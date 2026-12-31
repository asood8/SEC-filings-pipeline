"""The latest summarized filings as an Atom feed, for feed readers and chat apps that follow
feeds (Slack's RSS app, for one): all watchlist filings, or one company's, or one form type's,
or only the unusual ones."""

import uuid
from datetime import UTC, datetime, time
from html import escape
from typing import Annotated, Literal

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query, Request, Response

from filings_api import atom
from filings_api.conditional import conditional_response
from filings_api.queries import (
    CikFilter,
    FollowedFilter,
    ItemFilter,
    SessionDep,
    UnusualFilter,
    filing_select,
    marked_clause,
    reports_item,
    timeline_score_out,
)
from filings_common.amendments import base_form, matching_forms
from filings_common.db import Company, Filing, Summary
from filings_common.names import company_name
from filings_common.parsed import EASTERN
from filings_common.summaries import DISCLAIMER, FilingSummary
from filings_common.unusual import unusual_clause

router = APIRouter(tags=["feeds"])

FEED_SIZE = 50


def _form_label(form_type: str) -> str:
    """ "Form 4", "Form 4/A"; 8-Ks are known by their number alone."""
    return f"Form {form_type}" if base_form(form_type) == "4" else form_type


def _public_url(request: Request) -> str:
    """The feed's own address as readers reach it: the proxy in front takes https and passes the
    request on as http, saying so in X-Forwarded-Proto."""
    forwarded = request.headers.get("X-Forwarded-Proto")
    if request.app.state.trust_proxy_headers and forwarded in ("http", "https"):
        return str(request.url.replace(scheme=forwarded))
    return str(request.url)


def _html(summary: FilingSummary, sec_url: str, unusual: str | None = None) -> str:
    """The summary's paragraphs and key points, why the filing is unusual if it is, then the
    filing's link and the disclaimer. Every piece is escaped: summaries are model output."""
    parts = [f"<p>{escape(p.strip())}</p>" for p in summary.summary.split("\n\n") if p.strip()]
    if summary.key_points:
        parts.append(
            "<ul>" + "".join(f"<li>{escape(k)}</li>" for k in summary.key_points) + "</ul>"
        )
    if unusual is not None:
        parts.append(f"<p><strong>Unusual for the company.</strong> {escape(unusual)}</p>")
    parts.append(f'<p><a href="{escape(sec_url)}">The filing on sec.gov</a></p>')
    parts.append(f"<p><small>{escape(DISCLAIMER)}</small></p>")
    return "".join(parts)


@router.get(
    "/feeds/filings.atom",
    summary="Latest filings as an Atom feed",
    response_class=Response,
    responses={
        200: {"content": {"application/atom+xml": {}}, "description": "An Atom feed."},
        404: {"description": "No company with that CIK."},
    },
)
def filings_feed(
    session: SessionDep,
    request: Request,
    cik: CikFilter = None,
    form_type: Annotated[Literal["4", "8-K"] | None, Query()] = None,
    item: ItemFilter = None,
    unusual: UnusualFilter = False,
    followed: FollowedFilter = False,
) -> Response:
    """The 50 latest filings that have a summary, newest first, each with its summary, key
    points, and a link to the filing on sec.gov. Paste the URL into a feed reader; `cik`,
    `form_type`, and `item` narrow it to one company, one form (with its amendments: 4/As are
    Form 4s), or 8-Ks reporting one item; `unusual` keeps only the filings the timeline model found
    unusual for their company, and `followed` only those of them that were often followed by some
    other filing."""
    parts = []
    if cik is not None:
        ticker = session.scalar(sa.select(Company.ticker).where(Company.cik == cik))
        if ticker is None:
            raise HTTPException(status_code=404, detail="company not found")
        parts.append(ticker)
    if item is not None:  # only 8-Ks report items
        parts.append(f"8-K item {item}")
    elif form_type is not None:
        parts.append(f"{_form_label(form_type)}s")
    if followed:  # unusual ones, all of them
        parts.append("unusual and often followed by another filing")
    elif unusual:
        parts.append("unusual only")
    title = "Filingwire" + (f": {', '.join(parts)}" if parts else "")

    current = (
        sa.select(Summary.summary, Summary.created_at)
        .where(Summary.accession_no == Filing.accession_no)
        .order_by(Summary.created_at.desc(), Summary.id.desc())
        .limit(1)
        .lateral("current_summary")
    )
    query = (
        filing_select()
        .add_columns(current.c.summary, current.c.created_at)
        .join(current, sa.true())  # filings without a summary yet are left out
        .order_by(Filing.filed_at.desc(), Filing.accession_no.desc())
        .limit(FEED_SIZE)
    )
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

    entries = []
    for filing, ticker, name, _, score, items, summary_json, summarized_at in session.execute(
        query
    ).all():
        summary = FilingSummary.model_validate(summary_json)
        scored = timeline_score_out(filing.form_type, score, items)
        published = filing.accepted_at or datetime.combine(filing.filed_at, time(), EASTERN)
        entries.append(
            atom.Entry(
                # Permanent and unique: EDGAR never moves a filing. The raw document's URL, as it
                # always was: a new id would make readers show every entry again.
                id=filing.primary_doc_url,
                title=f"{ticker} {_form_label(filing.form_type)}: {summary.headline}",
                published=published,
                updated=max(published, summarized_at),
                link=filing.readable_url,
                author=company_name(name),
                category=filing.form_type,
                html=_html(
                    summary,
                    filing.readable_url,
                    scored.reason if scored is not None and scored.unusual else None,
                ),
            )
        )
    # Stable whatever host or scheme the request came through, unlike the URL itself.
    view = f"filings?cik={cik or ''}&form_type={form_type or ''}"
    if item is not None:  # appended only when set, so the existing feeds keep their ids
        view += f"&item={item}"
    if unusual:
        view += "&unusual=true"
    if followed:
        view += "&followed=true"
    body = atom.feed(
        entries,
        id=f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, f'sec-filings:{view}')}",
        title=title,
        self_url=_public_url(request),
        updated=max((e.updated for e in entries), default=datetime.now(UTC)),
    )
    return conditional_response(request, body, media_type="application/atom+xml; charset=utf-8")
