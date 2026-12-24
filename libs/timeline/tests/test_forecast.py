import math
from pathlib import Path

import numpy as np
import pytest

from filings_timeline import features
from filings_timeline.forecast import TARGETS, Forecaster, feature_history
from filings_timeline.inference import MIN_LOG_RATE, NumpyModel
from filings_timeline.timeline import Timeline

from .test_inference import random_model


@pytest.fixture
def timeline(data_dir: Path) -> Timeline:
    return Timeline.load(data_dir / "dataset")


def fixed_rates(timeline: Timeline, rates: dict[str, float | np.ndarray]) -> NumpyModel:
    """A model whose intensities (a day) ignore the history: `rates` by type, one number or one
    per hazard range; every other type all but never."""
    model = random_model(timeline)
    bias = np.full((timeline.types, features.BINS), MIN_LOG_RATE)
    for name, rate in rates.items():
        bias[timeline.tokens.index(name)] = np.log(rate)
    model.weights["hazard.weight"] = np.zeros_like(model.weights["hazard.weight"])
    model.weights["hazard.bias"] = bias.reshape(-1)
    return model


def test_a_constant_rate_gives_poissons_chances(timeline: Timeline) -> None:
    model = fixed_rates(timeline, {"4 sell": 0.05, "8-K 1.01": 0.002})
    forecaster = Forecaster(model, targets=["8-K 1.01"], samples=4000)
    cutoff = timeline.days[int(timeline.starts[3]) + 50] + 0.5
    got = forecaster.forecast(timeline, 3, cutoff, 90.0, np.random.default_rng(1))
    assert got is not None
    target, sell = timeline.tokens.index("8-K 1.01"), timeline.tokens.index("4 sell")
    # The forecast type's chance is exact: every sample's future has the same intensity.
    assert got.probability[target] == pytest.approx(1 - math.exp(-0.18), abs=1e-9)
    assert got.expected[target] == pytest.approx(0.18, abs=1e-9)
    # A counted type's, within sampling error (sd of the mean count: sqrt(4.5 / 4000) = 0.034).
    assert got.expected[sell] == pytest.approx(4.5, abs=0.12)
    assert got.probability[sell] == pytest.approx(1 - math.exp(-4.5), abs=0.01)
    assert got.stopped == 0


def test_the_intensity_is_followed_through_its_ranges(timeline: Timeline) -> None:
    # Nothing else happens, so the forecast type's intensity after the company's last event
    # holds for the whole horizon, changing at each range's edge.
    rates = np.geomspace(1.0, 1e-4, features.BINS)
    model = fixed_rates(timeline, {"8-K 1.01": rates})
    company = 5
    days = timeline.days[timeline.starts[company] : timeline.starts[company + 1]]
    cutoff = days[30] + 3.5
    since = cutoff - days[days < cutoff][-1]  # from the last event before the cutoff
    got = Forecaster(model, targets=["8-K 1.01"], samples=3).forecast(
        timeline, company, cutoff, 90.0, np.random.default_rng(2)
    )
    assert got is not None
    room = features.overlap(np.array([since]), np.array([since + 90.0]))[0]
    expected = float(rates @ room)
    assert got.expected[timeline.tokens.index("8-K 1.01")] == pytest.approx(expected, rel=1e-9)


@pytest.mark.parametrize("batch", [None, 3])  # 3: batches of 3, 3 and 1
def test_futures_stop_at_the_most_events(timeline: Timeline, batch: int | None) -> None:
    model = fixed_rates(timeline, {"4 sell": 1000.0})
    forecaster = Forecaster(model, targets=["8-K 1.01"], samples=7, max_events=5, batch=batch)
    got = forecaster.forecast(timeline, 0, timeline.days[100], 90.0, np.random.default_rng(3))
    assert got is not None
    assert got.stopped == 7
    assert got.expected[timeline.tokens.index("4 sell")] == 5


def test_no_forecast_without_earlier_events(timeline: Timeline) -> None:
    model = fixed_rates(timeline, {"4 sell": 0.05})
    first = timeline.days[int(timeline.starts[2])]
    forecaster = Forecaster(model, targets=["8-K 1.01"], samples=2)
    assert forecaster.forecast(timeline, 2, first, 90.0, np.random.default_rng(0)) is None


def test_unknown_types_are_refused(timeline: Timeline) -> None:
    with pytest.raises(ValueError, match="no type"):
        Forecaster(random_model(timeline), targets=["8-K 4.02"])


TOKENS = ("10-K", "10-Q", "8-K 2.02", "DEF 14A", "15-12B", "4 sell", "8-K 1.01")


