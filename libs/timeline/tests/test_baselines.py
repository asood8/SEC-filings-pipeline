import itertools
import json
from collections.abc import Callable
from pathlib import Path

import numpy as np
import pytest

from filings_timeline import baselines as b
from filings_timeline.evaluate import Scores, evaluate
from filings_timeline.timeline import Timeline
from filings_timeline.walk import walk

Simulate = Callable[..., tuple[np.ndarray, np.ndarray, np.ndarray]]

# Real type names, so the calendar model's earnings clock and quarter state are in play.
TOKENS = ("8-K 2.02", "10-Q", "10-K", "15-12B", "8-K 1.01", "4 sell")
RATES = [0.012, 0.009, 0.003, 0.0005, 0.01, 0.03]  # per day


@pytest.fixture
def timeline(poisson: Simulate) -> Timeline:
    company, days, token = poisson(np.random.default_rng(7), companies=6, rates=RATES, days=900.0)
    return Timeline.from_arrays(
        company=company,
        days=days,
        token=token,
        tokens=TOKENS,
        end=900.0,
        validation_start=500.0,
        test_start=700.0,
    )


def _models(timeline: Timeline) -> list[b.RateModel | b.HawkesModel]:
    rng = np.random.default_rng(1)
    types = timeline.types
    rate = b.RateModel(np.array(RATES), prior_days=120.0, half_life=200.0)
    tables = {name: rng.lognormal(0, 0.7, (types, size)) for name, size in b.TABLES.items()}
    calendar = b.CalendarModel(rate, TOKENS, tables)
    hawkes = b.HawkesModel(
        b.CalendarModel(rate, TOKENS, tables),
        gamma=rng.uniform(0.5, 1.5, types),
        alpha=rng.uniform(0, 0.1, (types, types, len(b.TIMESCALES))),
    )
    return [rate, calendar, hawkes]


@pytest.mark.parametrize("which", [0, 1, 2], ids=["rate", "calendar", "hawkes"])
def test_the_compensator_is_the_integral_of_the_intensity(timeline: Timeline, which: int) -> None:
    """Integrate each type's intensity numerically between one company's events, with the
    model's state frozen, and compare with the model's own compensator."""
    model = _models(timeline)[which]
    s, e = timeline.starts[0], timeline.starts[1]
    model.start(1)
    one = slice(0, 1)
    checked = 0
    for i in range(s, e):
        at, token = timeline.days[i], timeline.token[i]
        if i > s:
            lo, hi = timeline.days[i - 1], at
            if hi - lo > 0.5:
                compensator = model.compensator(one, np.array([lo]), np.array([hi]))[0]
                grid = lo + (np.arange(20_000) + 0.5) * (hi - lo) / 20_000
                rows = np.zeros(len(grid), dtype=np.intp)
                for k in range(timeline.types):
                    tokens = np.full(len(grid), k)
                    values = model.intensity(rows, grid, tokens, rows)
                    numeric = values.sum() * (hi - lo) / len(grid)
                    assert compensator[k] == pytest.approx(numeric, rel=2e-3)
                checked += 1
        model.observe(one, np.array([at]), np.array([token]), np.array([i]))
        if checked >= 12:
            break
    assert checked >= 12


class Recorder:
    def __init__(self) -> None:
        self.loglik = 0.0
        self.compensator = 0.0
        self.events = 0

    def step(self, rows, compensator, token, intensity, index):  # type: ignore[no-untyped-def]
        self.loglik += float(np.log(intensity).sum())
        self.compensator += float(compensator.sum())
        self.events += len(token)

    def finish(self, rows, compensator):  # type: ignore[no-untyped-def]
        self.compensator += float(compensator.sum())


@pytest.mark.parametrize("which", [0, 1, 2], ids=["rate", "calendar", "hawkes"])
@pytest.mark.parametrize("score_from", [0.0, 500.0])
def test_walking_companies_together_is_walking_them_one_by_one(
    timeline: Timeline, which: int, score_from: float
) -> None:
    together = Recorder()
    walk(
        timeline,
        np.arange(timeline.companies),
        score_from=score_from,
        until=900.0,
        model=_models(timeline)[which],
        sink=together,
    )
    alone = Recorder()
    for company in range(timeline.companies):
        walk(
            timeline,
            np.array([company]),
            score_from=score_from,
            until=900.0,
            model=_models(timeline)[which],
            sink=alone,
        )
    assert together.events == alone.events > 0
    assert together.loglik == pytest.approx(alone.loglik)
    assert together.compensator == pytest.approx(alone.compensator)
    if score_from == 0.0:
        first_events = timeline.companies
        assert together.events == len(timeline.days) - first_events


def test_scoring_stops_at_until_and_counts_the_silence_after(timeline: Timeline) -> None:
    rate = b.RateModel(np.array(RATES), prior_days=1e12, half_life=None)  # just the prior
    scores = Scores(timeline.companies, timeline.types)
    walk(
        timeline,
        np.arange(timeline.companies),
        score_from=500.0,
        until=700.0,
        model=rate,
        sink=scores,
    )
    window = (timeline.days >= 500) & (timeline.days < 700)
    assert scores.events.sum() == window.sum()
    # A constant rate integrates to rate x length, for every company.
    assert scores.compensator == pytest.approx(np.array(RATES) * 200 * timeline.companies)


