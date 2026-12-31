"""Handle one event of a topic the notifier takes: `filings.ready` (a summarized filing) or
`calls.summarized` (an earnings call's Q&A). Each handler puts the alert together, finds the
subscriptions it goes to (filings_notifier.matching), and delivers it to each, once
(filings_notifier.delivery).

Every alert about an unusual filing says why. Once every alert about a filing is sent, failed, or
waiting to be tried again, the filing moves ready → notified.
"""

import logging
from collections.abc import Callable, Mapping
from datetime import datetime

import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.orm import Session

from filings_common import telemetry
from filings_common.alert_filters import CALL_QA
from filings_common.consumer import PermanentError, Received
from filings_common.db import (
    CallSummary,
    CallTranscript,
    Company,
    Filing,
    FilingStatus,
    Form8KFiling,
    Notification,
    Summary,
    TimelineScore,
)
from filings_common.events import CallSummarized, FilingReady, Topic
from filings_common.names import company_name
from filings_common.parsed import InvestorCall
from filings_common.summaries import FilingSummary
from filings_common.unusual import is_unusual, reason
from filings_notifier.channels import Alert
from filings_notifier.delivery import AlertDelivery, DeliveryOutcome
from filings_notifier.matching import call_subscriptions, filing_subscriptions

logger = logging.getLogger(__name__)


class NotificationHandler(AlertDelivery):
    """Handle one `filings.ready` event (above)."""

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
            subscription_ids = filing_subscriptions(session, alert, event.cik, discovered_at)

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


def _log_outcomes(subject: str, outcomes: list[DeliveryOutcome]) -> None:
    waiting = sum(outcome in ("retry", "over_limit") for outcome in outcomes)
    logger.info("%s: %d subscription(s) alerted, %d waiting", subject, len(outcomes), waiting)


class CallNotificationHandler(AlertDelivery):
    """Handle one `calls.summarized` event: alert, once, every subscription that wants the
    company's earnings-call Q&A (ADR-0022)."""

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
            subscription_ids = call_subscriptions(session, transcript, summary)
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