def test_the_history_kept_gives_later_events_the_same_inputs() -> None:
    """A company's later events computed after only `feature_history` of its earlier ones have
    the inputs they have after all of them: for every cutoff of a timeline with reports years
    apart, proxy statements, a deregistration and bursts of trades."""
    rng = np.random.default_rng(4)
    chunks = [
        np.sort(rng.uniform(lo, hi, size))
        for lo, hi, size in ((0, 2000, 120), (2100, 2200, 60), (2900, 3000, 40))
    ]
    days = np.unique(np.round(np.concatenate(chunks), 3))
    token = rng.choice(len(TOKENS), size=len(days), p=[0.04, 0.1, 0.06, 0.03, 0.01, 0.5, 0.26])
    full = Timeline.from_arrays(
        company=np.zeros(len(days), dtype=np.intp),
        days=days,
        token=token,
        tokens=TOKENS,
        marks={"trade": rng.integers(0, 3, len(days))},
        end=4000.0,
        validation_start=3000.0,
        test_start=3500.0,
    )
    every = features.compute(full)
    for cut in range(1, len(days) - 3):
        kept = feature_history(days[:cut], TOKENS, token[:cut])
        rows = np.r_[kept, np.arange(cut, cut + 3)]
        part = Timeline.from_arrays(
            company=np.zeros(len(rows), dtype=np.intp),
            days=days[rows],
            token=token[rows],
            tokens=TOKENS,
            marks={"trade": full.marks["trade"][rows]},
            end=full.end,
            validation_start=full.validation_start,
            test_start=full.test_start,
        )
        computed = features.compute(part)
        for name, values in every.items():
            np.testing.assert_array_equal(computed[name][-3:], values[cut : cut + 3], err_msg=name)


@pytest.mark.parametrize(("name", "item"), [("8-K 1.01", True), ("4 sell", False)])
def test_only_an_8ks_items_come_at_the_same_moment(
    timeline: Timeline, name: str, item: bool
) -> None:
    # Follow-ups within the hour, mostly within a minute (3,000 a day: a mean gap of 29 s).
    rates = np.full(features.BINS, 0.05)
    rates[0] = 3000.0
    model = fixed_rates(timeline, {name: rates})
    got = Forecaster(model, targets=["8-K 2.02"], samples=40, max_events=6).forecast(
        timeline, 1, timeline.days[200] + 0.5, 90.0, np.random.default_rng(5), paths=True
    )
    assert got is not None
    gaps = np.concatenate([np.diff(days) for days, _ in got.paths])
    assert len(gaps) > 100
    if item:
        # Every gap under a minute became none; the longer ones stayed.
        assert (gaps == 0).mean() > 0.6
        assert not ((gaps > 0) & (gaps < 1 / 1440)).any()
    else:
        assert (gaps > 0).all()
        assert (gaps < 1 / 1440).mean() > 0.6


def test_batches_change_the_draws_not_the_forecast(timeline: Timeline) -> None:
    model = random_model(timeline, seed=3, max_log_rate=-4.0)
    company = 4
    cutoff = timeline.days[int(timeline.starts[company]) + 40] + 0.5

    def forecast(batch: int | None, samples: int, seed: int) -> np.ndarray:
        forecaster = Forecaster(model, targets=["8-K 1.01"], samples=samples, batch=batch)
        got = forecaster.forecast(timeline, company, cutoff, 90.0, np.random.default_rng(seed))
        assert got is not None
        assert got.samples == samples
        return np.concatenate([got.probability, got.expected, [got.stopped]])

    # One batch of all the samples is the forecast drawn all together, draw for draw.
    assert np.array_equal(forecast(None, 12, 0), forecast(12, 12, 0))
    assert np.array_equal(forecast(None, 12, 0), forecast(40, 12, 0))
    # Smaller batches (the last one short) draw other futures from the same distribution.
    together, batched = forecast(None, 600, 1), forecast(7, 600, 2)
    assert not np.array_equal(together, batched)
    types = timeline.types
    # Each chance's sampling error is at most sqrt(0.25 / 600) = 0.02, so a difference's is at
    # most 0.029: 0.08 is almost three of them.
    np.testing.assert_allclose(batched[:types], together[:types], atol=0.08)


def test_every_forecast_type_has_its_own_wording() -> None:
    from filings_common import forecasts

    for token in TARGETS:
        words = forecasts.filings(token)
        assert not words.startswith("Forms "), token  # the fallback
        assert "(" in words, token  # names the form or item


def test_the_error_is_how_far_a_forecast_moves_with_other_futures(timeline: Timeline) -> None:
    model = random_model(timeline, seed=3, max_log_rate=-3.0)
    forecaster = Forecaster(model, targets=["8-K 1.01"], samples=32)
    company = 4
    cutoff = timeline.days[int(timeline.starts[company]) + 40] + 0.5
    runs = []
    for seed in range(60):
        got = forecaster.forecast(timeline, company, cutoff, 90.0, np.random.default_rng(seed))
        assert got is not None
        runs.append((got.probability, got.error))
    chances, errors = (np.array(values) for values in zip(*runs, strict=True))
    spread = chances.std(axis=0, ddof=1)
    moves = spread > 1e-6
    assert moves.any()
    # 60 runs know the spread to about 10%.
    ratio = np.sqrt((errors**2).mean(axis=0))[moves] / spread[moves]
    assert ((ratio > 0.6) & (ratio < 1.5)).all(), ratio


def test_one_future_says_nothing_about_its_error(timeline: Timeline) -> None:
    model = random_model(timeline, seed=3, max_log_rate=-4.0)
    forecaster = Forecaster(model, targets=["8-K 1.01"], samples=1)
    cutoff = timeline.days[int(timeline.starts[4]) + 40] + 0.5
    got = forecaster.forecast(timeline, 4, cutoff, 90.0, np.random.default_rng(0))
    assert got is not None
    assert np.isinf(got.error).all()
