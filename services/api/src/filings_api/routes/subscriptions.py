"""The signed-in user's alert subscriptions: list, create, change, delete, and preview.

A subscription alerts one target (a Discord or Slack webhook, or the account's own email address)
about new filings of one watchlist company, optionally only some forms. A keyword alert has a
`query` too: only filings whose summary matches it, of one company or of every watchlist company.

- Every query is scoped to the caller: someone else's subscription answers 404, exactly like a
  missing one, so ids reveal nothing.
- Writes lock the user's row first (`SELECT ... FOR UPDATE`), so one user's writes run one at a
  time: concurrent requests can't both slip under the cap or past the duplicate check.
- Webhook URLs contain a secret token, so responses mask them and they are never logged.
- Responses are per user, so they carry `Cache-Control: no-store`.
"""

from collections.abc import Iterable
from datetime import date, datetime, timedelta
from typing import Annotated, Any

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session

from filings_api.auth import CurrentUser
from filings_api.queries import SessionDep, company_by_ticker, filing_select, to_filing_out
from filings_api.schemas import (
    AlertPreview,
    AlertPreviewQuery,
    CallPreviewOut,
    CompanyRef,
    DeliveryOut,
    Destination,
    SubscriptionBatch,
    SubscriptionBatchOut,
    SubscriptionCreate,
    SubscriptionOut,
    SubscriptionUpdate,
)
from filings_common.alert_filters import (
    CALL_QA,
    OPEN_MARKET_CODES,
    TradeLine,
    wants_8k,
    wants_form4,
)
from filings_common.amendments import changes_nothing, with_amendments
from filings_common.db import (
    CallSummary,
    CallTranscript,
    Channel,
    Company,
    Filing,
    FilingSearch,
    FilingStatus,
    Form4Filing,
    Form4Transaction,
    Notification,
    NotificationStatus,
    Subscription,
    User,
)
from filings_common.names import company_name
from filings_common.parsed import EASTERN
from filings_common.targets import masked_target, target_is_valid
from filings_common.unusual import unusual_clause

# Per user. Keeps the list short enough to need no pages, and bounds one account's alert fan-out.
MAX_SUBSCRIPTIONS = 25

PREVIEW_ITEMS = 10
PREVIEW_CANDIDATES = 1000  # filings checked at most, newest first

NO_STORE = {"Cache-Control": "no-store"}
UNIQUE_VIOLATION = "23505"  # Postgres SQLSTATE

# Ids are Postgres bigints: a larger number would be a database error rather than a clean 422.
SubscriptionId = Annotated[int, Path(ge=1, le=2**63 - 1)]


def _email_alerts(request: Request) -> bool:
    """Whether this site sends email (ApiSettings.email_alerts)."""
    return bool(request.app.state.email_alerts)


EmailAlerts = Annotated[bool, Depends(_email_alerts)]

# What a valid webhook URL looks like, for error messages (the patterns are in filings_common).
WEBHOOK_SHAPES = {
    Channel.DISCORD: "a Discord webhook URL, https://discord.com/api/webhooks/<id>/<token>",
    Channel.SLACK: "a Slack webhook URL, https://hooks.slack.com/services/<team>/<id>/<token>",
}


def _no_store(response: Response) -> None:
    response.headers.update(NO_STORE)


router = APIRouter(tags=["subscriptions"], dependencies=[Depends(_no_store)])


def _error(status_code: int, detail: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail=detail, headers=NO_STORE)


def _duplicate(subject: str) -> HTTPException:
    return _error(409, f"you already have a subscription to {subject} with this channel and target")


def _subject(company: Company | None, query: str | None) -> str:
    """What a subscription is about, for messages: "AAPL", "filings mentioning “buyback”", or
    "every company" (unusual-only alerts on the watchlist)."""
    if query is None:
        return company.ticker if company is not None else "every company"
    mentioning = f"filings mentioning \u201c{query}\u201d"
    return f"{company.ticker} {mentioning}" if company is not None else mentioning


