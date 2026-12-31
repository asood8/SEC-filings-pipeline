"""Shared query pieces: a filing joined with its company, current headline and timeline score, a
Form 4's reporting owners, and a company looked up by ticker."""

from collections.abc import Iterator, Mapping, Sequence
from datetime import date
from typing import Annotated, Any

import sqlalchemy as sa
from fastapi import Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session, sessionmaker

from filings_api.schemas import (
    FilingOut,
    FollowingKind,
    FollowsOut,
    ReportingOwnerOut,
    TimelineScoreOut,
)
from filings_common import follows
from filings_common.amendments import matching_forms
from filings_common.db import Company, Filing, FilingSearch, Form8KFiling, TimelineScore
from filings_common.embeddings import Embedder
from filings_common.forecasts import chance
from filings_common.names import company_name, display_name, relationship_label
from filings_common.parsed import OwnerRelationship
from filings_common.unusual import is_unusual, reason, unusual_clause


def get_session(request: Request) -> Iterator[Session]:
    sessions: sessionmaker[Session] = request.app.state.sessions
    with sessions() as session:
        yield session


def get_embedder(request: Request) -> Embedder | None:
    embedder: Embedder | None = request.app.state.embedder
    return embedder


SessionDep = Annotated[Session, Depends(get_session)]
EmbedderDep = Annotated[Embedder | None, Depends(get_embedder)]
# CIKs have at most 10 digits; a bigger number would overflow the bigint column (a 500).
CikFilter = Annotated[int | None, Query(ge=1, le=9_999_999_999)]
ItemFilter = Annotated[
    str | None,
    Query(
        pattern=r"^\d\.\d{2}$",
        description="Only 8-Ks reporting this item, e.g. 2.02 (results) or 5.02 (officer changes).",
    ),
]
UnusualFilter = Annotated[
    bool,
    Query(
        description="Only filings the timeline model found unusual for their company "
        "(`timeline_score.unusual`)."
    ),
]
FollowedFilter = Annotated[
    bool,
    Query(
        description="Only unusual filings of a kind that was followed, in at least "
        f"{follows.MARKED_FROM:.0%} of cases, by some other filing more often than usual "
        "(`timeline_score.follows.marked`)."
    ),
]
Since = Annotated[date | None, Query(description="Only filings filed on or after this date.")]
Until = Annotated[date | None, Query(description="Only filings filed on or before this date.")]


def reports_item(item: str) -> sa.ColumnElement[bool]:
    """The filing is an 8-K that reports `item`."""
    return (
        sa.select(Form8KFiling.accession_no)
        .where(
            Form8KFiling.accession_no == Filing.accession_no, Form8KFiling.items.contains([item])
        )
        .correlate(Filing)  # not filing_select's own join of the 8-K's items
        .exists()
    )


def marked_clause() -> sa.ColumnElement[bool]:
    """`timeline_score.follows.marked` in SQL, for a query that joins `timeline_scores`: an
    unusual filing that, counted as `follows.counted_as` counts it, points to another."""
    event = TimelineScore.token
    counted = sa.case(
        *(
            (
                sa.or_(
                    event == d,
                    sa.and_(event.startswith("8-K "), reports_item(d.removeprefix("8-K "))),
                ),
                d,
            )
            for d in follows.DECISIVE
        ),
        else_=event,
    )
    return sa.and_(unusual_clause(), counted.in_(sorted(follows.marked_events())))


def check_dates(since: date | None, until: date | None) -> None:
    if since is not None and until is not None and since > until:
        raise HTTPException(status_code=422, detail="since is after until")


def filing_filters(
    *,
    cik: int | None = None,
    form_type: str | None = None,
    item: str | None = None,
    unusual: bool = False,
    followed: bool = False,
    since: date | None = None,
    until: date | None = None,
) -> list[sa.ColumnElement[bool]]:
    """The conditions of a filing list's filters, for a `filing_select`. A form stands for its
    amendments too (4: Form 4s and 4/As)."""
    conditions: list[sa.ColumnElement[bool]] = []
    if cik is not None:
        conditions.append(Filing.cik == cik)
    if form_type is not None:
        conditions.append(Filing.form_type.in_(matching_forms(form_type)))
    if item is not None:
        conditions.append(reports_item(item))
    if unusual:
        conditions.append(unusual_clause())
    if followed:
        conditions.append(marked_clause())
    if since is not None:
        conditions.append(Filing.filed_at >= since)
    if until is not None:
        conditions.append(Filing.filed_at <= until)
    return conditions


