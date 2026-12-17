"""Seed `company_events` with the watchlist companies' history (ADR-0024, phase 3): run once,
from the laptop's downloads, against the database it is pointed at. Re-running adds nothing.

For each watchlist company:

- **Until the dataset's end** (`meta.json` `splits.end`, the start of the quarter after the
  newest insider data set): its events in the built dataset, Forms 3, 4 and 5 with their
  details. Source `dataset`.
- **From then on:** the filings in its list in the downloaded submissions archive, by the rules
  discovery uses (`store.listed_rows`). Source `filing list`; discovery records the same rows
  for its lookback, so they meet without duplicates.

What it leaves alone: a filing the parser already recorded (source `form 4`) keeps its row, and
Forms 4 and 4/A after the dataset's end come only from the parser (`filings-rebuild-key-fields`
for the ones parsed before the table existed). Those filed between the dataset's end and the
company's first discovery backfill are missing until the next insider data set is downloaded
and the seed is run again.

Whether a dataset event was timed by its filing date isn't stored in the dataset: an event is
taken as timed by its date when its accession number has no acceptance time in the company's
list, as `build` decides it.
"""

import json
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from filings_common.db import Company, CompanyEvent, EventSource
from filings_timeline import build, events, store
from filings_timeline.vocab import TOKENS


@dataclass
class SeedResult:
    companies: int = 0
    not_in_dataset: int = 0
    dataset_rows: int = 0
    listed_rows: int = 0
    written: int = 0


def accession_text(number: int) -> str:
    """The dataset's integer accession number in SEC's form (0001193125-26-397059)."""
    digits = f"{number:018d}"
    return f"{digits[:10]}-{digits[10:12]}-{digits[12:]}"


def check_vocabulary(meta: dict[str, Any]) -> None:
    """The dataset's token ids and marks must be this code's: they are stored by name."""
    if list(meta["tokens"]) != list(TOKENS):
        raise ValueError("the dataset's vocabulary isn't this code's: rebuild it first")
    if tuple(meta["marks"]) != events.MARK_COLUMNS:
        raise ValueError(f"the dataset's marks {list(meta['marks'])} aren't this code's")


def seed(
    sessions: sessionmaker[Session],
    dataset_dir: Path,
    submissions_zip: Path,
    *,
    log: Callable[[str], None] = print,
) -> SeedResult:
    meta = json.loads((dataset_dir / "meta.json").read_text())
    check_vocabulary(meta)
    end = datetime.fromisoformat(meta["splits"]["end"]).astimezone(UTC)
    companies = json.loads((dataset_dir / "companies.json").read_text())
    index_of = {int(c["cik"]): i for i, c in enumerate(companies)}
    with np.load(dataset_dir / "events.npz") as z:
        columns = {name: z[name] for name in ("company", "time", "token", "accession")}
        columns |= {name: z[name] for name in events.MARK_COLUMNS}
    if np.any(np.diff(columns["company"]) < 0):
        raise ValueError("events.npz isn't sorted by company")
    with sessions() as session:
        watchlist = list(
            session.scalars(
                sa.select(Company.cik).where(Company.on_watchlist).order_by(Company.cik)
            )
        )
    result = SeedResult()
    with zipfile.ZipFile(submissions_zip) as archive:
        members = set(archive.namelist())
        for cik in watchlist:
            read = build.read_pages(archive, cik, members)
            listed = [f for page in (read[1] if read else []) for f in events.listed_filings(page)]
            # As `build` decides it: an event is timed by SEC's acceptance time when the
            # company's list gives a readable one for its accession number.
            timed = {
                f.accession_no for f in listed if not events.acceptance(f.accepted, f.filed)[1]
            }
            rows = []
            company = index_of.get(cik)
            if company is None:
                result.not_in_dataset += 1
            else:
                lo, hi = np.searchsorted(columns["company"], [company, company + 1])
                rows += _dataset_rows(cik, columns, lo, hi, timed)
                result.dataset_rows += len(rows)
            later = [r for r in store.listed_rows(cik, listed, since=end.date()) if r["at"] >= end]
            result.listed_rows += len(later)
            rows += later
            with sessions.begin() as session:
                parsed = set(
                    session.scalars(
                        sa.select(CompanyEvent.accession_no).where(
                            CompanyEvent.cik == cik, CompanyEvent.source == EventSource.FORM4
                        )
                    )
                )
                written = store.insert_new(
                    session, [r for r in rows if r["accession_no"] not in parsed]
                )
            result.written += written
            result.companies += 1
            if result.companies % 50 == 0:
                log(f"{result.companies}/{len(watchlist)} companies, {result.written:,} new rows")
    log(
        f"seeded {result.companies} companies ({result.not_in_dataset} not in the dataset): "
        f"{result.dataset_rows:,} dataset rows, {result.listed_rows:,} from the filing lists "
        f"after {end:%Y-%m-%d}; {result.written:,} new"
    )
    return result


def _dataset_rows(
    cik: int, columns: dict[str, np.ndarray], lo: int, hi: int, timed: set[str]
) -> list[dict[str, Any]]:
    rows = []
    for i in range(lo, hi):
        accession_no = accession_text(int(columns["accession"][i]))
        rows.append(
            {
                "cik": cik,
                "accession_no": accession_no,
                "token": TOKENS[int(columns["token"][i])],
                "at": datetime.fromtimestamp(int(columns["time"][i]), UTC),
                "timed_by_date": accession_no not in timed,
                "source": EventSource.DATASET,
                **{name: int(columns[name][i]) for name in events.MARK_COLUMNS},
            }
        )
    return rows
