import zipfile
from datetime import date
from pathlib import Path

import pytest

from filings_timeline import marks as m
from filings_timeline.insiders import InsiderFiling, accession_number, read_quarter
from filings_timeline.sources import RawFiles

AMERICAN_TOWER = 1053507
GLOBALFOUNDRIES = 1709048


def _quarter(raw: RawFiles, quarter: str) -> dict[int, InsiderFiling]:
    return {f.accession: f for f in read_quarter(raw.quarter(quarter))}


def test_accession_numbers_become_integers() -> None:
    assert accession_number("0001053507-26-000139") == 105350726000139
    with pytest.raises(ValueError, match="not an accession number"):
        accession_number("0001053507-26-00013")


def test_reads_every_insider_filing_of_a_quarter(raw: RawFiles) -> None:
    filings = _quarter(raw, "2026q3")
    assert {f.issuer_cik for f in filings.values()} == {AMERICAN_TOWER, GLOBALFOUNDRIES}
    assert len(filings) == 5


def test_a_directors_open_market_purchase(raw: RawFiles) -> None:
    filing = _quarter(raw, "2026q3")[105350726000139]
    assert (filing.form, filing.filed) == ("4", date(2026, 8, 25))
    assert filing.marks.trade is m.Trade.BUY
    assert filing.marks.role is m.Role.DIRECTOR
    assert filing.marks.plan is m.Plan.NO_PLAN  # the 10b5-1 box, answered "no"
    assert filing.marks.late is m.Late.ON_TIME


def test_a_sale_under_a_plan_by_the_checkbox(raw: RawFiles) -> None:
    filing = _quarter(raw, "2026q3")[105350726000135]
    assert filing.marks.trade is m.Trade.SELL
    assert filing.marks.plan is m.Plan.PLAN


def test_a_new_directors_form_3(raw: RawFiles) -> None:
    filing = _quarter(raw, "2026q3")[105350726000147]
    assert filing.form == "3"
    assert filing.marks.trade is m.Trade.NONE
    assert filing.marks.role is m.Role.DIRECTOR


def test_before_the_checkbox_a_plan_is_read_from_the_footnotes(raw: RawFiles) -> None:
    """2006: no 10b5-1 box; the CEO's sale says so in a footnote."""
    filing = _quarter(raw, "2006q1")[122573806000025]
    assert filing.marks.trade is m.Trade.SELL
    assert filing.marks.role is m.Role.CEO
    assert filing.marks.plan is m.Plan.PLAN
    assert filing.marks.value is m.Value.UNDER_10M


def test_a_late_form_5(raw: RawFiles) -> None:
    filing = _quarter(raw, "2006q1")[122573806000002]
    assert filing.form == "5"
    assert filing.marks.trade is m.Trade.GIFT
    assert filing.marks.late is m.Late.LATE


def test_a_row_with_the_wrong_number_of_fields_is_skipped(tmp_path: Path) -> None:
    header = "ACCESSION_NUMBER\tFILING_DATE\tDOCUMENT_TYPE\tISSUERCIK\tREMARKS"
    good = "0000000001-26-000001\t31-JUL-2026\t4\t0000000002\t"
    bad = "0000000001-26-000002\t31-JUL-2026\t4"
    empty = {
        "REPORTINGOWNER.tsv": "ACCESSION_NUMBER\tRPTOWNER_RELATIONSHIP\tRPTOWNER_TITLE",
        "NONDERIV_TRANS.tsv": "ACCESSION_NUMBER\tTRANS_CODE",
        "DERIV_TRANS.tsv": "ACCESSION_NUMBER\tTRANS_CODE",
        "FOOTNOTES.tsv": "ACCESSION_NUMBER\tFOOTNOTE_ID\tFOOTNOTE_TXT",
    }
    path = tmp_path / "2026q3_form345.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("SUBMISSION.tsv", "\n".join([header, good, bad]) + "\n")
        for name, text in empty.items():
            archive.writestr(name, text + "\n")
    filings = list(read_quarter(path))
    assert [f.accession for f in filings] == [126000001]
    assert filings[0].marks.plan is m.Plan.NOT_STATED  # no checkbox column before 2023
