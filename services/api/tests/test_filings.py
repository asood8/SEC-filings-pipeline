from collections.abc import Callable
from datetime import date
from typing import Any

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.engine import Engine

from filings_api.routes import filings
from filings_common.db import (
    Filing,
    Form4Filing,
    Form4Transaction,
    Form8KFiling,
    TimelineScore,
    session_factory,
)

pytestmark = pytest.mark.integration


def accessions(page: dict[str, Any]) -> list[str]:
    return [f["accession_no"] for f in page["items"]]


def test_lists_latest_first_with_headlines(client: TestClient, ids: Any) -> None:
    page = client.get("/filings").json()
    assert accessions(page) == [ids.form4, ids.msft_8k, ids.apple_8k]
    assert page["next_cursor"] is None
    first = page["items"][0]
    assert (first["ticker"], first["company_name"], first["form_type"]) == (
        "AAPL",
        "Apple Inc.",
        "4",
    )
    assert first["headline"] == "Tim Cook sold 50,000 AAPL shares"


def test_cursor_pagination_walks_every_filing_once(client: TestClient, ids: Any) -> None:
    seen, cursor = [], None
    while True:
        params: dict[str, Any] = {"limit": 1} | ({"cursor": cursor} if cursor else {})
        page = client.get("/filings", params=params).json()
        seen += accessions(page)
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == [ids.form4, ids.msft_8k, ids.apple_8k]


@pytest.mark.parametrize("cursor", ["not-a-cursor", "WzFd"])  # garbage; valid base64 of [1]
def test_bad_cursor_is_a_400(client: TestClient, ids: Any, cursor: str) -> None:
    assert client.get("/filings", params={"cursor": cursor}).status_code == 400


def test_filters(client: TestClient, ids: Any) -> None:
    assert accessions(client.get("/filings", params={"cik": 789019}).json()) == [ids.msft_8k]
    assert accessions(client.get("/filings", params={"form_type": "8-K"}).json()) == [
        ids.msft_8k,
        ids.apple_8k,
    ]


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"since": "2026-09-29"}, ["form4", "msft_8k"]),
        ({"until": "2026-09-28"}, ["apple_8k"]),
        ({"since": "2026-09-29", "until": "2026-09-29"}, ["msft_8k"]),  # both included
    ],
)
def test_filing_dates(
    client: TestClient, ids: Any, params: dict[str, str], expected: list[str]
) -> None:
    page = client.get("/filings", params=params).json()
    assert accessions(page) == [getattr(ids, name) for name in expected]


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"item": "5.02"}, ["apple_8k"]),  # Apple's CFO appointment
        ({"item": "2.02"}, ["msft_8k"]),  # Microsoft's results
        ({"item": "2.02", "cik": 320193}, []),
        ({"item": "1.05"}, []),
    ],
)
def test_8k_item_filter(
    client: TestClient, ids: Any, params: dict[str, Any], expected: list[str]
) -> None:
    page = client.get("/filings", params=params).json()
    assert accessions(page) == [getattr(ids, name) for name in expected]


def test_8k_item_must_look_like_one(client: TestClient) -> None:
    assert client.get("/filings", params={"item": "5"}).status_code == 422


def test_dates_out_of_order(client: TestClient) -> None:
    response = client.get("/filings", params={"since": "2026-10-01", "until": "2026-09-01"})
    assert response.status_code == 422


