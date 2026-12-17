import json
import math
from collections.abc import Callable
from pathlib import Path

import numpy as np
import pytest

from filings_timeline import baselines as b
from filings_timeline.cli import main
from filings_timeline.evaluate import Result, evaluate, marks_reference, rescaling_error
from filings_timeline.timeline import Timeline, Window

Simulate = Callable[..., tuple[np.ndarray, np.ndarray, np.ndarray]]


def test_rescaled_gaps_of_the_right_model_are_uniform() -> None:
    rng = np.random.default_rng(0)
    event = rng.exponential(1.0, 20_000)
    cut = rng.exponential(2.0, len(event))  # where the window ends, independently
    gap, ended = np.minimum(event, cut), event <= cut
    right, wrong = rescaling_error(gap, ended), rescaling_error(gap * 2, ended)
    assert right is not None
    assert right < 0.01
    # A model expecting events twice as often as they come (its gaps twice too long)
    assert wrong is not None
    assert wrong > 0.1


def test_no_event_means_no_calibration() -> None:
    assert rescaling_error(np.array([0.5, 2.0]), np.array([False, False])) is None


def test_the_true_model_is_calibrated_and_a_wrong_one_is_not(poisson: Simulate) -> None:
    rates = [0.05, 0.01]
    company, days, token = poisson(
        np.random.default_rng(4), companies=300, rates=rates, days=1095.0
    )
    timeline = Timeline.from_arrays(
        company=company,
        days=days,
        token=token,
        tokens=("8-K 1.01", "4 sell"),
        end=1095.0,
        validation_start=365.0,
        test_start=730.0,
    )
    window = timeline.windows()["test"]
    true = evaluate(b.RateModel(np.array(rates), 1e12, None), timeline, window)
    wrong = evaluate(b.RateModel(np.array(rates) * 3, 1e12, None), timeline, window)
    assert true.companies == 300
    assert true.calibration is not None
    assert true.calibration < 0.02
    assert true.counts_off is not None
    assert true.counts_off < 0.05
    assert wrong.calibration is not None
    assert wrong.calibration > 0.15
    assert wrong.nll_nonroutine > true.nll_nonroutine
    # The exact NLL of a Poisson process: per event, log-rate terms plus rate x time.
    expected = -np.mean(np.log(np.array(rates)[timeline.token[timeline.days >= 730]]))
    expected += sum(rates) * 365 * 300 / true.nonroutine_events
    assert true.nll_nonroutine == pytest.approx(expected, rel=1e-9)


def test_routine_types_are_left_out_of_the_gates_measure(poisson: Simulate) -> None:
    company, days, token = poisson(
        np.random.default_rng(6), companies=50, rates=[0.02, 0.02], days=1095.0
    )
    timeline = Timeline.from_arrays(
        company=company,
        days=days,
        token=token,
        tokens=("10-Q", "8-K 1.01"),
        end=1095.0,
        validation_start=365.0,
        test_start=730.0,
    )
    result = evaluate(
        b.RateModel(np.array([0.02, 0.02]), 1e12, None), timeline, timeline.windows()["test"]
    )
    routine, nonroutine = result.types
    assert routine.routine
    assert not nonroutine.routine
    assert result.nonroutine_events == nonroutine.events
    assert result.nll_nonroutine == pytest.approx(nonroutine.nll)


