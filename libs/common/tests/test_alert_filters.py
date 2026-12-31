from datetime import date
from typing import Any, get_args

import pytest
from sqlalchemy.engine import Engine

from filings_common.alert_filters import (
    Form4Trades,
    TradeLine,
    alert_reason,
    trade_lines,
    wants_8k,
    wants_form4,
)
from filings_common.db import Company, Filing, Form4Filing, Form4Transaction, session_factory

SALE = TradeLine("S", 1_000, 250.0)  # $250,000
PURCHASE = TradeLine("P", 100, 50.0)  # $5,000
UNPRICED_SALE = TradeLine("S", 20_000, None)  # the price is only in a footnote
TAX = TradeLine("F", 500, 240.0)  # withheld for taxes: not an open-market trade
AWARD = TradeLine("A", 2_000, None)


@pytest.mark.parametrize(
    ("trades", "min_value", "lines", "wanted"),
    [
        # The default: every Form 4, whatever it reports.
        ("all", None, [TAX], True),
        ("all", None, [], True),
        # Open-market trades only: a tax-withholding or award-only filing is skipped.
        ("open_market", None, [TAX, AWARD], False),
        ("open_market", None, [TAX, SALE], True),
        ("open_market", None, [PURCHASE], True),
        # Purchases only.
        ("purchases", None, [SALE], False),
        ("purchases", None, [SALE, PURCHASE], True),
        # A minimum counts the matching trades' value, shares x price.
        ("open_market", 100_000, [SALE], True),
        ("open_market", 300_000, [SALE], False),
        ("open_market", 255_000, [SALE, PURCHASE], True),  # $250,000 + $5,000
        ("purchases", 10_000, [SALE, PURCHASE], False),  # the sale doesn't count
        # With "all", a minimum still needs open-market trades: only they have a market value.
        ("all", 1, [TAX, AWARD], False),
        ("all", 100_000, [SALE], True),
        # A price only in a footnote: the value is unknown, so the alert isn't risked.
        ("open_market", 10**9, [UNPRICED_SALE], True),
        ("purchases", 1, [UNPRICED_SALE], False),  # still not a purchase
    ],
)
def test_wants_form4(
    trades: str, min_value: int | None, lines: list[TradeLine], wanted: bool
) -> None:
    assert wants_form4(trades, min_value, lines) is wanted


@pytest.mark.integration
def test_trade_lines_are_each_filings_open_market_stock_trades(clean_db: Engine) -> None:
    both, awards_only, other = (f"0000000001-26-00000{n}" for n in (1, 2, 3))
    lines = [  # accession number, line, code, is a derivative, shares, price
        (both, 1, "S", False, 1_000, 250.0),
        (both, 2, "P", False, 100, None),
        (both, 3, "F", False, 500, 240.0),  # withheld for taxes
        (both, 4, "S", True, 10, 5.0),  # an option sold
        (awards_only, 1, "A", False, 300, 0.0),
        (other, 1, "P", False, 7, 7.0),  # not asked for
    ]
    sessions = session_factory(clean_db)
    with sessions.begin() as session:
        session.add(Company(cik=1, ticker="ACME", name="Acme Corp"))
        session.flush()
        for accession_no in (both, awards_only, other):
            session.add(
                Filing(
                    accession_no=accession_no,
                    cik=1,
                    form_type="4",
                    filed_at=date(2026, 10, 1),
                    primary_doc_url="u",
                    raw_object_key="k",
                )
            )
            session.flush()
            session.add(
                Form4Filing(
                    accession_no=accession_no,
                    period_of_report=date(2026, 9, 30),
                    issuer_cik=1,
                    issuer_name="Acme Corp",
                    reporting_owners=["DOE JANE"],
                    transaction_codes=[],
                )
            )
            session.flush()
        session.add_all(
            Form4Transaction(
                accession_no=accession_no,
                line=line,
                security_title="Common Stock",
                code=code,
                is_derivative=derivative,
                shares=shares,
                price_per_share=price,
            )
            for accession_no, line, code, derivative, shares, price in lines
        )
    with sessions() as session:
        found = trade_lines(session, [both, awards_only])
        assert trade_lines(session, []) == {}
    assert sorted(found[both], key=lambda line: line.code or "") == [
        TradeLine("P", 100, None),
        TradeLine("S", 1_000, 250.0),
    ]
    assert found == {both: found[both], awards_only: []}


def test_the_choices_match_the_database_check() -> None:
    # subscriptions.form4_trades has CHECK (form4_trades IN ('all', 'open_market', 'purchases')).
    assert get_args(Form4Trades) == ("all", "open_market", "purchases")


@pytest.mark.parametrize(
    ("items", "filing_items", "wanted"),
    [
        ([], ["5.02", "9.01"], True),  # no items chosen: every 8-K
        (["2.02"], ["2.02", "9.01"], True),
        (["2.02", "5.02"], ["5.02"], True),  # any one of them is enough
        (["2.02"], ["5.02", "9.01"], False),
        (["2.02"], [], False),
    ],
)
def test_wants_8k(items: list[str], filing_items: list[str], wanted: bool) -> None:
    assert wants_8k(items, filing_items) is wanted


PLAIN: dict[str, Any] = {
    "query": None,
    "form4_trades": "all",
    "form4_min_value": None,
    "form8k_items": [],
}


@pytest.mark.parametrize(
    ("form_type", "settings", "reason"),
    [
        # A plain alert on the filer: the alert already says which company.
        ("4", {"ticker": "AAPL"}, None),
        # Filed by someone else about the company followed (the issuer).
        ("4", {"ticker": "LEN"}, "Your alert: LEN"),
        (
            "4",
            {"ticker": "AAPL", "form4_trades": "open_market", "form4_min_value": 1_000_000},
            "Your alert: AAPL \u00b7 Form 4: open-market trades only, $1,000,000 or more",
        ),
        (
            "4",
            {"ticker": "AAPL", "form4_trades": "purchases"},
            "Your alert: AAPL \u00b7 Form 4: purchases only",
        ),
        # Only this form's filters: an 8-K isn't told about the Form 4 settings, nor a Form 4 about
        # the 8-K items.
        ("8-K", {"ticker": "AAPL", "form4_trades": "purchases"}, None),
        ("4", {"ticker": "AAPL", "form8k_items": ["2.02"]}, None),
        (
            "8-K",
            {"ticker": "AAPL", "form8k_items": ["2.02", "5.02"]},
            "Your alert: AAPL \u00b7 8-K: 2.02, 5.02",
        ),
        (
            "8-K",
            {"ticker": None, "query": "buyback"},
            "Your alert: \u201cbuyback\u201d (any watchlist company)",
        ),
        ("8-K", {"ticker": "AAPL", "query": "buyback"}, "Your alert: AAPL \u201cbuyback\u201d"),
        # Unusual filings only (ADR-0024): every form says so.
        (
            "8-K",
            {"ticker": "AAPL", "unusual_only": True},
            "Your alert: AAPL \u00b7 unusual filings only",
        ),
        (
            "4",
            {"ticker": None, "unusual_only": True},
            "Your alert: any watchlist company \u00b7 unusual filings only",
        ),
        (
            "8-K",
            {"ticker": None, "query": "buyback", "unusual_only": True},
            "Your alert: \u201cbuyback\u201d (any watchlist company) \u00b7 unusual filings only",
        ),
    ],
)
def test_alert_reason(form_type: str, settings: dict[str, Any], reason: str | None) -> None:
    assert alert_reason(form_type, "AAPL", **(PLAIN | settings)) == reason
