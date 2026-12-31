import logging
from collections import Counter
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import httpx2
import pytest
import sqlalchemy as sa
from opentelemetry import trace
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from sqlalchemy.engine import Engine

from filings_common.config import EdgarSettings
from filings_common.db import Company, Filing, FilingExhibit, OutboxEvent, session_factory
from filings_common.edgar import EdgarClient
from filings_common.events import FilingDiscovered, Topic
from filings_common.storage import LocalObjectStore
from filings_discovery.companies import parse_company_tickers_exchange, sync_companies
from filings_discovery.config import DiscoverySettings
from filings_discovery.job import backfill_exhibits, discover

# Type of the make_submissions fixture (conftest.py).
SubmissionsFactory = Callable[..., dict[str, Any]]

pytestmark = pytest.mark.integration

APPLE, MICROSOFT = 320193, 789019
ARCHIVE = "https://www.sec.gov/Archives/edgar/data"


class NoLimit:
    def acquire(self) -> float:
        return 0.0


class FakeSec:
    """Serves canned EDGAR responses and counts requests per URL."""

    def __init__(self, routes: dict[str, httpx2.Response]) -> None:
        self.routes = routes
        self.hits: Counter[str] = Counter()

    def client(self) -> EdgarClient:
        def handler(request: httpx2.Request) -> httpx2.Response:
            url = str(request.url)
            self.hits[url] += 1
            return self.routes.get(url, httpx2.Response(404))

        settings = EdgarSettings(_env_file=None, contact_email="ops@example.com", max_attempts=1)
        return EdgarClient(settings, NoLimit(), transport=httpx2.MockTransport(handler))


@pytest.fixture
def fake_sec(make_submissions: SubmissionsFactory) -> FakeSec:
    apple = make_submissions(
        ("0000320193-26-000101", "8-K", "2026-09-30", "aapl-20260930.htm"),
        ("0001140361-26-000202", "4", "2026-09-29", "xslF345X05/form4.xml"),
        ("0000320193-26-000099", "10-Q", "2026-09-28", "aapl-10q.htm"),  # form not collected
        ("0000320193-26-000050", "8-K", "2026-07-01", "old-8k.htm"),  # before the lookback
    )
    return FakeSec(
        {
            "https://data.sec.gov/submissions/CIK0000320193.json": httpx2.Response(200, json=apple),
            # Microsoft's submissions request fails: it must not stop Apple's discovery.
            f"{ARCHIVE}/320193/000032019326000101/aapl-20260930.htm": httpx2.Response(
                200, content=b"<html>8-K</html>", headers={"Content-Type": "text/html"}
            ),
            f"{ARCHIVE}/320193/000114036126000202/form4.xml": httpx2.Response(
                200, content=b"<ownershipDocument/>", headers={"Content-Type": "text/xml"}
            ),
            # The 8-K's document list (same layout as EDGAR's index-headers pages) and its
            # press release. The contract (EX-10.1) must not be downloaded.
            f"{ARCHIVE}/320193/000032019326000101/0000320193-26-000101-index-headers.html": (
                httpx2.Response(200, text=index_headers_page())
            ),
            f"{ARCHIVE}/320193/000032019326000101/pressrelease.htm": httpx2.Response(
                200, content=b"<p>Results</p>", headers={"Content-Type": "text/html"}
            ),
        }
    )


def index_headers_page() -> str:
    documents = [
        ("8-K", 1, "aapl-20260930.htm", "8-K"),
        ("EX-99.1", 2, "pressrelease.htm", "PRESS RELEASE"),
        ("EX-10.1", 3, "agreement.htm", "CREDIT AGREEMENT"),
    ]
    blocks = "".join(
        f"&lt;DOCUMENT&gt;\n&lt;TYPE&gt;{t}\n&lt;SEQUENCE&gt;{n}\n&lt;FILENAME&gt;{f}\n"
        f'&lt;DESCRIPTION&gt;{d}\n&lt;TEXT&gt;\n<a href="{f}">{f}</a><br>\n&lt;/DOCUMENT&gt;\n'
        for t, n, f, d in documents
    )
    return f"<HTML><BODY><!--\n<SEC-HEADER>hdr\n--><PRE>{blocks}</PRE></BODY></HTML>"


def run(
    engine: Engine,
    sec: FakeSec,
    store: LocalObjectStore,
    exhibit_form_types: set[str] | None = None,
) -> Any:
    with sec.client() as edgar:
        return discover(
            session_factory(engine),
            edgar,
            store,
            form_types={"4", "8-K"},
            since=date(2026, 9, 1),
            exhibit_form_types={"8-K"} if exhibit_form_types is None else exhibit_form_types,
        )


