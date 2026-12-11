"""Clocks the calendar model reads, and how to integrate along them.

Between two of a company's events, three clocks run at once: days since its last earnings
release or periodic report, days since its last event of any kind, and the calendar month. Each
is cut into buckets, and the calendar model's intensity is constant while no clock changes
bucket. `segments` cuts an interval at every bucket change, so an integral is a sum over
segments.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

import numpy as np

from filings_timeline.timeline import DAY_SECONDS
from filings_timeline.vocab import START

# Days since the last earnings release (8-K item 2.02), 10-Q or 10-K: the earnings cycle
# (insider trading windows, the next quarter's report about 90 days later).
EARNINGS_EDGES = np.array([0, 1, 3, 7, 14, 30, 45, 60, 75, 85, 95, 110, 180, 400], dtype=float)
NO_EARNINGS = len(EARNINGS_EDGES)  # the bucket of a company with no earnings event yet
EARNINGS_BUCKETS = len(EARNINGS_EDGES) + 1

# Days since the company's last event of any kind: bursts, and companies that went quiet.
SILENCE_EDGES = np.array([0, 1, 7, 30, 90, 180, 365, 730], dtype=float)
SILENCE_BUCKETS = len(SILENCE_EDGES)

MONTHS = 12


def _month_starts() -> tuple[np.ndarray, np.ndarray]:
    starts, months = [], []
    for year in range(START.year - 1, 2041):
        for month in range(1, 13):
            when = datetime(year, month, 1, tzinfo=UTC)
            starts.append((when.timestamp() - START.timestamp()) / DAY_SECONDS)
            months.append(month - 1)
    return np.array(starts), np.array(months, dtype=np.intp)


MONTH_STARTS, MONTH_OF = _month_starts()


def earnings_bucket(since: np.ndarray) -> np.ndarray:
    """Bucket of days since the last earnings event; NaN (none yet) has its own bucket."""
    bucket = np.searchsorted(EARNINGS_EDGES, np.nan_to_num(since, nan=0.0), side="right") - 1
    return np.where(np.isnan(since), NO_EARNINGS, np.maximum(bucket, 0))


def silence_bucket(since: np.ndarray) -> np.ndarray:
    return np.maximum(np.searchsorted(SILENCE_EDGES, since, side="right") - 1, 0)


def month(at: np.ndarray) -> np.ndarray:
    return MONTH_OF[np.searchsorted(MONTH_STARTS, at, side="right") - 1]


@dataclass(frozen=True)
class Segments:
    row: np.ndarray  # which interval each segment is part of (sorted, every row at least once)
    length: np.ndarray
    earnings: np.ndarray  # bucket of each clock during the segment
    silence: np.ndarray
    month: np.ndarray


def segments(
    lo: np.ndarray, hi: np.ndarray, earnings: np.ndarray, previous: np.ndarray
) -> Segments:
    """Cut each interval [lo, hi] where a clock changes bucket. `earnings` is the time of each
    row's last earnings event (NaN if none) and `previous` the time of its last event."""
    n = len(lo)
    rows = [np.arange(n), np.arange(n)]
    points = [lo, hi]
    for origin, edges in ((earnings, EARNINGS_EDGES[1:]), (previous, SILENCE_EDGES[1:])):
        crossing = origin[:, None] + edges[None, :]
        inside = (crossing > lo[:, None]) & (crossing < hi[:, None])  # False where NaN
        row, _ = np.nonzero(inside)
        rows.append(row)
        points.append(crossing[inside])
    first = np.searchsorted(MONTH_STARTS, lo, side="right")
    count = np.maximum(np.searchsorted(MONTH_STARTS, hi, side="left") - first, 0)
    row = np.repeat(np.arange(n), count)
    offset = np.arange(len(row)) - np.repeat(np.cumsum(count) - count, count)
    rows.append(row)
    points.append(MONTH_STARTS[np.repeat(first, count) + offset])

    row = np.concatenate(rows)
    point = np.concatenate(points)
    order = np.lexsort((point, row))
    row, point = row[order], point[order]
    pair = np.flatnonzero(row[:-1] == row[1:])  # each row's points: lo, crossings, hi
    row = row[pair]
    start, stop = point[pair], point[pair + 1]
    middle = (start + stop) / 2
    return Segments(
        row=row,
        length=stop - start,
        earnings=earnings_bucket(middle - earnings[row]),
        silence=silence_bucket(middle - previous[row]),
        month=month(middle),
    )
