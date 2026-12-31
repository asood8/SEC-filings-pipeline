"""The classical baselines (ADR-0024, phase 1). Each one builds on the one before:

- `RateModel`: each type at the company's own recent rate, shrunk toward the rate of all
  companies. The intensity is constant between a company's events.
- `CalendarModel`: the rate, times factors for where the company is in its calendar: days since
  its last earnings release or periodic report, days since its last event, the 10-Qs since its
  last 10-K (or deregistered), and the month. Fitted by iterative proportional fitting.
- `HawkesModel`: a calendar as background, plus excitation: every event raises every type's
  intensity for a while, by an amount learned for each pair of types, on three timescales.
  Fitted by expectation-maximization, which also refits the background's calendar tables on
  the events the background explains (not the ones excitation does). The neural model has to
  beat this one.

Times are in days, so intensities are events per day.
"""

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from filings_timeline import clocks
from filings_timeline.timeline import Timeline
from filings_timeline.walk import Rows, walk

ANCHORS = ("8-K 2.02", "10-Q", "10-K")
DEREGISTRATION = ("15-12B", "15-12G", "15-15D")
# The quarter state: 0-3 = 10-Qs since the last 10-K, then these two.
NO_ANNUAL = 4
DEREGISTERED = 5
QUARTER_STATES = 6

# Hawkes kernels' timescales, in days: within the hour (one filing's items, insiders filing
# together), a couple of days, and a month.
TIMESCALES = (1 / 24, 2.0, 30.0)


class RateModel:
    """λ_k = (n_k + a·r_k) / (E + a): the company's count of type k over its exposure, both
    weighted toward recent years if `half_life` is set, with `a` days of the all-company rate
    r_k as a prior. Updated at each event, constant in between."""

    name = "rate"

    def __init__(self, prior_rate: np.ndarray, prior_days: float, half_life: float | None):
        self.prior_rate = np.asarray(prior_rate, dtype=float)
        self.prior_days = float(prior_days)
        self.half_life = half_life

    def start(self, companies: int) -> None:
        self.counts = np.zeros((companies, len(self.prior_rate)))
        self.exposure = np.zeros(companies)
        self.previous = np.full(companies, np.nan)

    def rates(self, rows: Rows) -> np.ndarray:
        prior = self.prior_days * self.prior_rate
        rates: np.ndarray = (self.counts[rows] + prior) / (self.exposure[rows] + self.prior_days)[
            :, None
        ]
        return rates

    def compensator(self, rows: Rows, lo: np.ndarray, hi: np.ndarray) -> np.ndarray:
        result: np.ndarray = self.rates(rows) * (hi - lo)[:, None]
        return result

    def rate_of(self, rows: Rows, token: np.ndarray) -> np.ndarray:
        counts = self.counts[rows][np.arange(len(token)), token]
        prior = self.prior_days * self.prior_rate[token]
        result: np.ndarray = (counts + prior) / (self.exposure[rows] + self.prior_days)
        return result

    def intensity(
        self, rows: Rows, at: np.ndarray, token: np.ndarray, index: np.ndarray
    ) -> np.ndarray:
        return self.rate_of(rows, token)

    def observe(self, rows: slice, at: np.ndarray, token: np.ndarray, index: np.ndarray) -> None:
        gap = np.nan_to_num(at - self.previous[rows], nan=0.0)
        if self.half_life:
            decay = np.exp(-math.log(2) * gap / self.half_life)
            self.counts[rows] *= decay[:, None]
            mean_life = self.half_life / math.log(2)
            self.exposure[rows] = self.exposure[rows] * decay + (1 - decay) * mean_life
        else:
            self.exposure[rows] += gap
        self.counts[np.arange(len(at)), token] += 1
        self.previous[rows] = at

    def parameters(self) -> dict[str, np.ndarray]:
        return {
            "prior_rate": self.prior_rate,
            "prior_days": np.array(self.prior_days),
            "half_life": np.array(self.half_life or 0.0),
        }


def prior_rates(timeline: Timeline, until: float) -> np.ndarray:
    """Events of each type per day of company history before `until`, over all companies (one
    pseudo-event per type, so a type never seen still has a small rate)."""
    before = timeline.days < until
    counts = np.bincount(timeline.token[before], minlength=timeline.types)
    first = timeline.days[timeline.starts[:-1]]
    exposure = np.clip(until - first, 0, None).sum()
    result: np.ndarray = (counts + 1) / exposure
    return result


