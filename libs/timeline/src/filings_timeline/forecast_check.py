"""`filings-timeline forecast-check`: the model's forecasts judged against what happened
(ADR-0024, phase 5).

**What is judged.** At each quarter start in a window (whose 90 days end inside it), every
company with an event in the year before gets a forecast (`forecast.Forecaster`): for each rare
type, the chance of at least one in the next 90 days. Each is compared with what the company did
in those 90 days, and with three simpler forecasts:

- **all companies**: the share of company-quarters with one, over the five years before the
  window (only quarters whose 90 days end before it);
- **the company's industry**: the same within its SIC major group (two digits), pulled toward
  the overall share for small industries;
- **the company's own past**: how many of its last 12 quarters had one, pulled toward its
  industry's share.

**Calibration** (validation only): the model's chances for a type can be too high or too low
across the board, so each type gets one number, a shift of the log-odds fitted on the
validation years by logistic regression (pulled toward no shift). On the validation years it is
judged by fitting on the first year's quarters and scoring the second's, so the numbers shown
are out of sample.

**The check** (test years, once): a type's forecasts may be shown only if, on the test years,
with the calibration from the validation years,

- at least `MIN_EVENTS` company-quarters had one;
- they score better than the industry's share (lower log loss);
- the expected number is within 50% of the observed (observed / expected between 2/3 and 3/2),
  or no further off than the industry's share is;
- they rank the companies that had one above those that didn't (AUC at least `MIN_AUC`).

Like the gate, the test years are used once: every run is logged (`models/forecast-log.jsonl`),
and a model and calibration already in the log are refused unless `again` gives the reason.
"""

import hashlib
import json
import multiprocessing
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from filings_timeline import features
from filings_timeline.forecast import TARGETS, Forecaster
from filings_timeline.inference import NumpyModel
from filings_timeline.score import model_sha256
from filings_timeline.timeline import DAY_SECONDS, YEAR_DAYS, Timeline, Window
from filings_timeline.vocab import START

HORIZON = 90.0  # days
QUARTER_DAYS = YEAR_DAYS / 4
BASE_YEARS = 5  # the simpler forecasts' years before the window
INDUSTRY_PULL = 50.0  # company-quarters of the overall share an industry's share starts from
OWN_PULL = 4.0  # quarters of the industry's share a company's own share starts from
OWN_QUARTERS = 12
CALIBRATION_PULL = 1.0  # how strongly a type's shift is pulled toward none
MIN_EVENTS = 20
MIN_AUC = 0.7
OFF_BY = 1.5  # observed / expected allowed between 1 / OFF_BY and OFF_BY
METHOD_VERSION = 1  # the forecasts' method (forecast.py's sampling and this module's rules)


class CheckError(RuntimeError):
    """The check can't run (no calibration, or the test years already seen)."""


@dataclass(frozen=True)
class Outcomes:
    """Forecasts at each (company, cutoff) and what happened in the 90 days after."""

    company: np.ndarray  # (n,)
    cutoff: np.ndarray  # (n,) days since 2006
    probability: np.ndarray  # (n, types) the model's, uncalibrated
    observed: np.ndarray  # (n, types) events in the 90 days
    stopped: np.ndarray  # (n,) samples cut short at the event cap
    tokens: tuple[str, ...]
    model_sha256: str
    samples: int

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(
            path,
            company=self.company,
            cutoff=self.cutoff,
            probability=self.probability,
            observed=self.observed,
            stopped=self.stopped,
            meta=np.array(
                json.dumps(
                    {
                        "tokens": self.tokens,
                        "model_sha256": self.model_sha256,
                        "samples": self.samples,
                    }
                )
            ),
        )

    @classmethod
    def load(cls, path: Path) -> "Outcomes":
        with np.load(path) as saved:
            meta = json.loads(str(saved["meta"]))
            return cls(
                saved["company"],
                saved["cutoff"],
                saved["probability"],
                saved["observed"],
                saved["stopped"],
                tuple(meta["tokens"]),
                meta["model_sha256"],
                int(meta["samples"]),
            )

    def take(self, rows: np.ndarray) -> "Outcomes":
        return Outcomes(
            self.company[rows],
            self.cutoff[rows],
            self.probability[rows],
            self.observed[rows],
            self.stopped[rows],
            self.tokens,
            self.model_sha256,
            self.samples,
        )


