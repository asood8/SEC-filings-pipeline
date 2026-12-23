"""What the neural timeline model sees of each event, and how its intensities are shaped
(ADR-0024, phase 2). numpy only: phase 3 computes the same inputs in production.

**Inputs.** Each event becomes a few small integers, each looked up in an embedding table by
the model: its type and Form 3/4/5 details, the time since the company's previous event, the
Eastern-time hour, weekday and month, the calendar model's clocks after the event (days since
the last earnings release or periodic report, 10-Qs since the last 10-K), days since the last
10-K and the last proxy statement, and how many events the company filed in the year before.
Everything is computed from the event and the company's earlier events only.

**Intensities.** After each event the model gives every type a constant intensity in each of
the ranges of `HAZARD_EDGES` of time since that event, so integrating it over any stretch is
exact. The first range is an hour long, like the Hawkes model's fastest kernel: events that
share a timestamp (an 8-K's items) can't score better just because a range is shorter.
"""

from datetime import UTC, datetime, timedelta
from functools import cache
from zoneinfo import ZoneInfo

import numpy as np

from filings_timeline import clocks
from filings_timeline.timeline import Timeline
from filings_timeline.vocab import INSIDER_FORMS, START

EASTERN = ZoneInfo("America/New_York")

# Time since the event (days) where the intensities may change; the last range never ends.
HAZARD_EDGES = np.array(
    [
        0,
        1 / 24,
        3 / 24,
        8 / 24,
        1,
        2,
        3,
        5,
        7,
        10,
        14,
        21,
        30,
        45,
        60,
        75,
        90,
        120,
        180,
        270,
        365,
        730,
    ],
    dtype=float,
)
BINS = len(HAZARD_EDGES)

# The gap since the company's previous event, as an input: 0 = first event, 1 = same moment,
# then (0, 1 min), [1 min, 5 min), [5 min, 15 min), [15 min, 1 h), then the hazard ranges.
_GAP_EDGES = np.r_[[1 / 1440, 5 / 1440, 15 / 1440], HAZARD_EDGES[1:]]
GAP_BUCKETS = 3 + len(_GAP_EDGES)

# Days since the last 10-K or proxy statement: fine around a year, where the next one is due.
_YEARLY_EDGES = np.array([0, 7, 30, 90, 180, 270, 330, 355, 375, 400, 730], dtype=float)
YEARLY_BUCKETS = len(_YEARLY_EDGES) + 1  # the last one: none yet

# Events in the year before: 0, 1, 2-3, 4-7, ... 512 or more
_COUNT_BUCKETS = 11
RECENT_DAYS = 365.0

ANNUAL, QUARTERLY, PROXY = "10-K", "10-Q", "DEF 14A"
DEREGISTRATION = ("15-12B", "15-12G", "15-15D")


def feature_sizes(timeline: Timeline) -> dict[str, int]:
    """Every input's number of values, in the order the model adds them up."""
    sizes = {"token": timeline.types}
    sizes |= {
        f"mark_{name}": int(values.max(initial=0)) + 1 for name, values in timeline.marks.items()
    }
    sizes |= {
        "gap": GAP_BUCKETS,
        "hour": 24,
        "weekday": 7,
        "month": clocks.MONTHS,
        "earnings": clocks.EARNINGS_BUCKETS,
        "quarter": 6,
        "annual": YEARLY_BUCKETS,
        "proxy": YEARLY_BUCKETS,
        "recent_all": _COUNT_BUCKETS,
        "recent_insider": _COUNT_BUCKETS,
        "recent_8k": _COUNT_BUCKETS,
    }
    return sizes


def compute(timeline: Timeline) -> dict[str, np.ndarray]:
    """Every event's inputs: small integers, one array per name of `feature_sizes`."""
    days, token, n = timeline.days, timeline.token, len(timeline.days)
    first = np.repeat(timeline.starts[:-1], np.diff(timeline.starts))  # each event's company start
    ids = {name: i for i, name in enumerate(timeline.tokens)}

    def kind(names: set[str] | frozenset[str]) -> np.ndarray:
        return np.isin(token, [ids[t] for t in names if t in ids])

    out: dict[str, np.ndarray] = {"token": token.astype(np.int16)}
    for name, values in timeline.marks.items():
        out[f"mark_{name}"] = values.astype(np.int8)

    gap = np.diff(days, prepend=np.nan)
    gap[first == np.arange(n)] = np.nan
    gap_bucket = np.zeros(n, dtype=np.int8)  # 0: the company's first event
    gap_bucket[gap == 0] = 1
    later = gap > 0
    gap_bucket[later] = 2 + np.searchsorted(_GAP_EDGES, gap[later], side="right")
    out["gap"] = gap_bucket

    local = days + eastern_offset_hours(days) / 24
    out["hour"] = (np.floor(local * 24) % 24).astype(np.int8)
    out["weekday"] = ((np.floor(local) + START.weekday()) % 7).astype(np.int8)
    out["month"] = clocks.month(days).astype(np.int8)

    anchors = kind({"8-K 2.02", ANNUAL, QUARTERLY})
    out["earnings"] = clocks.earnings_bucket(_since_last(anchors, days, first)).astype(np.int8)
    out["quarter"] = _quarter_state(
        kind({ANNUAL}), kind({QUARTERLY}), kind(set(DEREGISTRATION)), first
    )
    for name, form in (("annual", ANNUAL), ("proxy", PROXY)):
        since = _since_last(kind({form}), days, first)
        bucket = np.searchsorted(_YEARLY_EDGES, since, side="right") - 1
        out[name] = np.where(np.isnan(since), YEARLY_BUCKETS - 1, bucket).astype(np.int8)

    insider = np.array([t in INSIDER_FORMS or t.startswith("4 ") for t in timeline.tokens])
    eight_k = np.array([t.startswith("8-K") for t in timeline.tokens])
    company = np.repeat(np.arange(timeline.companies), np.diff(timeline.starts))
    for name, mask in (
        ("recent_all", np.ones(n, dtype=bool)),
        ("recent_insider", insider[token]),
        ("recent_8k", eight_k[token]),
    ):
        count = _recent_count(mask, days, company)
        out[name] = np.minimum(np.ceil(np.log2(count + 1)), _COUNT_BUCKETS - 1).astype(np.int8)
    return out