TABLES = {
    "quarter": QUARTER_STATES,
    "earnings": clocks.EARNINGS_BUCKETS,
    "silence": clocks.SILENCE_BUCKETS,
    "month": clocks.MONTHS,
}


class CalendarModel(RateModel):
    """λ_k = rate_k · quarter[k, q] · earnings[k, e(t)] · silence[k, s(t)] · month[k, m(t)]."""

    name = "calendar"

    def __init__(
        self,
        rate: RateModel,
        tokens: tuple[str, ...],
        tables: dict[str, np.ndarray] | None = None,
    ):
        super().__init__(rate.prior_rate, rate.prior_days, rate.half_life)
        types = len(tokens)
        self.tables = tables or {name: np.ones((types, size)) for name, size in TABLES.items()}
        ids = {token: i for i, token in enumerate(tokens)}
        self.anchors = np.array([ids[t] for t in ANCHORS if t in ids], dtype=np.intp)
        self.deregistration = np.array([ids[t] for t in DEREGISTRATION if t in ids], dtype=np.intp)
        self.annual = ids.get("10-K", -1)
        self.quarterly = ids.get("10-Q", -1)
        self.collecting: str | None = None

    def collect(self, table: str, *, weighted: bool = False) -> None:
        """Count observed and expected events by bucket of one table, in the next walk. With
        `weighted`, each event's count is left to the caller (a Hawkes model counts each event
        by the share of its intensity that comes from the background), at `self.bucket`."""
        self.collecting = table
        self.weighted = weighted
        types = len(self.prior_rate)
        self.observed = np.zeros((TABLES[table], types))
        self.expected = np.zeros((TABLES[table], types))

    def start(self, companies: int) -> None:
        super().start(companies)
        self.earnings = np.full(companies, np.nan)
        self.quarter = np.full(companies, NO_ANNUAL, dtype=np.intp)

    def compensator(self, rows: Rows, lo: np.ndarray, hi: np.ndarray) -> np.ndarray:
        t = self.tables
        seg = clocks.segments(lo, hi, self.earnings[rows], self.previous[rows])
        shape = t["earnings"][:, seg.earnings] * t["silence"][:, seg.silence]
        shape = (shape * t["month"][:, seg.month]).T * seg.length[:, None]
        first = np.searchsorted(seg.row, np.arange(len(lo)))
        integral = np.add.reduceat(shape, first, axis=0)
        quarter = self.quarter[rows]
        level = self.rates(rows) * t["quarter"][:, quarter].T
        if self.collecting == "quarter":
            self.expected += _by_bucket(quarter, level * integral, QUARTER_STATES)
        elif self.collecting:
            bucket = getattr(seg, self.collecting)
            self.expected += _by_bucket(bucket, level[seg.row] * shape, TABLES[self.collecting])
        result: np.ndarray = level * integral
        return result

    def intensity(
        self, rows: Rows, at: np.ndarray, token: np.ndarray, index: np.ndarray
    ) -> np.ndarray:
        t = self.tables
        buckets = {
            "quarter": self.quarter[rows],
            "earnings": clocks.earnings_bucket(at - self.earnings[rows]),
            "silence": clocks.silence_bucket(at - self.previous[rows]),
            "month": clocks.month(at),
        }
        value = self.rate_of(rows, token)
        for name, bucket in buckets.items():
            value = value * t[name][token, bucket]
        if self.collecting:
            self.bucket = buckets[self.collecting]
            if not self.weighted:
                np.add.at(self.observed, (self.bucket, token), 1)
        return value

    def observe(self, rows: slice, at: np.ndarray, token: np.ndarray, index: np.ndarray) -> None:
        super().observe(rows, at, token, index)
        earnings = self.earnings[rows]
        anchor = np.isin(token, self.anchors)
        earnings[anchor] = at[anchor]
        quarter = self.quarter[rows]
        quarterly = token == self.quarterly
        # A 10-Q moves the count on (up to 3); after a deregistration it's unknown again.
        quarter[quarterly] = np.select(
            [quarter[quarterly] < 3, quarter[quarterly] == DEREGISTERED],
            [quarter[quarterly] + 1, NO_ANNUAL],
            quarter[quarterly],
        )
        quarter[token == self.annual] = 0
        quarter[np.isin(token, self.deregistration)] = DEREGISTERED

    def parameters(self) -> dict[str, np.ndarray]:
        return super().parameters() | {f"table_{k}": v for k, v in self.tables.items()}


