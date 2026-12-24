"""Counting what tends to follow each kind of filing (filings_timeline.follows)."""

import json
from pathlib import Path

import numpy as np
import pytest

from filings_common.follows import KINDS
from filings_timeline import follows
from filings_timeline.follows import Cases, count, stands_out
from filings_timeline.timeline import YEAR_DAYS, Timeline

TOKENS = (
    *("10-Q", "S-3ASR", "8-K 4.02", "NT 10-K", "NT 10-Q", "8-K 5.02"),
    *("8-K 2.01", "8-K 3.01", "8-K 5.01", "4 other", "8-K 1.01"),
)
KIND = {name: i for i, name in enumerate(KINDS)}


def timeline(*companies: list[tuple[float, str]]) -> Timeline:
    rows = [
        (c, day, TOKENS.index(token))
        for c, events in enumerate(companies)
        for day, token in sorted(events)
    ]
    company, days, token = (np.array(column) for column in zip(*rows, strict=True))
    return Timeline.from_arrays(
        company=company,
        days=days,
        token=token,
        tokens=TOKENS,
        end=7000.0,
        validation_start=5844.0,
        test_start=6574.0,
    )


def quarterly(until: float, start: float = 0.0) -> list[tuple[float, str]]:
    return [(day, "10-Q") for day in np.arange(start, until, 91.0)]


def late(cases: Cases) -> int:
    return int(cases.followed[:, KIND["late report"]].sum())


def test_only_later_filings_within_90_days_count() -> None:
    def followed(after: float) -> int:
        events = [*quarterly(2000), (900, "S-3ASR"), (1000, "8-K 4.02"), (1000 + after, "NT 10-Q")]
        return late(count(timeline(events), 0, 2000).after["8-K 4.02"])

    assert [followed(d) for d in (0.0, 0.9, 1.5, 90.0, 90.5, -5.0)] == [0, 0, 1, 1, 0, 0]


def test_either_filing_of_a_kind_counts_once() -> None:
    events = [
        *quarterly(2000),
        (900, "S-3ASR"),
        (1000, "8-K 4.02"),
        (1010, "NT 10-Q"),
        (1020, "NT 10-K"),
    ]
    assert late(count(timeline(events), 0, 2000).after["8-K 4.02"]) == 1


def test_a_case_is_the_first_of_its_kind_in_a_year() -> None:
    events = [
        *quarterly(4000),
        *((day, "S-3ASR") for day in (100, 1100, 2100, 3100)),
        (200, "8-K 4.02"),  # the data starts less than a year before: maybe not the first
        (1000, "8-K 4.02"),
        (1100, "8-K 4.02"),  # 100 days after the last
        (1400, "8-K 4.02"),  # 300 days after the last, although 400 after the first
        (1400 + YEAR_DAYS + 1, "8-K 4.02"),
    ]
    assert count(timeline(events), 0, 4000).after["8-K 4.02"].n == 2


def test_a_company_is_large_for_three_years_after_a_shelf_registration() -> None:
    def cases(at: float) -> int:
        found = count(
            timeline([*quarterly(4000), (1000, "S-3ASR"), (at, "8-K 4.02")]), 0, 4000
        ).after
        return found["8-K 4.02"].n if "8-K 4.02" in found else 0

    # Before it, the company's later size says nothing yet: counting it would pick winners.
    assert [cases(d) for d in (900.0, 1001.0, 2000.0, 1000 + 3 * YEAR_DAYS + 1)] == [0, 1, 1, 0]


def test_an_8k_with_a_decisive_item_is_a_case_of_that_item_alone() -> None:
    bought = [(1000.0, "8-K 2.01"), (1000.0, "8-K 3.01"), (1000.0, "8-K 5.01")]
    buyer = [(1000.0, "8-K 2.01"), (1003.0, "8-K 5.01")]  # another filing, days later
    listing = [(1000.0, "8-K 2.01"), (1000.0, "8-K 3.01")]
    companies = [
        [*quarterly(2000), (900, "S-3ASR"), *events] for events in (bought, buyer, listing)
    ]
    got = count(timeline(*companies), 0, 2000).after
    assert {name: got[name].n for name in ("8-K 2.01", "8-K 3.01", "8-K 5.01")} == {
        "8-K 2.01": 1,
        "8-K 3.01": 1,
        "8-K 5.01": 2,
    }


def test_kinds_that_mix_different_news_arent_counted() -> None:
    events = [
        *quarterly(2000),
        *((900.0, "S-3ASR"), (1000.0, "4 other"), (1000.0, "8-K 1.01"), (1000.0, "8-K 5.02")),
    ]
    assert list(count(timeline(events), 0, 2000).after) == ["8-K 5.02"]


def test_usual_is_the_share_of_large_companies_stretches() -> None:
    large = [*quarterly(2000), (500, "S-3ASR"), (1000, "NT 10-K")]
    small = [*quarterly(2000), *((day, "NT 10-K") for day in range(400, 1900, 80))]
    got = count(timeline(large, small), 0, 2000)
    # Stretches start every 30 days from 510, the first after the S-3ASR, to 1590, the last
    # within three years of it; those from 930 to 990 have the notice 2 to 90 days in.
    assert got.stretches == len(range(510, 1596, 30))
    assert got.usual[KIND["late report"]] == pytest.approx(3 / got.stretches)


