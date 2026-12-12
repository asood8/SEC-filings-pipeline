from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from filings_timeline import clocks, features
from filings_timeline.timeline import Timeline
from filings_timeline.vocab import START

TOKENS = ("10-K", "10-Q", "8-K 2.02", "DEF 14A", "15-12B", "4 sell", "8-K 1.01")


def _days(moment: datetime) -> float:
    return (moment - START).total_seconds() / 86_400


@pytest.mark.parametrize(
    ("moment", "offset"),
    [
        (datetime(2026, 3, 8, 6, 59, tzinfo=UTC), -5),  # 1:59 am EST
        (datetime(2026, 3, 8, 7, 0, tzinfo=UTC), -4),  # 3:00 am EDT
        (datetime(2026, 11, 1, 5, 59, tzinfo=UTC), -4),
        (datetime(2026, 11, 1, 6, 0, tzinfo=UTC), -5),
        (datetime(2006, 4, 2, 6, 59, tzinfo=UTC), -5),  # 2006: April to October
        (datetime(2006, 4, 2, 7, 0, tzinfo=UTC), -4),
        (datetime(2006, 3, 12, 12, 0, tzinfo=UTC), -5),
    ],
)
def test_eastern_time_changes_on_the_hour(moment: datetime, offset: int) -> None:
    assert features.eastern_offset_hours(np.array([_days(moment)]))[0] == offset


def _company() -> tuple[Timeline, dict[str, np.ndarray]]:
    at = datetime(2024, 1, 2, 21, 30, tzinfo=UTC)  # 4:30 pm EST, a Tuesday
    events = [
        (at, "10-Q"),
        (at, "8-K 2.02"),  # the same moment
        (at + timedelta(seconds=30), "4 sell"),
        (at + timedelta(seconds=150), "8-K 1.01"),
        (datetime(2024, 3, 1, 21, 0, tzinfo=UTC), "10-K"),
        (datetime(2024, 5, 1, 20, 0, tzinfo=UTC), "10-Q"),
        (datetime(2024, 8, 1, 20, 0, tzinfo=UTC), "10-Q"),
        (datetime(2024, 9, 1, 20, 0, tzinfo=UTC), "15-12B"),
        (datetime(2025, 5, 1, 20, 0, tzinfo=UTC), "DEF 14A"),
    ]
    timeline = Timeline.from_arrays(
        company=np.zeros(len(events), dtype=np.intp),
        days=np.array([_days(m) for m, _ in events]),
        token=np.array([TOKENS.index(t) for _, t in events]),
        tokens=TOKENS,
        end=_days(datetime(2026, 1, 1, tzinfo=UTC)),
        validation_start=_days(datetime(2025, 1, 1, tzinfo=UTC)),
        test_start=_days(datetime(2025, 6, 1, tzinfo=UTC)),
    )
    return timeline, features.compute(timeline)


def test_the_gap_since_the_previous_event() -> None:
    _, f = _company()
    # first event, the same moment, 30 seconds, 2 minutes, then [45, 60) days
    assert list(f["gap"][:5]) == [0, 1, 2, 3, 18]


def test_eastern_hour_weekday_and_month() -> None:
    _, f = _company()
    assert f["hour"][0] == 16
    assert f["weekday"][0] == 1  # Tuesday
    assert f["month"][0] == 0
    assert f["hour"][5] == 16  # 8 pm UTC in May is 4 pm EDT


def test_the_calendar_clocks_after_each_event() -> None:
    _, f = _company()
    # 10-Qs since the last 10-K: none yet (4) for the first events, then 0, 1, 2, then
    # deregistered (5), which stays until the next periodic report.
    assert list(f["quarter"]) == [4, 4, 4, 4, 0, 1, 2, 5, 5]
    # The 8-K 1.01 comes 2.5 minutes after the earnings release.
    assert f["earnings"][3] == clocks.earnings_bucket(np.array([2.5 / 1440]))[0]
    assert f["earnings"][0] == clocks.earnings_bucket(np.array([0.0]))[0]


def test_days_since_the_last_annual_report_and_proxy() -> None:
    _, f = _company()
    none = features.YEARLY_BUCKETS - 1
    assert list(f["annual"][:4]) == [none] * 4
    assert f["annual"][4] == 0  # the 10-K itself
    assert f["annual"][8] == 9  # 426 days after the 10-K: [400, 730)
    assert list(f["proxy"][:8]) == [none] * 8
    assert f["proxy"][8] == 0


def test_events_in_the_year_before() -> None:
    _, f = _company()
    # On 2025-05-01: the 10-Q of 2024-08-01, the deregistration and the proxy itself (the
    # 10-Q of 2024-05-01 is exactly a year before, so out): 3, in bucket ceil(log2(4)) = 2.
    assert f["recent_all"][8] == 2
    assert f["recent_all"][0] == 1  # itself
    assert f["recent_insider"][2] == 1
    assert f["recent_8k"][3] == 2  # the earnings release and the 8-K itself


def test_every_input_is_within_its_size(data_dir: Path) -> None:
    timeline = Timeline.load(data_dir / "dataset")
    computed = features.compute(timeline)
    sizes = features.feature_sizes(timeline)
    assert set(computed) == set(sizes)
    for name, size in sizes.items():
        assert computed[name].min() >= 0
        assert computed[name].max() < size, name
        assert len(computed[name]) == len(timeline.days)


def test_the_ranges_cover_the_time_once(poisson: Callable[..., object]) -> None:
    rng = np.random.default_rng(0)
    lo = rng.uniform(0, 1000, 500)
    hi = lo + rng.exponential(100, 500)
    share = features.overlap(lo, hi)
    assert share.shape == (500, features.BINS)
    assert share.sum(axis=1) == pytest.approx(hi - lo)
    assert list(features.bucket_of(features.HAZARD_EDGES)) == list(range(features.BINS))
    assert features.bucket_of(np.array([1e9]))[0] == features.BINS - 1
