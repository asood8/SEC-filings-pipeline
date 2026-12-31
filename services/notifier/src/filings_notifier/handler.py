"""Handle one `filings.ready` event: alert every matching subscription, once.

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
  filing. Every alert about an unusual filing says why.
- Keyword alerts and alerts on every company also skip a filing discovered more than
  KEYWORD_ALERT_MAX_DELAY_DAYS after it was filed: when a company joins the watchlist, its past
  month of filings arrives at once, and nobody wants a month of old news. A company's own
  subscribers can't predate its joining, and after an outage they still get what they missed.
- Each alert is a `notifications` row, unique per (subscription, filing). It is delivered inside
  a transaction that locks the row, and skipped unless still pending, so redeliveries, replays,
  and concurrent notifiers never alert a subscription twice about the same filing.
- A permanent failure (deleted webhook) marks that alert failed and moves on. A transient one
  leaves it pending with a time to try again (`retry_at`): filings_notifier.retries does, less and
  less often, until it goes out or GIVE_UP_AFTER has passed. The event itself is done, so one
  user's broken webhook never holds up the topic.
- Emails stay under two daily limits (EmailLimits): past either, an email waits in the same way.
- Once every alert is sent, failed, or waiting, the filing moves ready → notified.

A crash between a successful send and the commit can resend that one alert; webhooks offer no
idempotency keys, so that tiny window can't be closed.

Each delivery is a span with only the channel and the outcome: never the target (a secret webhook
URL or a personal email address), and errors by type only, since their messages can quote it. The
`filings.notifications` metric counts deliveries by the same channel and outcome.
"""

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Literal

import sqlalchemy as sa
from opentelemetry import trace
from opentelemetry.trace import Span
from pydantic import ValidationError
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from filings_common import metrics, telemetry, unsubscribe
from filings_common.alert_filters import (
    CALL_QA,
    OPEN_MARKET_CODES,
    TradeLine,
    alert_reason,
    wants_8k,
    wants_form4,
)
from filings_common.amendments import base_form, changes_nothing
from filings_common.consumer import PermanentError, Received
from filings_common.db import (
    CallSummary,
    CallTranscript,
    Channel,
    Company,
    EmailSend,
    Filing,
    FilingSearch,
    FilingStatus,
    Form4Filing,
    Form4Transaction,
    Form8KFiling,
    Notification,
    NotificationStatus,
    Subscription,
    Summary,
    TimelineScore,
)
from filings_common.events import CallSummarized, FilingReady, Topic
from filings_common.names import company_name
from filings_common.parsed import InvestorCall
from filings_common.summaries import FilingSummary
from filings_common.targets import target_is_valid
from filings_common.unusual import is_unusual, reason
from filings_notifier.channels import (
    Alert,
    DeliveryError,
    PermanentDeliveryError,
    Sender,
    UncertainDeliveryError,
)

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

# Filings discovered longer than this after their filing date alert no keyword alert, nor any
# alert on every company (above).
KEYWORD_ALERT_MAX_DELAY_DAYS = 3

# A pending alert is tried again a minute after its first failure, then after twice as long each
# time, up to an hour apart; after three days it is old news, and marked failed.
RETRY_FIRST = timedelta(minutes=1)
RETRY_MAX = timedelta(hours=1)
GIVE_UP_AFTER = timedelta(days=3)
# An email held by a daily limit costs nothing to look at again.
RETRY_OVER_LIMIT = timedelta(minutes=10)

DeliveryOutcome = Literal["sent", "failed", "retry", "over_limit", "already_settled"]


def retry_delay(attempts: int) -> timedelta:
    """How long after its `attempts`th failed attempt an alert is tried again."""
    doublings = min(attempts - 1, 10)  # far past RETRY_MAX already; keeps the number small
    return min(RETRY_FIRST * int(2**doublings), RETRY_MAX)


@dataclass(frozen=True)
class EmailLimits:
    """How many emails may go out in any 24 hours (a rolling day, so no calendar day can pass it
    either). Email Delivery bills past its free 100 a day; Oracle's quota caps it too, but doesn't
    report what it counts. The limit per account keeps one account from using up everyone's."""

    total: int
    per_user: int

    def reached(self, session: Session, user_id: int) -> str | None:
        """Why this account can't be emailed now, or None if it can."""
        total, own = session.execute(
            sa.select(sa.func.count(), sa.func.count().filter(EmailSend.user_id == user_id)).where(
                EmailSend.sent_at >= sa.func.now() - timedelta(days=1)
            )
        ).one()
        if total >= self.total:
            return f"the site's daily email limit ({self.total}) is reached"
        if own >= self.per_user:
            return f"your daily email limit ({self.per_user}) is reached"
        return None


