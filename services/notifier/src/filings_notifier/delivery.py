"""Deliver one alert to one subscription, once.

- Each alert is a `notifications` row, unique per (subscription, filing) or (subscription, call).
  It is delivered inside a transaction that locks the row, and skipped unless still pending, so
  redeliveries, replays, and concurrent notifiers never alert a subscription twice about the same
  thing.
- A permanent failure (deleted webhook) marks that alert failed and moves on. A transient one
  leaves it pending with a time to try again (`retry_at`): filings_notifier.retries does, less and
  less often, until it goes out or GIVE_UP_AFTER has passed. The event itself is done, so one
  user's broken webhook never holds up the topic.
- Emails stay under two daily limits (EmailLimits): past either, an email waits in the same way.

A crash between a successful send and the commit can resend that one alert; webhooks offer no
idempotency keys, so that tiny window can't be closed.

Each delivery is a span with only the channel and the outcome: never the target (a secret webhook
URL or a personal email address), and errors by type only, since their messages can quote it. The
`filings.notifications` metric counts deliveries by the same channel and outcome.
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any, Literal

import sqlalchemy as sa
from opentelemetry import trace
from opentelemetry.trace import Span
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from filings_common import metrics, telemetry, unsubscribe
from filings_common.alert_filters import alert_reason
from filings_common.db import (
    Channel,
    Company,
    EmailSend,
    Notification,
    NotificationStatus,
    Subscription,
)
from filings_common.targets import target_is_valid
from filings_notifier.channels import (
    Alert,
    DeliveryError,
    PermanentDeliveryError,
    Sender,
    UncertainDeliveryError,
)

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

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


class AlertDelivery:
    """Sends alerts through each channel's sender. The handlers of both topics build on it."""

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