def test_form_4_detail(client: TestClient, ids: Any) -> None:
    detail = client.get(f"/filings/{ids.form4}").json()
    assert detail["summary"]["provider"] == "template"
    assert detail["summary"]["ungrounded_numbers"] is None  # templates aren't checked
    sale = {
        "is_derivative": False,
        "security_title": "Common Stock",
        "transaction_date": "2026-09-29",
        "code": "S",
        "acquired_disposed": "D",
        "nature_of_ownership": None,  # not stored for the seeded lines
        "superseded_by": None,
    }
    assert detail["form4"] == {
        "period_of_report": "2026-09-29",
        "issuer_cik": 320193,
        "issuer_name": "Apple Inc.",
        "issuer_ticker": "AAPL",
        "reporting_owners": [
            {
                "cik": 1214156,
                "name": "COOK TIMOTHY D",
                "display_name": "Timothy D Cook",
                "relationship": "Executive Chair, Director",
                "is_director": True,
                "is_officer": True,
                "officer_title": "Executive Chair",
                "is_ten_percent_owner": False,
                "is_other": False,
                "other_text": None,
            }
        ],
        "transaction_codes": ["S"],
        "is_10b5_1": True,
        "transactions": [  # by line
            sale
            | {
                "line": 1,
                "shares": 30000.0,
                "price_per_share": 254.5,
                "shares_owned_after": 3250000.0,
                "direct_or_indirect": "D",
            },
            sale
            | {
                "line": 2,
                "shares": 20000.0,
                "price_per_share": None,
                "shares_owned_after": 3230000.0,
                "direct_or_indirect": "I",
            },
        ],
    }
    assert (detail["items"], detail["investor_call"], detail["exhibits"]) == (None, None, [])


UNKNOWN_RELATIONSHIP = dict.fromkeys(
    [
        "relationship",
        "is_director",
        "is_officer",
        "officer_title",
        "is_ten_percent_owner",
        "is_other",
        "other_text",
    ]
)


def test_form_4_saved_before_owner_relationships_were_stored(
    client: TestClient, ids: Any, seeded: Engine
) -> None:
    with session_factory(seeded).begin() as session:
        session.get_one(Form4Filing, ids.form4).reporting_owner_relationships = None
    owners = client.get(f"/filings/{ids.form4}").json()["form4"]["reporting_owners"]
    assert owners == [
        {"cik": 1214156, "name": "COOK TIMOTHY D", "display_name": "Timothy D Cook"}
        | UNKNOWN_RELATIONSHIP
    ]


def test_form_4_saved_before_owner_ciks_were_stored(
    client: TestClient, ids: Any, seeded: Engine
) -> None:
    with session_factory(seeded).begin() as session:
        form4 = session.get_one(Form4Filing, ids.form4)
        form4.reporting_owner_ciks = form4.reporting_owner_relationships = None
    owners = client.get(f"/filings/{ids.form4}").json()["form4"]["reporting_owners"]
    assert owners == [
        {"cik": None, "name": "COOK TIMOTHY D", "display_name": "Timothy D Cook"}
        | UNKNOWN_RELATIONSHIP
    ]


def test_8k_detail_has_items_exhibits_and_grounding_flags(client: TestClient, ids: Any) -> None:
    detail = client.get(f"/filings/{ids.msft_8k}").json()
    assert detail["items"] == ["2.02", "9.01"]
    assert detail["investor_call"] == {
        "kind": "Earnings call",
        "day": "2026-10-28",
        "starts_at": "2026-10-28T14:30:00-07:00",
        "webcast_url": "https://www.microsoft.com/investor",
    }
    assert detail["exhibits"] == [
        {
            "type": "EX-99.1",
            "filename": "ex991.htm",
            "sec_url": "https://www.sec.gov/Archives/edgar/data/789019/000078901926000003/ex991.htm",
        }
    ]
    assert detail["summary"]["ungrounded_numbers"] == ["9.9 billion"]
    assert detail["summary"]["ungrounded_names"] == ["Whitfield"]
    assert detail["form4"] is None


def test_unknown_and_malformed_accession_numbers(client: TestClient, ids: Any) -> None:
    assert client.get("/filings/0000000000-26-999999").status_code == 404
    assert client.get("/filings/nope").status_code == 422


def test_limit_is_bounded(client: TestClient, ids: Any) -> None:
    assert client.get("/filings", params={"limit": 0}).status_code == 422
    assert client.get("/filings", params={"limit": 101}).status_code == 422


def test_health_check(client: TestClient, ids: Any) -> None:
    assert client.get("/healthz").json() == {"status": "ok"}


@pytest.mark.parametrize("path", ["/filings", "/search?q=cfo"])
def test_out_of_range_ciks_are_refused_cleanly(client: TestClient, path: str) -> None:
    separator = "&" if "?" in path else "?"
    assert client.get(f"{path}{separator}cik=99999999999999999999").status_code == 422


