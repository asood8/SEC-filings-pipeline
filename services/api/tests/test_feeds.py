import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.engine import Engine

from filings_api import atom
from filings_common.db import Filing, Summary, session_factory

ClientFactory = Callable[..., TestClient]

pytestmark = pytest.mark.integration

NS = {"a": atom.ATOM_NS}


def parse(response: Any) -> ET.Element:
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/atom+xml; charset=utf-8"
    return ET.fromstring(response.content)


def titles(feed: ET.Element) -> list[str]:
    return [
        entry.findtext("a:title", namespaces=NS) or "" for entry in feed.iterfind("a:entry", NS)
    ]


def test_summarized_filings_newest_first(client: TestClient, seeded: Engine, ids: Any) -> None:
    with session_factory(seeded).begin() as session:  # discovered, not summarized yet: left out
        session.add(
            Filing(
                accession_no="0000320193-26-000099",
                cik=320193,
                form_type="8-K",
                filed_at=date(2026, 10, 1),
                primary_doc_url="https://www.sec.gov/Archives/0000320193-26-000099.htm",
                raw_object_key="filings/320193/0000320193-26-000099/doc",
            )
        )
    feed = parse(client.get("/feeds/filings.atom"))
    assert feed.findtext("a:title", namespaces=NS) == "Filingwire"
    assert titles(feed) == [
        "AAPL Form 4: Tim Cook sold 50,000 AAPL shares",
        "MSFT 8-K: Microsoft reports record quarterly revenue",
        "AAPL 8-K: Apple names Kevan Parekh chief financial officer",
    ]
    entry = feed.findall("a:entry", NS)[1]
    url = f"https://www.sec.gov/Archives/{ids.msft_8k}.htm"
    assert entry.findtext("a:id", namespaces=NS) == url
    assert entry.find("a:link", NS).get("href") == url  # type: ignore[union-attr]
    assert entry.findtext("a:author/a:name", namespaces=NS) == "Microsoft Corp"
    assert entry.find("a:category", NS).get("term") == "8-K"  # type: ignore[union-attr]
    assert entry.findtext("a:published", namespaces=NS) == "2026-09-29T00:00:00-04:00"
    content = entry.find("a:content", NS)
    assert content is not None
    assert content.get("type") == "html"
    assert content.text == (
        "<p>Microsoft reported record revenue and raised guidance.</p>"
        "<ul><li>Microsoft reported record revenue and raised guidance.</li></ul>"
        f'<p><a href="{url}">The filing on sec.gov</a></p>'
        "<p><small>Automated summary; may contain errors and is not investment advice.</small></p>"
    )


@pytest.mark.parametrize(
    ("params", "title", "count"),
    [
        ({"cik": 320193}, "Filingwire: AAPL", 2),
        ({"form_type": "8-K"}, "Filingwire: 8-Ks", 2),
        ({"form_type": "4"}, "Filingwire: Form 4s", 1),
        ({"cik": 320193, "form_type": "8-K"}, "Filingwire: AAPL, 8-Ks", 1),
    ],
)
def test_filters(
    client: TestClient, ids: Any, params: dict[str, Any], title: str, count: int
) -> None:
    feed = parse(client.get("/feeds/filings.atom", params=params))
    assert feed.findtext("a:title", namespaces=NS) == title
    assert len(titles(feed)) == count


def test_one_8k_item(client: TestClient, ids: Any) -> None:
    feed = parse(client.get("/feeds/filings.atom", params={"item": "5.02"}))
    assert feed.findtext("a:title", namespaces=NS) == "Filingwire: 8-K item 5.02"
    assert titles(feed) == ["AAPL 8-K: Apple names Kevan Parekh chief financial officer"]


def test_feed_ids_dont_change_with_new_filters(client: TestClient, ids: Any) -> None:
    # Readers know feeds by id: the ids of feeds without an item stay what they were.
    feed_id = parse(client.get("/feeds/filings.atom", params={"cik": 320193})).findtext(
        "a:id", namespaces=NS
    )
    old = uuid.uuid5(uuid.NAMESPACE_URL, "sec-filings:filings?cik=320193&form_type=")
    assert feed_id == f"urn:uuid:{old}"


def test_unknown_company_or_form(client: TestClient, ids: Any) -> None:
    assert client.get("/feeds/filings.atom", params={"cik": 42}).status_code == 404
    assert client.get("/feeds/filings.atom", params={"form_type": "10-K"}).status_code == 422


