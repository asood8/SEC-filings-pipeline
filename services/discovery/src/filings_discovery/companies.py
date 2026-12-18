"""Load SEC's ticker ↔ CIK map into the companies table and flag the watchlist."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from itertools import batched
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from filings_common.db import Company
from filings_discovery.watchlist import normalize_ticker

_BATCH_SIZE = 1000


@dataclass(frozen=True)
class CompanyRecord:
    cik: int
    name: str
    ticker: str
    exchange: str | None


@dataclass(frozen=True)
class Watchlist:
    """The watchlist's CIKs, and the tickers SEC's map doesn't have."""

    ciks: set[int]
    unknown: list[str]


def parse_company_tickers_exchange(document: dict[str, Any]) -> list[CompanyRecord]:
    """Parse company_tickers_exchange.json: {"fields": [...], "data": [[cik, name, ...], ...]}."""
    column = {field: i for i, field in enumerate(document["fields"])}
    return [
        CompanyRecord(
            cik=int(row[column["cik"]]),
            name=row[column["name"]],
            ticker=normalize_ticker(row[column["ticker"]]),
            exchange=row[column["exchange"]] or None,
        )
        for row in document["data"]
    ]


def resolve_watchlist(records: Iterable[CompanyRecord], tickers: Sequence[str]) -> Watchlist:
    """CIKs for the watchlist tickers, and the tickers SEC's map doesn't have."""
    by_ticker = {r.ticker: r.cik for r in records}
    return Watchlist(
        ciks={by_ticker[t] for t in tickers if t in by_ticker},
        unknown=[t for t in tickers if t not in by_ticker],
    )


def watchlisted_under(session: Session, tickers: Sequence[str]) -> set[int]:
    """CIKs of the companies already on the watchlist under these tickers.

    SEC drops a ticker from its map when the company stops trading (taken private, merged away)
    and when it changes ticker. Either way the company stays on the watchlist until someone edits
    the file: one with a new ticker keeps filing under its CIK, and one that stopped trading
    simply files nothing more. A typo matches no company, so it adds none.
    """
    if not tickers:
        return set()
    return set(
        session.scalars(
            sa.select(Company.cik).where(Company.on_watchlist, Company.ticker.in_(tickers))
        )
    )


def sync_companies(
    session: Session, records: Sequence[CompanyRecord], watchlist_ciks: set[int]
) -> int:
    """Upsert every company and set `on_watchlist`. Returns the number of companies written.

    Share classes (GOOGL/GOOG) share one CIK; the first one listed becomes the company's ticker.
    """
    unique: dict[int, CompanyRecord] = {}
    for record in records:
        unique.setdefault(record.cik, record)
    for batch in batched(unique.values(), _BATCH_SIZE):
        stmt = pg_insert(Company).values(
            [
                {
                    "cik": r.cik,
                    "ticker": r.ticker,
                    "name": r.name,
                    "exchange": r.exchange,
                    "on_watchlist": r.cik in watchlist_ciks,
                }
                for r in batch
            ]
        )
        session.execute(
            stmt.on_conflict_do_update(
                index_elements=[Company.cik],
                set_={
                    "ticker": stmt.excluded.ticker,
                    "name": stmt.excluded.name,
                    "exchange": stmt.excluded.exchange,
                    "on_watchlist": stmt.excluded.on_watchlist,
                    "updated_at": sa.func.now(),
                },
            )
        )
    # Companies no longer in SEC's map keep their rows (filings reference them), but leave the
    # watchlist if they were removed from it.
    session.execute(
        sa.update(Company)
        .where(Company.on_watchlist, Company.cik.not_in(watchlist_ciks))
        .values(on_watchlist=False, updated_at=sa.func.now())
    )
    return len(unique)
