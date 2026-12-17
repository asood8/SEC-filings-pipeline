"""Build the timeline dataset from the downloaded bulk files, without any network access.

1. Read every quarter of the insider data sets into one table of insider filings (each quarter
   is cached next to its zip as .npz, so a rebuild skips the slow part).
2. The companies are the issuers in that table that also filed at least `MIN_PERIODIC`
   annual or quarterly reports since 2006, read from the submissions archive. Companies that
   later stopped filing are kept, so the model doesn't learn only from survivors.
3. A company's events: its own filings (`vocab.filing_tokens`) plus the insider filings whose
   issuer it is, timed by SEC's acceptance time from its filing list. An insider filing missing
   from that list is timed at 21:00 UTC on its filing date (counted in the meta file).

The output, in `<data dir>/dataset`:

- `events.npz`: one row per event, sorted by company, time, token. Columns: `company` (index into
  companies.json), `time` (Unix seconds, UTC), `token` (index into the vocabulary), the marks
  (`trade`, `role`, `value`, `holdings`, `plan`, `late`, `owners`; 0 for a company's own
  filings), and `accession` (the filing's accession number as an integer).
- `companies.json`: per company, its CIK, name, tickers, industry code and event count.
- `meta.json`: the vocabulary, the marks' names, the splits, the source files and the counts of
  what was left out.
"""

import functools
import hashlib
import json
import logging
import zipfile
from array import array
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from enum import IntEnum
from pathlib import Path
from typing import Any

import numpy as np

from filings_timeline import insiders as insider_reader
from filings_timeline import marks as m
from filings_timeline import vocab
from filings_timeline.events import FALLBACK_TIME, MARK_COLUMNS
from filings_timeline.insiders import InsiderFiling, accession_number, read_quarter
from filings_timeline.sources import RawFiles
from filings_timeline.vocab import (
    INSIDER_FORMS,
    PERIODIC_FORMS,
    START,
    TEST_START,
    TOKEN_IDS,
    TOKENS,
    VALIDATION_START,
    VOCAB_VERSION,
    filing_tokens,
    form4_token,
)

logger = logging.getLogger(__name__)

MIN_PERIODIC = 4  # annual or quarterly reports since 2006: a year of history at least
MARK_ENUMS: dict[str, type[IntEnum]] = {
    "trade": m.Trade,
    "role": m.Role,
    "value": m.Value,
    "holdings": m.Holdings,
    "plan": m.Plan,
    "late": m.Late,
    "owners": m.Owners,
}
_INSIDER_DTYPE = np.dtype(
    [("accession", "i8"), ("issuer", "i8"), ("token", "i2"), ("filed", "i4")]
    + [(column, "i1") for column in MARK_COLUMNS]
)


@dataclass
class Company:
    cik: int
    name: str
    tickers: list[str]
    sic: str
    industry: str
    entity_type: str
    events: int = 0
    first: str = ""
    last: str = ""


@dataclass
class Filing:
    accession: int
    form: str
    accepted: int  # Unix seconds, UTC
    items: str
    timed_by_date: bool  # no acceptance time: timed at FALLBACK_TIME on its filing date


@dataclass
class Summary:
    companies: int = 0
    events: int = 0
    insider_filings: int = 0
    issuers: int = 0
    left_out: Counter[str] = field(default_factory=Counter)
    forms_left_out: Counter[str] = field(default_factory=Counter)
    end: datetime = START  # where the newest insider data ends (exclusive)


def build(
    raw: RawFiles,
    out: Path,
    *,
    min_periodic: int = MIN_PERIODIC,
    log: Callable[[str], None] = print,
) -> Summary:
    summary = Summary()
    insiders = insider_table(raw, log=log)
    summary.end = data_end(raw)
    summary.insider_filings = len(insiders)
    insiders = insiders[np.argsort(insiders["issuer"], kind="stable")]
    issuers, starts = np.unique(insiders["issuer"], return_index=True)
    ends = [*starts[1:], len(insiders)]
    summary.issuers = len(issuers)
    log(f"{len(insiders):,} insider filings from {len(issuers):,} issuers")

    columns: dict[str, array[int]] = {
        "company": array("i"),
        "time": array("q"),
        "token": array("h"),
        **{column: array("b") for column in MARK_COLUMNS},
        "accession": array("q"),
    }
    companies: list[Company] = []
    with zipfile.ZipFile(raw.submissions) as archive:
        members = set(archive.namelist())
        for number, (cik, start, end) in enumerate(zip(issuers, starts, ends, strict=True)):
            if number and number % 2000 == 0:
                log(f"  {number:,} of {len(issuers):,} issuers read")
            listing = read_company(archive, int(cik), members)
            if listing is None:
                summary.left_out["no filing list in the submissions archive"] += 1
                continue
            company, filings = listing
            if (
                sum(f.form in PERIODIC_FORMS and f.accepted >= START.timestamp() for f in filings)
                < min_periodic
            ):
                summary.left_out[
                    f"fewer than {min_periodic} annual or quarterly reports since 2006"
                ] += 1
                continue
            events = company_events(filings, insiders[start:end], summary, end=summary.end)
            if not events:
                summary.left_out["no events since 2006"] += 1
                continue
            index = len(companies)
            for event in events:
                columns["company"].append(index)
                columns["time"].append(event[0])
                columns["token"].append(event[1])
                for column, value in zip(MARK_COLUMNS, event[2], strict=True):
                    columns[column].append(value)
                columns["accession"].append(event[3])
            company.events = len(events)
            company.first = _day(events[0][0])
            company.last = _day(events[-1][0])
            companies.append(company)
    summary.companies = len(companies)
    summary.events = len(columns["company"])
    _write(out, columns, companies, raw, summary)
    log(f"{summary.events:,} events from {summary.companies:,} companies -> {out}")
    return summary


