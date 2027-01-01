"""Deliver the alerts that couldn't go out when their event was handled (ADR-0012).

The handlers leave such an alert pending, with the time it is due again (`notifications.retry_at`).
The consume loop calls `AlertRetrier.run_if_due` between messages: it tries the due ones, a few per
pass so events keep flowing, through the same `deliver` as the first time. That locks the row and
settles or postpones it, so nothing here can send an alert twice.

It also measures how many alerts have waited over an hour (`filings.notifications.waiting`), and
deletes the email log's old rows.
"""

import logging
import time
from collections.abc import Callable
from datetime import timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from filings_common import metrics
from filings_common.db import (
    Channel,
    EmailSend,
    Notification,
    NotificationStatus,
    Subscription,
)
from filings_notifier.delivery import GIVE_UP_AFTER, RETRY_MAX
from filings_notifier.handler import CallNotificationHandler, NotificationHandler

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 30.0
# At most this many alerts a pass, and none started after this long: far under the consumer's poll
# interval (5 minutes), even when every one waits for a timeout.
BATCH = 20
PASS_SECONDS = 60.0
WAITING_AFTER = timedelta(hours=1)
KEEP_EMAIL_SENDS = timedelta(days=2)  # the limits look back one


class AlertRetrier:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        filings: NotificationHandler,
        calls: CallNotificationHandler,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._sessions = sessions
        self._filings, self._calls = filings, calls
        self._clock = clock
        self._due = clock()

    def run_if_due(self) -> None:
        """One pass, if the last one was INTERVAL_SECONDS ago. Never raises: a database that is
        down is no reason to stop consuming, and the next pass finds the same alerts."""
        if self._clock() < self._due:
            return
        try:
            self.run()
        except Exception as exc:
            logger.warning("could not retry the pending alerts: %s", type(exc).__name__)
        self._due = self._clock() + INTERVAL_SECONDS

    def run(self) -> None:
        stop_at = self._clock() + PASS_SECONDS
        with self._sessions() as session:
            due = session.scalars(
                sa.select(Notification.id)
                .where(
                    Notification.status == NotificationStatus.PENDING,
                    Notification.retry_at <= sa.func.now(),
                )
                .order_by(Notification.retry_at)
                .limit(BATCH)
            ).all()
        for notification_id in due:
            if self._clock() >= stop_at:
                break
            try:
                self._retry(notification_id)
            except Exception as exc:
                logger.warning("alert %d can't be retried: %s", notification_id, type(exc).__name__)
                self._postpone(notification_id)
        self._measure()

    def _retry(self, notification_id: int) -> None:
        with self._sessions() as session:
            notification = session.get(Notification, notification_id)
            if notification is None:
                return  # its alert or account was deleted meanwhile
            handler = self._filings if notification.transcript_id is None else self._calls
            alert = handler.pending_alert(session, notification)
            subscription_id = notification.subscription_id
        if alert is None:
            raise LookupError("no summary to alert about")
        handler.deliver(subscription_id, alert)

    def _postpone(self, notification_id: int) -> None:
        """Out of the way of the other due alerts, and failed once it is too old."""
        too_old = Notification.created_at <= sa.func.now() - GIVE_UP_AFTER
        with self._sessions.begin() as session:
            session.execute(
                sa.update(Notification)
                .where(
                    Notification.id == notification_id,
                    Notification.status == NotificationStatus.PENDING,
                )
                .values(
                    status=sa.case(
                        (too_old, NotificationStatus.FAILED.value),
                        else_=NotificationStatus.PENDING.value,
                    ),
                    retry_at=sa.case((too_old, None), else_=sa.func.now() + RETRY_MAX),
                    last_error="the alert could not be put together",
                )
            )

    def _measure(self) -> None:
        with self._sessions.begin() as session:
            session.execute(
                sa.delete(EmailSend).where(EmailSend.sent_at < sa.func.now() - KEEP_EMAIL_SENDS)
            )
            rows = session.execute(
                sa.select(Subscription.channel, sa.func.count())
                .join(Notification, Notification.subscription_id == Subscription.id)
                .where(
                    Notification.status == NotificationStatus.PENDING,
                    Notification.created_at <= sa.func.now() - WAITING_AFTER,
                )
                .group_by(Subscription.channel)
            ).all()
        waiting = {channel: count for channel, count in rows}  # noqa: C416 (rows aren't tuples to mypy)
        metrics.NOTIFICATIONS_WAITING_VALUES.replace(
            self,
            [(waiting.get(c, 0), {metrics.ALERT_CHANNEL: c.value}) for c in Channel],
        )