def seed_companies(engine: Engine, company_tickers: dict[str, Any]) -> None:
    with session_factory(engine).begin() as session:
        records = parse_company_tickers_exchange(company_tickers)
        sync_companies(session, records, {APPLE, MICROSOFT})


def test_discovers_stores_and_announces_new_filings_exactly_once(
    clean_db: Engine, fake_sec: FakeSec, company_tickers: dict[str, Any], tmp_path: Path
) -> None:
    sessions = session_factory(clean_db)
    with sessions.begin() as session:
        records = parse_company_tickers_exchange(company_tickers)
        sync_companies(session, records, {APPLE, MICROSOFT})
    store = LocalObjectStore(tmp_path)

    first = run(clean_db, fake_sec, store)
    second = run(clean_db, fake_sec, store)

    assert (first.companies, first.new_filings, first.failed_ciks) == (2, 2, [MICROSOFT])
    assert second.new_filings == 0
    # Documents were downloaded once; the re-run skipped known filings without fetching them.
    assert all(n == 1 for url, n in fake_sec.hits.items() if url.startswith(ARCHIVE))

    with sessions() as session:
        filings = session.scalars(sa.select(Filing).order_by(Filing.filed_at)).all()
        events = session.scalars(sa.select(OutboxEvent).order_by(OutboxEvent.id)).all()

    assert [(f.accession_no, f.form_type) for f in filings] == [
        ("0001140361-26-000202", "4"),
        ("0000320193-26-000101", "8-K"),
    ]
    form4 = filings[0]
    assert form4.primary_doc_url == f"{ARCHIVE}/320193/000114036126000202/form4.xml"  # parsed
    # What people are sent to: SEC's rendered page, as the list of filings names it.
    assert form4.view_url == f"{ARCHIVE}/320193/000114036126000202/xslF345X05/form4.xml"
    assert form4.readable_url == form4.view_url
    assert filings[1].view_url == filings[1].primary_doc_url  # an 8-K is a web page already
    assert store.get(form4.raw_object_key) == b"<ownershipDocument/>"

    assert [e.topic for e in events] == [Topic.FILINGS_DISCOVERED] * 2
    announced = [FilingDiscovered.model_validate(e.payload) for e in events]
    assert [a.accession_no for a in announced] == [f.accession_no for f in filings]
    assert announced[0].raw_object_key == form4.raw_object_key
    assert all(e.key == e.payload["accession_no"] for e in events)

    with sessions() as session:
        [exhibit] = session.scalars(sa.select(FilingExhibit)).all()
    assert (exhibit.accession_no, exhibit.exhibit_type, exhibit.filename) == (
        "0000320193-26-000101",
        "EX-99.1",
        "pressrelease.htm",
    )
    assert store.get(exhibit.object_key) == b"<p>Results</p>"
    assert not any("agreement.htm" in url for url in fake_sec.hits)
    with sessions() as session:  # from the same submissions response; Microsoft's failed
        industries = {
            ticker: (industry, sic)
            for ticker, industry, sic in session.execute(
                sa.select(Company.ticker, Company.industry, Company.sic)
            )
        }
    assert (industries["AAPL"], industries["MSFT"]) == (
        ("Electronic Computers", "3571"),
        (None, None),
    )
    assert not any("000114036126000202-index" in url for url in fake_sec.hits)  # Form 4: none


def test_a_filing_that_cant_be_fetched_doesnt_hold_up_the_newer_ones(
    clean_db: Engine,
    make_submissions: SubmissionsFactory,
    company_tickers: dict[str, Any],
    tmp_path: Path,
) -> None:
    seed_companies(clean_db, company_tickers)
    names = [f"0000320193-26-{n:06d}" for n in range(101, 108)]

    def document(name: str) -> str:
        return f"{ARCHIVE}/320193/{name.replace('-', '')}/form4.xml"

    def sec(rows: list[str], available: list[str]) -> FakeSec:
        listed = make_submissions(*((n, "4", "2026-09-28", "form4.xml") for n in rows))
        xml = httpx2.Response(200, content=b"<x/>", headers={"Content-Type": "text/xml"})
        return FakeSec(
            {
                "https://data.sec.gov/submissions/CIK0000320193.json": httpx2.Response(
                    200, json=listed
                )
            }
            | {document(n): xml for n in available}
        )

    def stored() -> list[str]:
        with clean_db.connect() as conn:
            return list(conn.scalars(sa.select(Filing.accession_no).order_by(Filing.accession_no)))

    store = LocalObjectStore(tmp_path)
    result = run(clean_db, sec(names[:3], available=names[1:3]), store)
    assert stored() == names[1:3]
    assert result.new_filings == 2
    assert APPLE in result.failed_ciks  # the run still says something is wrong

    result = run(clean_db, sec(names[:3], available=names[:3]), store)  # it is there now
    assert stored() == names[:3]
    assert (result.new_filings, APPLE in result.failed_ciks) == (1, False)

    down = sec(names, available=[])  # SEC is down: a few tries, not the company's whole list
    run(clean_db, down, store)
    assert sum(down.hits[document(n)] for n in names) == 3