def _watchlist_companies(session: Session, tickers: Iterable[str]) -> dict[int, Company]:
    """The watchlist companies `tickers` name, by CIK: 422 for an unknown ticker or one off the
    watchlist (filings, and so alerts, are only collected for watchlist companies)."""
    companies: dict[int, Company] = {}
    unknown, unwatched = [], []
    for ticker in tickers:
        company = company_by_ticker(session, ticker)
        if company is None:
            unknown.append(ticker.strip())
        elif not company.on_watchlist:
            unwatched.append(company.ticker)
        else:
            companies.setdefault(company.cik, company)
    if unknown:
        raise _error(422, f"unknown ticker(s): {', '.join(unknown)}")
    if unwatched:
        raise _error(
            422,
            f"not on the watchlist (filings, and so alerts, are only collected for watchlist "
            f"companies): {', '.join(unwatched)}",
        )
    return companies


def _checked_query(session: Session, query: str) -> str:
    """A query that can match something: one of only stop words ("the") never does."""
    nodes = session.scalar(
        sa.select(sa.func.numnode(sa.func.websearch_to_tsquery("english", query)))
    )
    if not nodes:
        raise _error(422, f"the query \u201c{query}\u201d has no searchable words")
    # One that an empty document matches says only what to leave out ("-routine", "x OR -y").
    if session.scalar(
        sa.select(sa.literal("").op("@@")(sa.func.websearch_to_tsquery("english", query)))
    ):
        raise _error(
            422, f"the query \u201c{query}\u201d matches nearly everything: add a word to look for"
        )
    return query


def _subscription_out(
    subscription: Subscription, company: Company | None, last: Notification | None = None
) -> SubscriptionOut:
    return SubscriptionOut(
        id=subscription.id,
        company=None
        if company is None
        else CompanyRef(cik=company.cik, ticker=company.ticker, name=company.name),
        query=subscription.query,
        form_types=subscription.form_types,
        form4_trades=subscription.form4_trades,
        form4_min_value=subscription.form4_min_value,
        form8k_items=subscription.form8k_items,
        unusual_only=subscription.unusual_only,
        channel=subscription.channel,
        target=masked_target(subscription.channel, subscription.target),
        created_at=subscription.created_at,
        last_delivery=None
        if last is None
        else DeliveryOut(
            status=last.status.value,
            accession_no=last.accession_no,
            call_id=last.transcript_id,
            at=last.sent_at or last.updated_at,
            error=last.last_error if last.status is not NotificationStatus.SENT else None,
        ),
    )


def _last_deliveries(session: Session, subscription_ids: list[int]) -> dict[int, Notification]:
    """Each subscription's most recent notification, in one query."""
    if not subscription_ids:
        return {}
    latest = session.scalars(
        sa.select(Notification)
        .where(Notification.subscription_id.in_(subscription_ids))
        .order_by(Notification.subscription_id, Notification.id.desc())
        .ext(distinct_on(Notification.subscription_id))
    )
    return {notification.subscription_id: notification for notification in latest}


def _own_subscription(
    session: Session, user: User, subscription_id: int
) -> tuple[Subscription, Company | None]:
    row = session.execute(
        sa.select(Subscription, Company)
        .outerjoin(Company, Company.cik == Subscription.cik)
        .where(Subscription.id == subscription_id, Subscription.user_id == user.id)
    ).one_or_none()
    if row is None:
        raise _error(404, "subscription not found")
    subscription, company = row
    return subscription, company