def quarter_starts(window: Window) -> list[float]:
    """The quarter starts in `window` whose 90 days end inside it (days since 2006)."""
    out = []
    year = (START + timedelta(days=window.start)).year
    while True:
        for month in (1, 4, 7, 10):
            at = (datetime(year, month, 1, tzinfo=UTC) - START).total_seconds() / DAY_SECONDS
            if at >= window.start and at + HORIZON <= window.end:
                out.append(at)
            if at + HORIZON > window.end:
                return out
        year += 1


def active_at(timeline: Timeline, cutoff: float) -> np.ndarray:
    """Companies with an event in the year before `cutoff`."""
    before = (timeline.days >= cutoff - YEAR_DAYS) & (timeline.days < cutoff)
    return np.unique(timeline.company_of()[before])


def observed_after(timeline: Timeline, company: np.ndarray, cutoff: np.ndarray) -> np.ndarray:
    """(n, types): each company's events of each type in the 90 days from its cutoff."""
    out = np.zeros((len(company), timeline.types), dtype=np.int32)
    for i, (k, at) in enumerate(zip(company, cutoff, strict=True)):
        s, e = int(timeline.starts[k]), int(timeline.starts[k + 1])
        days = timeline.days[s:e]
        lo, hi = np.searchsorted(days, [at, at + HORIZON])
        out[i] = np.bincount(timeline.token[s + lo : s + hi], minlength=timeline.types)
    return out


_STATE: dict[str, Any] = {}


def _one(job: tuple[int, float, int]) -> tuple[np.ndarray, int]:
    company, cutoff, seed = job
    forecaster: Forecaster = _STATE["forecaster"]
    got = forecaster.forecast(
        _STATE["timeline"],
        company,
        cutoff,
        HORIZON,
        np.random.default_rng(seed),
        inputs=_STATE["inputs"],
    )
    assert got is not None  # active companies have events before the cutoff
    return got.probability.astype(np.float32), got.stopped


def targets_of(tokens: Sequence[str]) -> list[str]:
    """The forecast types (`forecast.TARGETS`) the model knows, in that order."""
    return [name for name in TARGETS if name in tokens]


def run(
    timeline: Timeline,
    model_dir: Path,
    window: Window,
    *,
    targets: Sequence[str],
    companies: int | None = None,
    samples: int = 32,
    workers: int = 1,
    seed: int = 0,
    progress: bool = False,
) -> Outcomes:
    """The model's forecasts at every quarter start of `window` for the companies active then
    (`companies`: a random sample of that many of those active at the window's start, the same
    sample at every cutoff)."""
    model = NumpyModel.load(model_dir)
    forecaster = Forecaster(model, targets=targets, samples=samples)
    rng = np.random.default_rng(seed)
    cutoffs = quarter_starts(window)
    chosen = None
    if companies is not None:
        candidates = timeline.active(window)
        size = min(companies, len(candidates))
        chosen = set(rng.choice(candidates, size=size, replace=False).tolist())
    jobs = [
        (int(company), cutoff, int(rng.integers(2**31)))
        for cutoff in cutoffs
        for company in active_at(timeline, cutoff)
        if chosen is None or int(company) in chosen
    ]
    _STATE.update(timeline=timeline, inputs=features.compute(timeline), forecaster=forecaster)
    started = time.monotonic()
    results: list[tuple[np.ndarray, int]] = []
    try:
        if workers > 1:
            context = multiprocessing.get_context("fork")  # the timeline is shared, not copied
            with context.Pool(workers) as pool:
                for done, result in enumerate(pool.imap(_one, jobs, chunksize=8), 1):
                    results.append(result)
                    _report(progress, done, len(jobs), started)
        else:
            for done, job in enumerate(jobs, 1):
                results.append(_one(job))
                _report(progress, done, len(jobs), started)
    finally:
        _STATE.clear()
    company = np.array([j[0] for j in jobs], dtype=np.int64)
    cutoff = np.array([j[1] for j in jobs])
    return Outcomes(
        company=company,
        cutoff=cutoff,
        probability=np.stack([r[0] for r in results]) if results else np.zeros((0, 0)),
        observed=observed_after(timeline, company, cutoff),
        stopped=np.array([r[1] for r in results], dtype=np.int64),
        tokens=timeline.tokens,
        model_sha256=model_sha256(model_dir),
        samples=samples,
    )