def test_the_measure_splits_into_quiet_starts_and_bursts() -> None:
    # One company; the test window is days 10-30. Rates: 10-Q 0.1, 8-K 1.01 0.2 per day.
    # Events in the window: an 8-K at 12 (after quiet), another 0.01 days later (a burst),
    # a 10-Q at 20 (routine: not counted, but the stretch before it is quiet time), and an
    # 8-K 0.02 days after the 10-Q (a burst).
    timeline = Timeline.from_arrays(
        company=np.zeros(5, dtype=np.intp),
        days=np.array([0.0, 12.0, 12.01, 20.0, 20.02]),
        token=np.array([1, 1, 1, 0, 1]),
        tokens=("10-Q", "8-K 1.01"),
        end=30.0,
        validation_start=5.0,
        test_start=10.0,
    )
    model = b.RateModel(np.array([0.1, 0.2]), 1e12, None)
    result = evaluate(model, timeline, timeline.windows()["test"])
    log_rate = math.log(0.2)
    quiet = 0.2 * (2.0 + 7.99 + 9.98) - log_rate  # 10-12, 12.01-20, 20.02-30; the 8-K at 12
    burst = 0.2 * (0.01 + 0.02) - 2 * log_rate
    assert result.events_after_quiet == 1
    assert result.nll_after_quiet == pytest.approx(quiet, rel=1e-6)
    # From one hour on, the first hour after the 8-K at 12.01 and after the one at 20.02 is
    # left out (the stretch from 10 starts long after the event at 0).
    assert result.nll_after_quiet_from_hour == pytest.approx(quiet - 2 * 0.2 / 24, rel=1e-6)
    assert result.nll_in_burst == pytest.approx(burst / 2, rel=1e-6)
    assert result.nll_nonroutine == pytest.approx((quiet + burst) / 3, rel=1e-6)
    assert (result.events_same_time, result.nll_same_time) == (0, None)  # no ties here
    assert result.nll_rest_of_burst() == pytest.approx(result.nll_in_burst)


def test_events_at_the_same_moment_are_reported_apart() -> None:
    # An 8-K at 12 (after quiet), a second item at the same moment, a third 0.01 days later,
    # and a 10-Q at that moment too (routine: not counted). Rates as above.
    timeline = Timeline.from_arrays(
        company=np.zeros(5, dtype=np.intp),
        days=np.array([0.0, 12.0, 12.0, 12.01, 12.01]),
        token=np.array([1, 1, 1, 1, 0]),
        tokens=("10-Q", "8-K 1.01"),
        end=30.0,
        validation_start=5.0,
        test_start=10.0,
    )
    model = b.RateModel(np.array([0.1, 0.2]), 1e12, None)
    result = evaluate(model, timeline, timeline.windows()["test"])
    log_rate = math.log(0.2)
    assert result.events_same_time == 1  # the second item; the 10-Q isn't counted
    assert result.nll_same_time == pytest.approx(-log_rate)  # no time passed: no compensator
    assert result.nll_rest_of_burst() == pytest.approx(0.2 * 0.01 - log_rate, rel=1e-6)
    assert result.nll_in_burst == pytest.approx((0.2 * 0.01 - 2 * log_rate) / 2, rel=1e-6)
    saved = Result.from_json(result.to_json())
    assert saved == result
    old = {k: v for k, v in result.to_json().items() if "same_time" not in k}
    assert Result.from_json(old).nll_rest_of_burst() is None  # scores saved before the split


