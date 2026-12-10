from datetime import date

import pytest

from filings_timeline import marks as m
from filings_timeline.marks import Line, Owner


@pytest.mark.parametrize(
    ("codes", "expected"),
    [
        ([], m.Trade.NONE),
        (["P"], m.Trade.BUY),
        (["M", "S"], m.Trade.SELL),  # exercise and sell is a sale
        (["A", "F"], m.Trade.AWARD),  # vest and withhold for tax is an award
        (["M", "F"], m.Trade.EXERCISE),
        (["F"], m.Trade.TAX),
        (["G", "A"], m.Trade.GIFT),
        (["J"], m.Trade.OTHER),
        (["s "], m.Trade.SELL),  # codes as typed: case and spaces vary
        (["P", "S"], m.Trade.BUY),
    ],
)
def test_the_headline_trade_is_the_most_telling_code(codes: list[str], expected: m.Trade) -> None:
    assert m.trade(codes) is expected


@pytest.mark.parametrize(
    ("relationship", "title", "expected"),
    [
        ("Officer", "Chief Executive Officer", m.Role.CEO),
        ("Director,Officer", "President and CEO", m.Role.CEO),
        ("Officer", "EVP & C.F.O.", m.Role.CFO),
        ("Officer", "Principal Financial Officer", m.Role.CFO),
        ("Officer", "See Remarks", m.Role.OFFICER),
        ("Officer", "Chief Operating Officer", m.Role.OFFICER),
        ("Director", "", m.Role.DIRECTOR),
        ("TenPercentOwner", "", m.Role.TEN_PERCENT_OWNER),
        ("Other", "Former CEO", m.Role.OTHER),  # not an officer box: the title doesn't count
        ("", "", m.Role.UNKNOWN),
    ],
)
def test_role(relationship: str, title: str, expected: m.Role) -> None:
    assert m.role([Owner(relationship, title)]) is expected


def test_the_most_senior_owner_gives_the_role() -> None:
    owners = [Owner("TenPercentOwner"), Owner("Officer", "CFO"), Owner("Director")]
    assert m.role(owners) is m.Role.CFO


def test_value_counts_the_headline_trades_priced_non_derivative_lines() -> None:
    lines = [
        Line("S", shares=1_000, price=50.0),  # $50,000
        Line("S", shares=1_000, price=60.0),  # $60,000
        Line("M", shares=2_000, price=10.0),  # the exercise isn't the headline
        Line("S", derivative=True, shares=9_999, price=99.0),
    ]
    assert m.value(lines, m.Trade.SELL) is m.Value.UNDER_1M  # $110,000


@pytest.mark.parametrize(
    ("dollars", "expected"),
    [
        (9_999, m.Value.UNDER_10K),
        (10_000, m.Value.UNDER_100K),
        (999_999, m.Value.UNDER_1M),
        (5_000_000, m.Value.UNDER_10M),
        (10_000_000, m.Value.OVER_10M),
    ],
)
def test_value_buckets(dollars: float, expected: m.Value) -> None:
    assert m.value([Line("P", shares=dollars, price=1.0)], m.Trade.BUY) is expected


def test_an_award_without_a_price_has_no_value() -> None:
    assert m.value([Line("A", shares=1_000, price=0.0)], m.Trade.AWARD) is m.Value.UNKNOWN


@pytest.mark.parametrize(
    ("lines", "headline", "expected"),
    [
        # 100 sold of 10,100 held before
        ([Line("S", shares=100, owned_after=10_000)], m.Trade.SELL, m.Holdings.UNDER_1),
        # sold in two lines, 2,000 of 10,000; the holdings after the last line count
        (
            [
                Line("S", shares=1_000, owned_after=9_000),
                Line("S", shares=1_000, owned_after=8_000),
            ],
            m.Trade.SELL,
            m.Holdings.UNDER_50,
        ),
        ([Line("S", shares=500, owned_after=0)], m.Trade.SELL, m.Holdings.OVER_50),
        # bought 1,000, holding 20,000 after
        ([Line("P", shares=1_000, owned_after=20_000)], m.Trade.BUY, m.Holdings.UNDER_10),
        # held indirectly (a trust): not counted
        ([Line("S", shares=100, owned_after=1, direct=False)], m.Trade.SELL, m.Holdings.UNKNOWN),
        ([Line("A", shares=100, owned_after=1_000)], m.Trade.AWARD, m.Holdings.UNKNOWN),
    ],
)
def test_holdings(lines: list[Line], headline: m.Trade, expected: m.Holdings) -> None:
    assert m.holdings(lines, headline) is expected


@pytest.mark.parametrize(
    ("checkbox", "texts", "expected"),
    [
        (True, [], m.Plan.PLAN),
        (False, [], m.Plan.NO_PLAN),
        (None, [], m.Plan.NOT_STATED),
        (None, ["Sold under a Rule 10b5-1 trading plan adopted May 1."], m.Plan.PLAN),
        (None, ["pursuant to a 10b5 1 plan"], m.Plan.PLAN),
        (False, ["sold under the reporting person's 10b5-1 plan"], m.Plan.PLAN),
        (None, ["Price is a weighted average."], m.Plan.NOT_STATED),
    ],
)
def test_plan(checkbox: bool | None, texts: list[str], expected: m.Plan) -> None:
    assert m.plan(checkbox, texts) is expected


@pytest.mark.parametrize(
    ("lines", "filed", "expected"),
    [
        ([Line("S", transaction_date=date(2026, 7, 30))], date(2026, 8, 3), m.Late.ON_TIME),
        ([Line("S", transaction_date=date(2026, 7, 1))], date(2026, 8, 3), m.Late.LATE),
        ([Line("S", transaction_date=date(2026, 8, 3), late=True)], date(2026, 8, 3), m.Late.LATE),
        ([Line("S")], date(2026, 8, 3), m.Late.UNKNOWN),
        ([], date(2026, 8, 3), m.Late.UNKNOWN),  # a Form 3: no trades to be late with
    ],
)
def test_late(lines: list[Line], filed: date, expected: m.Late) -> None:
    assert m.late(lines, filed) is expected


def test_owners() -> None:
    assert m.owners(0) is m.Owners.UNKNOWN
    assert m.owners(1) is m.Owners.ONE
    assert m.owners(3) is m.Owners.SEVERAL