class NotificationHandler:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        senders: Mapping[Channel, Sender],
        *,
        site_url: str | None = None,
        api_url: str | None = None,
        unsubscribe_secret: str | None = None,
        email_limits: EmailLimits | None = None,
    ) -> None:
        self._sessions = sessions
        self._senders = senders
        self._email_limits = email_limits
        # The website's address (ALERTS_SITE_URL): alerts link its page for the filing or call.
        self._site_url = site_url.rstrip("/") if site_url else None
        # Email alerts' one-click unsubscribe (ADR-0012): the API's address (ALERTS_API_URL) and
        # the secret that signs the links (UNSUBSCRIBE_SECRET). Without both, no links.
        self._api_url = api_url.rstrip("/") if api_url else None
        self._unsubscribe_secret = unsubscribe_secret
        metrics.start_at_zero(
            metrics.NOTIFICATIONS,
            (
                {metrics.ALERT_CHANNEL: channel.value, telemetry.OUTCOME: outcome}
                for channel in senders
                for outcome in metrics.NOTIFICATION_OUTCOMES
            ),
        )

    def __call__(self, received: Received) -> None:
        try:
            event = FilingReady.model_validate_json(received.value)
        except ValidationError as exc:
            raise PermanentError(f"invalid {Topic.FILINGS_READY} event: {exc}") from exc
        telemetry.tag_filing(event.accession_no, form_type=event.form_type, cik=event.cik)

        with self._sessions() as session:
            summary = session.get(Summary, event.summary_id)
            found = self._alert(session, event.accession_no, summary)
            if found is None:
                raise PermanentError(f"no filing or summary for {event.accession_no}")
            alert, discovered_at = found
            subscription_ids = self._matching_subscriptions(
                session, alert, event.cik, discovered_at
            )

        outcomes = [self.deliver(sid, alert) for sid in subscription_ids]
        with self._sessions.begin() as session:
            session.execute(
                sa.update(Filing)
                .where(
                    Filing.accession_no == event.accession_no, Filing.status == FilingStatus.READY
                )
                .values(status=FilingStatus.NOTIFIED, updated_at=sa.func.now())
            )
        _log_outcomes(event.accession_no, outcomes)

    def pending_alert(self, session: Session, notification: Notification) -> Alert | None:
        """A pending notification's alert again, from the filing's newest summary."""
        summary = session.scalars(
            sa.select(Summary)
            .where(Summary.accession_no == notification.accession_no)
            .order_by(Summary.id.desc())
            .limit(1)
        ).one_or_none()
        found = self._alert(session, str(notification.accession_no), summary)
        return found[0] if found is not None else None

    def _alert(
        self, session: Session, accession_no: str, summary: Summary | None
    ) -> tuple[Alert, datetime] | None:
        """The alert to send, and when the filing was discovered."""
        row = session.execute(
            sa.select(Filing, Company)
            .join(Company, Company.cik == Filing.cik)
            .where(Filing.accession_no == accession_no)
        ).one_or_none()
        if row is None or summary is None:
            return None
        filing, company = row
        content = FilingSummary.model_validate(summary.summary)
        form8k = session.get(Form8KFiling, filing.accession_no)  # None unless an 8-K
        score = session.get(TimelineScore, filing.accession_no)  # saved when it was parsed
        alert = Alert(
            accession_no=filing.accession_no,
            company_name=company_name(company.name),
            ticker=company.ticker,
            form_type=filing.form_type,
            filed_at=filing.filed_at,
            headline=content.headline,
            summary=content.summary,
            key_points=content.key_points,
            url=filing.readable_url,
            investor_call=(
                InvestorCall.model_validate(form8k.investor_call)
                if form8k is not None and form8k.investor_call is not None
                else None
            ),
            page_url=self._page(f"filings/{filing.accession_no}"),
            unusual=(
                reason(score.token, score.expected_per_year, score.percentile, score.compared_with)
                if score is not None and is_unusual(filing.form_type, score.percentile)
                else None
            ),
        )
        return alert, filing.created_at

    def _page(self, path: str) -> str | None:
        return f"{self._site_url}/{path}" if self._site_url else None

    def _unsubscribe_links(self, subscription: Subscription) -> tuple[str | None, str | None]:
        """An email alert's unsubscribe URL and confirmation page, signed for its subscription.
        None for webhook alerts: anyone who can read the channel could follow the link."""
        if (
            subscription.channel is not Channel.EMAIL
            or self._api_url is None
            or self._unsubscribe_secret is None
        ):
            return None, None
        query = f"unsubscribe?token={unsubscribe.token(subscription.id, self._unsubscribe_secret)}"
        return f"{self._api_url}/{query}", self._page(query)

    def _matching_subscriptions(
        self, session: Session, alert: Alert, cik: int, discovered_at: datetime
    ) -> list[int]:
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
                    lines = _trade_lines(session, alert.accession_no)
                if not wants_form4(row.form4_trades, row.form4_min_value, lines):
                    continue
            wanted.append(row.id)
        return wanted

    def deliver(self, subscription_id: int, alert: Alert) -> DeliveryOutcome:
        """Deliver one alert, unless it is already settled. One that can't go out yet is left
        pending, with the time to try it again."""
        with telemetry.redacted_span(tracer, "deliver alert") as span:
            outcome, channel = self._deliver_once(subscription_id, alert, span)
            span.set_attribute(telemetry.OUTCOME, outcome)
        # Counted once committed, and only attempts: not alerts already settled, or held back.
        if channel is not None and outcome in metrics.NOTIFICATION_OUTCOMES:
            metrics.NOTIFICATIONS.add(
                1, {metrics.ALERT_CHANNEL: channel.value, telemetry.OUTCOME: outcome}
            )
        return outcome

    def _deliver_once(
        self, subscription_id: int, alert: Alert, span: Span
    ) -> tuple[DeliveryOutcome, Channel | None]:
        """Deliver the alert unless it is already settled. Returns the outcome (sent, failed for
        good, retry after a transient failure, over_limit for an email held back, or
        already_settled) and the channel, if any."""
        with self._sessions.begin() as session:
            # One notification per subscription and filing, or per subscription and call.
            subject: dict[str, Any] = (
                {"accession_no": alert.accession_no}
                if alert.call_id is None
                else {"transcript_id": alert.call_id}
            )
            column = (
                Notification.accession_no if alert.call_id is None else Notification.transcript_id
            )
            session.execute(
                pg_insert(Notification)
                .values(subscription_id=subscription_id, **subject)
                .on_conflict_do_nothing(index_elements=["subscription_id", *subject])
            )
            notification = session.execute(
                sa.select(Notification)
                .where(
                    Notification.subscription_id == subscription_id,
                    column == next(iter(subject.values())),
                )
                .with_for_update()
            ).scalar_one()
            if notification.status is not NotificationStatus.PENDING:
                return "already_settled", None  # sent, or failed for good: never alert twice
            subscription = session.get_one(Subscription, subscription_id)
            channel = subscription.channel
            span.set_attribute(metrics.ALERT_CHANNEL, channel.value)
            now = session.scalar(sa.select(sa.func.now())) or notification.created_at
            too_old = now - notification.created_at >= GIVE_UP_AFTER
            if channel is Channel.EMAIL and self._email_limits is not None:
                held = self._email_limits.reached(session, subscription.user_id)
                if held is not None:
                    notification.last_error = held
                    if too_old:
                        notification.status = NotificationStatus.FAILED
                        notification.retry_at = None
                        return "failed", channel
                    notification.retry_at = now + RETRY_OVER_LIMIT
                    logger.info("alert %d waits: %s", notification.id, held)
                    return "over_limit", channel
            notification.attempts += 1
            try:
                if not target_is_valid(subscription.channel, subscription.target):
                    raise PermanentDeliveryError(f"invalid {subscription.channel} target")
                reason = alert_reason(
                    alert.form_type,
                    alert.ticker,
                    ticker=(
                        session.scalar(
                            sa.select(Company.ticker).where(Company.cik == subscription.cik)
                        )
                        if subscription.cik is not None
                        else None
                    ),
                    query=subscription.query,
                    form4_trades=subscription.form4_trades,
                    form4_min_value=subscription.form4_min_value,
                    form8k_items=subscription.form8k_items,
                    unusual_only=subscription.unusual_only,
                )
                url, page = self._unsubscribe_links(subscription)
                _send(
                    self._senders[subscription.channel],
                    subscription.target,
                    replace(alert, reason=reason, unsubscribe_url=url, unsubscribe_page=page),
                )
            except PermanentDeliveryError as exc:
                notification.status = NotificationStatus.FAILED
                notification.retry_at = None
                notification.last_error = str(exc)[:500]
                logger.warning("alert %d failed permanently: %s", notification.id, exc)
                telemetry.record_error(span, exc, redact=True)
                return "failed", channel
            except DeliveryError as exc:
                if channel is Channel.EMAIL and isinstance(exc, UncertainDeliveryError):
                    session.add(EmailSend(user_id=subscription.user_id))  # it may be billed
                notification.last_error = str(exc)[:500]
                telemetry.record_error(span, exc, redact=True)
                if too_old:
                    notification.status = NotificationStatus.FAILED
                    notification.retry_at = None
                    logger.warning(
                        "gave up on alert %d after %d attempts: %s",
                        notification.id,
                        notification.attempts,
                        exc,
                    )
                    return "failed", channel
                notification.retry_at = now + retry_delay(notification.attempts)
                logger.warning("alert %d not delivered yet: %s", notification.id, exc)
                return "retry", channel
            if channel is Channel.EMAIL:
                session.add(EmailSend(user_id=subscription.user_id))
            notification.status = NotificationStatus.SENT
            notification.sent_at = sa.func.now()
            notification.retry_at = None
            notification.last_error = None
            return "sent", channel