def _lock_user(session: Session, user: User) -> User:
    """Lock the user's row and re-read it, so checks see its current email: a concurrent
    sign-in may have changed it (and moved the email alerts) since `current_user` loaded it."""
    return session.scalars(
        sa.select(User)
        .where(User.id == user.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one()


def _checked_target(user: User, channel: Channel, target: str | None, *, email_alerts: bool) -> str:
    """The target to store for `channel`, or 422.

    Email alerts only go to the account's own address, so nobody can point alerts at a stranger's
    inbox: an omitted target means that address, and any other address is refused. Where the site
    sends no email, new email alerts are refused.
    """
    if channel is Channel.EMAIL:
        if not email_alerts:
            raise _error(422, "email alerts aren't available on this site yet")
        if target is not None and target.strip().casefold() != user.email.casefold():
            raise _error(422, "email alerts can only go to your account's email address")
        if not target_is_valid(Channel.EMAIL, user.email):
            raise _error(422, "your account's email address can't receive alerts")
        return user.email
    if target is None:
        raise _error(422, f"target is required: {WEBHOOK_SHAPES[channel]}")
    target = target.strip()
    if not target_is_valid(channel, target):
        raise _error(422, f"target must be {WEBHOOK_SHAPES[channel]}")
    return target


def _check_not_duplicate(
    session: Session,
    user: User,
    company: Company | None,
    query: str | None,
    channel: Channel,
    target: str,
    *,
    excluding: int | None = None,
) -> None:
    """Like the unique constraint: no company (or no query) equals no company (no query)."""
    select = sa.select(Subscription.id).where(
        Subscription.user_id == user.id,
        Subscription.cik.is_not_distinct_from(company.cik if company is not None else None),
        Subscription.query.is_not_distinct_from(query),
        Subscription.channel == channel,
        Subscription.target == target,
    )
    if excluding is not None:
        select = select.where(Subscription.id != excluding)
    if session.scalars(select.limit(1)).first() is not None:
        raise _duplicate(_subject(company, query))


def _commit(session: Session, subject: str | None) -> None:
    """Commit. The unique constraint on (user_id, cik, query, channel, target) backs up the
    duplicate check, e.g. against rows written outside the API: a violation is a 409 too."""
    try:
        session.commit()
    except sa.exc.IntegrityError as exc:
        session.rollback()
        if getattr(exc.orig, "sqlstate", None) == UNIQUE_VIOLATION:
            if subject is None:
                raise _error(409, "a subscription was added at the same time; try again") from None
            raise _duplicate(subject) from None
        raise


def _count(session: Session, user: User) -> int:
    return session.execute(
        sa.select(sa.func.count()).select_from(Subscription).where(Subscription.user_id == user.id)
    ).scalar_one()


@router.get(
    "/subscriptions",
    summary="Your subscriptions",
    description=f"Oldest first. At most {MAX_SUBSCRIPTIONS}, so there are no pages.",
)
def list_subscriptions(session: SessionDep, user: CurrentUser) -> list[SubscriptionOut]:
    rows = session.execute(
        sa.select(Subscription, Company)
        .outerjoin(Company, Company.cik == Subscription.cik)
        .where(Subscription.user_id == user.id)
        .order_by(Subscription.id)
    ).all()
    last = _last_deliveries(session, [subscription.id for subscription, _ in rows])
    return [_subscription_out(s, company, last.get(s.id)) for s, company in rows]


@router.post(
    "/subscriptions",
    status_code=201,
    summary="Subscribe to a company's filings",
    description=(
        "Alerts are available for watchlist companies. For email, `target` defaults to your "
        f"account's address, the only one allowed. At most {MAX_SUBSCRIPTIONS} per account."
    ),
)
def create_subscription(
    session: SessionDep, user: CurrentUser, body: SubscriptionCreate, email_alerts: EmailAlerts
) -> SubscriptionOut:
    company = None
    if body.ticker is not None:
        company = company_by_ticker(session, body.ticker)
        if company is None:
            raise _error(422, f"unknown ticker: {body.ticker}")
        if not company.on_watchlist:
            raise _error(
                422,
                f"{company.ticker} is not on the watchlist; filings (and so alerts) are only "
                "collected for watchlist companies",
            )
    query = _checked_query(session, body.query) if body.query is not None else None
    user = _lock_user(session, user)
    target = _checked_target(user, body.channel, body.target, email_alerts=email_alerts)
    if _count(session, user) >= MAX_SUBSCRIPTIONS:
        raise _error(
            409, f"you have the maximum of {MAX_SUBSCRIPTIONS} subscriptions; delete one first"
        )
    _check_not_duplicate(session, user, company, query, body.channel, target)
    subscription = Subscription(
        user_id=user.id,
        cik=company.cik if company is not None else None,
        query=query,
        form_types=body.form_types,
        form4_trades=body.form4_trades,
        form4_min_value=body.form4_min_value,
        form8k_items=body.form8k_items,
        unusual_only=body.unusual_only,
        channel=body.channel,
        target=target,
    )
    session.add(subscription)
    _commit(session, _subject(company, query))
    return _subscription_out(subscription, company)


def _batch_target(
    session: Session, user: User, destination: Destination, *, email_alerts: bool
) -> str:
    """The target to store for one destination of a batch, or 422."""
    if destination.target_from is None or destination.channel is Channel.EMAIL:
        return _checked_target(
            user, destination.channel, destination.target, email_alerts=email_alerts
        )
    if destination.target is not None:
        raise _error(422, "give either target or target_from, not both")
    source = session.scalars(
        sa.select(Subscription).where(
            Subscription.id == destination.target_from, Subscription.user_id == user.id
        )
    ).one_or_none()
    if source is None or source.channel is not destination.channel:
        raise _error(
            422, f"target_from must be one of your {destination.channel.value} subscriptions"
        )
    return source.target


@router.post(
    "/subscriptions/batch",
    status_code=201,
    summary="Subscribe to several companies and destinations at once",
    description=(
        "Creates every combination of `tickers` and `destinations`, all or nothing. Combinations "
        "you already have are left unchanged and listed in `existing`. A webhook can be reused "
        "from an existing subscription with `target_from`. The "
        f"{MAX_SUBSCRIPTIONS}-subscription limit applies to the total."
    ),
)
def create_subscriptions(
    session: SessionDep, user: CurrentUser, body: SubscriptionBatch, email_alerts: EmailAlerts
) -> SubscriptionBatchOut:
    companies = _watchlist_companies(session, body.tickers)
    query = _checked_query(session, body.query) if body.query is not None else None
    # No tickers (with a query or unusual only): one alert on every company per destination.
    subjects: list[Company | None] = list(companies.values()) or [None]

    user = _lock_user(session, user)
    targets = list(
        dict.fromkeys(
            (d.channel, _batch_target(session, user, d, email_alerts=email_alerts))
            for d in body.destinations
        )
    )
    existing = {
        (subscription.cik, subscription.query, subscription.channel, subscription.target): (
            subscription
        )
        for subscription in session.scalars(
            sa.select(Subscription).where(
                Subscription.user_id == user.id,
                Subscription.cik.in_(companies) if companies else Subscription.cik.is_(None),
            )
        )
    }
    created: list[tuple[Subscription, Company | None]] = []
    already: list[tuple[Subscription, Company | None]] = []
    for company in subjects:
        cik = company.cik if company is not None else None
        for channel, target in targets:
            if match := existing.get((cik, query, channel, target)):
                already.append((match, company))
            else:
                subscription = Subscription(
                    user_id=user.id,
                    cik=cik,
                    query=query,
                    form_types=list(body.form_types),
                    form4_trades=body.form4_trades,
                    form4_min_value=body.form4_min_value,
                    form8k_items=list(body.form8k_items),
                    unusual_only=body.unusual_only,
                    channel=channel,
                    target=target,
                )
                created.append((subscription, company))
    total = _count(session, user) + len(created)
    if total > MAX_SUBSCRIPTIONS:
        raise _error(
            409,
            f"that would make {total} subscriptions, over the maximum of {MAX_SUBSCRIPTIONS}; "
            "choose fewer or delete some first",
        )
    session.add_all(subscription for subscription, _ in created)
    _commit(session, None)
    return SubscriptionBatchOut(
        created=[_subscription_out(s, company) for s, company in created],
        existing=[_subscription_out(s, company) for s, company in already],
    )


def _today() -> date:
    return datetime.now(EASTERN).date()


def _trade_lines(session: Session, accession_nos: list[str]) -> dict[str, list[TradeLine]]:
    """Form 4s' open-market stock trades, the only lines the filters look at (as the notifier
    reads them)."""
    lines: dict[str, list[TradeLine]] = {accession_no: [] for accession_no in accession_nos}
    for row in session.execute(
        sa.select(
            Form4Transaction.accession_no,
            Form4Transaction.code,
            Form4Transaction.shares,
            Form4Transaction.price_per_share,
        ).where(
            Form4Transaction.accession_no.in_(accession_nos),
            Form4Transaction.is_derivative.is_(False),
            Form4Transaction.code.in_(sorted(OPEN_MARKET_CODES)),
        )
    ):
        lines[row.accession_no].append(TradeLine(row.code, row.shares, row.price_per_share))
    return lines


@router.get(
    "/subscriptions/preview",
    summary="Which recent filings and earnings calls an alert would have sent",
    description=(
        "Takes an alert's settings, as `POST /subscriptions/batch` does but without destinations, "
        "and lists the summarized filings of the last `days` it would have alerted about, newest "
        "first, matched as the notifier matches them, and likewise the earnings calls whose Q&A "
        "was summarized. Saves nothing; needs sign-in, like every alert route."
    ),
)
def preview_alert(
    session: SessionDep, user: CurrentUser, params: Annotated[AlertPreviewQuery, Query()]
) -> AlertPreview:
    companies = _watchlist_companies(session, params.tickers)
    since = _today() - timedelta(days=params.days)
    query = (
        filing_select()
        .add_columns(Form4Filing.accession_no.label("form4"))
        .outerjoin(Form4Filing, Form4Filing.accession_no == Filing.accession_no)
        # Alerts go out once a filing is summarized (ready), and stay sent (notified).
        .where(
            Filing.status.in_([FilingStatus.READY, FilingStatus.NOTIFIED]),
            Filing.filed_at >= since,
        )
        .order_by(Filing.filed_at.desc(), Filing.accession_no.desc())
        .limit(PREVIEW_CANDIDATES + 1)
    )
    if companies:  # a company's alerts include Form 4s others file about it, as the issuer
        query = query.where(Filing.cik.in_(companies) | Form4Filing.issuer_cik.in_(companies))
    if params.form_types:  # amendments count as their form, as in the notifier
        query = query.where(Filing.form_type.in_(with_amendments(params.form_types)))
    if params.query is not None:
        words = _checked_query(session, params.query)
        query = query.where(
            FilingSearch.tsv.op("@@")(sa.func.websearch_to_tsquery("english", words))
        )
    if params.unusual_only:
        query = query.where(unusual_clause())
    rows = session.execute(query).all()
    capped = len(rows) > PREVIEW_CANDIDATES
    rows = rows[:PREVIEW_CANDIDATES]

    # The same filters as the notifier (filings_common.alert_filters).
    form4_filtered = params.form4_trades != "all" or params.form4_min_value is not None
    lines = _trade_lines(session, [r.form4 for r in rows if r.form4]) if form4_filtered else {}

    def wanted(row: Any) -> bool:
        if row[0].form_type == "4/A" and changes_nothing(session, row.form4):
            return False  # the notifier alerts nobody about it
        if row.form4 is not None:
            return not form4_filtered or wants_form4(
                params.form4_trades, params.form4_min_value, lines[row.form4]
            )
        items = row.form8k_items
        return items is None or wants_8k(params.form8k_items, items)

    matches = [row for row in rows if wanted(row)]
    calls_matched, calls = _call_preview(session, params, list(companies), since)
    return AlertPreview(
        since=since,
        matched=len(matches),
        capped=capped,
        items=[to_filing_out(*row[:6]) for row in matches[:PREVIEW_ITEMS]],
        calls_matched=calls_matched,
        calls=calls,
    )


def _call_preview(
    session: Session, params: AlertPreviewQuery, ciks: list[int], since: date
) -> tuple[int, list[CallPreviewOut]]:
    """The summarized earnings calls since `since` that the alert would have sent, as the notifier
    matches them (filings_notifier.handler.CallNotificationHandler): the alert follows the
    company, isn't a keyword alert, and takes every form or earnings-call Q&A. Their count and
    the newest few, each with its current summary's headline. Calls aren't scored, so an
    unusual-only alert gets none."""
    if params.query is not None or params.unusual_only or not ciks:
        return 0, []
    if params.form_types and CALL_QA not in params.form_types:
        return 0, []
    current = (
        sa.select(
            CallSummary.transcript_id, CallSummary.takeaways["headline"].astext.label("headline")
        )
        .order_by(CallSummary.transcript_id, CallSummary.created_at.desc(), CallSummary.id.desc())
        .ext(distinct_on(CallSummary.transcript_id))
        .subquery()
    )
    rows = session.execute(
        sa.select(
            CallTranscript.id,
            Company.ticker,
            Company.name,
            CallTranscript.call_date,
            current.c.headline,
        )
        .join(current, current.c.transcript_id == CallTranscript.id)
        .join(Company, Company.cik == CallTranscript.cik)
        .where(CallTranscript.cik.in_(ciks), CallTranscript.call_date >= since)
        .order_by(CallTranscript.call_date.desc(), CallTranscript.id.desc())
    ).all()
    return len(rows), [
        CallPreviewOut(
            id=id_,
            ticker=ticker,
            company_name=company_name(name),
            call_date=day,
            headline=headline,
        )
        for id_, ticker, name, day, headline in rows[:PREVIEW_ITEMS]
    ]


@router.patch(
    "/subscriptions/{subscription_id}",
    summary="Change a subscription",
    description=(
        "Omitted fields keep their values. A new channel needs a new `target`, except email, "
        "which uses your account's address."
    ),
)
def update_subscription(
    session: SessionDep,
    user: CurrentUser,
    subscription_id: SubscriptionId,
    body: SubscriptionUpdate,
    email_alerts: EmailAlerts,
) -> SubscriptionOut:
    user = _lock_user(session, user)
    subscription, company = _own_subscription(session, user, subscription_id)
    channel = body.channel or subscription.channel
    if body.target is None and channel == subscription.channel:
        target = subscription.target  # unchanged
    else:
        target = _checked_target(user, channel, body.target, email_alerts=email_alerts)
    if (channel, target) != (subscription.channel, subscription.target):
        _check_not_duplicate(
            session,
            user,
            company,
            subscription.query,
            channel,
            target,
            excluding=subscription.id,
        )

    if body.form_types is not None:
        subscription.form_types = list(body.form_types)
    if body.form4_trades is not None:
        subscription.form4_trades = body.form4_trades
    if "form4_min_value" in body.model_fields_set:  # null removes the minimum
        subscription.form4_min_value = body.form4_min_value
    if body.form8k_items is not None:
        subscription.form8k_items = list(body.form8k_items)
    if body.unusual_only is not None:
        if not body.unusual_only and company is None and subscription.query is None:
            raise _error(
                422, "an alert on every company needs a query or unusual_only; delete it instead"
            )
        subscription.unusual_only = body.unusual_only
    subscription.channel, subscription.target = channel, target
    _commit(session, _subject(company, subscription.query))
    last = _last_deliveries(session, [subscription.id])
    return _subscription_out(subscription, company, last.get(subscription.id))


@router.delete(
    "/subscriptions/{subscription_id}",
    status_code=204,
    summary="Unsubscribe",
    description="Its alert history is deleted with it.",
)
def delete_subscription(
    session: SessionDep, user: CurrentUser, subscription_id: SubscriptionId
) -> None:
    deleted = session.scalars(
        sa.delete(Subscription)
        .where(Subscription.id == subscription_id, Subscription.user_id == user.id)
        .returning(Subscription.id)
    ).first()
    if deleted is None:
        raise _error(404, "subscription not found")
    session.commit()