def test_the_parts_add_up_to_the_measure(poisson: Simulate) -> None:
    company, days, token = poisson(
        np.random.default_rng(9), companies=200, rates=[0.3, 0.5, 0.2], days=1095.0
    )
    days = np.round(days * 24) / 24  # whole hours, so some events share a timestamp
    timeline = Timeline.from_arrays(
        company=company,
        days=days,
        token=token,
        tokens=("10-Q", "8-K 1.01", "4 sell"),
        end=1095.0,
        validation_start=365.0,
        test_start=730.0,
    )
    model = b.RateModel(np.array([0.3, 0.5, 0.2]), 90.0, 365.0)
    result = evaluate(model, timeline, timeline.windows()["test"])
    assert result.nll_after_quiet is not None
    assert result.nll_in_burst is not None
    in_burst = result.nonroutine_events - result.events_after_quiet
    assert 0 < in_burst < result.events_after_quiet
    assert result.nll_after_quiet * result.events_after_quiet + (
        result.nll_in_burst * in_burst
    ) == pytest.approx(result.nll_nonroutine * result.nonroutine_events, rel=1e-9)
    # Leaving out each quiet stretch's first hour lowers it by that hour's non-routine
    # events: 0.7 a day for an hour, in about 1 / 0.7 quiet stretches per non-routine event
    # (the 10-Qs end stretches too).
    assert result.nll_after_quiet_from_hour is not None
    lowered = result.nll_after_quiet - result.nll_after_quiet_from_hour
    assert lowered == pytest.approx(1 / 24, rel=0.1)
    # The events at the same moment as the previous one: the non-routine events in the
    # window whose company's previous event has the same timestamp.
    window = timeline.windows()["test"]
    scored = np.isin(timeline.company_of(), timeline.active(window))
    first = np.zeros(len(timeline.days), dtype=bool)
    first[timeline.starts[:-1]] = True
    tied = np.r_[False, np.diff(timeline.days) == 0] & ~first
    in_window = (timeline.days >= window.start) & (timeline.days < window.end)
    counted = ~timeline.routine()[timeline.token]
    assert result.events_same_time == int((tied & in_window & counted & scored).sum()) > 0


def test_details_are_scored_by_their_training_frequencies() -> None:
    # Company 0 sells as an officer in training, then twice in the test window (one as a
    # director); company 1's 10-K carries no details.
    timeline = Timeline.from_arrays(
        company=np.array([0, 0, 0, 0, 1]),
        days=np.array([10.0, 20.0, 760.0, 800.0, 750.0]),
        token=np.array([0, 0, 0, 0, 1]),
        marks={"role": np.array([3, 3, 3, 4, 0])},
        tokens=("4 sell", "10-K"),
        end=1000.0,
        validation_start=365.0,
        test_start=740.0,
    )
    window = Window("test", 740.0, 1000.0)
    # 5 role values; officer seen twice among two training sales: (2 + 1) / (2 + 5).
    officer, director = 3 / 7, 1 / 7
    assert timeline.active(window).tolist() == []  # nobody filed in the year before
    assert marks_reference(timeline, window) is None
    wider = Window("test", 400.0, 1000.0)
    timeline_active = Timeline.from_arrays(
        company=np.array([0, 0, 0, 0, 0]),
        days=np.array([10.0, 20.0, 300.0, 760.0, 800.0]),
        token=np.array([0, 0, 1, 0, 0]),
        marks={"role": np.array([3, 3, 0, 3, 4])},
        tokens=("4 sell", "10-K"),
        end=1000.0,
        validation_start=365.0,
        test_start=740.0,
    )
    assert marks_reference(timeline_active, wider) == pytest.approx(
        -(np.log(officer) + np.log(director)) / 2
    )


def test_the_baselines_command(data_dir: Path) -> None:
    assert main(["--data-dir", str(data_dir), "baselines", "--iterations", "3"]) == 0
    models = data_dir / "models"
    assert {p.name for p in models.iterdir()} == {
        "rate.npz",
        "calendar.npz",
        "hawkes.npz",
        "evaluation.json",
        "baselines.md",
    }
    saved = (models / "evaluation.json").read_text()
    evaluation = json.loads(saved)
    scored = {(r["model"], r["window"]) for r in evaluation["results"]}
    assert scored == {
        (m, w) for m in ("rate", "calendar", "hawkes") for w in ("validation", "test")
    }
    report = (models / "baselines.md").read_text()
    assert "## The gate" in report
    assert "## After a quiet hour, and within a burst" in report
    assert "NLL after a quiet hour, from one hour on: at most" in report
    # Scoring the saved models again gives the same numbers, keeping the fit's settings.
    assert main(["--data-dir", str(data_dir), "baselines", "--rescore"]) == 0
    assert (models / "evaluation.json").read_text() == saved
    assert "| 4 sell |" in report