def _report(progress: bool, done: int, total: int, started: float) -> None:
    if progress and (done % 1000 == 0 or done == total):
        print(f"{done:,} of {total:,} forecasts, {time.monotonic() - started:.0f} s", flush=True)


def industry_of(companies: Sequence[dict[str, Any]]) -> np.ndarray:
    """Each company's SIC major group (the code's first two digits), or -1."""
    return np.array(
        [
            int(str(c.get("sic") or "")[:2]) if str(c.get("sic") or "")[:2].isdigit() else -1
            for c in companies
        ],
        dtype=np.int64,
    )


@dataclass(frozen=True)
class BaseRates:
    """Shares of company-quarters with at least one event of each type."""

    overall: np.ndarray  # (types,)
    industry: dict[int, np.ndarray]  # SIC major group -> (types,)
    quarters: int  # company-quarters counted
    since: float
    until: float

    def for_industry(self, group: int) -> np.ndarray:
        return self.industry.get(group, self.overall)

    def to_json(self, tokens: Sequence[str], names: Sequence[str]) -> dict[str, Any]:
        keep = [tokens.index(n) for n in names]
        return {
            "overall": {n: float(self.overall[k]) for n, k in zip(names, keep, strict=True)},
            "industry": {
                str(g): {n: float(rates[k]) for n, k in zip(names, keep, strict=True)}
                for g, rates in sorted(self.industry.items())
            },
            "quarters": self.quarters,
            "since": _date(self.since),
            "until": _date(self.until),
        }


def base_rates(timeline: Timeline, industry: np.ndarray, until: float) -> BaseRates:
    """The shares over the `BASE_YEARS` before `until`, from quarters whose 90 days end by then."""
    window = Window("base", until - BASE_YEARS * YEAR_DAYS, until)
    company, had = [], []
    for cutoff in quarter_starts(window):
        active = active_at(timeline, cutoff)
        company.append(active)
        had.append(observed_after(timeline, active, np.full(len(active), cutoff)) > 0)
    companies = np.concatenate(company)
    seen = np.concatenate(had)
    overall = seen.mean(axis=0)
    groups = industry[companies]
    by_industry = {}
    for group in np.unique(groups):
        if group < 0:
            continue
        rows = groups == group
        by_industry[int(group)] = (seen[rows].sum(axis=0) + INDUSTRY_PULL * overall) / (
            rows.sum() + INDUSTRY_PULL
        )
    return BaseRates(overall, by_industry, len(companies), window.start, until)


def simple_forecasts(
    timeline: Timeline, outcomes: Outcomes, industry: np.ndarray, rates: BaseRates
) -> dict[str, np.ndarray]:
    """The three simpler forecasts for each of `outcomes`' rows: (n, types) each."""
    n = len(outcomes.company)
    overall = np.broadcast_to(rates.overall, (n, timeline.types))
    by_industry = np.stack([rates.for_industry(int(g)) for g in industry[outcomes.company]])
    own = np.zeros((n, timeline.types))
    for i, (k, cutoff) in enumerate(zip(outcomes.company, outcomes.cutoff, strict=True)):
        s, e = int(timeline.starts[k]), int(timeline.starts[k + 1])
        days, token = timeline.days[s:e], timeline.token[s:e]
        lo = cutoff - OWN_QUARTERS * QUARTER_DAYS
        past = (days >= lo) & (days < cutoff)
        quarter = np.floor((days[past] - lo) / QUARTER_DAYS).astype(np.int64)
        seen = np.zeros((OWN_QUARTERS, timeline.types), dtype=bool)
        seen[quarter, token[past]] = True
        span = min(OWN_QUARTERS, int(np.ceil((cutoff - max(lo, days[0])) / QUARTER_DAYS)))
        own[i] = (seen.sum(axis=0) + OWN_PULL * by_industry[i]) / (max(span, 1) + OWN_PULL)
    return {"all companies": overall, "industry": by_industry, "own past": own}


