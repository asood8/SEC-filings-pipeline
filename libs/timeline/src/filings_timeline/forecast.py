"""How likely each kind of filing is in a company's next months, by the neural timeline model
(ADR-0024, phase 5).

**Simulated futures.** After each event the model gives every type's intensity until the next
one. Over 90 days a company files more events, each changing what comes after, so a forecast
simulates: from the company's events before the cutoff it draws the next event (its time from
the intensities, then its type and, for an insider filing, its details), reads it, and draws
again, until the horizon. The samples share the reading of the company's own events
(`NumpyModel.remember`); each simulated event is one more position (`NumpyModel.extend`).

**Rare types without counting them.** The types forecast (`targets`, all rare) are never drawn:
each sample adds up their intensity along its future instead, and the chance of none is
exp(-that sum). Averaged over the samples, that is the chance of at least one, with far less
noise than counting the samples that drew one (a 0.3% chance would need thousands of samples).
It is exact for one type left out; leaving several rare types out at once changes the futures by
about those types' own chances, a second-order error. The other types are counted.

**Same-moment items.** An 8-K's items share one acceptance time in SEC's data. A drawn 8-K item
within a minute of another is put at the same moment, as it would be in the data. Other events
keep their times: Form 4s often come seconds apart.

**The inputs** of a simulated event come from `features.compute`, the same code as the real
events', run over the company's events that any later input can depend on (`feature_history`)
plus the sample's own simulated ones.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

import numpy as np

from filings_timeline import features
from filings_timeline.features import ANNUAL, DEREGISTRATION, PROXY, QUARTERLY, RECENT_DAYS
from filings_timeline.inference import Memory, NumpyModel
from filings_timeline.timeline import Timeline
from filings_timeline.vocab import INSIDER_FORMS

MINUTE = 1 / 1440  # days
# Rare types worth a forecast: late filings, restated or amended reports, auditors, listing,
# bankruptcy, impairments and restructuring, defaults, proxy fights, deregistration.
TARGETS: tuple[str, ...] = (
    "NT 10-K",
    "NT 10-Q",
    "10-K/A",
    "10-Q/A",
    "8-K 1.02",
    "8-K 1.03",
    "8-K 2.04",
    "8-K 2.05",
    "8-K 2.06",
    "8-K 3.01",
    "8-K 4.01",
    "8-K 4.02",
    "8-K 5.01",
    "DEFC14A",
    "DFAN14A",
    "PX14A6G",
    "15-12B",
    "15-12G",
    "15-15D",
    "25-NSE",
    "25",
)


@dataclass(frozen=True)
class Forecast:
    """For each type (the model's order): the chance of at least one event of it in the horizon,
    its standard error (how far it would move with other simulated futures; infinite with one
    sample), and the expected number."""

    probability: np.ndarray
    error: np.ndarray
    expected: np.ndarray
    samples: int
    stopped: int  # samples stopped at `max_events` before the horizon (their futures cut short)
    # Each sample's simulated events, (days, type ids), when asked for (`paths=True`).
    paths: tuple[tuple[np.ndarray, np.ndarray], ...] = ()


def feature_history(days: np.ndarray, tokens: Sequence[str], token: np.ndarray) -> np.ndarray:
    """The positions of a company's events (in time order) that the inputs of any event after
    them depend on: the year before the last one (the recent counts), the last one (the gap),
    the last earnings anchor, 10-K, proxy statement, deregistration and periodic report, and the
    10-Qs since that 10-K (the calendar clocks)."""
    if not len(days):
        return np.zeros(0, dtype=np.intp)
    ids = {name: i for i, name in enumerate(tokens)}

    def positions(names: Iterable[str]) -> np.ndarray:
        return np.flatnonzero(np.isin(token, [ids[n] for n in names if n in ids]))

    keep = [np.flatnonzero(days > days[-1] - RECENT_DAYS), [len(days) - 1]]
    for names in (
        ("8-K 2.02", ANNUAL, QUARTERLY),
        (ANNUAL,),
        (PROXY,),
        DEREGISTRATION,
        (ANNUAL, QUARTERLY),
    ):
        found = positions(names)
        if len(found):
            keep.append(found[-1:])
    annual = positions((ANNUAL,))
    if len(annual):
        quarterly = positions((QUARTERLY,))
        keep.append(quarterly[quarterly > annual[-1]])
    return np.unique(np.concatenate([np.asarray(k, dtype=np.intp) for k in keep]))


class Forecaster:
    def __init__(
        self,
        model: NumpyModel,
        *,
        targets: Sequence[str] = TARGETS,
        samples: int = 32,
        max_events: int = 512,
        batch: int | None = None,
    ):
        """`batch`: how many samples are drawn together (all of them by default). Fewer use
        less memory (the added events' keys and values grow with samples x events) and more
        time; the forecast's distribution is the same."""
        config = model.config
        self.model = model
        self.tokens = config.tokens
        self.samples = samples
        self.max_events = max_events
        self.batch = min(batch or samples, samples)
        unknown = [t for t in targets if t not in self.tokens]
        if unknown:
            raise ValueError(f"the model has no type {unknown}")
        self.target = np.isin(np.arange(config.types), [self.tokens.index(t) for t in targets])
        self.item = np.array([t.startswith("8-K ") for t in self.tokens])
        self.insider = np.array([t in INSIDER_FORMS or t.startswith("4 ") for t in self.tokens])
        self.mark_names = tuple(config.marks)

    def forecast(
        self,
        timeline: Timeline,
        company: int,
        cutoff: float,
        horizon: float,
        rng: np.random.Generator,
        inputs: Mapping[str, np.ndarray] | None = None,
        *,
        paths: bool = False,
    ) -> Forecast | None:
        """The forecast for `company` of `timeline` for [cutoff, cutoff + horizon), from its
        events before the cutoff (None if it has none). `inputs`: `features.compute(timeline)`,
        computed here if not given."""
        s, e = int(timeline.starts[company]), int(timeline.starts[company + 1])
        end = s + int(np.searchsorted(timeline.days[s:e], cutoff, side="left"))
        if end <= s:
            return None
        every = features.compute(timeline) if inputs is None else inputs
        model, config = self.model, self.model.config
        begin = max(s, end - config.context)
        window = {name: values[begin:end] for name, values in every.items()}
        hidden, prefix = model.remember(window, timeline.days[begin:end], samples=0)

        history = s + feature_history(timeline.days[s:end], timeline.tokens, timeline.token[s:end])
        base = (
            timeline.days[history],
            timeline.token[history],
            {name: values[history] for name, values in timeline.marks.items()},
        )
        exposure, counts, kept = [], [], []
        stopped = 0
        for first in range(0, self.samples, self.batch):
            n = min(self.batch, self.samples - first)
            got = self._simulate(
                timeline, end, cutoff, horizon, rng, hidden[-1:], prefix.take(np.arange(n)), base
            )
            exposure.append(got[0])
            counts.append(got[1])
            stopped += got[2]
            if paths:
                kept.extend(got[3])
        every_exposure, every_count = np.concatenate(exposure), np.concatenate(counts)
        probability = np.where(
            self.target,
            1 - np.exp(-every_exposure).mean(axis=0),
            (every_count > 0).mean(axis=0),
        )
        each = np.where(self.target, 1 - np.exp(-every_exposure), every_count > 0)
        n = len(each)
        error = each.std(axis=0, ddof=1) / np.sqrt(n) if n > 1 else np.full(each.shape[1], np.inf)
        expected = np.where(self.target, every_exposure.mean(axis=0), every_count.mean(axis=0))
        return Forecast(probability, error, expected, self.samples, stopped, tuple(kept))

    def _simulate(
        self,
        timeline: Timeline,
        end: int,
        cutoff: float,
        horizon: float,
        rng: np.random.Generator,
        hidden: np.ndarray,
        memory: Memory,
        base: tuple[np.ndarray, np.ndarray, Mapping[str, np.ndarray]],
    ) -> tuple[np.ndarray, np.ndarray, int, list[tuple[np.ndarray, np.ndarray]]]:
        """One batch of `memory.samples` futures: each sample's summed target intensity, its
        counts of the other types, how many were stopped at the cap, and the paths drawn."""
        model, config, n = self.model, self.model.config, memory.samples
        base_days, base_token, base_marks = base
        last = np.repeat(hidden, n, axis=0)
        log_rate = model.log_hazard(last)
        last_day = np.full(n, timeline.days[end - 1])
        last_token = np.full(n, timeline.token[end - 1])
        since = cutoff - last_day  # where each sample's next draw starts, after its last event
        finish = cutoff + horizon
        # Each sample's simulated events: every sample still going has drawn as many as the
        # others, so they fill the same columns.
        cap = self.max_events
        added_days = np.zeros((n, cap))
        added_token = np.zeros((n, cap), dtype=np.intp)
        added_marks = {name: np.zeros((n, cap), dtype=np.int64) for name in timeline.marks}
        drawn_count = np.zeros(n, dtype=np.intp)
        exposure = np.zeros((n, config.types))  # the targets' summed intensity
        counts = np.zeros((n, config.types))
        active = np.arange(n)
        stopped = 0
        drawn = ~self.target

        for step in range(self.max_events + 1):
            if not len(active):
                break
            rate = np.exp(log_rate)
            draw = rate * drawn[None, :, None]
            total = draw.sum(axis=1)  # (samples, bins)
            room = features.overlap(since, finish - last_day)
            cumulative = np.cumsum(total * room, axis=1)
            threshold = rng.exponential(size=len(active))
            ends = cumulative[:, -1] <= threshold
            if step == self.max_events:
                stopped += int((~ends).sum())
                ends[:] = True
            # The samples whose futures end here: their targets' intensity to the horizon.
            exposure[active[ends]] += _summed(rate[ends], room[ends], self.target)
            go = ~ends
            if not go.any():
                break
            rate, draw, total = rate[go], draw[go], total[go]
            cumulative, threshold = cumulative[go], threshold[go]
            lo = since[go]
            ids = active[go]
            bucket = np.argmax(cumulative >= threshold[:, None], axis=1)
            rows = np.arange(len(ids))
            before = np.where(bucket > 0, cumulative[rows, bucket - 1], 0.0)
            start = np.maximum(lo, features.HAZARD_EDGES[bucket])
            elapsed = start + (threshold - before) / total[rows, bucket]
            exposure[ids] += _summed(rate, features.overlap(lo, elapsed), self.target)

            chances = draw[rows, :, bucket]
            chances /= chances.sum(axis=1, keepdims=True)
            token = _categorical(rng, chances)
            previous = last_token[go]
            together = self.item[token] & self.item[previous] & (elapsed < MINUTE)
            day = last_day[go] + np.where(together, 0.0, elapsed)
            day = np.where(day < cutoff, last_day[go] + elapsed, day)
            counts[ids, token] += 1

            marks = {name: np.zeros(len(ids), dtype=np.int64) for name in timeline.marks}
            insider = self.insider[token]
            if insider.any() and self.mark_names:
                logits = model.mark_logits(last[go][insider], token[insider])
                for name in self.mark_names:
                    marks[name][insider] = _categorical(rng, _softmax(logits[name]))

            added_days[ids, step] = day
            added_token[ids, step] = token
            for name in timeline.marks:
                added_marks[name][ids, step] = marks[name]
            drawn_count[ids] += 1
            new_inputs = self._inputs(
                timeline,
                base_days,
                base_token,
                base_marks,
                added_days[ids, : step + 1],
                added_token[ids, : step + 1],
                {name: values[ids, : step + 1] for name, values in added_marks.items()},
            )
            if not go.all():
                memory = memory.take(np.flatnonzero(go))
            last = model.extend(memory, new_inputs, day)
            log_rate = model.log_hazard(last)
            last_day, last_token = day, token
            since = np.zeros(len(ids))
            active = ids

        drawn_paths = [
            (added_days[i, : drawn_count[i]].copy(), added_token[i, : drawn_count[i]].copy())
            for i in range(n)
        ]
        return exposure, counts, stopped, drawn_paths

    def _inputs(
        self,
        timeline: Timeline,
        base_days: np.ndarray,
        base_token: np.ndarray,
        base_marks: Mapping[str, np.ndarray],
        added_days: np.ndarray,
        added_token: np.ndarray,
        added_marks: Mapping[str, np.ndarray],
    ) -> dict[str, np.ndarray]:
        """Each sample's newest event's inputs, by `features.compute` over the company's
        `feature_history` and the sample's simulated events (samples, events so far)."""
        samples, length = len(added_days), len(base_days) + added_days.shape[1]

        def joined_up(base: np.ndarray, added: np.ndarray) -> np.ndarray:
            shared = np.broadcast_to(base, (samples, len(base)))
            return np.concatenate([shared, added], axis=1).reshape(-1)

        joined = Timeline.from_arrays(
            company=np.repeat(np.arange(samples), length),
            days=joined_up(base_days, added_days),
            token=joined_up(base_token, added_token).astype(np.intp),
            tokens=timeline.tokens,
            marks={name: joined_up(base_marks[name], added_marks[name]) for name in timeline.marks},
            end=timeline.end,
            validation_start=timeline.validation_start,
            test_start=timeline.test_start,
        )
        computed = features.compute(joined)
        newest = np.arange(1, samples + 1) * length - 1
        return {name: values[newest] for name, values in computed.items()}


def _summed(rate: np.ndarray, room: np.ndarray, target: np.ndarray) -> np.ndarray:
    """(samples, types): the targets' intensity summed over `room` (samples, bins) of each
    range; 0 for the other types."""
    result = np.zeros(rate.shape[:2])
    result[:, target] = (rate[:, target] @ room[:, :, None])[..., 0]
    return result


def _categorical(rng: np.random.Generator, chances: np.ndarray) -> np.ndarray:
    """One draw per row of `chances` (rows summing to 1)."""
    cumulative = np.cumsum(chances, axis=1)
    u = rng.uniform(size=(len(chances), 1)) * cumulative[:, -1:]
    result: np.ndarray = np.minimum((cumulative < u).sum(axis=1), chances.shape[1] - 1)
    return result


def _softmax(logits: np.ndarray) -> np.ndarray:
    shifted = np.exp(logits - logits.max(axis=1, keepdims=True))
    result: np.ndarray = shifted / shifted.sum(axis=1, keepdims=True)
    return result