def test_nearby_filings_are_the_companys_own_within_two_weeks(
    client: TestClient, seeded: Engine, ids: Any
) -> None:
    with session_factory(seeded).begin() as session:
        for accession_no, filed in [
            ("0000320193-26-000060", date(2026, 10, 12)),  # 14 days after the 8-K: included
            ("0000320193-26-000061", date(2026, 10, 13)),  # 15 days after: not
        ]:
            session.add(
                Filing(
                    accession_no=accession_no,
                    cik=320193,
                    form_type="8-K",
                    filed_at=filed,
                    primary_doc_url=f"https://www.sec.gov/Archives/{accession_no}.htm",
                    raw_object_key=f"filings/320193/{accession_no}/doc",
                )
            )
    detail = client.get(f"/filings/{ids.apple_8k}").json()  # filed 2026-09-28
    # Apple's, not Microsoft's (filed the day after), newest first, without the filing itself.
    assert [f["accession_no"] for f in detail["nearby"]] == ["0000320193-26-000060", ids.form4]
    assert detail["nearby"][1]["headline"] == "Tim Cook sold 50,000 AAPL shares"
    assert client.get(f"/filings/{ids.msft_8k}").json()["nearby"] == []


def test_nearby_keeps_the_nearest(
    client: TestClient, seeded: Engine, ids: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    with session_factory(seeded).begin() as session:
        for accession_no, filed in [
            ("0000320193-26-000062", date(2026, 10, 10)),  # 10 days after the Form 4
            ("0000320193-26-000063", date(2026, 9, 29)),  # 1 day before
        ]:
            session.add(
                Filing(
                    accession_no=accession_no,
                    cik=320193,
                    form_type="8-K",
                    filed_at=filed,
                    primary_doc_url=f"https://www.sec.gov/Archives/{accession_no}.htm",
                    raw_object_key=f"filings/320193/{accession_no}/doc",
                )
            )
    monkeypatch.setattr(filings, "NEARBY_LIMIT", 2)
    nearby = client.get(f"/filings/{ids.form4}").json()["nearby"]  # filed 2026-09-30
    # The two nearest (1 and 2 days away), not the one 10 days away; shown newest first.
    assert [f["accession_no"] for f in nearby] == ["0000320193-26-000063", ids.apple_8k]


# --- Amendments (ADR-0021) ---------------------------------------------------------------------

AMENDMENT = "0001214156-26-000009"  # a Form 4/A correcting Tim Cook's sale (ids.form4)


@pytest.fixture
def amended(seeded: Engine, ids: Any) -> None:
    """A Form 4/A restating the sale's first line with another price; the parser has linked it
    and marked the line it restates."""
    with session_factory(seeded).begin() as session:
        session.add(
            Filing(
                accession_no=AMENDMENT,
                cik=320193,
                form_type="4/A",
                filed_at=date(2026, 10, 2),
                primary_doc_url=f"https://www.sec.gov/Archives/{AMENDMENT}.xml",
                raw_object_key=f"filings/320193/{AMENDMENT}/form4a.xml",
                amends_filed_at=date(2026, 9, 30),
                amends_accession_no=ids.form4,
            )
        )
        session.flush()
        original = session.get_one(Form4Filing, ids.form4)
        session.add(
            Form4Filing(
                accession_no=AMENDMENT,
                period_of_report=original.period_of_report,
                issuer_cik=original.issuer_cik,
                issuer_name=original.issuer_name,
                issuer_ticker=original.issuer_ticker,
                reporting_owners=original.reporting_owners,
                reporting_owner_ciks=original.reporting_owner_ciks,
                reporting_owner_relationships=original.reporting_owner_relationships,
                transaction_codes=["S"],
                is_10b5_1=True,
            )
        )
        session.flush()
        session.add(
            Form4Transaction(
                accession_no=AMENDMENT,
                line=1,
                is_derivative=False,
                security_title="Common Stock",
                transaction_date=date(2026, 9, 29),
                code="S",
                shares=30_000,
                price_per_share=255.5,
                acquired_disposed="D",
                shares_owned_after=3_250_000,
                direct_or_indirect="D",
            )
        )
        session.execute(
            sa.update(Form4Transaction)
            .where(Form4Transaction.accession_no == ids.form4, Form4Transaction.line == 1)
            .values(superseded_by=AMENDMENT)
        )


@pytest.mark.usefixtures("amended")
def test_an_amendment_and_its_original_point_at_each_other(client: TestClient, ids: Any) -> None:
    amendment = client.get(f"/filings/{AMENDMENT}").json()
    assert (amendment["form_type"], amendment["amends_filed_at"]) == ("4/A", "2026-09-30")
    assert amendment["amends_accession_no"] == ids.form4
    assert amendment["amends"]["accession_no"] == ids.form4
    assert amendment["amends"]["headline"] == "Tim Cook sold 50,000 AAPL shares"
    assert amendment["amended_by"] == []

    original = client.get(f"/filings/{ids.form4}").json()
    assert (original["amends"], original["amends_accession_no"]) == (None, None)
    assert [a["accession_no"] for a in original["amended_by"]] == [AMENDMENT]
    lines = original["form4"]["transactions"]
    assert [line["superseded_by"] for line in lines] == [AMENDMENT, None]


@pytest.mark.usefixtures("amended")
def test_a_form_filter_includes_its_amendments(client: TestClient, ids: Any) -> None:
    page = client.get("/filings", params={"form_type": "4"}).json()
    assert accessions(page) == [AMENDMENT, ids.form4]
    assert page["items"][0]["amends_accession_no"] == ids.form4  # in lists too
    assert accessions(client.get("/filings", params={"form_type": "4/A"}).json()) == [AMENDMENT]
    assert accessions(client.get("/filings", params={"form_type": "8-K"}).json()) == [
        ids.msft_8k,
        ids.apple_8k,
    ]


def test_scores_are_worded_when_read(
    client: TestClient, ids: Any, add_score: Callable[..., None]
) -> None:
    # Saved with older words: the API words the numbers now (filings_common.unusual).
    add_score(ids.apple_8k, 1.0, token="8-K 5.02", per_year=1 / 54_437_609)
    score = client.get(f"/filings/{ids.apple_8k}").json()["timeline_score"]
    assert score == {
        "unusual": True,
        "percentile": 1.0,
        "compared_with": 127,
        "event": "8-K 5.02",
        "expected_per_year": pytest.approx(1 / 54_437_609),
        "reason": "An 8-K, item 5.02 (Departure of Directors or Certain Officers; Election of "
        "Directors; Appointment of Certain Officers; Compensatory Arrangements of Certain "
        "Officers): at that moment the model expected less than one a century, more unusual "
        "than any of the company's 127 filings before.",
        "follows": score["follows"],  # test_an_unusual_filing_says_what_tends_to_follow
    }
    items = client.get("/filings").json()["items"]
    listed = {f["accession_no"]: f["timeline_score"] for f in items}
    assert listed[ids.apple_8k] == score
    assert listed[ids.msft_8k] is None  # not scored


def test_an_unusual_filing_says_what_tends_to_follow(
    client: TestClient, ids: Any, add_score: Callable[..., None]
) -> None:
    add_score(ids.apple_8k, 1.0, token="8-K 5.04")
    add_score(ids.msft_8k, 0.5, token="8-K 5.04")  # not unusual: nothing to explain
    add_score(ids.form4, 1.0, token="4 gift")
    scores = {
        f["accession_no"]: f["timeline_score"] for f in client.get("/filings").json()["items"]
    }
    found = scores[ids.apple_8k]["follows"]
    assert found["filings"].startswith("8-Ks reporting item 5.04 (")
    assert (found["since"], found["until"], found["horizon_days"]) == (
        "2006-01-01",
        "2024-01-01",
        90,
    )
    deal = found["kinds"][0]
    assert deal["filing"] == "an 8-K on a completed acquisition or sale (item 2.01)"
    assert (deal["direction"], deal["share_text"], deal["usual_text"]) == ("more", "24%", "5%")
    assert deal["share"] > deal["usual"]
    assert scores[ids.msft_8k]["follows"] is None
    assert scores[ids.form4]["follows"]["kinds"] == []  # counted, and nothing stood out


def test_what_follows_goes_by_a_decisive_item(
    client: TestClient, ids: Any, add_score: Callable[..., None], seeded: Engine
) -> None:
    """An 8-K on a completed acquisition by the company that was bought, not its buyer."""
    with seeded.begin() as connection:
        connection.execute(
            sa.update(Form8KFiling)
            .where(Form8KFiling.accession_no == ids.apple_8k)
            .values(items=["2.01", "5.01", "9.01"])
        )
    add_score(ids.apple_8k, 1.0, token="8-K 2.01")
    found = client.get(f"/filings/{ids.apple_8k}").json()["timeline_score"]
    assert found["event"] == "8-K 2.01"
    assert found["follows"]["filings"].startswith("8-Ks reporting item 5.01 (")


def test_filings_often_followed_by_another(
    client: TestClient, ids: Any, add_score: Callable[..., None]
) -> None:
    add_score(ids.apple_8k, 1.0, token="8-K 5.04")
    add_score(ids.msft_8k, 0.5, token="8-K 5.04")  # not unusual
    add_score(ids.form4, 1.0, token="4 gift")  # unusual, and nothing in particular follows
    listed = client.get("/filings", params={"followed": True}).json()
    assert accessions(listed) == [ids.apple_8k]
    assert listed["items"][0]["timeline_score"]["follows"]["marked"] is True
    form4 = client.get(f"/filings/{ids.form4}").json()["timeline_score"]
    assert form4["follows"]["marked"] is False
    # Together with the other filters.
    assert (
        accessions(client.get("/filings", params={"followed": True, "form_type": "4"}).json()) == []
    )


@pytest.mark.parametrize("items", [[], ["9.01"], ["5.01"], ["3.01", "1.03"], ["2.01", "3.01"]])
def test_the_followed_filter_keeps_what_the_scores_mark(
    client: TestClient,
    ids: Any,
    add_score: Callable[..., None],
    seeded: Engine,
    items: list[str],
) -> None:
    """The filter is SQL and the mark Python: the same for every event, whatever else is
    reported."""
    add_score(ids.apple_8k, 1.0)
    for event in ["8-K", "8-K/A", "8-K 1.03", "8-K 2.01", "8-K 7.01", "8-K 5.04", "4 buy", "4 tax"]:
        with seeded.begin() as connection:
            connection.execute(
                sa.update(Form8KFiling)
                .where(Form8KFiling.accession_no == ids.apple_8k)
                .values(items=items)
            )
            connection.execute(sa.update(TimelineScore).values(token=event))
        found = client.get(f"/filings/{ids.apple_8k}").json()["timeline_score"]["follows"]
        listed = accessions(client.get("/filings", params={"followed": True}).json())
        assert listed == ([ids.apple_8k] if found and found["marked"] else []), event


def test_a_score_without_a_percentile_isnt_shown(
    client: TestClient, ids: Any, add_score: Callable[..., None]
) -> None:
    # Too few earlier filings: the surprise alone, against a nearly empty history, means nothing.
    add_score(ids.apple_8k, None, per_year=1e-9, compared=3)
    assert client.get(f"/filings/{ids.apple_8k}").json()["timeline_score"] is None
    assert accessions(client.get("/filings", params={"unusual": True}).json()) == []


def test_unusual_filings_by_each_forms_threshold(
    client: TestClient, ids: Any, add_score: Callable[..., None]
) -> None:
    add_score(ids.form4, 0.97, token="4 sell")  # a Form 4 from the 95th percentile
    add_score(ids.msft_8k, 0.97)  # an 8-K only from the 99th
    add_score(ids.apple_8k, 0.99)
    assert accessions(client.get("/filings", params={"unusual": True}).json()) == [
        ids.form4,
        ids.apple_8k,
    ]
    assert accessions(
        client.get("/filings", params={"unusual": True, "form_type": "8-K"}).json()
    ) == [ids.apple_8k]
    assert client.get(f"/filings/{ids.msft_8k}").json()["timeline_score"]["unusual"] is False
    # Every list of filings carries the score: a company's, too.
    recent = client.get("/companies/AAPL").json()["recent_filings"]
    assert [f["timeline_score"]["unusual"] for f in recent] == [True, True]