def logit(p: np.ndarray) -> np.ndarray:
    q = np.clip(p, 1e-6, 1 - 1e-6)
    result: np.ndarray = np.log(q / (1 - q))
    return result


def calibrated(p: np.ndarray, shift: np.ndarray) -> np.ndarray:
    """`p` with each type's log-odds shifted (shift: (types,), 0 for no change)."""
    result: np.ndarray = 1 / (1 + np.exp(-(logit(p) + shift)))
    return result


def calibrated_error(p: np.ndarray, error: np.ndarray, shift: np.ndarray) -> np.ndarray:
    """The standard error of `calibrated(p, shift)` when `p` has the standard error `error`: the
    shift moves the log-odds, so their error stays the same."""
    after = calibrated(p, shift)
    before = calibrated(p, np.zeros_like(shift))  # `p`, kept off 0 and 1 the same way
    result: np.ndarray = error * after * (1 - after) / (before * (1 - before))
    return result


def fit_shift(p: np.ndarray, had: np.ndarray) -> float:
    """The log-odds shift that makes `p` best fit `had` (logistic regression with the model's
    log-odds as a fixed offset, pulled toward 0), by Newton's method."""
    x, y, a = logit(p), had.astype(np.float64), 0.0
    for _ in range(100):
        q = 1 / (1 + np.exp(-(x + a)))
        gradient = float((q - y).sum()) + CALIBRATION_PULL * a
        curvature = float((q * (1 - q)).sum()) + CALIBRATION_PULL
        a -= gradient / curvature
        if abs(gradient) < 1e-9:
            break
    return a


def fit_calibration(outcomes: Outcomes, targets: Sequence[str]) -> np.ndarray:
    """(types,): each target type's shift; 0 for the others."""
    shift = np.zeros(len(outcomes.tokens))
    for name in targets:
        k = outcomes.tokens.index(name)
        shift[k] = fit_shift(outcomes.probability[:, k], outcomes.observed[:, k] > 0)
    return shift


def log_loss(p: np.ndarray, had: np.ndarray) -> float:
    q = np.clip(p, 1e-6, 1 - 1e-6)
    return float(-np.mean(np.where(had, np.log(q), np.log(1 - q))))


def auc(p: np.ndarray, had: np.ndarray) -> float | None:
    """The chance a company-quarter with one gets a higher forecast than one without (ties
    half)."""
    positive, negative = int(had.sum()), int((~had).sum())
    if not positive or not negative:
        return None
    _, inverse, counts = np.unique(p, return_inverse=True, return_counts=True)
    ranks = (np.cumsum(counts) - (counts - 1) / 2)[inverse]  # average ranks, 1-based
    return float((ranks[had].sum() - positive * (positive + 1) / 2) / (positive * negative))


def judge(
    outcomes: Outcomes,
    shift: np.ndarray,
    simple: dict[str, np.ndarray],
    targets: Sequence[str],
) -> list[dict[str, Any]]:
    """Each target type's numbers on `outcomes`, and whether it passes the check."""
    rows = []
    for name in targets:
        k = outcomes.tokens.index(name)
        had = outcomes.observed[:, k] > 0
        p = calibrated(outcomes.probability[:, k], np.full(1, shift[k]))
        industry = simple["industry"][:, k]
        observed, expected = int(had.sum()), float(p.sum())
        ratio = observed / expected if expected else None
        industry_ratio = observed / float(industry.sum()) if industry.sum() else None
        losses = {"model": log_loss(p, had)} | {
            label: log_loss(q[:, k], had) for label, q in simple.items()
        }
        ranking = auc(p, had)
        off = abs(np.log(ratio)) if ratio else np.inf
        industry_off = abs(np.log(industry_ratio)) if industry_ratio else np.inf
        checks = {
            "enough events": observed >= MIN_EVENTS,
            "beats the industry's share": losses["model"] < losses["industry"],
            "expected close to observed": bool(off <= np.log(OFF_BY) or off <= industry_off),
            "ranks well": ranking is not None and ranking >= MIN_AUC,
        }
        rows.append(
            {
                "type": name,
                "forecasts": len(had),
                "observed": observed,
                "expected": expected,
                "observed_over_expected": ratio,
                "industry_observed_over_expected": industry_ratio,
                "log_loss": losses,
                "skill_over_industry": 1 - losses["model"] / losses["industry"],
                "auc": ranking,
                "auc_own_past": auc(simple["own past"][:, k], had),
                "shift": float(shift[k]),
                "checks": checks,
                "passed": all(checks.values()),
            }
        )
    return rows