def _send(sender: Sender, target: str, alert: Alert) -> None:
    """Send the alert. An error no sender expects counts as transient: it says nothing about the
    target, and mustn't keep the other subscriptions' alerts from going out."""
    try:
        sender.send(target, alert)
    except DeliveryError:
        raise
    except Exception as exc:
        raise DeliveryError(f"unexpected {type(exc).__name__}") from exc


def _log_outcomes(subject: str, outcomes: list[DeliveryOutcome]) -> None:
    waiting = sum(outcome in ("retry", "over_limit") for outcome in outcomes)
    logger.info("%s: %d subscription(s) alerted, %d waiting", subject, len(outcomes), waiting)


def _trade_lines(session: Session, accession_no: str) -> list[TradeLine]:
    """A Form 4's open-market stock trades, the only lines the filters look at."""
    rows = session.execute(
        sa.select(
            Form4Transaction.code, Form4Transaction.shares, Form4Transaction.price_per_share
        ).where(
            Form4Transaction.accession_no == accession_no,
            Form4Transaction.is_derivative.is_(False),
            Form4Transaction.code.in_(sorted(OPEN_MARKET_CODES)),
        )
    )
    return [TradeLine(row.code, row.shares, row.price_per_share) for row in rows]


class CallNotificationHandler(NotificationHandler):
    """Handle one `calls.summarized` event: alert, once, every subscription that follows the
    company and wants earnings-call Q&A (alert_filters.CALL_QA among its form types, or no form
    types: every form), created before the summary was written (ADR-0022). Keyword alerts match
    filings' search documents, which calls don't have, so they aren't alerted, and nor are
    unusual-only alerts: calls aren't scored. Delivery is the filings' (one `notifications` row
    per subscription and call)."""

    def __call__(self, received: Received) -> None:
        try:
            event = CallSummarized.model_validate_json(received.value)
        except ValidationError as exc:
            raise PermanentError(f"invalid {Topic.CALLS_SUMMARIZED} event: {exc}") from exc
        with self._sessions() as session:
            row = session.execute(
                sa.select(CallSummary, CallTranscript, Company)
                .join(CallTranscript, CallTranscript.id == CallSummary.transcript_id)
                .join(Company, Company.cik == CallTranscript.cik)
                .where(CallSummary.id == event.summary_id)
            ).one_or_none()
            if row is None:
                raise PermanentError(f"no summary {event.summary_id} of call {event.transcript_id}")
            summary, transcript, company = row
            alert = self._call_alert(summary, transcript, company)
            subscription_ids = list(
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
        outcomes = [self.deliver(sid, alert) for sid in subscription_ids]
        _log_outcomes(f"call {event.transcript_id}", outcomes)

    def pending_alert(self, session: Session, notification: Notification) -> Alert | None:
        """A pending notification's alert again, from the call's newest summary."""
        row = session.execute(
            sa.select(CallSummary, CallTranscript, Company)
            .join(CallTranscript, CallTranscript.id == CallSummary.transcript_id)
            .join(Company, Company.cik == CallTranscript.cik)
            .where(CallTranscript.id == notification.transcript_id)
            .order_by(CallSummary.id.desc())
            .limit(1)
        ).one_or_none()
        return self._call_alert(*row) if row is not None else None

    def _call_alert(
        self, summary: CallSummary, transcript: CallTranscript, company: Company
    ) -> Alert:
        takeaways = FilingSummary.model_validate(summary.takeaways)
        return Alert(
            accession_no="",
            company_name=company_name(company.name),
            ticker=company.ticker,
            form_type=CALL_QA,
            filed_at=transcript.call_date,
            headline=f"Earnings call Q&A: {takeaways.headline}",
            summary=takeaways.summary,
            key_points=takeaways.key_points,
            url=transcript.source_url,
            call_id=transcript.id,
            page_url=self._page(f"calls/qa/{transcript.id}"),
        )


class TopicHandler:
    """One handler per topic, for a consumer of several topics."""

    def __init__(self, handlers: Mapping[str, Callable[[Received], None]]) -> None:
        self._handlers = dict(handlers)

    def __call__(self, received: Received) -> None:
        handler = self._handlers.get(received.topic)
        if handler is None:
            raise PermanentError(f"no handler for {received.topic}")
        handler(received)