def test_nothing_after_the_period_is_read() -> None:
    events = [*quarterly(2000), (900, "S-3ASR"), (1000, "8-K 4.02"), (1050, "NT 10-Q")]
    assert "8-K 4.02" not in count(timeline(events), 0, 1080).after  # its 90 days end later
    assert late(count(timeline(events), 0, 1091).after["8-K 4.02"]) == 1


def cases(n: int, followed: int, own: float) -> Cases:
    """`n` companies with a case each, the first `followed` of them followed."""
    column = (np.arange(n) < followed).astype(np.float64)[:, None]
    return Cases(np.ones(n, dtype=np.int64), column, np.full((n, 1), own))


def one_busy_company(own: float) -> Cases:
    """100 companies' cases, none followed, and one company's 40, all of them."""
    n = np.append(np.ones(100, dtype=np.int64), 40)
    return Cases(n, np.append(np.zeros(100), 40.0)[:, None], (n * own)[:, None])


@pytest.mark.parametrize(
    ("train", "usual", "check", "expected"),
    [
        (cases(400, 80, 0.05), 0.05, cases(50, 9, 0.05), 1),
        (cases(400, 80, 0.05), 0.05, cases(50, 3, 0.05), 0),  # gone in the later years
        (cases(400, 80, 0.18), 0.05, cases(50, 9, 0.18), 0),  # usual for the same companies
        (cases(400, 36, 0.05), 0.05, cases(50, 9, 0.05), 0),  # less than twice the odds
        (cases(400, 16, 0.01), 0.01, cases(50, 9, 0.01), 0),  # clear, but under 5%
        (cases(20, 4, 0.05), 0.05, cases(50, 9, 0.05), 0),  # too few followed
        (one_busy_company(0.05), 0.05, cases(50, 9, 0.05), 0),  # one company's habit
        (cases(400, 80, 0.5), 0.5, cases(50, 10, 0.5), -1),
        (cases(20, 6, 0.5), 0.5, cases(50, 10, 0.5), 0),  # could be chance
        (cases(400, 80, 0.5), 0.5, cases(50, 24, 0.5), 0),
        (cases(400, 80, 0.21), 0.5, cases(50, 10, 0.21), 0),
        (cases(400, 0, 0.02), 0.02, cases(50, 0, 0.02), 0),  # rarely comes anyway
    ],
)
def test_what_stands_out(train: Cases, usual: float, check: Cases, expected: int) -> None:
    got = stands_out(train, np.array([usual]), check, np.array([usual]))
    assert got.tolist() == [expected]


def test_a_few_companies_cases_dont_make_a_pattern() -> None:
    """One company with 40 of the 50 follow-ups: resampling companies shows how unsure it is."""
    each = np.ones(100, dtype=np.int64)
    one = Cases(np.append(each, 40), np.append(each < 0, 40.0)[:, None], np.zeros((101, 1)))
    one.followed[:10] = 1
    low, high = one.interval()
    assert one.share[0] == pytest.approx(50 / 140)
    assert low[0] < 0.1
    assert high[0] > 0.5


def many_companies() -> Timeline:
    """150 companies, each with withdrawn statements in 2009 and in 2022, 4 in 5 of them followed
    by a late report, and one unremarkable officer change in each of those years."""
    companies = []
    for c in range(150):
        events = [*quarterly(6900, start=float(c % 91))]
        events += [(day, "S-3ASR") for day in (900.0, 1900.0, 2900.0, 3900.0, 4900.0, 5800.0)]
        for at in (1300.0 + c, 5900.0 + c):
            events.append((at, "8-K 4.02"))
            events.append((at + 200, "8-K 5.02"))
            if c % 5:
                events.append((at + 20, "NT 10-Q"))
        companies.append(events)
    return timeline(*companies)


def test_the_table_lists_what_stood_out_with_both_periods_counts() -> None:
    data = follows.build(many_companies())
    after = data["after"]["8-K 4.02"]
    assert (after["cases"], after["companies"]) == (300, 150)
    (kind,) = after["kinds"]
    assert (kind["kind"], kind["direction"], kind["share"]) == ("late report", "more", 0.8)
    assert (kind["trained"]["cases"], kind["trained"]["followed"]) == (150, 120)
    assert (kind["checked"]["cases"], kind["checked"]["followed"]) == (150, 120)
    # Counted, and nothing followed it: "nothing stood out" isn't "too few to say".
    assert data["after"]["8-K 5.02"]["kinds"] == []
    assert (data["since"], data["until"]) == ("2006-01-01", "2024-01-01")
    report = follows.render(data)
    assert "| 8-K 4.02 | 300 | late report | 80.0% |" in report
    assert "Nothing stood out after: 8-K 5.02 (300)." in report


def test_the_command_writes_the_table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from filings_timeline import cli

    monkeypatch.setattr(Timeline, "load", lambda _path: many_companies())
    assert cli.main(["--data-dir", str(tmp_path), "follows"]) == 0
    out = tmp_path / "models" / "follows"
    assert json.loads((out / "timeline_follows.json").read_text())["after"]["8-K 4.02"]
    assert (out / "follows.md").read_text().startswith("After a large company's first filing")
