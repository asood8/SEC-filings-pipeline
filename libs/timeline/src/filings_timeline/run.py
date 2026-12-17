"""Fit the three baselines and score them: `filings-timeline baselines` (ADR-0024, phase 1).

Parameters are fitted on the training years (2006-2021); the rate model's two settings are
chosen on the validation years (2022-2023); every model is then scored on validation and test
(2024 on). The neural model of phase 2 follows the same protocol, and the gate compares it
with the Hawkes model's test score.
"""

import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

from filings_timeline import baselines
from filings_timeline.evaluate import Result, evaluate, marks_reference
from filings_timeline.report import render
from filings_timeline.timeline import Timeline

# The rate model's settings tried on the validation years: days of the all-company rate in the
# prior, and the half-life (days) of the weight on a company's past events (None: no decay).
PRIOR_DAYS = (90.0, 365.0)
HALF_LIVES = (None, 365.0, 730.0, 1461.0)
MODELS = ("rate", "calendar", "hawkes")


@dataclass(frozen=True)
class Run:
    results: list[Result]
    marks: dict[str, float | None]
    settings: dict[str, object]


def run_baselines(
    timeline: Timeline,
    out: Path,
    *,
    sample: int | None = None,
    iterations: int = 30,
    hawkes_refits: int = 2,
    log: Callable[[str], None] = print,
) -> Run:
    windows = timeline.windows()
    train_end = timeline.validation_start
    started = time.monotonic()

    prior = baselines.prior_rates(timeline, train_end)
    best: tuple[float, baselines.RateModel] | None = None
    for prior_days in PRIOR_DAYS:
        for half_life in HALF_LIVES:
            candidate = baselines.RateModel(prior, prior_days, half_life)
            nll = evaluate(candidate, timeline, windows["validation"]).nll_nonroutine
            log(f"rate prior {prior_days:g} days, half-life {half_life}: {nll:.4f}")
            if best is None or nll < best[0]:
                best = (nll, candidate)
    assert best is not None
    rate = best[1]

    companies = np.unique(timeline.company_of()[timeline.days < train_end])
    if sample and sample < len(companies):
        rng = np.random.default_rng(0)
        companies = np.sort(rng.choice(companies, sample, replace=False))
    log(f"fitting on {len(companies):,} companies' training years")
    calendar = baselines.fit_calendar(timeline, rate, companies, until=train_end, log=log)
    hawkes = baselines.fit_hawkes(
        timeline,
        calendar,
        companies,
        until=train_end,
        iterations=iterations,
        refits=hawkes_refits,
        log=log,
    )

    for model in (rate, calendar, hawkes):
        baselines.save(model, out / f"{model.name}.npz")
    settings: dict[str, object] = {
        "rate_prior_days": rate.prior_days,
        "rate_half_life": rate.half_life,
        "fitted_on_companies": len(companies),
        "hawkes_timescales_days": list(baselines.TIMESCALES),
        "hawkes_background_refits": hawkes_refits,
        "hawkes_silence_tied_below_days": max(baselines.TIMESCALES),
        "fit_minutes": round((time.monotonic() - started) / 60, 1),
        "fitted_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    return score(timeline, out, [rate, calendar, hawkes], settings, log=log)


def rescore(timeline: Timeline, out: Path, *, log: Callable[[str], None] = print) -> Run:
    """Score the models saved in `out` again, without fitting (after a change to the scores)."""
    models = [baselines.load(out / f"{name}.npz", timeline.tokens) for name in MODELS]
    evaluation = out / "evaluation.json"
    settings = json.loads(evaluation.read_text())["settings"] if evaluation.exists() else {}
    return score(timeline, out, models, settings, log=log)


def score(
    timeline: Timeline,
    out: Path,
    models: Sequence[baselines.RateModel | baselines.HawkesModel],
    settings: dict[str, object],
    *,
    log: Callable[[str], None] = print,
) -> Run:
    windows = timeline.windows()
    results = []
    for model in models:
        for name in ("validation", "test"):
            result = evaluate(model, timeline, windows[name])
            log(
                f"{model.name} on {name}: {result.nll_nonroutine:.4f} nats per non-routine "
                f"event ({_num(result.nll_after_quiet)} after a quiet hour, "
                f"{_num(result.nll_after_quiet_from_hour)} from one hour on, "
                f"{_num(result.nll_in_burst)} in a burst), calibration {_num(result.calibration)}"
            )
            results.append(result)
    marks = {name: marks_reference(timeline, windows[name]) for name in ("validation", "test")}
    run = Run(results, marks, settings)
    out.mkdir(parents=True, exist_ok=True)
    (out / "evaluation.json").write_text(
        json.dumps(
            {
                "settings": settings,
                "marks_reference": marks,
                "results": [r.to_json() for r in results],
            },
            indent=1,
        )
    )
    (out / "baselines.md").write_text(render(run.results, run.marks, run.settings))
    return run


def _num(value: float | None) -> str:
    return "-" if value is None else f"{value:.4f}"