def _by_bucket(bucket: np.ndarray, values: np.ndarray, size: int) -> np.ndarray:
    """Sum the rows of `values` by bucket: shape (size, columns)."""
    one_hot = np.zeros((len(bucket), size))
    one_hot[np.arange(len(bucket)), bucket] = 1
    result: np.ndarray = one_hot.T @ values
    return result


class HawkesModel:
    """λ_k(t) = gamma_k·calendar_k(t) + Σ_j Σ_m alpha[k_j, k, m] · beta_m · exp(-beta_m(t - t_j)),
    over the company's earlier events j and the kernels m (beta_m = 1 / timescale)."""

    name = "hawkes"

    def __init__(
        self,
        background: CalendarModel,
        gamma: np.ndarray,
        alpha: np.ndarray,
        timescales: tuple[float, ...] = TIMESCALES,
    ):
        self.background = background
        self.gamma = np.asarray(gamma, dtype=float)
        self.alpha = np.asarray(alpha, dtype=float)  # (source type, target type, kernel)
        self.beta = 1 / np.asarray(timescales, dtype=float)
        self.fitting = False
        self.cached = False

    def start(self, companies: int) -> None:
        types, _, kernels = self.alpha.shape
        if not (self.fitting and self.cached):
            self.background.start(companies)
        self.excitation = np.zeros((companies, types, kernels))
        self.previous = np.full(companies, np.nan)
        # alpha arranged for the two products: by source (for integrals), by target (intensity)
        self._by_source = self.alpha.transpose(0, 2, 1).reshape(types * kernels, types)
        self._by_target = self.alpha.transpose(1, 0, 2).reshape(types, types * kernels)

    def fit_mode(self, events: int) -> None:
        """For fitting: remember the background's values in the first walk, reuse them after,
        and collect the EM statistics."""
        self.fitting = True
        self.cached = False
        self.background_at = np.full(events, np.nan)
        self.background_total = np.zeros(len(self.gamma))

    def collect(self) -> None:
        types, _, kernels = self.alpha.shape
        if not self.cached:
            self.background_total = np.zeros(types)  # Σ background compensator, by type
        self.loglik = 0.0
        self.weights = np.zeros((types, kernels))  # Σ ∫ kernel, by source type
        self.from_events = np.zeros((types, types * kernels))  # Σ R/λ, by target type
        self.from_background = np.zeros(types)  # Σ background/λ, by target type

    def _decayed(self, rows: Rows, at: np.ndarray) -> np.ndarray:
        gap = np.nan_to_num(at - self.previous[rows], nan=0.0)
        decay: np.ndarray = self.excitation[rows] * np.exp(-np.outer(gap, self.beta))[:, None, :]
        return decay

    def compensator(self, rows: Rows, lo: np.ndarray, hi: np.ndarray) -> np.ndarray:
        n = len(lo)
        mass = -np.expm1(-np.outer(hi - lo, self.beta)) / self.beta  # (n, kernels)
        moved = np.any(lo != self.previous[rows])  # scoring from a window's start
        state = self._decayed(rows, lo) if moved else self.excitation[rows]
        weights = state * mass[:, None, :]
        excited = weights.reshape(n, -1) @ self._by_source
        if self.fitting:
            self.weights += weights.sum(axis=0)
            if self.cached:
                return np.asarray(excited)
            background = self.background.compensator(rows, lo, hi)
            self.background_total += background.sum(axis=0)
        else:
            background = self.background.compensator(rows, lo, hi)
        result: np.ndarray = self.gamma * background + excited
        return result

    def intensity(
        self, rows: Rows, at: np.ndarray, token: np.ndarray, index: np.ndarray
    ) -> np.ndarray:
        n = len(at)
        if self.fitting and self.cached:
            background = self.background_at[index]
        else:
            background = self.background.intensity(rows, at, token, index)
            if self.fitting:
                self.background_at[index] = background
        decayed = self._decayed(rows, at)
        self._decayed_at = (rows, decayed) if isinstance(rows, slice) else None
        state = decayed.reshape(n, -1)
        excited = np.einsum("ij,ij->i", self._by_target[token], state)
        value: np.ndarray = self.gamma[token] * background + excited
        if self.fitting:
            self.loglik += float(np.log(value).sum())
            order = np.argsort(token, kind="stable")
            sorted_token = token[order]
            first = np.flatnonzero(np.r_[True, sorted_token[1:] != sorted_token[:-1]])
            shares = state[order] / value[order, None]
            self.from_events[sorted_token[first]] += np.add.reduceat(shares, first, axis=0)
            self.from_background += np.bincount(
                token, background / value, minlength=len(self.gamma)
            )
            calendar = self.background
            if calendar.collecting:  # a table refit: count each event by its background share
                np.add.at(
                    calendar.observed,
                    (calendar.bucket, token),
                    self.gamma[token] * background / value,
                )
        return value

    def observe(self, rows: slice, at: np.ndarray, token: np.ndarray, index: np.ndarray) -> None:
        if not (self.fitting and self.cached):
            self.background.observe(rows, at, token, index)
        cached = getattr(self, "_decayed_at", None)
        if cached is not None and cached[0] == rows:
            self.excitation[rows] = cached[1]  # decayed to `at` already, for the intensity
        else:
            self.excitation[rows] = self._decayed(rows, at)
        self._decayed_at = None
        self.excitation[np.arange(len(at)), token, :] += self.beta
        self.previous[rows] = at

    def parameters(self) -> dict[str, np.ndarray]:
        return self.background.parameters() | {
            "gamma": self.gamma,
            "alpha": self.alpha,
            "timescales": 1 / self.beta,
        }