Event = tuple[int, int, tuple[int, ...], int]  # time, token, marks, accession


def company_events(
    filings: list[Filing], insiders: np.ndarray, summary: Summary, *, end: datetime
) -> list[Event]:
    """One company's events from 2006 to `end`, in time order (ties by token)."""
    start = int(START.timestamp())
    stop = int(end.timestamp())
    after_end = f"events from {end.date()}, after the newest insider data"
    accepted = {f.accession: f.accepted for f in filings}
    events: list[Event] = []
    no_marks = (0,) * len(MARK_COLUMNS)
    for f in filings:
        if f.accepted < start or f.form in INSIDER_FORMS:
            continue
        tokens = filing_tokens(f.form, f.items)
        if not tokens:
            summary.forms_left_out[f.form] += 1
            continue
        if f.accepted >= stop:
            summary.left_out[after_end] += len(tokens)
            continue
        events.extend((f.accepted, TOKEN_IDS[token], no_marks, f.accession) for token in tokens)
    for row in insiders:
        accession = int(row["accession"])
        when = accepted.get(accession)
        timed_by_date = when is None
        if when is None:
            when = _at_fallback(date.fromordinal(int(row["filed"])))
        if when < start:
            continue
        if when >= stop:
            summary.left_out[after_end] += 1
            continue
        if timed_by_date:
            summary.left_out["insider filings timed by filing date (not in the filing list)"] += 1
        events.append(
            (when, int(row["token"]), tuple(int(row[c]) for c in MARK_COLUMNS), accession)
        )
    events.sort(key=lambda event: (event[0], event[1]))
    return _dedupe(events)


def _dedupe(events: list[Event]) -> list[Event]:
    """The same filing listed twice (a company's own filing list repeats a few) gives its
    events once."""
    seen: set[tuple[int, int]] = set()
    unique = []
    for event in events:
        key = (event[3], event[1])
        if key not in seen:
            seen.add(key)
            unique.append(event)
    return unique


