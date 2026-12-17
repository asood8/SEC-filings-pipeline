"""Company timeline events in Postgres (`company_events`, ADR-0024 phase 3): what discovery, the
parser and the one-time seed write, by the rules of `events`."""

from collections.abc import Iterable, Sequence
from datetime import date, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from filings_common.db import CompanyEvent, EventSource
from filings_timeline import events

NO_MARKS = dict.fromkeys(events.MARK_COLUMNS, 0)

# Rows per INSERT: 13 columns, well under Postgres's 65,535 parameters.
BATCH = 2_000


def listed_rows(
    cik: int, listed: Iterable[events.ListedFiling], *, since: date | None = None
) -> list[dict[str, Any]]:
    """The events of a company's own filings (one per 8-K item) filed on or after `since`."""
    rows = []
    for filing in listed:
        if since is not None and filing.filed < since:
            continue
        tokens = events.listed_tokens(filing.form, filing.items)
        if not tokens:
            continue
        at, timed_by_date = events.acceptance(filing.accepted, filing.filed)
        rows += [
            {
                "cik": cik,
                "accession_no": filing.accession_no,
                "token": token,
                "at": at,
                "timed_by_date": timed_by_date,
                "source": EventSource.FILING_LIST,
                **NO_MARKS,  # a company's own filings have no details
            }
            for token in tokens
        ]
    return rows


def insert_new(session: Session, rows: Sequence[dict[str, Any]]) -> int:
    """Insert the rows not already there; returns how many were new."""
    written = 0
    for start in range(0, len(rows), BATCH):
        written += len(
            session.execute(
                pg_insert(CompanyEvent)
                .values(list(rows[start : start + BATCH]))
                .on_conflict_do_nothing()
                .returning(CompanyEvent.cik)
            ).all()
        )
    return written


def record_listed(
    sessions: sessionmaker[Session],
    cik: int,
    listed: Iterable[events.ListedFiling],
    *,
    since: date,
) -> int:
    """Record the company's listed events from `since` on; known ones are left as they are.
    Returns how many were new."""
    rows = listed_rows(cik, listed, since=since)
    if not rows:
        return 0
    with sessions.begin() as session:
        return insert_new(session, rows)


def replace_insider_event(
    session: Session,
    *,
    cik: int,
    accession_no: str,
    event: events.InsiderEvent,
    at: datetime,
    timed_by_date: bool,
) -> None:
    """Make a parsed insider filing's event the only one of its accession number: a reparse can
    find another headline trade (another token), and a seeded row of the same filing gives way.
    Inside the caller's transaction."""
    session.execute(sa.delete(CompanyEvent).where(CompanyEvent.accession_no == accession_no))
    session.execute(
        pg_insert(CompanyEvent).values(
            cik=cik,
            accession_no=accession_no,
            token=event.token,
            at=at,
            timed_by_date=timed_by_date,
            source=EventSource.FORM4,
            **event.mark_values(),
        )
    )