def bucket_of(since: np.ndarray) -> np.ndarray:
    """The hazard range each time since the event (days, >= 0) falls in."""
    return np.searchsorted(HAZARD_EDGES, since, side="right") - 1


def overlap(lo: np.ndarray, hi: np.ndarray) -> np.ndarray:
    """How much of [lo, hi) (days since the event) falls in each hazard range: shape
    (n, BINS), so a row's compensator is its intensities times this, summed."""
    ends = np.r_[HAZARD_EDGES[1:], np.inf]
    a = np.maximum(lo[:, None], HAZARD_EDGES[None, :])
    b = np.minimum(hi[:, None], ends[None, :])
    result: np.ndarray = np.clip(b - a, 0, None)
    return result


def eastern_offset_hours(days: np.ndarray) -> np.ndarray:
    """US Eastern time's offset from UTC (-5 or -4) at each moment (days since 2006, UTC)."""
    table, first = _eastern_offsets()
    hour = np.clip(np.floor(days * 24).astype(np.int64) - first, 0, len(table) - 1)
    result: np.ndarray = table[hour]
    return result


@cache
def _eastern_offsets() -> tuple[np.ndarray, int]:
    """The offset for every hour from 2005 to 2041, and the first one's hour since 2006."""
    begin = datetime(2005, 1, 1, tzinfo=UTC)
    hours = int((datetime(2041, 1, 1, tzinfo=UTC) - begin).total_seconds() // 3600)
    # The offset only changes twice a year: look it up at each day's midnight UTC, then hour by
    # hour in the two days from the last midnight before each change.
    offsets = np.empty(hours, dtype=np.float64)
    for hour in range(0, hours, 24):
        moment = begin + timedelta(hours=hour)
        value = moment.astimezone(EASTERN).utcoffset()
        assert value is not None
        offsets[hour : hour + 24] = value.total_seconds() / 3600
    for change in np.flatnonzero(np.diff(offsets[::24])):
        for h in range(int(change) * 24, min(int(change) * 24 + 48, hours)):
            value = (begin + timedelta(hours=h)).astimezone(EASTERN).utcoffset()
            assert value is not None
            offsets[h] = value.total_seconds() / 3600
    first = int((begin - START).total_seconds() // 3600)
    return offsets, first


def _since_last(mask: np.ndarray, days: np.ndarray, first: np.ndarray) -> np.ndarray:
    """Days since the company's last event in `mask` at or before each event (NaN if none)."""
    last = _last_index(mask, first)
    return np.where(last >= 0, days - days[np.maximum(last, 0)], np.nan)


def _last_index(mask: np.ndarray, first: np.ndarray) -> np.ndarray:
    """Index of the company's last event in `mask` at or before each event, or -1."""
    index = np.where(mask, np.arange(len(mask)), -1)
    last = np.maximum.accumulate(index)
    return np.where(last >= first, last, -1)


def _quarter_state(
    annual: np.ndarray, quarterly: np.ndarray, deregistration: np.ndarray, first: np.ndarray
) -> np.ndarray:
    """Like the calendar model's: 0-3 10-Qs since the last 10-K, 4 no 10-K yet, 5
    deregistered since the last periodic report."""
    last_annual = _last_index(annual, first)
    quarters = np.cumsum(quarterly)
    since = quarters - quarters[np.maximum(last_annual, 0)]
    state = np.where(last_annual >= 0, np.minimum(since, 3), 4)
    deregistered = _last_index(deregistration, first) > _last_index(annual | quarterly, first)
    return np.where(deregistered, 5, state).astype(np.int8)


def _recent_count(mask: np.ndarray, days: np.ndarray, company: np.ndarray) -> np.ndarray:
    """The company's events in `mask` in the year before each event, the event included."""
    key = company * 1e6 + days  # sorted: by company, then time
    begin = np.searchsorted(key, key - RECENT_DAYS, side="right")
    total = np.r_[0, np.cumsum(mask)]
    count: np.ndarray = total[np.arange(len(mask)) + 1] - total[begin]
    return count