@dataclass
class Totals:
    """A sink that only adds up the log-likelihood."""

    loglik: float = 0.0
    events: int = 0
    by_type: np.ndarray = field(default_factory=lambda: np.zeros(0))

    def step(
        self,
        rows: np.ndarray,
        compensator: np.ndarray,
        token: np.ndarray,
        intensity: np.ndarray,
        index: np.ndarray,
    ) -> None:
        self.loglik += float(np.log(intensity).sum() - compensator.sum())
        self.events += len(token)

    def finish(self, rows: np.ndarray, compensator: np.ndarray) -> None:
        self.loglik -= float(compensator.sum())


def fit_calendar(
    timeline: Timeline,
    rate: RateModel,
    companies: np.ndarray,
    *,
    until: float,
    cycles: int = 3,
    smoothing: float = 1.0,
    log: Callable[[str], None] = print,
) -> CalendarModel:
    """Iterative proportional fitting: one table at a time, each set so the events it expects
    in every bucket match the events observed there (with `smoothing` events of slack)."""
    model = CalendarModel(rate, timeline.tokens)
    for cycle in range(cycles):
        for name in TABLES:
            model.collect(name)
            totals = Totals()
            walk(timeline, companies, score_from=0.0, until=until, model=model, sink=totals)
            model.tables[name] *= ((model.observed + smoothing) / (model.expected + smoothing)).T
            log(f"  calendar cycle {cycle + 1}, {name}: {totals.loglik / totals.events:.4f}")
    model.collecting = None
    return model