def test_the_newest_summary_is_used_and_escaped(
    client: TestClient, seeded: Engine, ids: Any
) -> None:
    with session_factory(seeded).begin() as session:
        session.add(
            Summary(
                accession_no=ids.apple_8k,
                provider="ollama",
                model="llama3.2:3b",
                prompt_version=2,
                summary={
                    "headline": "Apple <b>names</b> a CFO\x07",
                    "summary": "First & foremost.\n\nSecond <script>x</script>.",
                    "key_points": [],
                },
                created_at=datetime(2027, 1, 4, 12, tzinfo=UTC),  # after the seeded ones
            )
        )
    feed = parse(client.get("/feeds/filings.atom", params={"cik": 320193, "form_type": "8-K"}))
    [entry] = feed.findall("a:entry", NS)
    assert entry.findtext("a:title", namespaces=NS) == "AAPL 8-K: Apple <b>names</b> a CFO"
    assert entry.findtext("a:updated", namespaces=NS) == "2027-01-04T12:00:00+00:00"
    content = entry.findtext("a:content", namespaces=NS) or ""
    # Unescaped once by the XML parser, it is HTML with the model's markup as plain text.
    assert content.startswith(
        "<p>First &amp; foremost.</p><p>Second &lt;script&gt;x&lt;/script&gt;.</p><p><a "
    )


def test_the_feed_id_doesnt_depend_on_the_host(client: TestClient, ids: Any) -> None:
    def feed_id(host: str) -> str | None:
        response = client.get("/feeds/filings.atom", headers={"Host": host})
        return parse(response).findtext("a:id", namespaces=NS)

    assert feed_id("api.example.com") == feed_id("localhost")
    assert (feed_id("localhost") or "").startswith("urn:uuid:")


def test_the_feeds_own_link_is_the_address_readers_use(
    make_client: ClientFactory, ids: Any
) -> None:
    behind_proxy = {"X-Forwarded-Proto": "https"}
    trusting = make_client(trust_proxy_headers=True)
    url = "http://api.example.com/feeds/filings.atom"
    assert (
        'href="https://api.example.com/feeds/filings.atom"'
        in trusting.get(url, headers=behind_proxy).text
    )
    assert (
        'href="http://api.example.com/feeds/filings.atom"'
        in make_client().get(url, headers=behind_proxy).text
    )


def test_characters_xml_cant_hold_are_dropped() -> None:
    moment = datetime(2026, 10, 22, tzinfo=UTC)
    entry = atom.Entry(
        id="https://example.com/1",
        title="null\x00 and surrogate\ud800 and bell\x07, tab\tkept",
        published=moment,
        updated=moment,
        link="https://example.com/1",
        author="Example",
        category="8-K",
        html="<p>ok</p>",
    )
    body = atom.feed([entry], id="urn:uuid:x", title="T", self_url="https://x/", updated=moment)
    [parsed] = ET.fromstring(body).findall("a:entry", NS)
    assert parsed.findtext("a:title", namespaces=NS) == "null and surrogate and bell, tab\tkept"


def test_unchanged_feeds_answer_not_modified(client: TestClient, seeded: Engine, ids: Any) -> None:
    first = client.get("/feeds/filings.atom")
    etag = first.headers["ETag"]
    again = client.get("/feeds/filings.atom", headers={"If-None-Match": etag})
    assert (again.status_code, again.content, again.headers["ETag"]) == (304, b"", etag)
    for other in ['"something-else"', ""]:
        assert (
            client.get("/feeds/filings.atom", headers={"If-None-Match": other}).status_code == 200
        )
    # Weak validators and lists match too (RFC 9110's weak comparison for If-None-Match).
    listed = client.get("/feeds/filings.atom", headers={"If-None-Match": f'"x", W/{etag}'})
    assert listed.status_code == 304
    assert client.get("/feeds/filings.atom", params={"cik": 320193}).headers["ETag"] != etag

    with session_factory(seeded).begin() as session:  # a new summary is a new version
        session.add(
            Summary(
                accession_no=ids.apple_8k,
                provider="ollama",
                model="llama3.2:3b",
                prompt_version=2,
                summary={"headline": "Apple names a CFO", "summary": "New.", "key_points": []},
                created_at=datetime(2027, 1, 4, tzinfo=UTC),
            )
        )
    changed = client.get("/feeds/filings.atom", headers={"If-None-Match": etag})
    assert changed.status_code == 200
    assert changed.headers["ETag"] != etag


