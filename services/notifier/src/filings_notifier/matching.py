"""Which subscriptions an alert goes to.

A filing's (`filing_subscriptions`):
- A subscription matches if it follows the filing's company, or, for a Form 4, the issuer whose
  stock was traded (following Lennar catches Berkshire's Form 4 about buying Lennar), and if its
  form types include the filing's (empty means all). An amendment counts as its form: Form 4
  alerts include Form 4/As, 8-K alerts 8-K/As (ADR-0021).
- A Form 4/A that restates its original's trades unchanged (a power of attorney attached, say)
  alerts nobody; it is still stored and shown.
- Alerts are about new filings: a subscription only matches filings discovered after it was
  created. Otherwise replaying the topic would send a new subscription every past filing.
- An unusual-only alert matches only a filing the timeline model found unusual for its company
  (filings_common.unusual, ADR-0024); with no company and no query, every unusual watchlist
  filing.
- Keyword alerts and alerts on every company also skip a filing discovered more than
  KEYWORD_ALERT_MAX_DELAY_DAYS after it was filed: when a company joins the watchlist, its past
  month of filings arrives at once, and nobody wants a month of old news. A company's own
  subscribers can't predate its joining, and after an outage they still get what they missed.

An earnings call's (`call_subscriptions`): below. The website's alert preview (the API's
routes/subscriptions.py) applies the same rules to past filings and calls.
"""

import logging
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from filings_common.alert_filters import CALL_QA, TradeLine, trade_lines, wants_8k, wants_form4
from filings_common.amendments import base_form, changes_nothing
from filings_common.db import (
    CallSummary,
    CallTranscript,
    FilingSearch,
    Form4Filing,
    Form8KFiling,
    Subscription,
)
from filings_notifier.channels import Alert

logger = logging.getLogger(__name__)

# Filings discovered longer than this after their filing date alert no keyword alert, nor any
# alert on every company (above).
KEYWORD_ALERT_MAX_DELAY_DAYS = 3


def filing_subscriptions(
    session: Session, alert: Alert, cik: int, discovered_at: datetime
) -> list[int]:
    """The subscriptions to alert about a filing, found under company `cik`."""
    if alert.form_type == "4/A" and changes_nothing(session, alert.accession_no):
        logger.info("%s changes no reported trade; nobody is alerted", alert.accession_no)
        return []
    ciks = {cik}
    form4 = session.get(Form4Filing, alert.accession_no)
    if form4 is not None:
        ciks.add(form4.issuer_cik)
    query = (
        sa.select(
            Subscription.id,
            Subscription.form4_trades,
            Subscription.form4_min_value,
            Subscription.form8k_items,
        )
        .where(
            # A company's subscriptions, and keyword or unusual-only alerts on every company
            # (cik NULL).
            Subscription.cik.in_(ciks) | Subscription.cik.is_(None),
            # Keyword alerts: the filing's search document must match the query.
            Subscription.query.is_(None)
            | sa.exists().where(
                FilingSearch.accession_no == alert.accession_no,
                FilingSearch.tsv.op("@@")(
                    sa.func.websearch_to_tsquery("english", Subscription.query)
                ),
            ),
            Subscription.created_at <= discovered_at,
            # No form types means all of them; otherwise the filing's (or, for an
            # amendment, the form it amends) must be listed.
            (sa.func.cardinality(Subscription.form_types) == 0)
            | Subscription.form_types.overlap(
                sorted({alert.form_type, base_form(alert.form_type)})
            ),
        )
        .order_by(Subscription.id)
    )
    if alert.unusual is None:
        query = query.where(Subscription.unusual_only.is_(False))
    if discovered_at.date() - alert.filed_at > timedelta(days=KEYWORD_ALERT_MAX_DELAY_DAYS):
        query = query.where(Subscription.query.is_(None), Subscription.cik.is_not(None))
    rows = session.execute(query).all()
    if form4 is None:
        # 8-K item filters (filings_common.alert_filters); other forms have no items.
        form8k = session.get(Form8KFiling, alert.accession_no)
        filing_items = form8k.items if form8k is not None else []
        return [
            row.id for row in rows if form8k is None or wants_8k(row.form8k_items, filing_items)
        ]
    # Form 4 filters (filings_common.alert_filters): read the trade lines once, if needed.
    lines: list[TradeLine] | None = None
    wanted = []
    for row in rows:
        if row.form4_trades != "all" or row.form4_min_value is not None:
            if lines is None:
                lines = trade_lines(session, [alert.accession_no])[alert.accession_no]
            if not wants_form4(row.form4_trades, row.form4_min_value, lines):
                continue
        wanted.append(row.id)
    return wanted


def call_subscriptions(
    session: Session, transcript: CallTranscript, summary: CallSummary
) -> list[int]:
    """The subscriptions to alert about an earnings call's Q&A: those that follow the company and
    want it (alert_filters.CALL_QA among their form types, or no form types: every form), created
    before the summary was written (ADR-0022). Keyword alerts match filings' search documents,
    which calls don't have, so they aren't alerted, and nor are unusual-only alerts: calls aren't
    scored."""
    return list(
        session.scalars(
            sa.select(Subscription.id)
            .where(
                Subscription.cik == transcript.cik,
                Subscription.query.is_(None),
                Subscription.unusual_only.is_(False),
                Subscription.created_at <= summary.created_at,
                (sa.func.cardinality(Subscription.form_types) == 0)
                | Subscription.form_types.contains([CALL_QA]),
            )
            .order_by(Subscription.id)
        )
    )
