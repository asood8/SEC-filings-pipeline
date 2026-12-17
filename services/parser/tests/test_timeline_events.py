"""The parser's timeline events against the timeline dataset's, on real filings (ADR-0024,
phase 3): each Form 4 fixture that is also in SEC's insider data sets
(tests/fixtures/form4/insider-data-sets: those filings' rows, from the 2025-2026 quarters) must
give the event the dataset was built with: the same token and the same details."""

import re
import zipfile
from pathlib import Path

import pytest

from filings_parser.form4 import parse_form4, timeline_event
from filings_timeline import events
from filings_timeline.insiders import InsiderFiling, read_quarter
from filings_timeline.marks import Late
from filings_timeline.vocab import form4_token

FIXTURES = Path(__file__).parents[3] / "tests" / "fixtures" / "form4"
DATA_SETS = FIXTURES / "insider-data-sets"


def _dataset_filings(tmp_path: Path) -> dict[str, InsiderFiling]:
    archive = tmp_path / "2026q0_form345.zip"
    with zipfile.ZipFile(archive, "w") as z:
        for table in DATA_SETS.glob("*.tsv"):
            z.write(table, table.name)
    return {f"{f.accession:018d}": f for f in read_quarter(archive)}


def _accession(digits: str) -> str:
    return f"{digits[:10]}-{digits[10:12]}-{digits[12:]}"


def test_every_fixture_in_the_data_sets_gives_the_datasets_event(tmp_path: Path) -> None:
    dataset = {_accession(k): v for k, v in _dataset_filings(tmp_path).items()}
    assert len(dataset) == 31
    compared = []
    for path in sorted(FIXTURES.glob("**/*.xml")):
        expected = dataset.get(path.stem)
        if expected is None:
            continue
        form = parse_form4(path.read_bytes())
        mine = timeline_event(form, expected.filed)
        token = form4_token(expected.marks.trade) if expected.form == "4" else expected.form
        assert (path.stem, mine.token, mine.marks) == (path.stem, token, expected.marks)
        assert form.issuer.cik == expected.issuer_cik
        compared.append(path.stem)
    assert len(compared) == 31


@pytest.mark.parametrize(
    ("form", "items", "tokens"),
    [
        ("8-K", "2.02,9.01", ["8-K 2.02"]),
        ("8-K", "9.01", ["8-K"]),
        ("4", "", []),
        ("4/A", "", []),
        ("3", "", ["3"]),
        ("10-K", "", ["10-K"]),
        ("424B2", "", []),
    ],
)
def test_the_parser_leaves_listed_forms_to_discovery(
    form: str, items: str, tokens: list[str]
) -> None:
    assert events.listed_tokens(form, items) == tokens


def test_secs_late_flag_marks_a_filing_late() -> None:
    # A filing on time by its dates, with SEC's timeliness flag set to "L" on one line (none of
    # the real fixtures sets it).
    raw = (FIXTURES / "0000950103-26-014647.xml").read_text()
    flagged, count = re.subn(
        r"<transactionTimeliness>\s*(<value>\s*</value>)?\s*</transactionTimeliness>",
        "<transactionTimeliness><value>L</value></transactionTimeliness>",
        raw,
        count=1,
    )
    assert count == 1
    on_time = parse_form4(raw.encode())
    late = parse_form4(flagged.encode())
    assert [t.timeliness for t in late.transactions][:1] == ["L"]
    filed = max(t.transaction_date for t in on_time.transactions if t.transaction_date)
    assert timeline_event(on_time, filed).marks.late is Late.ON_TIME
    assert timeline_event(late, filed).marks.late is Late.LATE
