"""Fit the three baselines and score them: `filings-timeline baselines` (ADR-0024, phase 1).

Parameters are fitted on the training years (2006-2021); the rate model's two settings are
chosen on the validation years (2022-2023); every model is then scored on validation and test
(2024 on). The neural model of phase 2 follows the same protocol, and the gate compares it
with the Hawkes model's test score.
"""

import json
import time
from collections.abc import Callable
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
            score = evaluate(candidate, timeline, windows["validation"]).nll_nonroutine
            log(f"rate prior {prior_days:g} days, half-life {half_life}: {score:.4f}")
            if best is None or score < best[0]:
                best = (score, candidate)
    assert best is not None
    rate = best[1]

    companies = np.unique(timeline.company_of()[timeline.days < train_end])
    if sample and sample < len(companies):
        rng = np.random.default_rng(0)
        companies = np.sort(rng.choice(companies, sample, replace=False))
    log(f"fitting on {len(companies):,} companies' training years")
    calendar = baselines.fit_calendar(timeline, rate, companies, until=train_end, log=log)
    hawkes = baselines.fit_hawkes(
        timeline, calendar, companies, until=train_end, iterations=iterations, log=log
    )

    results = []
    for model in (rate, calendar, hawkes):
        baselines.save(model, out / f"{model.name}.npz")
        for name in ("validation", "test"):
            result = evaluate(model, timeline, windows[name])
            log(
                f"{model.name} on {name}: {result.nll_nonroutine:.4f} nats per non-routine "
                f"event, calibration {result.calibration}"
            )
            results.append(result)
    marks = {name: marks_reference(timeline, windows[name]) for name in ("validation", "test")}
    settings: dict[str, object] = {
        "rate_prior_days": rate.prior_days,
        "rate_half_life": rate.half_life,
        "fitted_on_companies": len(companies),
        "hawkes_timescales_days": list(baselines.TIMESCALES),
        "minutes": round((time.monotonic() - started) / 60, 1),
        "finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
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