def test_new_filings_are_counted_by_form_type_and_a_run_without_any_reports_zero(
    clean_db: Engine,
    fake_sec: FakeSec,
    company_tickers: dict[str, Any],
    tmp_path: Path,
    measured: Any,
) -> None:
    seed_companies(clean_db, company_tickers)
    store = LocalObjectStore(tmp_path)
    run(clean_db, fake_sec, store)
    assert measured.total("filings.discovered", {"filings.form_type": "4"}) == 1
    assert measured.total("filings.discovered", {"filings.form_type": "8-K"}) == 1

    run(clean_db, fake_sec, store)  # nothing new: zeros, for the "no filings" alert to see
    assert measured.total("filings.discovered") == 2
    assert measured.attribute_sets("filings.discovered") == [
        {"filings.form_type": "4"},
        {"filings.form_type": "8-K"},
    ]


def test_backfill_fetches_exhibits_for_filings_that_have_none(
    clean_db: Engine, fake_sec: FakeSec, company_tickers: dict[str, Any], tmp_path: Path
) -> None:
    seed_companies(clean_db, company_tickers)
    store = LocalObjectStore(tmp_path)
    run(clean_db, fake_sec, store, exhibit_form_types=set())  # discovered before exhibits existed
    sessions = session_factory(clean_db)

    with fake_sec.client() as edgar:
        assert backfill_exhibits(sessions, edgar, store, form_types={"8-K"}) == (1, 1)
        assert backfill_exhibits(sessions, edgar, store, form_types={"8-K"}) == (0, 0)
    with sessions() as session:
        assert session.scalar(sa.select(sa.func.count()).select_from(FilingExhibit)) == 1


