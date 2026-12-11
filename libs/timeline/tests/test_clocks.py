import numpy as np
import pytest

from filings_timeline import clocks


def test_buckets_of_the_earnings_clock() -> None:
    since = np.array([0.0, 0.5, 1.0, 89.0, 1000.0, np.nan])
    assert clocks.earnings_bucket(since).tolist() == [0, 0, 1, 9, 13, clocks.NO_EARNINGS]


def test_months_follow_the_calendar() -> None:
    # Day 0 is 2006-01-01; day 31 is February 1st; day 365 is 2007-01-01.
    assert clocks.month(np.array([0.0, 30.9, 31.0, 364.9, 365.0])).tolist() == [0, 0, 1, 11, 0]


def test_segments_cover_each_interval_and_match_the_clocks() -> None:
    rng = np.random.default_rng(3)
    n = 200
    lo = rng.uniform(0, 3000, n)
    hi = lo + rng.exponential(60, n) * (rng.uniform(size=n) > 0.1)  # some of length 0
    previous = lo - rng.exponential(5, n)
    earnings = np.where(rng.uniform(size=n) < 0.2, np.nan, lo - rng.uniform(0, 200, n))
    seg = clocks.segments(lo, hi, earnings, previous)

    assert np.all(np.diff(seg.row) >= 0)
    assert np.array_equal(np.unique(seg.row), np.arange(n))
    assert np.allclose(np.bincount(seg.row, seg.length, minlength=n), hi - lo)
    # Every clock is in one bucket throughout a segment: check at both ends of each.
    before = np.cumsum(seg.length) - seg.length  # length of all earlier segments
    first = np.searchsorted(seg.row, seg.row)  # each row's first segment
    start = lo[seg.row] + before - before[first]
    long = seg.length > 1e-9
    for point in (start + 1e-7, start + seg.length - 1e-7):
        point, row = point[long], seg.row[long]
        assert np.array_equal(clocks.month(point), seg.month[long])
        assert np.array_equal(clocks.silence_bucket(point - previous[row]), seg.silence[long])
        assert np.array_equal(clocks.earnings_bucket(point - earnings[row]), seg.earnings[long])


@pytest.mark.parametrize("length", [0.0, 2.5, 4000.0])
def test_a_single_interval(length: float) -> None:
    seg = clocks.segments(
        np.array([10.0]), np.array([10.0 + length]), np.array([np.nan]), np.array([10.0])
    )
    assert seg.length.sum() == pytest.approx(length)
    assert set(seg.earnings.tolist()) == {clocks.NO_EARNINGS}