def data_end(raw: RawFiles) -> datetime:
    """The start of the quarter after the newest insider data set: the dataset ends there,
    so its last weeks don't have company filings without the insider filings beside them."""
    quarters = raw.quarters()
    if not quarters:
        raise FileNotFoundError(f"no insider data sets in {raw.insiders}: run download first")
    year, quarter = (int(part) for part in quarters[-1].name[:6].split("q"))
    return datetime(year + quarter // 4, quarter % 4 * 3 + 1, 1, tzinfo=UTC)


def insider_table(raw: RawFiles, *, log: Callable[[str], None] = print) -> np.ndarray:
    """Every insider filing of every downloaded quarter, one row per accession number."""
    tables = [_quarter_table(path, log=log) for path in raw.quarters()]
    if not tables:
        raise FileNotFoundError(f"no insider data sets in {raw.insiders}: run download first")
    table = np.concatenate(tables)
    _, first = np.unique(table["accession"], return_index=True)
    return table[np.sort(first)]


@functools.cache
def cache_key() -> str:
    """What a cached quarter table depends on: the code that reads a quarter, the marks and
    the vocabulary (token ids are positions in it), and the table's layout. Any change to
    them makes the cache stale."""
    digest = hashlib.sha256(str(_INSIDER_DTYPE.descr).encode())
    for module in (insider_reader, m, vocab):
        digest.update(Path(module.__file__ or "").read_bytes())
    return digest.hexdigest()


def _quarter_table(path: Path, *, log: Callable[[str], None]) -> np.ndarray:
    """A quarter's insider filings, read from its zip or from the cache beside it."""
    cache = path.with_suffix(".npz")
    if cache.exists() and cache.stat().st_mtime >= path.stat().st_mtime:
        with np.load(cache) as saved:
            if "key" in saved.files and str(saved["key"]) == cache_key():
                table: np.ndarray = saved["filings"]
                return table
    rows = [_insider_row(filing) for filing in read_quarter(path)]
    table = np.array(rows, dtype=_INSIDER_DTYPE)
    np.savez_compressed(cache, filings=table, key=np.array(cache_key()))
    log(f"{path.name}: {len(table):,} insider filings")
    return table


def _insider_row(filing: InsiderFiling) -> tuple[int, ...]:
    marks = filing.marks
    token = form4_token(marks.trade) if filing.form == "4" else filing_tokens(filing.form)[0]
    return (
        filing.accession,
        filing.issuer_cik,
        TOKEN_IDS[token],
        filing.filed.toordinal(),
        *(int(getattr(marks, column)) for column in MARK_COLUMNS),
    )


def read_pages(
    archive: zipfile.ZipFile, cik: int, members: set[str] | None = None
) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    """A company's submissions file and the pages of its filing list (`filings.recent`, then
    the older pages it names), or None if the archive doesn't have it."""
    name = f"CIK{cik:010d}.json"
    if members is not None and name not in members:
        return None
    try:
        main = json.loads(archive.read(name))
    except KeyError:
        return None
    pages = [main["filings"]["recent"]]
    for older in main["filings"].get("files", []):
        try:
            pages.append(json.loads(archive.read(older["name"])))
        except KeyError:
            logger.warning("CIK %d: page %s is missing from the archive", cik, older["name"])
    return main, pages


def read_company(
    archive: zipfile.ZipFile, cik: int, members: set[str] | None = None
) -> tuple[Company, list[Filing]] | None:
    """A company's details and every filing in its list (the recent page and the older ones)."""
    read = read_pages(archive, cik, members)
    if read is None:
        return None
    main, pages = read
    company = Company(
        cik=cik,
        name=str(main.get("name") or ""),
        tickers=[str(t) for t in main.get("tickers") or []],
        sic=str(main.get("sic") or ""),
        industry=str(main.get("sicDescription") or ""),
        entity_type=str(main.get("entityType") or ""),
    )
    return company, [filing for page in pages for filing in _page_filings(page)]


def _page_filings(page: dict[str, list[Any]]) -> Iterable[Filing]:
    for accession, form, filed, accepted, items in zip(
        page["accessionNumber"],
        page["form"],
        page["filingDate"],
        page["acceptanceDateTime"],
        page["items"],
        strict=True,
    ):
        try:
            number = accession_number(accession)
            filed_on = date.fromisoformat(filed)
        except ValueError:
            continue
        when = _acceptance(accepted)
        yield Filing(
            accession=number,
            form=" ".join(str(form).upper().split()),
            accepted=when if when is not None else _at_fallback(filed_on),
            items=str(items or ""),
            timed_by_date=when is None,
        )


def _acceptance(text: str) -> int | None:
    """SEC's acceptance time ("2026-12-03T23:35:15.000Z"), in Unix seconds."""
    if not text:
        return None
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return int(when.timestamp())


def _at_fallback(day: date) -> int:
    return int(datetime.combine(day, FALLBACK_TIME, UTC).timestamp())


def _day(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, UTC).date().isoformat()


def _write(
    out: Path,
    columns: dict[str, "array[int]"],
    companies: list[Company],
    raw: RawFiles,
    summary: Summary,
) -> None:
    out.mkdir(parents=True, exist_ok=True)
    arrays = {
        name: np.frombuffer(values, dtype=values.typecode) for name, values in columns.items()
    }
    np.savez_compressed(out / "events.npz", allow_pickle=False, **arrays)
    (out / "companies.json").write_text(json.dumps([asdict(c) for c in companies], indent=0))
    sources = [raw.submissions, *raw.quarters()]
    meta = {
        "vocab_version": VOCAB_VERSION,
        "tokens": list(TOKENS),
        "marks": {column: [e.name for e in enum] for column, enum in MARK_ENUMS.items()},
        "splits": {
            "start": START.isoformat(),
            "end": summary.end.isoformat(),
            "validation_start": VALIDATION_START.isoformat(),
            "test_start": TEST_START.isoformat(),
        },
        "built_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "sources": [
            {"file": p.name, "bytes": p.stat().st_size, "modified": _modified(p)} for p in sources
        ],
        "counts": {
            "companies": summary.companies,
            "events": summary.events,
            "insider_filings": summary.insider_filings,
            "issuers": summary.issuers,
            "left_out": dict(summary.left_out.most_common()),
            "forms_left_out": dict(summary.forms_left_out.most_common(50)),
        },
    }
    (out / "meta.json").write_text(json.dumps(meta, indent=2))


def _modified(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat(timespec="seconds")