def test_a_company_with_nothing_new_logs_no_info_line(
    clean_db: Engine,
    fake_sec: FakeSec,
    company_tickers: dict[str, Any],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    seed_companies(clean_db, company_tickers)
    store = LocalObjectStore(tmp_path)
    with caplog.at_level(logging.DEBUG, logger="filings_discovery.job"):
        run(clean_db, fake_sec, store)
        caplog.clear()
        run(clean_db, fake_sec, store)  # Apple's filings are known now
    lines = [
        (r.levelno, r.getMessage()) for r in caplog.records if "candidate filings" in r.message
    ]
    assert lines == [(logging.DEBUG, f"CIK {APPLE}: 2 candidate filings, 0 new")]


def test_a_company_with_new_filings_logs_an_info_line(
    clean_db: Engine,
    fake_sec: FakeSec,
    company_tickers: dict[str, Any],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    seed_companies(clean_db, company_tickers)
    with caplog.at_level(logging.INFO, logger="filings_discovery.job"):
        run(clean_db, fake_sec, LocalObjectStore(tmp_path))
    assert f"CIK {APPLE}: 2 candidate filings, 2 new" in caplog.messages


def test_each_new_filing_gets_its_own_trace_linked_to_the_poll(
    clean_db: Engine,
    fake_sec: FakeSec,
    company_tickers: dict[str, Any],
    tmp_path: Path,
    spans: InMemorySpanExporter,
) -> None:
    seed_companies(clean_db, company_tickers)
    run(clean_db, fake_sec, LocalObjectStore(tmp_path))

    finished = spans.get_finished_spans()
    [poll] = [s for s in finished if s.name == "discovery poll"]
    apple, microsoft = (s for s in finished if s.name == "poll company")
    filings = {
        (s.attributes or {})["filings.accession_no"]: s
        for s in finished
        if s.name == "discover filing"
    }
    assert set(filings) == {"0001140361-26-000202", "0000320193-26-000101"}

    # The poll is one trace: a span per company, the failed one marked failed.
    assert poll.parent is None
    assert {apple.context.trace_id, microsoft.context.trace_id} == {poll.context.trace_id}
    assert (poll.attributes or {})["filings.new_filings"] == 2
    assert microsoft.status.status_code is StatusCode.ERROR

    # Each filing is the root of a trace of its own, linked to the company poll that found it,
    # with its SEC requests and stores inside it.
    for filing in filings.values():
        assert filing.parent is None
        assert filing.context.trace_id != poll.context.trace_id
        assert [link.context for link in filing.links] == [apple.context]
        inside = [s.name for s in finished if s.context.trace_id == filing.context.trace_id]
        assert {"GET", "object_store put", "record filing"} <= set(inside)
    assert len({f.context.trace_id for f in filings.values()}) == 2

    # Its outbox event carries that trace, from the span that recorded it.
    with session_factory(clean_db)() as session:
        events = session.scalars(sa.select(OutboxEvent)).all()
    for event in events:
        assert event.trace_context is not None
        _, trace_id, span_id, _ = event.trace_context["traceparent"].split("-")
        filing = filings[event.key]
        assert trace_id == trace.format_trace_id(filing.context.trace_id)
        [record] = [
            s
            for s in finished
            if s.name == "record filing" and trace.format_span_id(s.context.span_id) == span_id
        ]
        assert record.parent is not None
        assert record.parent.span_id == filing.context.span_id


def test_known_filings_get_their_readable_link_from_the_next_poll(
    clean_db: Engine,
    make_submissions: SubmissionsFactory,
    company_tickers: dict[str, Any],
    tmp_path: Path,
) -> None:
    seed_companies(clean_db, company_tickers)
    sessions = session_factory(clean_db)
    known = "0001140361-26-000202"
    raw = f"{ARCHIVE}/320193/000114036126000202/form4.xml"
    with sessions.begin() as session:  # discovered before the readable link was stored
        session.add(
            Filing(
                accession_no=known,
                cik=APPLE,
                form_type="4",
                filed_at=date(2026, 9, 29),
                primary_doc_url=raw,
                raw_object_key="filings/320193/0001140361-26-000202/form4.xml",
            )
        )
    with sessions() as session:
        assert session.get_one(Filing, known).readable_url == raw  # until then, the raw XML
    sec = FakeSec(
        {
            "https://data.sec.gov/submissions/CIK0000320193.json": httpx2.Response(
                200, json=make_submissions((known, "4", "2026-09-29", "xslF345X06/form4.xml"))
            ),
        }
    )
    with sec.client() as edgar:
        result = discover(
            sessions, edgar, LocalObjectStore(tmp_path), form_types={"4"}, since=date(2026, 9, 1)
        )

    assert result.new_filings == 0
    assert not any(url.startswith(ARCHIVE) for url in sec.hits)  # no document fetched again
    with sessions() as session:
        filing = session.get_one(Filing, known)
    assert filing.view_url == f"{ARCHIVE}/320193/000114036126000202/xslF345X06/form4.xml"
    assert filing.primary_doc_url == raw


def test_amendments_are_collected_and_report_dates_recorded(
    clean_db: Engine,
    make_submissions: SubmissionsFactory,
    company_tickers: dict[str, Any],
    tmp_path: Path,
) -> None:
    seed_companies(clean_db, company_tickers)
    sessions = session_factory(clean_db)
    known = "0000320193-26-000101"
    with sessions.begin() as session:  # discovered before report dates were stored
        session.add(
            Filing(
                accession_no=known,
                cik=APPLE,
                form_type="8-K",
                filed_at=date(2026, 9, 30),
                primary_doc_url=f"{ARCHIVE}/320193/000032019326000101/aapl-20260930.htm",
                raw_object_key="filings/320193/0000320193-26-000101/aapl-20260930.htm",
            )
        )
    amendment = "0001140361-26-000203"
    submissions = make_submissions(
        (known, "8-K", "2026-09-30", "aapl-20260930.htm", "2026-09-29"),
        (amendment, "4/A", "2026-10-02", "xslF345X05/form4a.xml", "2026-09-28"),
    )
    sec = FakeSec(
        {
            "https://data.sec.gov/submissions/CIK0000320193.json": httpx2.Response(
                200, json=submissions
            ),
            f"{ARCHIVE}/320193/000114036126000203/form4a.xml": httpx2.Response(
                200, content=b"<ownershipDocument/>", headers={"Content-Type": "text/xml"}
            ),
        }
    )
    settings = DiscoverySettings(_env_file=None)  # the default forms include amendments
    with sec.client() as edgar:
        result = discover(
            sessions,
            edgar,
            LocalObjectStore(tmp_path),
            form_types=settings.form_types,
            since=date(2026, 9, 1),
            exhibit_form_types=settings.exhibit_form_types,
        )

    assert result.new_filings == 1
    with sessions() as session:
        rows = session.execute(
            sa.select(Filing.accession_no, Filing.form_type, Filing.report_date).order_by(
                Filing.accession_no
            )
        ).all()
    assert [tuple(row) for row in rows] == [
        (known, "8-K", date(2026, 9, 29)),  # filled in from the poll
        (amendment, "4/A", date(2026, 9, 28)),
    ]
