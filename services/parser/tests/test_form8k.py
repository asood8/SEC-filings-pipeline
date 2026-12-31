"""8-K parser tests against real EDGAR documents in tests/fixtures/form8k/ (named by accession
number). Expected item lists are SEC's own, from each filing's entry in the submissions API."""

import json
from pathlib import Path

import pytest

from filings_common.parsed import ITEM_TITLES, Form8K
from filings_parser.documents import RawExhibit
from filings_parser.form8k import (
    MAX_EXHIBIT_TEXT,
    Form8KParseError,
    html_to_lines,
    parse,
    parse_form8k,
)

FIXTURES = Path(__file__).parents[3] / "tests" / "fixtures" / "form8k"

SEC_ITEMS = {
    "0000002488-26-000182": ["3.02"],
    "0000007084-26-000054": ["2.02", "9.01"],  # each title flush against its number
    "0000063908-26-000076": ["7.01", "9.01"],
    "0000320187-26-000143": ["5.02", "5.07", "9.01"],
    "0000320187-26-000184": ["2.02", "2.05", "9.01"],
    "0000731766-26-000205": ["7.01"],
    "0000796343-26-000144": ["5.02", "7.01", "9.01"],
    "0000796343-26-000147": ["2.02", "9.01"],
    "0001018724-26-000036": ["5.02"],
    "0001104659-26-107526": ["8.01", "9.01"],
    "0001108524-26-000210": ["7.01", "9.01"],
    "0001213900-26-115944": ["1.01", "2.03", "9.01"],  # "Item" and its number on two lines
    "0001628280-26-063820": ["1.01", "1.02", "2.03", "9.01"],
    "0001628280-26-064366": ["2.02", "9.01"],
}
# EX-99 exhibits of some fixtures, under form8k/exhibits/<accession number>/.
EXHIBITS = FIXTURES / "exhibits"


def fixture(accession_no: str) -> Form8K:
    return parse_form8k((FIXTURES / f"{accession_no}.htm").read_bytes())


def test_every_fixture_is_covered() -> None:
    assert sorted(p.stem for p in FIXTURES.glob("*.htm")) == sorted(SEC_ITEMS)


@pytest.mark.parametrize("accession_no", sorted(SEC_ITEMS))
def test_items_match_secs_item_list(accession_no: str) -> None:
    form = fixture(accession_no)
    assert [item.number for item in form.items] == SEC_ITEMS[accession_no]
    for item in form.items:
        assert item.title == ITEM_TITLES[item.number]
        assert item.text, f"Item {item.number} has no text"
        assert not any(line.upper().startswith("SIGNATURE") for line in item.text.splitlines())


def test_earnings_release_item() -> None:
    [results, exhibits] = fixture("0000796343-26-000147").items
    assert results.text.startswith("On September 10, 2026, Adobe Inc.")
    assert "attached hereto as Exhibit 99.1" in results.text
    assert "Adobe Reports Record Q3 Results" in exhibits.text


def test_a_title_flush_against_the_item_number() -> None:
    [results, _] = fixture("0000007084-26-000054").items
    assert results.title == "Results of Operations and Financial Condition"
    assert results.text.startswith("On November 3, 2026, Archer-Daniels-Midland Company (ADM)")


def test_a_heading_split_after_the_word_item() -> None:
    # Carrier's filing agent breaks the source line inside the heading ("<b>Item\n1.01 ...</b>").
    items = {i.number: i for i in fixture("0001213900-26-115944").items}
    assert items["1.01"].text.startswith("On November 4, 2026, Carrier Global Corporation")
    assert items["2.03"].text.startswith("The information set forth in Item 1.01")


def test_a_lone_item_word_before_other_text_stays_as_it_is() -> None:
    html = b"<p>Item</p><p>Item 8.01 Other Events.</p><p>Text.</p><p>Item</p><p>4 of the plan</p>"
    [other] = parse_form8k(html).items
    assert other.number == "8.01"
    assert other.text == "Text.\nItem\n4 of the plan"