def fit_hawkes(
    timeline: Timeline,
    background: CalendarModel,
    companies: np.ndarray,
    *,
    until: float,
    timescales: tuple[float, ...] = TIMESCALES,
    iterations: int = 30,
    tolerance: float = 1e-4,
    refits: int = 2,
    smoothing: float = 1.0,
    tie_silence_below: float | None = None,
    log: Callable[[str], None] = print,
) -> HawkesModel:
    """Expectation-maximization: each event is shared out between the background and the
    earlier events in proportion to what each adds to its intensity; gamma and alpha are then
    set to the shares they explain over the compensators they integrate to.

    The background starts as a copy of the fitted calendar (whose tables were fitted to every
    event, bursts included). After EM converges, each of its tables is refitted in turn, as in
    `fit_calendar` but counting each event by its background share, then EM runs again:
    `refits` times. Every step is an EM step, so the likelihood never goes down.

    The silence buckets shorter than `tie_silence_below` days (by default the longest
    timescale) share one factor: what happens
    in the weeks after an event is the excitation's to explain. Left free, those buckets and
    the kernels describe nearly the same thing, and EM moves between them only very slowly."""
    types = timeline.types
    tables = {name: table.copy() for name, table in background.tables.items()}
    tied = _tied_silence(max(timescales) if tie_silence_below is None else tie_silence_below)
    tables["silence"][:, tied] = tables["silence"][:, tied[-1:]]
    calendar = CalendarModel(background, timeline.tokens, tables)
    alpha = np.full((types, types, len(timescales)), 1e-3)
    model = HawkesModel(calendar, np.ones(types), alpha, timescales)
    model.fit_mode(len(timeline.days))
    calendar.collecting = None
    for refit in range(refits + 1):
        _expectation_maximization(
            model,
            timeline,
            companies,
            until=until,
            iterations=iterations,
            tolerance=tolerance,
            log=log,
        )
        if refit == refits:
            break
        for name in TABLES:
            model.cached = False  # the background changes with each table
            calendar.collect(name, weighted=True)
            model.collect()
            totals = Totals()
            walk(timeline, companies, score_from=0.0, until=until, model=model, sink=totals)
            observed, expected = calendar.observed, model.gamma * calendar.expected
            if name == "silence":  # one factor for the tied buckets
                observed[tied] = observed[tied].sum(axis=0)
                expected[tied] = expected[tied].sum(axis=0)
            calendar.tables[name] *= ((observed + smoothing) / (expected + smoothing)).T
            log(f"  hawkes background {refit + 1}, {name}: {totals.loglik / totals.events:.4f}")
        calendar.collecting = None
        model.cached = False
    model.fitting = False
    return model


def _tied_silence(below: float) -> np.ndarray:
    """The silence buckets that end at or before `below` days (the first is always one)."""
    ends = np.r_[clocks.SILENCE_EDGES[1:], np.inf]
    return np.arange(max(1, int(np.sum(ends <= below))))


def _expectation_maximization(
    model: HawkesModel,
    timeline: Timeline,
    companies: np.ndarray,
    *,
    until: float,
    iterations: int,
    tolerance: float,
    log: Callable[[str], None],
) -> None:
    """EM for gamma and alpha with the background fixed: the first walk remembers the
    background's values, the later ones reuse them."""
    previous = -np.inf
    for iteration in range(iterations):
        model.collect()
        totals = Totals()
        walk(timeline, companies, score_from=0.0, until=until, model=model, sink=totals)
        model.cached = True
        compensator = model.gamma @ model.background_total + float(
            np.einsum("skm,sm->", model.alpha, model.weights)
        )
        loglik = float(model.loglik - compensator) / totals.events
        log(f"  hawkes iteration {iteration + 1}: {loglik:.4f}")
        types_, kernels = model.weights.shape
        from_events = model.from_events.reshape(types_, types_, kernels)  # (target, source, m)
        with np.errstate(invalid="ignore", divide="ignore"):
            share = from_events.transpose(1, 0, 2) / model.weights[:, None, :]
            model.alpha = np.where(model.weights[:, None, :] > 0, model.alpha * share, 0.0)
            # One pseudo-event at gamma = 1, so a type rare in the fit never gets a zero
            # background (and an event of it in a later year an infinite NLL).
            model.gamma = (model.gamma * model.from_background + 1) / (model.background_total + 1)
        if loglik - previous < tolerance:
            break
        previous = loglik


def save(model: RateModel | HawkesModel, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(path, allow_pickle=False, name=np.array(model.name), **model.parameters())


def load(path: Path, tokens: tuple[str, ...]) -> RateModel | HawkesModel:
    """A model saved by `save`, for the same vocabulary."""
    with np.load(path) as saved:
        p = {name: saved[name] for name in saved.files}
    if len(p["prior_rate"]) != len(tokens):
        raise ValueError(f"{path.name} has {len(p['prior_rate'])} types, not {len(tokens)}")
    rate = RateModel(p["prior_rate"], float(p["prior_days"]), float(p["half_life"]) or None)
    name = str(p["name"])
    if name == "rate":
        return rate
    tables = {k.removeprefix("table_"): v for k, v in p.items() if k.startswith("table_")}
    calendar = CalendarModel(rate, tokens, tables)
    if name == "calendar":
        return calendar
    return HawkesModel(calendar, p["gamma"], p["alpha"], tuple(float(t) for t in p["timescales"]))