def validation_check(
    timeline: Timeline,
    outcomes: Outcomes,
    industry: np.ndarray,
    window: Window,
    targets: Sequence[str],
) -> tuple[np.ndarray, list[dict[str, Any]], BaseRates]:
    """The calibration from all of `outcomes`, and the numbers it gets out of sample: fitted
    on the first year's quarters, judged on the rest."""
    rates = base_rates(timeline, industry, window.start)
    first_year = outcomes.cutoff < window.start + YEAR_DAYS
    fitted = fit_calibration(outcomes.take(np.flatnonzero(first_year)), targets)
    later = outcomes.take(np.flatnonzero(~first_year))
    rows = judge(later, fitted, simple_forecasts(timeline, later, industry, rates), targets)
    return fit_calibration(outcomes, targets), rows, rates


def render(rows: list[dict[str, Any]], title: str, note: str) -> str:
    """A markdown table of `judge`'s rows."""

    def number(value: float | None, fmt: str) -> str:
        return "-" if value is None else format(value, fmt)

    lines = [
        f"# {title}",
        "",
        note,
        "",
        "| Type | Had one | Expected | Observed / expected (industry's) | Skill over industry "
        "| AUC (own past's) | Passes |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for r in rows:
        failed = [name for name, ok in r["checks"].items() if not ok]
        lines.append(
            f"| {r['type']} | {r['observed']} | {r['expected']:.1f} "
            f"| {number(r['observed_over_expected'], '.2f')} "
            f"({number(r['industry_observed_over_expected'], '.2f')}) "
            f"| {r['skill_over_industry']:.1%} "
            f"| {number(r['auc'], '.3f')} ({number(r['auc_own_past'], '.3f')}) "
            f"| {'yes' if r['passed'] else 'no: ' + ', '.join(failed)} |"
        )
    return "\n".join(lines) + "\n"


def calibration_json(
    outcomes: Outcomes,
    shift: np.ndarray,
    rows: list[dict[str, Any]],
    rates: BaseRates,
    window: Window,
    targets: Sequence[str],
) -> dict[str, Any]:
    tokens = list(outcomes.tokens)
    return {
        "method_version": METHOD_VERSION,
        "model_sha256": outcomes.model_sha256,
        "horizon_days": HORIZON,
        "samples": outcomes.samples,
        "fitted_on": window_json(window),
        "forecasts": len(outcomes.company),
        "shift": {name: float(shift[tokens.index(name)]) for name in targets},
        "validation": rows,
        "base_rates": rates.to_json(tokens, targets),
    }


def window_json(window: Window) -> dict[str, str]:
    """The years a window's forecasts start in, as dates."""
    return {"since": _date(window.start), "until": _date(window.end)}


def calibration_id(calibration: dict[str, Any]) -> str:
    """What identifies a calibration: its model, method and shifts (not the results the test
    years add to its file)."""
    fitted = {key: calibration[key] for key in ("model_sha256", "method_version", "shift")}
    return hashlib.sha256(json.dumps(fitted, sort_keys=True).encode()).hexdigest()


def check_log(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def refuse_seen(log: list[dict[str, Any]], model: str, calibration: str, again: str | None) -> None:
    """The test years judge one model and calibration: refuse any further one without a
    reason, and the same one at all."""
    if any(e["model_sha256"] == model and e["calibration_id"] == calibration for e in log):
        raise CheckError("this model and calibration have been checked on the test years already")
    if log and not again:
        raise CheckError(
            f"the test years have judged {len(log)} forecast method(s) already; "
            "give --again REASON for another look"
        )


def _date(days: float) -> str:
    return (START + timedelta(days=days)).date().isoformat()
