"""Forms 3, 4 and 5 from SEC's quarterly Insider Transactions Data Sets.

Each quarter is a zip of tab-separated files, described by the readme inside it: SUBMISSION (one
row per filing: issuer, form, filing date, 10b5-1 checkbox), REPORTINGOWNER (one per owner),
NONDERIV_TRANS and DERIV_TRANS (one per transaction line), and FOOTNOTES. A filing's rows share
its accession number. Fields hold no tabs or line breaks, so a plain split reads them; quotes are
literal characters, not CSV quoting.

`read_quarter` turns one zip into `InsiderFiling`s, one per accession number.
"""

import io
import logging
import zipfile
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from filings_timeline.marks import Line, Marks, Owner, marks

logger = logging.getLogger(__name__)

FORMS = frozenset({"3", "3/A", "4", "4/A", "5", "5/A"})


@dataclass(frozen=True)
class InsiderFiling:
    accession: int  # the accession number's 18 digits, as one integer
    issuer_cik: int
    form: str
    filed: date
    marks: Marks


def accession_number(text: str) -> int:
    """0000320193-24-000123 as the integer 32019324000123: compact, and sorts the same way."""
    digits = text.replace("-", "")
    if len(digits) != 18 or not digits.isdigit():
        raise ValueError(f"not an accession number: {text!r}")
    return int(digits)


def read_quarter(path: Path) -> Iterator[InsiderFiling]:
    """Every Form 3, 4 and 5 (and amendment) in one quarter's zip."""
    with zipfile.ZipFile(path) as archive:
        owners: defaultdict[str, list[Owner]] = defaultdict(list)
        for row in _rows(archive, "REPORTINGOWNER.tsv"):
            owners[row["ACCESSION_NUMBER"]].append(
                Owner(row["RPTOWNER_RELATIONSHIP"], row.get("RPTOWNER_TITLE", ""))
            )
        lines: defaultdict[str, list[Line]] = defaultdict(list)
        for table, derivative in (("NONDERIV_TRANS.tsv", False), ("DERIV_TRANS.tsv", True)):
            for row in _rows(archive, table):
                lines[row["ACCESSION_NUMBER"]].append(_line(row, derivative=derivative))
        texts: defaultdict[str, list[str]] = defaultdict(list)
        for row in _rows(archive, "FOOTNOTES.tsv"):
            texts[row["ACCESSION_NUMBER"]].append(row["FOOTNOTE_TXT"])
        for row in _rows(archive, "SUBMISSION.tsv"):
            form = row["DOCUMENT_TYPE"].strip().upper()
            if form not in FORMS:
                continue
            key = row["ACCESSION_NUMBER"]
            try:
                accession = accession_number(key)
                issuer = int(row["ISSUERCIK"])
                filed = _date(row["FILING_DATE"])
            except ValueError:
                logger.warning("%s: skipping unreadable filing %r", path.name, key)
                continue
            if filed is None:
                continue
            yield InsiderFiling(
                accession=accession,
                issuer_cik=issuer,
                form=form,
                filed=filed,
                marks=marks(
                    lines.get(key, []),
                    owners.get(key, []),
                    filed=filed,
                    checkbox=_checkbox(row.get("AFF10B5ONE", "")),
                    texts=[*texts.get(key, []), row.get("REMARKS", "")],
                ),
            )


def _rows(archive: zipfile.ZipFile, name: str) -> Iterator[dict[str, str]]:
    with archive.open(name) as raw:
        text = io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline="")
        header = text.readline().rstrip("\r\n").split("\t")
        for number, line in enumerate(text, start=2):
            fields = line.rstrip("\r\n").split("\t")
            if len(fields) != len(header):
                logger.warning(
                    "%s line %d: %d fields, not %d", name, number, len(fields), len(header)
                )
                continue
            yield dict(zip(header, fields, strict=True))


def _line(row: dict[str, str], *, derivative: bool) -> Line:
    return Line(
        code=row["TRANS_CODE"],
        derivative=derivative,
        shares=_number(row.get("TRANS_SHARES", "")),
        price=_number(row.get("TRANS_PRICEPERSHARE", "")),
        owned_after=_number(row.get("SHRS_OWND_FOLWNG_TRANS", "")),
        direct=row.get("DIRECT_INDIRECT_OWNERSHIP", "D").strip().upper() != "I",
        transaction_date=_date(row.get("TRANS_DATE", "")),
        late=row.get("TRANS_TIMELINESS", "").strip().upper() == "L",
    )


def _number(text: str) -> float | None:
    try:
        return float(text) if text.strip() else None
    except ValueError:
        return None


def _date(text: str) -> date | None:
    """SEC writes dates as 31-JUL-2026."""
    text = text.strip()
    if not text:
        return None
    try:
        return datetime.strptime(text, "%d-%b-%Y").date()
    except ValueError:
        return None


def _checkbox(text: str) -> bool | None:
    """AFF10B5ONE is "1"/"0" in some quarters, "true"/"false" in others, empty if unanswered."""
    value = text.strip().lower()
    if value in ("1", "true"):
        return True
    if value in ("0", "false"):
        return False
    return None