def _hawkes_events(
    rng: np.random.Generator, *, companies: int, days: float, mu: float, alpha: float, scale: float
) -> Timeline:
    """One type: a background at `mu` per day, each event having Poisson(alpha) children
    after exponential delays with mean `scale` days (the branching form of a Hawkes process)."""
    rows = []
    for company in range(companies):
        generation = rng.uniform(0, days, rng.poisson(mu * days))
        events = [generation]
        while len(generation):
            children = rng.poisson(alpha, len(generation))
            generation = np.repeat(generation, children) + rng.exponential(scale, children.sum())
            generation = generation[generation < days]
            events.append(generation)
        at = np.sort(np.concatenate(events))
        rows.append(np.column_stack([np.full(len(at), company), at]))
    table = np.concatenate(rows)
    return Timeline.from_arrays(
        company=table[:, 0].astype(np.intp),
        days=table[:, 1],
        token=np.zeros(len(table)),
        tokens=("X",),
        end=days,
        validation_start=days,
        test_start=days,
    )


def test_em_recovers_a_simulated_hawkes_process() -> None:
    timeline = _hawkes_events(
        np.random.default_rng(11), companies=300, days=1000.0, mu=0.02, alpha=0.5, scale=2.0
    )
    background = b.CalendarModel(
        b.RateModel(np.array([0.02]), prior_days=1e12, half_life=None), ("X",)
    )
    model = b.fit_hawkes(
        timeline,
        background,
        np.arange(300),
        until=1000.0,
        timescales=(2.0,),
        iterations=200,
        tolerance=1e-7,
        log=lambda _: None,
    )
    assert model.alpha[0, 0, 0] == pytest.approx(0.5, abs=0.06)
    assert model.gamma[0] == pytest.approx(1.0, abs=0.12)


def test_em_never_lowers_the_likelihood() -> None:
    timeline = _hawkes_events(
        np.random.default_rng(5), companies=50, days=500.0, mu=0.03, alpha=0.4, scale=1.0
    )
    logged: list[float] = []
    background = b.CalendarModel(
        b.RateModel(np.array([0.03]), prior_days=30.0, half_life=None), ("X",)
    )
    b.fit_hawkes(
        timeline,
        background,
        np.arange(50),
        until=500.0,
        iterations=15,
        tolerance=-1.0,
        refits=2,
        log=lambda line: logged.append(float(line.rsplit(" ", 1)[1])),
    )
    # Three rounds of 15 EM iterations, with the four tables refitted between them
    assert len(logged) == 3 * 15 + 2 * len(b.TABLES)
    assert all(later >= earlier - 1e-9 for earlier, later in itertools.pairwise(logged))


def test_refitting_the_background_finds_the_true_one() -> None:
    # A Hawkes process with a flat background: the calendar, fitted to every event, mistakes
    # the bursts for a busy first days after each event; the Hawkes fit's background doesn't.
    timeline = _hawkes_events(
        np.random.default_rng(3), companies=300, days=1000.0, mu=0.02, alpha=0.5, scale=0.5
    )
    rate = b.RateModel(np.array([0.02]), prior_days=1e12, half_life=None)
    calendar = b.fit_calendar(timeline, rate, np.arange(300), until=1000.0, log=lambda _: None)
    fitted = {name: table.copy() for name, table in calendar.tables.items()}

    def first_days(tables: dict[str, np.ndarray]) -> float:
        silence = tables["silence"][0]
        return float(silence[0] / silence[2:5].mean())  # under a day / 7-180 days

    model = b.fit_hawkes(
        timeline,
        calendar,
        np.arange(300),
        until=1000.0,
        timescales=(0.5,),
        iterations=200,
        tolerance=1e-7,
        tie_silence_below=7.0,
        log=lambda _: None,
    )
    assert first_days(calendar.tables) > 10
    assert first_days(model.background.tables) == pytest.approx(1.0, abs=0.1)
    assert model.alpha[0, 0, 0] == pytest.approx(0.5, abs=0.03)
    # The calendar it started from is a baseline of its own, left as it was.
    assert all(np.array_equal(calendar.tables[name], fitted[name]) for name in fitted)


def test_the_calendar_finds_a_busy_month(poisson: Simulate) -> None:
    january = 3.0  # three times as many events in January

    def factor(at: np.ndarray) -> np.ndarray:
        from filings_timeline.clocks import month

        return np.where(month(at) == 0, january, 1.0)

    company, days, token = poisson(
        np.random.default_rng(2), companies=60, rates=[0.1], days=3650.0, factor=factor
    )
    timeline = Timeline.from_arrays(
        company=company,
        days=days,
        token=token,
        tokens=("X",),
        end=3650.0,
        validation_start=3650.0,
        test_start=3650.0,
    )
    rate = b.RateModel(np.array([0.1]), prior_days=1e12, half_life=None)
    model = b.fit_calendar(timeline, rate, np.arange(60), until=3650.0, log=lambda _: None)
    months = model.tables["month"][0]
    assert months[0] / months[1:].mean() == pytest.approx(january, rel=0.1)


def test_saved_models_load_and_score_the_same(timeline: Timeline, tmp_path: Path) -> None:
    window = timeline.windows()["test"]
    for model in _models(timeline):
        b.save(model, tmp_path / f"{model.name}.npz")
        loaded = b.load(tmp_path / f"{model.name}.npz", TOKENS)
        assert loaded.name == model.name
        assert type(loaded) is type(model)
        # As JSON, so a NaN (a type with no events in the window) compares equal to itself
        assert json.dumps(evaluate(loaded, timeline, window).to_json()) == json.dumps(
            evaluate(model, timeline, window).to_json()
        )


def test_a_saved_model_for_another_vocabulary_is_refused(
    timeline: Timeline, tmp_path: Path
) -> None:
    b.save(_models(timeline)[0], tmp_path / "rate.npz")
    with pytest.raises(ValueError, match="types"):
        b.load(tmp_path / "rate.npz", (*TOKENS, "8-K 9.99"))