def filing_select() -> sa.Select[
    Filing, str, str, str | None, TimelineScore | None, list[str] | None
]:
    """What `to_filing_out` takes: the filing, its company, headline and score, and an 8-K's
    items."""
    return (
        sa.select(
            Filing,
            Company.ticker,
            Company.name,
            FilingSearch.title,
            TimelineScore,
            Form8KFiling.items.label("form8k_items"),
        )
        .join(Company, Company.cik == Filing.cik)
        .outerjoin(FilingSearch, FilingSearch.accession_no == Filing.accession_no)
        .outerjoin(TimelineScore, TimelineScore.accession_no == Filing.accession_no)
        .outerjoin(Form8KFiling, Form8KFiling.accession_no == Filing.accession_no)
    )


def to_filing_out(
    filing: Filing,
    ticker: str,
    name: str,
    headline: str | None,
    score: TimelineScore | None,
    items: Sequence[str] | None,
) -> FilingOut:
    return FilingOut(
        accession_no=filing.accession_no,
        cik=filing.cik,
        ticker=ticker,
        company_name=company_name(name),
        form_type=filing.form_type,
        filed_at=filing.filed_at,
        accepted_at=filing.accepted_at,
        status=filing.status,
        headline=headline,
        sec_url=filing.readable_url,
        amends_accession_no=filing.amends_accession_no,
        amends_filed_at=filing.amends_filed_at,
        timeline_score=timeline_score_out(filing.form_type, score, items),
    )


def timeline_score_out(
    form_type: str, score: TimelineScore | None, items: Sequence[str] | None
) -> TimelineScoreOut | None:
    """The score as the API shows it, worded now (filings_common.unusual). None without a
    percentile: a surprise measured against a nearly empty history means nothing."""
    if score is None or score.percentile is None:
        return None
    unusual = is_unusual(form_type, score.percentile)
    return TimelineScoreOut(
        unusual=unusual,
        percentile=score.percentile,
        compared_with=score.compared_with,
        event=score.token,
        expected_per_year=score.expected_per_year,
        reason=reason(score.token, score.expected_per_year, score.percentile, score.compared_with),
        follows=follows_out(score.token, items or ()) if unusual else None,
    )


def follows_out(event: str, items: Sequence[str]) -> FollowsOut | None:
    """What tended to come after filings of this kind (filings_common.follows)."""
    found = follows.after(event, items)
    if found is None:
        return None
    return FollowsOut(
        filings=found.filings,
        cases=found.cases,
        companies=found.companies,
        since=found.since,
        until=found.until,
        horizon_days=found.horizon_days,
        marked=follows.points_to(found) is not None,
        kinds=[
            FollowingKind(
                filing=kind.words,
                direction=kind.direction,
                share=kind.share,
                share_text=chance(kind.share),
                usual=kind.usual,
                usual_text=chance(kind.usual),
            )
            for kind in found.kinds
        ],
    )


def reporting_owners_out(
    names: Sequence[str],
    ciks: Sequence[int] | None,
    relationships: Sequence[Mapping[str, Any]] | None,
) -> list[ReportingOwnerOut]:
    """A Form 4's owners from its `form4_filings` row: names as filed, then CIKs and
    relationships in the same order (each NULL on rows saved before it was stored)."""
    return [
        ReportingOwnerOut(
            cik=cik, name=name, display_name=display_name(name), **_relationship_fields(role)
        )
        for name, cik, role in zip(
            names, _per_owner(ciks, names), _per_owner(relationships, names), strict=True
        )
    ]


def _per_owner[T](values: Sequence[T] | None, names: Sequence[str]) -> Sequence[T | None]:
    return values if values is not None and len(values) == len(names) else [None] * len(names)


def _relationship_fields(stored: Mapping[str, Any] | None) -> dict[str, Any]:
    if stored is None:
        return dict.fromkeys(["relationship", *OwnerRelationship.model_fields])
    relationship = OwnerRelationship.model_validate(stored)
    return {"relationship": relationship_label(relationship), **relationship.model_dump()}


def company_by_ticker(session: Session, ticker: str) -> Company | None:
    """Case-insensitive, with a dot or a dash as the class separator (BRK.B or BRK-B).

    Two companies can have one ticker: when a company reorganizes under a new CIK, SEC's map
    gives the new one the ticker, and the old one keeps it in our table (its filings are still
    here). The watchlist's comes first, then the one the map listed last."""
    normalized = ticker.strip().upper().replace(".", "-")  # BRK.B -> BRK-B, as SEC writes it
    return session.scalars(
        sa.select(Company)
        .where(Company.ticker == normalized)
        .order_by(Company.on_watchlist.desc(), Company.updated_at.desc(), Company.cik)
        .limit(1)
    ).first()