def test_a_forms_feed_includes_its_amendments(client: TestClient, seeded: Engine) -> None:
    amendment = "0001214156-26-000009"
    with session_factory(seeded).begin() as session:
        session.add(
            Filing(
                accession_no=amendment,
                cik=320193,
                form_type="4/A",
                filed_at=date(2026, 10, 2),
                primary_doc_url=f"https://www.sec.gov/Archives/{amendment}.xml",
                raw_object_key=f"filings/320193/{amendment}/form4a.xml",
            )
        )
        session.flush()
        session.add(
            Summary(
                accession_no=amendment,
                provider="template",
                model="form4-template",
                prompt_version=2,
                summary={
                    "headline": "Amended: Timothy D Cook sold 30,000 AAPL shares",
                    "summary": "This amends the Form 4 filed on Sep 30, 2026.",
                    "key_points": [],
                },
            )
        )
    feed = parse(client.get("/feeds/filings.atom", params={"form_type": "4"}))
    assert titles(feed)[0] == "AAPL Form 4/A: Amended: Timothy D Cook sold 30,000 AAPL shares"
    assert len(titles(feed)) == 2  # and the Form 4 it amends


def test_a_form_4_links_its_readable_page_and_keeps_its_id(
    client: TestClient, seeded: Engine, ids: Any
) -> None:
    raw = f"https://www.sec.gov/Archives/{ids.form4}.htm"
    view = f"https://www.sec.gov/Archives/xslF345X06/{ids.form4}.xml"
    with session_factory(seeded).begin() as session:
        session.get_one(Filing, ids.form4).view_url = view
    [entry] = [
        e
        for e in parse(client.get("/feeds/filings.atom")).findall("a:entry", NS)
        if e.findtext("a:id", namespaces=NS) == raw  # the id it always had
    ]
    assert entry.find("a:link", NS).get("href") == view  # type: ignore[union-attr]
    assert client.get(f"/filings/{ids.form4}").json()["sec_url"] == view


def test_unusual_filings_only(client: TestClient, ids: Any, add_score: Callable[..., None]) -> None:
    add_score(ids.form4, 0.97, token="4 sell", per_year=2.0, compared=40)
    add_score(ids.msft_8k, 0.97)  # not unusual for an 8-K
    feed = parse(client.get("/feeds/filings.atom", params={"unusual": True}))
    assert feed.findtext("a:title", namespaces=NS) == "Filingwire: unusual only"
    assert titles(feed) == ["AAPL Form 4: Tim Cook sold 50,000 AAPL shares"]
    content = feed.find("a:entry/a:content", NS)
    assert content is not None
    assert content.text is not None
    assert (
        "<p><strong>Unusual for the company.</strong> A Form 4 sale: at that moment the model "
        "expected about 2.0 a year, more unusual than 97% of the company&#x27;s 40 filings "
        "before.</p>"
    ) in content.text
    # Its own feed id; the feeds without the option keep theirs.
    feed_id = feed.findtext("a:id", namespaces=NS)
    plain = uuid.uuid5(uuid.NAMESPACE_URL, "sec-filings:filings?cik=&form_type=")
    unusual = uuid.uuid5(uuid.NAMESPACE_URL, "sec-filings:filings?cik=&form_type=&unusual=true")
    assert feed_id == f"urn:uuid:{unusual}"
    everything = parse(client.get("/feeds/filings.atom"))
    assert everything.findtext("a:id", namespaces=NS) == f"urn:uuid:{plain}"
    # The full feed says why too, for the unusual filing only.
    entries = everything.iterfind("a:entry", NS)
    contents = [e.findtext("a:content", namespaces=NS) or "" for e in entries]
    assert ["Unusual for the company" in c for c in contents] == [True, False, False]


def test_only_filings_often_followed_by_another(
    client: TestClient, ids: Any, add_score: Callable[..., None]
) -> None:
    add_score(ids.form4, 0.97, token="4 gift")  # unusual, and nothing in particular follows
    add_score(ids.apple_8k, 1.0, token="8-K 5.04")
    params = {"unusual": True, "followed": True}
    feed = parse(client.get("/feeds/filings.atom", params=params))
    assert (
        feed.findtext("a:title", namespaces=NS)
        == "Filingwire: unusual and often followed by another filing"
    )
    assert len(titles(feed)) == 1
    view = "sec-filings:filings?cik=&form_type=&unusual=true&followed=true"
    assert (
        feed.findtext("a:id", namespaces=NS) == f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, view)}"
    )
