from collections.abc import Callable

import numpy as np
import pytest

from filings_timeline import baselines as b
from filings_timeline import features
from filings_timeline.evaluate import evaluate
from filings_timeline.hazard import HazardModel
from filings_timeline.timeline import Timeline, Window

Simulate = Callable[..., tuple[np.ndarray, np.ndarray, np.ndarray]]
TOKENS = ("10-Q", "8-K 1.01", "4 sell")
RATES = [0.01, 0.02, 0.05]


@pytest.fixture
def timeline(poisson: Simulate) -> Timeline:
    company, days, token = poisson(np.random.default_rng(3), companies=30, rates=RATES, days=900.0)
    return Timeline.from_arrays(
        company=company,
        days=days,
        token=token,
        tokens=TOKENS,
        end=900.0,
        validation_start=500.0,
        test_start=700.0,
    )


def _all_events(timeline: Timeline, log_rate: Callable[[np.ndarray], np.ndarray]):  # type: ignore[no-untyped-def]
    """Intensities for every event of the companies asked for."""

    def hazards(companies: np.ndarray, window: Window) -> tuple[np.ndarray, np.ndarray]:
        index = np.concatenate(
            [np.arange(timeline.starts[c], timeline.starts[c + 1]) for c in companies]
        )
        return index, log_rate(index)

    return hazards


def test_constant_intensities_score_like_the_rate_model(timeline: Timeline) -> None:
    constant = np.log(np.array(RATES))[None, :, None]

    def log_rate(index: np.ndarray) -> np.ndarray:
        return np.broadcast_to(constant, (len(index), len(RATES), features.BINS)).copy()

    window = timeline.windows()["test"]
    rate = evaluate(b.RateModel(np.array(RATES), 1e12, None), timeline, window)
    for batch in (4, 1000):
        model = HazardModel("constant", timeline, _all_events(timeline, log_rate), batch)
        result = evaluate(model, timeline, window)
        assert result.nll == pytest.approx(rate.nll, rel=1e-6)
        assert result.nll_nonroutine == pytest.approx(rate.nll_nonroutine, rel=1e-6)
        assert result.calibration == pytest.approx(rate.calibration, rel=1e-6)
        assert result.events == rate.events


def test_batches_of_companies_score_the_same(timeline: Timeline) -> None:
    rng = np.random.default_rng(5)
    table = rng.normal(-4, 1, (len(timeline.days), len(RATES), features.BINS))
    window = timeline.windows()["validation"]
    results = [
        evaluate(
            HazardModel("random", timeline, _all_events(timeline, lambda i: table[i]), batch),
            timeline,
            window,
        )
        for batch in (3, 7, 1000)
    ]
    first = results[0]
    for other in results[1:]:  # the same, up to the order of floating-point sums
        assert other.events == first.events
        for name in ("nll", "nll_nonroutine", "nll_after_quiet", "calibration", "counts_off"):
            assert getattr(other, name) == pytest.approx(getattr(first, name), rel=1e-12)
        for a, c in zip(other.types, first.types, strict=True):
            assert a.calibration == pytest.approx(c.calibration, rel=1e-12)


def test_the_compensator_is_the_integral_of_the_intensity(timeline: Timeline) -> None:
    rng = np.random.default_rng(6)
    table = rng.normal(-3, 1.5, (len(timeline.days), len(RATES), features.BINS))
    model = HazardModel("random", timeline, _all_events(timeline, lambda i: table[i]), 100)
    model.prepare(np.array([0]), timeline.windows()["train"])
    model.start(1)
    one = slice(0, 1)
    s = timeline.starts[0]
    model.observe(one, timeline.days[s : s + 1], timeline.token[s : s + 1], np.array([s]))
    lo, hi = timeline.days[s], timeline.days[s] + 900.0  # through every range after the event
    compensator = model.compensator(one, np.array([lo + 0.01]), np.array([hi]))[0]
    grid = np.geomspace(0.01, 900.0, 400_001)
    middle, width = (grid[1:] + grid[:-1]) / 2, np.diff(grid)
    rows = np.zeros(len(middle), dtype=np.intp)
    for k in range(len(RATES)):
        values = model.intensity(rows, lo + middle, np.full(len(middle), k), rows)
        assert compensator[k] == pytest.approx((values * width).sum(), rel=1e-3)


def test_an_event_without_intensities_is_refused(timeline: Timeline) -> None:
    def none(companies: np.ndarray, window: Window) -> tuple[np.ndarray, np.ndarray]:
        return np.zeros(0, dtype=np.int64), np.zeros((0, len(RATES), features.BINS))

    with pytest.raises(ValueError, match="no intensities"):
        evaluate(HazardModel("none", timeline, none, 10), timeline, timeline.windows()["test"])
