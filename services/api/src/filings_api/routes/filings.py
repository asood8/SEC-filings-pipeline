from datetime import date, timedelta
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Path, Query

from filings_api.pagination import decode_cursor, encode_cursor
from filings_api.queries import (
    CikFilter,
    FollowedFilter,
    ItemFilter,
    SessionDep,
    Since,
    Until,
    UnusualFilter,
    check_dates,
    filing_select,
    marked_clause,
    reporting_owners_out,
    reports_item,
    to_filing_out,
)
from filings_api.schemas import (
    ExhibitOut,
    FilingDetail,
    FilingOut,
    Form4Details,
    Form4TransactionOut,
    InvestorCallOut,
    Page,
    SummaryOut,
)
from filings_common.amendments import matching_forms
from filings_common.db import (
    Filing,
    FilingExhibit,
    Form4Filing,
    Form4Transaction,
    Form8KFiling,
    Summary,
)
from filings_common.edgar import archive_url
from filings_common.names import company_name
from filings_common.summaries import FilingSummary
from filings_common.unusual import unusual_clause

router = APIRouter(tags=["filings"])

ACCESSION_PATTERN = r"^\d{10}-\d{2}-\d{6}$"
NEARBY_DAYS = 14
NEARBY_LIMIT = 10


@router.get("/filings", summary="Latest filings, newest first")
def list_filings(
    session: SessionDep,
    cik: CikFilter = None,
    form_type: Annotated[
        str | None,
        Query(description="A form and its amendments (4: Form 4s and 4/As), or an amendment."),
    ] = None,
    item: ItemFilter = None,
    unusual: UnusualFilter = False,
    followed: FollowedFilter = False,
    since: Since = None,
    until: Until = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: str | None = None,
) -> Page[FilingOut]:
    check_dates(since, until)
    query = filing_select().order_by(Filing.filed_at.desc(), Filing.accession_no.desc())
    if cik is not None:
        query = query.where(Filing.cik == cik)
    if form_type is not None:
        query = query.where(Filing.form_type.in_(matching_forms(form_type)))
    if item is not None:
        query = query.where(reports_item(item))
    if unusual:
        query = query.where(unusual_clause())
    if followed:
        query = query.where(marked_clause())
    if since is not None:
        query = query.where(Filing.filed_at >= since)
    if until is not None:
        query = query.where(Filing.filed_at <= until)
    if cursor is not None:
        filed_at, accession_no = decode_cursor(cursor, 2)
        try:
            after = date.fromisoformat(str(filed_at))
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid cursor") from None
        query = query.where(
            sa.tuple_(Filing.filed_at, Filing.accession_no) < sa.tuple_(after, str(accession_no))
        )
    rows = session.execute(query.limit(limit + 1)).all()
    items = [to_filing_out(*row) for row in rows[:limit]]
    more = len(rows) > limit
    next_cursor = encode_cursor(items[-1].filed_at, items[-1].accession_no) if more else None
    return Page(items=items, next_cursor=next_cursor)


@router.get("/filings/{accession_no}", summary="One filing with its current summary")
def get_filing(
    session: SessionDep, accession_no: Annotated[str, Path(pattern=ACCESSION_PATTERN)]
) -> FilingDetail:
    row = session.execute(filing_select().where(Filing.accession_no == accession_no)).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="filing not found")
    filing = row[0]
    summary = session.scalars(
        sa.select(Summary)
        .where(Summary.accession_no == accession_no)
        .order_by(Summary.created_at.desc(), Summary.id.desc())
        .limit(1)
    ).first()
    form4 = session.get(Form4Filing, accession_no)
    transactions = (
        session.scalars(
            sa.select(Form4Transaction)
            .where(Form4Transaction.accession_no == accession_no)
            .order_by(Form4Transaction.line)
        ).all()
        if form4 is not None
        else []
    )
    form8k = session.get(Form8KFiling, accession_no)
    exhibits = session.scalars(
        sa.select(FilingExhibit)
        .where(FilingExhibit.accession_no == accession_no)
        .order_by(FilingExhibit.sequence)
    ).all()
    # Context: what else the company filed around then (an 8-K's results, then insiders' sales).
    window = timedelta(days=NEARBY_DAYS)
    nearby = session.execute(
        filing_select()
        .where(
            Filing.cik == filing.cik,
            Filing.accession_no != accession_no,
            Filing.filed_at.between(filing.filed_at - window, filing.filed_at + window),
        )
        .order_by(
            sa.func.abs(Filing.filed_at - filing.filed_at),  # days apart
            Filing.filed_at.desc(),
            Filing.accession_no.desc(),
        )
        .limit(NEARBY_LIMIT)
    ).all()
    amendments = session.execute(
        filing_select()
        .where(Filing.amends_accession_no == accession_no)
        .order_by(Filing.filed_at, Filing.accepted_at, Filing.accession_no)
    ).all()
    original = (
        session.execute(
            filing_select().where(Filing.accession_no == filing.amends_accession_no)
        ).one_or_none()
        if filing.amends_accession_no is not None
        else None
    )
    return FilingDetail(
        **to_filing_out(*row).model_dump(),
        summary=(
            SummaryOut(
                **FilingSummary.model_validate(summary.summary).model_dump(),
                provider=summary.provider,
                model=summary.model,
                prompt_version=summary.prompt_version,
                created_at=summary.created_at,
                ungrounded_numbers=summary.ungrounded_numbers,
                ungrounded_names=summary.ungrounded_names,
            )
            if summary is not None
            else None
        ),
        form4=(
            Form4Details(
                period_of_report=form4.period_of_report,
                issuer_cik=form4.issuer_cik,
                issuer_name=company_name(form4.issuer_name),
                issuer_ticker=form4.issuer_ticker,
                reporting_owners=reporting_owners_out(
                    form4.reporting_owners,
                    form4.reporting_owner_ciks,
                    form4.reporting_owner_relationships,
                ),
                transaction_codes=form4.transaction_codes,
                is_10b5_1=form4.is_10b5_1,
                transactions=[Form4TransactionOut.model_validate(t) for t in transactions],
            )
            if form4 is not None
            else None
        ),
        items=form8k.items if form8k is not None else None,
        investor_call=(
            InvestorCallOut.model_validate(form8k.investor_call)
            if form8k is not None and form8k.investor_call is not None
            else None
        ),
        exhibits=[
            ExhibitOut(
                type=e.exhibit_type,
                filename=e.filename,
                sec_url=archive_url(filing.cik, accession_no, e.filename),
            )
            for e in exhibits
        ],
        nearby=sorted(
            (to_filing_out(*row) for row in nearby),
            key=lambda f: (f.filed_at, f.accession_no),
            reverse=True,
        ),
        amends=to_filing_out(*original) if original is not None else None,
        amended_by=[to_filing_out(*row) for row in amendments],
    )
