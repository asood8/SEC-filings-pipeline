"""Scoring a model on a window: the numbers the gate compares (ADR-0024).

**Log-likelihood.** For a point process with an intensity λ_k(t) per event type k, the
log-likelihood of what happened in a window is, per type, the log intensity at each of its
events minus the intensity integrated over the window (the compensator). Summed over the
non-routine types and divided by their number of events, it is the gate's measure: nats per
non-routine event (in days as the time unit; differences between models don't depend on it).
Routine events still shape every model's intensities; their own terms are reported apart.

**Calibration.** By the time-rescaling theorem, under the true model the compensator between
a company's consecutive events of one type is exponentially distributed with mean 1. So
u = 1 - exp(-gap) is uniform on [0, 1]. The window's end cuts the last gap of each company
short, so the distribution of u is estimated with Kaplan-Meier, and the calibration error is
its mean distance from uniform at u = 0.05, 0.10, ..., 0.95, averaged over the non-routine
types by their number of events. 0 is perfect. Alongside it, per type, observed events over
expected (the compensator summed over the window), which should be close to 1.

**Bursts.** Many events come in bursts: the items of one 8-K, directors' awards filed minutes
apart, a merger's batch of S-8 amendments. Once a burst has started, the rest of it is easy to
predict, and that is where most of the Hawkes model's gain comes from. Unusual-filing scores
depend on the event that starts a burst, so the gate's measure is also split in two: events
after an hour with nothing from the company, and events within an hour of its previous one.
Each event takes the compensator of the stretch that ends with it (the stretch after a
company's last event counts as quiet), so the two parts add up to the whole.

**The same moment.** Of the burst, the events at exactly the moment of the company's previous
one are reported apart too: a filing's later items (an 8-K's, a Form 4's several reporting
owners). The dataset stores them in the order of their type, so a model can learn that a
follow-up at the same moment is never of an earlier type. That is an artifact of sorting, not
a forecast: in production a filing's items arrive together. Reported only, not in the gate.
"""

import math
from dataclasses import asdict, dataclass

import numpy as np

from filings_timeline.timeline import Timeline, Window
from filings_timeline.vocab import INSIDER_FORMS
from filings_timeline.walk import Model, walk

GRID = np.round(np.arange(0.05, 1.0, 0.05), 2)
MIN_AT_RISK = 10  # a grid point counts only while this many gaps are still at risk
QUIET_DAYS = 1 / 24  # an event after this long without one from the company starts a burst