def test_references_inside_sentences_do_not_split_items() -> None:
    items = {i.number: i for i in fixture("0001628280-26-063820").items}
    assert items["2.03"].text == (
        "The information set forth in Item 1.01 above is incorporated herein by reference."
    )
    assert "$20.0 billion senior unsecured" in items["1.01"].text


@pytest.mark.parametrize(
    ("accession_no", "phrase"),
    [
        ("0001018724-26-000036", "elected Kevin R. Mandia as a director"),
        ("0001104659-26-107526", "pursuant to an Underwriting Agreement dated September 9, 2026"),
    ],
)
def test_table_of_contents_is_skipped(accession_no: str, phrase: str) -> None:
    # These filings open with a table of contents (headings, page numbers, "Signatures").
    assert phrase in "\n".join(item.text for item in fixture(accession_no).items)


def test_vote_results_table_rows_stay_on_one_line() -> None:
    votes = next(i for i in fixture("0000320187-26-000143").items if i.number == "5.07")
    assert "For Against Abstain Broker Non-Votes" in votes.text


def test_payload_is_json_ready() -> None:
    payload = parse((FIXTURES / "0000002488-26-000182.htm").read_bytes())
    assert json.loads(json.dumps(payload)) == payload
    assert payload["items"][0]["number"] == "3.02"


def test_html_to_lines_skips_hidden_content_and_breaks_on_blocks() -> None:
    html = (
        "<html><head><title>x</title><style>p{}</style></head><body>"
        '<div style="display: none"><ix:header>hidden facts</ix:header></div>'
        "<div>Item&#160;2.02 Results<br>of Operations</div>"
        "<table><tr><td>For</td><td>1,000</td></tr></table>"
        "<script>ignored()</script><p>  spaced   out </p></body></html>"
    )
    assert html_to_lines(html) == ["Item 2.02 Results", "of Operations", "For 1,000", "spaced out"]


@pytest.mark.parametrize(
    "hidden",
    [
        '<div style="display:none"><span>secret</div>',  # an element left open
        '<div style="display:none"><p>secret</div>',
        '<div style="display:none">secret</b></span></p> more</div>',  # end tags too many
        '<div style="display:none"><table><tr><td>secret</div> more</table></div>',
        '<div style="display:none"><div>secret</div> more</div>',
        '<p style="display:none">secret',  # ended by the next block
        '<table><tr><td><span style="display:none">secret</td></tr></table>',
    ],
)
def test_untidy_hidden_blocks_hide_what_they_hold_and_no_more(hidden: str) -> None:
    html = f"<body><div>before</div>{hidden}<div>after</div></body>"
    assert html_to_lines(html) == ["before", "after"]


def test_overlapping_tags_hide_nothing() -> None:
    html = "<div>one <b>two <i>three</b> four</i></div></div><p>five<p>six</p></p>"
    assert html_to_lines(html) == ["one two three four", "five", "six"]


def test_rejects_documents_without_items() -> None:
    with pytest.raises(Form8KParseError, match=r"no 'Item N\.NN' sections"):
        parse_form8k(b"<html><body><p>Nothing to see.</p></body></html>")


def test_exhibit_text_is_added_without_sec_packaging() -> None:
    accession_no = "0001628280-26-064366"  # Tesla Q3 production and deliveries
    release = EXHIBITS / accession_no / "exhibit991111111.htm"
    exhibit = RawExhibit("EX-99.1", release.name, "EX-99.1", release.read_bytes())
    payload = parse((FIXTURES / f"{accession_no}.htm").read_bytes(), [exhibit])
    [parsed] = payload["exhibits"]
    assert parsed["type"] == "EX-99.1"
    assert parsed["text"].startswith(
        "Exhibit 99.1\nTesla Third Quarter 2026 Production, Deliveries & Deployments"
    )
    assert "delivered over 486,000 vehicles" in parsed["text"]


def test_exhibit_text_is_capped() -> None:
    huge = RawExhibit("EX-99.1", "big.txt", None, b"word " * 100_000)
    payload = parse((FIXTURES / "0000002488-26-000182.htm").read_bytes(), [huge])
    assert len(payload["exhibits"][0]["text"]) == MAX_EXHIBIT_TEXT