class Scores:
    """A walk's sink: log-likelihood and compensator by type, and every rescaled gap."""

    def __init__(
        self,
        companies: int,
        types: int,
        *,
        days: np.ndarray | None = None,
        nonroutine: np.ndarray | None = None,
    ):
        self.types = types
        self.loglik = np.zeros(types)  # Σ log λ at the events
        self.events = np.zeros(types, dtype=np.int64)
        self.compensator = np.zeros(types)
        self.since = np.zeros((companies, types))  # compensator since each type's last event
        self._gaps: list[tuple[np.ndarray, np.ndarray, bool]] = []
        # The non-routine NLL split: [after a quiet hour, within a burst]
        self.days = days
        self.nonroutine = nonroutine
        self.split_nll = np.zeros(2)
        self.split_events = np.zeros(2, dtype=np.int64)
        # Of the quiet part, the non-routine compensator in each stretch's first hour: the
        # rest is the score from one hour on (see Result.nll_after_quiet_from_hour).
        self.head_days = QUIET_DAYS if nonroutine is not None else None
        self.quiet_head = 0.0
        self._head = np.zeros(0)
        # Of the burst part, the events at the same moment as the previous one
        self.same_time_nll = 0.0
        self.same_time_events = 0

    def head(self, rows: np.ndarray, compensator: np.ndarray) -> None:
        assert self.nonroutine is not None
        self._head = compensator[:, self.nonroutine].sum(axis=1)

    def step(
        self,
        rows: np.ndarray,
        compensator: np.ndarray,
        token: np.ndarray,
        intensity: np.ndarray,
        index: np.ndarray,
    ) -> None:
        self.compensator += compensator.sum(axis=0)
        self.since[rows] += compensator
        self.loglik += np.bincount(token, np.log(intensity), minlength=self.types)
        self.events += np.bincount(token, minlength=self.types)
        self._gaps.append((token, self.since[rows, token].copy(), True))
        self.since[rows, token] = 0.0
        if self.days is not None and self.nonroutine is not None:
            # A scored event is never a company's first, so index - 1 is its previous event.
            burst = (self.days[index] - self.days[index - 1] < QUIET_DAYS).astype(np.intp)
            counted = self.nonroutine[token]
            cost = compensator[:, self.nonroutine].sum(axis=1) - np.where(
                counted, np.log(intensity), 0.0
            )
            self.split_nll += np.bincount(burst, cost, minlength=2)
            self.split_events += np.bincount(burst[counted], minlength=2)
            self.quiet_head += float(self._head[burst == 0].sum())
            same = self.days[index] == self.days[index - 1]
            self.same_time_nll += float(cost[same].sum())
            self.same_time_events += int((same & counted).sum())

    def finish(self, rows: np.ndarray, compensator: np.ndarray) -> None:
        if self.nonroutine is not None:
            self.split_nll[0] += compensator[:, self.nonroutine].sum()
            self.quiet_head += float(self._head.sum())
        self.compensator += compensator.sum(axis=0)
        self.since[rows] += compensator
        token = np.tile(np.arange(self.types), len(rows))
        self._gaps.append((token, self.since[rows].ravel().copy(), False))

    def absorb(self, other: "Scores") -> None:
        """Add another walk's scores (of other companies) to these."""
        self.loglik += other.loglik
        self.events += other.events
        self.compensator += other.compensator
        self._gaps += other._gaps
        self.split_nll += other.split_nll
        self.split_events += other.split_events
        self.quiet_head += other.quiet_head
        self.same_time_nll += other.same_time_nll
        self.same_time_events += other.same_time_events

    def gaps(self) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Every rescaled gap: its type, its compensator, and whether it ended in an event."""
        if not self._gaps:
            return np.zeros(0, dtype=np.intp), np.zeros(0), np.zeros(0, dtype=bool)
        token = np.concatenate([t for t, _, _ in self._gaps])
        gap = np.concatenate([g for _, g, _ in self._gaps])
        ended = np.concatenate([np.full(len(t), e) for t, _, e in self._gaps])
        return token, gap, ended


def rescaling_error(gap: np.ndarray, ended: np.ndarray) -> float | None:
    """Mean distance of the Kaplan-Meier distribution of u = 1 - exp(-gap) from uniform."""
    if not ended.any():
        return None
    u = -np.expm1(-gap)
    order = np.argsort(u, kind="stable")
    u, ended = u[order], ended[order]
    at_risk = len(u) - np.arange(len(u))
    survival = np.cumprod(np.where(ended, 1 - 1 / at_risk, 1.0))
    last = np.searchsorted(u, GRID, side="right") - 1
    cdf = np.where(last >= 0, 1 - survival[np.maximum(last, 0)], 0.0)
    usable = len(u) - np.searchsorted(u, GRID, side="left") >= MIN_AT_RISK
    if not usable.any():
        return None
    return float(np.abs(cdf - GRID)[usable].mean())


@dataclass(frozen=True)
class TypeResult:
    token: str
    routine: bool
    events: int
    nll: float | None  # nats per event of this type
    observed_over_expected: float | None
    calibration: float | None


@dataclass(frozen=True)
class Result:
    model: str
    window: str
    companies: int
    events: int
    nonroutine_events: int
    nll: float  # nats per event, all types
    nll_nonroutine: float  # the gate's measure
    nll_after_quiet: float | None  # ... for events after an hour with nothing from the company
    # ... the same, scored from one hour after the previous event: when the next event comes,
    # given that none came within the hour (the first hour's expected events left out)
    nll_after_quiet_from_hour: float | None
    nll_in_burst: float | None  # ... for events within an hour of the company's previous one
    events_after_quiet: int  # non-routine events after a quiet hour
    calibration: float | None  # rescaling error, non-routine types
    counts_off: float | None  # mean |log(observed / expected)|, non-routine types
    types: list[TypeResult]
    # Of the burst, the events at the same moment as the company's previous one (a filing's
    # later items, stored in type order): reported, not in the gate. None in results saved
    # before 2026-12-17.
    nll_same_time: float | None = None
    events_same_time: int | None = None

    def nll_rest_of_burst(self) -> float | None:
        """NLL per non-routine burst event not at the same moment as the previous one."""
        if self.nll_in_burst is None or self.events_same_time is None:
            return None
        if self.nll_same_time is None:  # no event at the same moment
            return self.nll_in_burst
        burst = self.nonroutine_events - self.events_after_quiet
        rest = burst - self.events_same_time
        total = self.nll_in_burst * burst - self.nll_same_time * self.events_same_time
        return total / rest if rest else None

    def to_json(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict[str, object]) -> "Result":
        values = dict(data)
        values.setdefault("nll_after_quiet_from_hour", None)  # results saved before 2026-12-16
        values["types"] = [TypeResult(**t) for t in values["types"]]  # type: ignore[attr-defined]
        return cls(**values)  # type: ignore[arg-type]


def evaluate(
    model: Model, timeline: Timeline, window: Window, *, companies: np.ndarray | None = None
) -> Result:
    """Score `model` on `window`, for the companies active in the year before it (or the
    given ones), each conditioned on its whole earlier history.

    A model with a `prepare(companies, window)` method and a `batch_companies` size (the
    neural model) is walked a batch of companies at a time, after preparing for each."""
    if companies is None:
        companies = timeline.active(window)
    prepare = getattr(model, "prepare", None)
    size = getattr(model, "batch_companies", None) if prepare else None
    batches = (
        [companies[i : i + size] for i in range(0, len(companies), size)] if size else [companies]
    )
    total = Scores(0, timeline.types, days=timeline.days, nonroutine=~timeline.routine())
    for batch in batches:
        if prepare:
            prepare(batch, window)
        scores = Scores(
            len(batch), timeline.types, days=timeline.days, nonroutine=~timeline.routine()
        )
        walk(
            timeline,
            batch,
            score_from=window.start,
            until=window.end,
            model=model,
            sink=scores,
        )
        total.absorb(scores)
    return summarize(total, timeline, model.name, window, len(companies))


def summarize(
    scores: Scores, timeline: Timeline, model: str, window: Window, companies: int
) -> Result:
    routine = timeline.routine()
    loglik = scores.loglik - scores.compensator
    token, gap, ended = scores.gaps()
    by_type = np.argsort(token, kind="stable")
    bounds = np.searchsorted(token[by_type], np.arange(timeline.types + 1))
    types = []
    for k, name in enumerate(timeline.tokens):
        events = int(scores.events[k])
        part = by_type[bounds[k] : bounds[k + 1]]
        expected = scores.compensator[k]
        types.append(
            TypeResult(
                token=name,
                routine=bool(routine[k]),
                events=events,
                nll=-loglik[k] / events if events else None,
                observed_over_expected=events / expected if expected > 0 else None,
                calibration=rescaling_error(gap[part], ended[part]),
            )
        )
    nonroutine = ~routine
    events = int(scores.events.sum())
    nr_events = int(scores.events[nonroutine].sum())
    weighted = [
        (t.events, t.calibration, t.observed_over_expected)
        for t in types
        if not t.routine and t.events
    ]
    weight = sum(w for w, _, _ in weighted)
    calibration = [(w, c) for w, c, _ in weighted if c is not None]
    ratios = [(w, r) for w, _, r in weighted if r]
    return Result(
        model=model,
        window=window.name,
        companies=companies,
        events=events,
        nonroutine_events=nr_events,
        nll=float(-loglik.sum() / events) if events else math.nan,
        nll_nonroutine=float(-loglik[nonroutine].sum() / nr_events) if nr_events else math.nan,
        nll_after_quiet=_per_event(scores.split_nll[0], scores.split_events[0]),
        nll_after_quiet_from_hour=_per_event(
            scores.split_nll[0] - scores.quiet_head, scores.split_events[0]
        ),
        nll_in_burst=_per_event(scores.split_nll[1], scores.split_events[1]),
        events_after_quiet=int(scores.split_events[0]),
        calibration=(
            sum(w * c for w, c in calibration) / sum(w for w, _ in calibration)
            if calibration
            else None
        ),
        counts_off=(
            sum(w * abs(math.log(r)) for w, r in ratios) / weight if ratios and weight else None
        ),
        types=types,
        nll_same_time=_per_event(scores.same_time_nll, scores.same_time_events),
        events_same_time=scores.same_time_events,
    )


def _per_event(total: float, events: int) -> float | None:
    return float(total / events) if events else None


def insider_types(tokens: tuple[str, ...]) -> np.ndarray:
    """Per type: True for Forms 3, 4 and 5 (which carry details)."""
    return np.array([t in INSIDER_FORMS or t.startswith("4 ") for t in tokens])


def marks_reference(
    timeline: Timeline, window: Window, *, companies: np.ndarray | None = None
) -> float | None:
    """Nats per insider event of the Form 3/4/5 details in `window`, predicted by how often each
    value came with each type in the training years: the bar for the neural model's details.
    For the companies active in the year before the window, or the given ones."""
    if not timeline.marks:
        return None
    insider = insider_types(timeline.tokens)[timeline.token]
    train = insider & (timeline.days < timeline.validation_start)
    company = timeline.company_of()
    scored = (
        insider
        & (timeline.days >= window.start)
        & (timeline.days < window.end)
        & np.isin(company, timeline.active(window) if companies is None else companies)
    )
    if not scored.any():
        return None
    nll = 0.0
    for values in timeline.marks.values():
        size = int(values.max()) + 1
        counts = np.zeros((timeline.types, size))
        np.add.at(counts, (timeline.token[train], values[train]), 1)
        probability = (counts + 1) / (counts.sum(axis=1, keepdims=True) + size)
        nll -= float(np.log(probability[timeline.token[scored], values[scored]]).sum())
    return nll / int(scored.sum())
