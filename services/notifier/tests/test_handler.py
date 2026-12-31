from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from filings_common import unsubscribe
from filings_common.consumer import PermanentError, Received
from filings_common.db import (
    Channel,
    Company,
    EmailSend,
    Filing,
    FilingStatus,
    Form4Filing,
    Form4Transaction,
    Form8KFiling,
    Notification,
    NotificationStatus,
    Subscription,
    Summary,
    TimelineScore,
    User,
    session_factory,
)
from filings_common.events import FilingReady, Topic
from filings_common.parsed import InvestorCall
from filings_common.search import SearchDocument, upsert_document
from filings_notifier.channels import (
    Alert,
    DeliveryError,
    PermanentDeliveryError,
    UncertainDeliveryError,
)
from filings_notifier.delivery import GIVE_UP_AFTER, EmailLimits, retry_delay
from filings_notifier.handler import CallNotificationHandler, NotificationHandler
from filings_notifier.retries import INTERVAL_SECONDS, AlertRetrier

pytestmark = pytest.mark.integration

FORM4 = "0001193125-26-397059"  # Berkshire's Form 4 about buying Lennar
DISCORD = "https://discord.com/api/webhooks/1/apple-hook"
SLACK = "https://hooks.slack.com/services/T1/B1/applehook"


class FakeSender:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.alerts: list[Alert] = []
        self.failures: list[Exception] = []  # raised (in order) before succeeding

    def send(self, target: str, alert: Alert) -> None:
        if self.failures:
            raise self.failures.pop(0)
        self.sent.append((target, alert.accession_no))
        self.alerts.append(alert)


@pytest.fixture
def world(clean_db: Engine) -> dict[str, int]:
    """Berkshire filed a Form 4 about buying Lennar stock. Subscriptions follow each company."""
    with session_factory(clean_db).begin() as session:
        session.add_all(
            [
                Company(
                    cik=1067983, ticker="BRK-B", name="BERKSHIRE HATHAWAY INC", on_watchlist=True
                ),
                Company(cik=920760, ticker="LEN", name="LENNAR CORP", on_watchlist=False),
                Company(cik=320193, ticker="AAPL", name="Apple Inc.", on_watchlist=True),
            ]
        )
        session.flush()
        session.add(
            Filing(
                accession_no=FORM4,
                cik=1067983,
                form_type="4",
                filed_at=date(2026, 9, 19),
                primary_doc_url="https://www.sec.gov/x.xml",
                raw_object_key="filings/x.xml",
                status=FilingStatus.READY,
            )
        )
        session.flush()
        summary = Summary(
            accession_no=FORM4,
            provider="template",
            model="form4-template",
            prompt_version=1,
            summary={
                "headline": "Berkshire bought LEN shares",
                "summary": "Insider purchase.",
                "key_points": [],
            },
        )
        user = User(email="ops@example.com", google_sub="google-123")
        other = User(email="analyst@example.com", google_sub="google-456")
        session.add_all(
            [
                summary,
                user,
                other,
                Form4Filing(
                    accession_no=FORM4,
                    period_of_report=date(2026, 9, 17),
                    issuer_cik=920760,
                    issuer_name="LENNAR CORP",
                    issuer_ticker="LEN",
                    reporting_owners=["BERKSHIRE HATHAWAY INC"],
                    transaction_codes=["P"],
                    is_10b5_1=False,
                ),
            ]
        )
        session.flush()
        subs = {
            "berkshire_discord": Subscription(
                user_id=user.id, cik=1067983, form_types=[], channel=Channel.DISCORD, target=DISCORD
            ),
            "lennar_slack": Subscription(
                user_id=user.id, cik=920760, form_types=["4"], channel=Channel.SLACK, target=SLACK
            ),
            "berkshire_email": Subscription(
                user_id=user.id,
                cik=1067983,
                form_types=[],
                channel=Channel.EMAIL,
                target="ops@example.com",
            ),
            "berkshire_8k_only": Subscription(
                user_id=other.id,
                cik=1067983,
                form_types=["8-K"],
                channel=Channel.EMAIL,
                target="analyst@example.com",
            ),
            "apple": Subscription(
                user_id=user.id,
                cik=320193,
                form_types=[],
                channel=Channel.EMAIL,
                target="ops@example.com",
            ),
            "bad_target": Subscription(
                user_id=user.id,
                cik=1067983,
                form_types=[],
                channel=Channel.DISCORD,
                target="https://evil.example/hook",
            ),
        }
        session.add_all(subs.values())
        session.flush()
        ids = {"summary_id": summary.id, "user": user.id, "other": other.id}
        return ids | {name: s.id for name, s in subs.items()}


def ready_event(summary_id: int) -> Received:
    event = FilingReady(accession_no=FORM4, cik=1067983, form_type="4", summary_id=summary_id)
    return Received(Topic.FILINGS_READY, 0, 0, FORM4, event.model_dump_json().encode())


def notifications(engine: Engine) -> dict[int, tuple[NotificationStatus, int]]:
    with session_factory(engine)() as session:
        rows = session.scalars(sa.select(Notification)).all()
        return {n.subscription_id: (n.status, n.attempts) for n in rows}


def filing_status(engine: Engine) -> FilingStatus:
    with session_factory(engine)() as session:
        return session.get_one(Filing, FORM4).status


def sent_targets(fakes: dict[Channel, FakeSender]) -> list[str]:
    return [target for target, _ in fakes[Channel.DISCORD].sent]


def senders() -> dict[Channel, FakeSender]:
    return {Channel.DISCORD: FakeSender(), Channel.SLACK: FakeSender(), Channel.EMAIL: FakeSender()}


def test_alerts_each_matching_subscription_exactly_once(
    clean_db: Engine, world: dict[str, int]
) -> None:
    fakes = senders()
    handler = NotificationHandler(session_factory(clean_db), fakes)
    handler(ready_event(world["summary_id"]))
    handler(ready_event(world["summary_id"]))  # redelivery or replay

    assert fakes[Channel.DISCORD].sent == [(DISCORD, FORM4)]
    assert fakes[Channel.SLACK].sent == [(SLACK, FORM4)]  # follows the issuer, Lennar
    assert fakes[Channel.EMAIL].sent == [("ops@example.com", FORM4)]  # not the 8-K-only one
    # Berkshire filed it: Berkshire's own alerts need no explanation; Lennar's say why it came.
    assert fakes[Channel.DISCORD].alerts[0].reason is None
    assert fakes[Channel.SLACK].alerts[0].reason == "Your alert: LEN"
    states = notifications(clean_db)
    assert states[world["berkshire_discord"]] == (NotificationStatus.SENT, 1)
    assert states[world["bad_target"]][0] is NotificationStatus.FAILED  # never requested
    assert world["berkshire_8k_only"] not in states
    assert world["apple"] not in states
    assert filing_status(clean_db) is FilingStatus.NOTIFIED


def sent_before(engine: Engine, user_id: int, ago: str, count: int = 1) -> None:
    with session_factory(engine).begin() as session:
        sent_at = sa.func.now() - sa.text(f"interval '{ago}'")
        session.add_all([EmailSend(user_id=user_id, sent_at=sent_at) for _ in range(count)])


def notification(engine: Engine, subscription_id: int) -> Notification:
    with session_factory(engine)() as session:
        return session.scalars(
            sa.select(Notification).where(Notification.subscription_id == subscription_id)
        ).one()


def emails_logged(engine: Engine) -> list[int]:
    with session_factory(engine)() as session:
        return list(session.scalars(sa.select(EmailSend.user_id).order_by(EmailSend.id)))


@pytest.mark.parametrize(
    ("limits", "reason"),
    [
        (EmailLimits(total=1, per_user=5), "the site's daily email limit (1) is reached"),
        (EmailLimits(total=5, per_user=1), "your daily email limit (1) is reached"),
    ],
)
def test_an_email_past_a_daily_limit_waits(
    clean_db: Engine, world: dict[str, int], limits: EmailLimits, reason: str
) -> None:
    # Email Delivery bills past its free 100 a day. The email isn't lost: it waits its turn, and
    # the other channels' alerts still go out.
    sent_before(clean_db, world["user"], "23 hours")
    fakes = senders()
    handler = NotificationHandler(session_factory(clean_db), fakes, email_limits=limits)
    handler(ready_event(world["summary_id"]))

    assert fakes[Channel.EMAIL].sent == []
    assert fakes[Channel.DISCORD].sent == [(DISCORD, FORM4)]
    held = notification(clean_db, world["berkshire_email"])
    assert (held.status, held.attempts, held.last_error) == (NotificationStatus.PENDING, 0, reason)
    assert held.retry_at is not None
    assert filing_status(clean_db) is FilingStatus.NOTIFIED


def test_emails_older_than_a_day_dont_count_toward_the_limits(
    clean_db: Engine, world: dict[str, int]
) -> None:
    sent_before(clean_db, world["user"], "25 hours", count=3)
    fakes = senders()
    handler = NotificationHandler(
        session_factory(clean_db), fakes, email_limits=EmailLimits(total=1, per_user=1)
    )
    handler(ready_event(world["summary_id"]))
    assert fakes[Channel.EMAIL].sent == [("ops@example.com", FORM4)]


def test_one_accounts_emails_dont_use_up_another_accounts(
    clean_db: Engine, world: dict[str, int]
) -> None:
    sent_before(clean_db, world["other"], "1 hour", count=20)
    fakes = senders()
    handler = NotificationHandler(
        session_factory(clean_db), fakes, email_limits=EmailLimits(total=90, per_user=20)
    )
    handler(ready_event(world["summary_id"]))
    assert fakes[Channel.EMAIL].sent == [("ops@example.com", FORM4)]


def test_deleting_the_account_doesnt_reset_the_email_count(
    clean_db: Engine, world: dict[str, int]
) -> None:
    fakes = senders()
    handler = NotificationHandler(session_factory(clean_db), fakes)
    handler(ready_event(world["summary_id"]))
    assert emails_logged(clean_db) == [world["user"]]  # emails only, not the webhooks
    with session_factory(clean_db).begin() as session:
        session.execute(sa.delete(User).where(User.id == world["user"]))
    assert emails_logged(clean_db) == [world["user"]]
    with session_factory(clean_db)() as session:
        limits = EmailLimits(total=1, per_user=1)
        assert limits.reached(session, world["other"]) is not None  # the site's limit holds


def test_a_transient_failure_waits_and_a_replay_sends_only_it(
    clean_db: Engine, world: dict[str, int]
) -> None:
    fakes = senders()
    fakes[Channel.SLACK].failures = [DeliveryError("Slack returned 503")]
    handler = NotificationHandler(session_factory(clean_db), fakes)

    handler(ready_event(world["summary_id"]))  # done: the alert waits, not the event
    waiting = notification(clean_db, world["lennar_slack"])
    assert (waiting.status, waiting.attempts) == (NotificationStatus.PENDING, 1)
    assert waiting.retry_at is not None
    assert waiting.retry_at - waiting.created_at == timedelta(minutes=1)
    assert filing_status(clean_db) is FilingStatus.NOTIFIED

    handler(ready_event(world["summary_id"]))  # a replay delivers it early
    assert len(fakes[Channel.DISCORD].sent) == 1  # not resent
    assert fakes[Channel.SLACK].sent == [(SLACK, FORM4)]
    settled = notification(clean_db, world["lennar_slack"])
    assert (settled.status, settled.attempts) == (NotificationStatus.SENT, 2)
    assert (settled.retry_at, settled.last_error) == (None, None)


def test_an_unexpected_error_doesnt_stop_the_other_alerts(
    clean_db: Engine, world: dict[str, int]
) -> None:
    fakes = senders()
    fakes[Channel.DISCORD].failures = [ValueError(f"bad {DISCORD}")]
    NotificationHandler(session_factory(clean_db), fakes)(ready_event(world["summary_id"]))
    assert fakes[Channel.SLACK].sent == [(SLACK, FORM4)]
    assert fakes[Channel.EMAIL].sent == [("ops@example.com", FORM4)]
    waiting = notification(clean_db, world["berkshire_discord"])
    assert waiting.status is NotificationStatus.PENDING
    assert waiting.last_error == "unexpected ValueError"  # the message could quote the target


def test_permanent_failures_are_not_retried(clean_db: Engine, world: dict[str, int]) -> None:
    fakes = senders()
    fakes[Channel.DISCORD].failures = [PermanentDeliveryError("Unknown Webhook")]
    handler = NotificationHandler(session_factory(clean_db), fakes)
    handler(ready_event(world["summary_id"]))  # no exception: nothing to retry
    handler(ready_event(world["summary_id"]))
    assert notifications(clean_db)[world["berkshire_discord"]] == (NotificationStatus.FAILED, 1)
    assert fakes[Channel.DISCORD].sent == []
    assert filing_status(clean_db) is FilingStatus.NOTIFIED


def test_unknown_filing_is_a_permanent_error(clean_db: Engine, world: dict[str, int]) -> None:
    handler = NotificationHandler(session_factory(clean_db), senders())
    with pytest.raises(PermanentError):
        handler(ready_event(world["summary_id"] + 999))
    with pytest.raises(PermanentError):
        handler(Received(Topic.FILINGS_READY, 0, 0, FORM4, b"not json"))


def test_subscriptions_are_only_alerted_about_filings_found_after_them(
    clean_db: Engine, world: dict[str, int]
) -> None:
    """Replaying the topic must not send a newer subscription every past filing."""
    with session_factory(clean_db).begin() as session:
        user = session.scalars(sa.select(User).where(User.google_sub == "google-123")).one()
        late = Subscription(
            user_id=user.id,
            cik=1067983,
            form_types=[],
            channel=Channel.DISCORD,
            target="https://discord.com/api/webhooks/2/late-hook",
            created_at=sa.func.now() + sa.text("interval '1 minute'"),
        )
        session.add(late)
        session.flush()
        late_id = late.id
    fakes = senders()
    NotificationHandler(session_factory(clean_db), fakes)(ready_event(world["summary_id"]))
    assert late_id not in notifications(clean_db)
    assert (DISCORD, FORM4) in fakes[Channel.DISCORD].sent  # the earlier one still is


def test_delivery_spans_name_the_channel_and_outcome_but_never_the_target(
    clean_db: Engine, world: dict[str, int], spans: InMemorySpanExporter
) -> None:
    fakes = senders()
    # A transient error whose message quotes the webhook URL, as an HTTP client's might.
    fakes[Channel.SLACK].failures = [DeliveryError(f"Slack unreachable: POST {SLACK}")]
    handler = NotificationHandler(session_factory(clean_db), fakes)
    handler(ready_event(world["summary_id"]))
    handler(ready_event(world["summary_id"]))  # again: a replay

    deliveries = [s for s in spans.get_finished_spans() if s.name == "deliver alert"]
    assert [dict(s.attributes or {}) for s in deliveries] == [
        {"filings.alert.channel": "discord", "filings.outcome": "sent"},
        {"filings.alert.channel": "slack", "filings.outcome": "retry"},
        {"filings.alert.channel": "email", "filings.outcome": "sent"},
        {"filings.alert.channel": "discord", "filings.outcome": "failed"},  # the invalid target
        {"filings.outcome": "already_settled"},
        {"filings.alert.channel": "slack", "filings.outcome": "sent"},
        {"filings.outcome": "already_settled"},
        {"filings.outcome": "already_settled"},
    ]
    assert deliveries[1].status.status_code is StatusCode.ERROR
    assert deliveries[1].status.description == "filings_notifier.channels.DeliveryError"
    for span in spans.get_finished_spans():
        recorded = span.to_json()
        for private in ("discord.com", "hooks.slack.com", "@example.com", "evil.example"):
            assert private not in recorded


def test_deliveries_are_counted_by_channel_and_outcome(
    clean_db: Engine, world: dict[str, int], measured: Any
) -> None:
    fakes = senders()
    fakes[Channel.SLACK].failures = [DeliveryError("Slack returned 503")]
    handler = NotificationHandler(session_factory(clean_db), fakes)
    # Every channel and outcome starts at zero, so the first of each shows as an increase.
    assert len(measured.attribute_sets("filings.notifications")) == 9
    handler(ready_event(world["summary_id"]))
    handler(ready_event(world["summary_id"]))  # a replay; already settled alerts don't count

    def counted(channel: str, outcome: str) -> float:
        attributes = {"filings.alert.channel": channel, "filings.outcome": outcome}
        return float(measured.total("filings.notifications", attributes))

    assert counted("discord", "sent") == 1
    assert counted("discord", "failed") == 1  # the invalid target
    assert counted("slack", "retry") == 1
    assert counted("slack", "sent") == 1
    assert counted("email", "sent") == 1
    assert measured.total("filings.notifications") == 5


def test_an_8k_alert_carries_the_call_it_announces(clean_db: Engine, world: dict[str, int]) -> None:
    accession_no = "0000320193-26-000090"
    call = {
        "kind": "Earnings call",
        "day": "2026-10-29",
        "starts_at": "2026-10-29T14:00:00-07:00",
        "webcast_url": "https://investor.apple.com",
    }
    with session_factory(clean_db).begin() as session:
        session.add(
            Filing(
                accession_no=accession_no,
                cik=320193,
                form_type="8-K",
                filed_at=date(2026, 10, 1),
                primary_doc_url="https://www.sec.gov/aapl.htm",
                raw_object_key="filings/aapl.htm",
                status=FilingStatus.READY,
            )
        )
        session.flush()
        summary = Summary(
            accession_no=accession_no,
            provider="gemini",
            model="gemini-flash",
            prompt_version=1,
            summary={"headline": "Apple to report results", "summary": "...", "key_points": []},
        )
        session.add_all(
            [summary, Form8KFiling(accession_no=accession_no, items=["8.01"], investor_call=call)]
        )
        session.flush()
        summary_id = summary.id
    fakes = senders()
    event = FilingReady(
        accession_no=accession_no, cik=320193, form_type="8-K", summary_id=summary_id
    )
    NotificationHandler(session_factory(clean_db), fakes)(
        Received(Topic.FILINGS_READY, 0, 0, accession_no, event.model_dump_json().encode())
    )
    [alert] = fakes[Channel.EMAIL].alerts  # the Apple subscription
    assert alert.investor_call == InvestorCall(
        kind="Earnings call",
        day=date(2026, 10, 29),
        starts_at=datetime(2026, 10, 29, 21, 0, tzinfo=UTC),
        webcast_url="https://investor.apple.com",
    )


def test_form4_filters_choose_which_subscriptions_are_alerted(
    clean_db: Engine, world: dict[str, int]
) -> None:
    # Berkshire bought Lennar stock ($80,000) and had shares withheld for taxes.
    early = datetime(2026, 1, 1, tzinfo=UTC)  # before the filing was discovered
    hooks = {
        "purchases": "https://discord.com/api/webhooks/2/purchases",
        "over 50k": "https://discord.com/api/webhooks/3/over-50k",
        "over 100k": "https://discord.com/api/webhooks/4/over-100k",
    }
    with session_factory(clean_db).begin() as session:
        user_id = session.scalar(sa.select(User.id).where(User.email == "ops@example.com"))
        session.add_all(
            [
                Form4Transaction(
                    accession_no=FORM4,
                    line=1,
                    is_derivative=False,
                    security_title="Common Stock",
                    code="P",
                    shares=1_000,
                    price_per_share=80.0,
                    acquired_disposed="A",
                ),
                Form4Transaction(
                    accession_no=FORM4,
                    line=2,
                    is_derivative=False,
                    security_title="Common Stock",
                    code="F",
                    shares=50,
                    price_per_share=80.0,
                    acquired_disposed="D",
                ),
                Subscription(
                    user_id=user_id,
                    cik=920760,
                    form_types=["4"],
                    channel=Channel.DISCORD,
                    target=hooks["purchases"],
                    form4_trades="purchases",
                    created_at=early,
                ),
                Subscription(
                    user_id=user_id,
                    cik=920760,
                    form_types=["4"],
                    channel=Channel.DISCORD,
                    target=hooks["over 50k"],
                    form4_trades="open_market",
                    form4_min_value=50_000,
                    created_at=early,
                ),
                Subscription(
                    user_id=user_id,
                    cik=920760,
                    form_types=["4"],
                    channel=Channel.DISCORD,
                    target=hooks["over 100k"],
                    form4_min_value=100_000,
                    created_at=early,
                ),
            ]
        )
    fakes = senders()
    NotificationHandler(session_factory(clean_db), fakes)(ready_event(world["summary_id"]))
    sent = {target for target, _ in fakes[Channel.DISCORD].sent}
    assert hooks["purchases"] in sent
    assert hooks["over 50k"] in sent
    assert hooks["over 100k"] not in sent  # $80,000 is below its minimum
    assert DISCORD in sent  # the unfiltered subscription still gets it


def test_8k_item_filters_choose_which_subscriptions_are_alerted(
    clean_db: Engine, world: dict[str, int]
) -> None:
    accession_no = "0000320193-26-000091"  # an officer change: items 5.02 and 9.01
    early = datetime(2026, 1, 1, tzinfo=UTC)
    earnings = "https://discord.com/api/webhooks/5/earnings-only"
    officers = "https://discord.com/api/webhooks/6/officers-or-earnings"
    with session_factory(clean_db).begin() as session:
        user_id = session.scalar(sa.select(User.id).where(User.email == "ops@example.com"))
        session.add(
            Filing(
                accession_no=accession_no,
                cik=320193,
                form_type="8-K",
                filed_at=date(2026, 10, 1),
                primary_doc_url="https://www.sec.gov/aapl-502.htm",
                raw_object_key="filings/aapl-502.htm",
                status=FilingStatus.READY,
            )
        )
        session.flush()
        summary = Summary(
            accession_no=accession_no,
            provider="gemini",
            model="gemini-flash",
            prompt_version=1,
            summary={"headline": "Apple names a new CFO", "summary": "...", "key_points": []},
        )
        session.add_all(
            [
                summary,
                Form8KFiling(accession_no=accession_no, items=["5.02", "9.01"]),
                Subscription(
                    user_id=user_id,
                    cik=320193,
                    form_types=["8-K"],
                    channel=Channel.DISCORD,
                    target=earnings,
                    form8k_items=["2.02"],
                    created_at=early,
                ),
                Subscription(
                    user_id=user_id,
                    cik=320193,
                    form_types=["8-K"],
                    channel=Channel.DISCORD,
                    target=officers,
                    form8k_items=["2.02", "5.02"],
                    created_at=early,
                ),
            ]
        )
        session.flush()
        summary_id = summary.id
    fakes = senders()
    event = FilingReady(
        accession_no=accession_no, cik=320193, form_type="8-K", summary_id=summary_id
    )
    NotificationHandler(session_factory(clean_db), fakes)(
        Received(Topic.FILINGS_READY, 0, 0, accession_no, event.model_dump_json().encode())
    )
    sent = {target for target, _ in fakes[Channel.DISCORD].sent}
    assert officers in sent
    assert earnings not in sent  # it reports 5.02, not 2.02
    assert [target for target, _ in fakes[Channel.EMAIL].sent] == ["ops@example.com"]  # every 8-K


def add_buyback_filing(session: Session, accession_no: str, discovered_at: datetime) -> int:
    """An Apple 8-K filed 2026-10-01 about a buyback, searchable, discovered at `discovered_at`.
    Returns its summary's id."""
    session.add(
        Filing(
            accession_no=accession_no,
            cik=320193,
            form_type="8-K",
            filed_at=date(2026, 10, 1),
            primary_doc_url="https://www.sec.gov/aapl-buyback.htm",
            raw_object_key="filings/aapl-buyback.htm",
            status=FilingStatus.READY,
            created_at=discovered_at,
        )
    )
    session.flush()
    summary = Summary(
        accession_no=accession_no,
        provider="gemini",
        model="gemini-flash",
        prompt_version=1,
        summary={
            "headline": "Apple authorizes a $110 billion buyback",
            "summary": "Apple's board authorized repurchasing up to $110 billion of stock.",
            "key_points": [],
        },
    )
    session.add(summary)
    session.flush()
    upsert_document(
        session,
        accession_no,
        summary.id,
        SearchDocument(
            title="Apple authorizes a $110 billion buyback",
            company="Apple Inc.",
            body="Apple's board authorized repurchasing up to $110 billion of stock.",
            ticker="AAPL",
        ),
    )
    return summary.id


def test_keyword_alerts_skip_filings_discovered_long_after_filing(
    clean_db: Engine, world: dict[str, int]
) -> None:
    # A company that joins the watchlist brings its past month of filings: a keyword alert on
    # every company doesn't send them, the company's own subscribers (none yet, in practice) do.
    accession_no = "0000320193-26-000093"
    early = datetime(2026, 1, 1, tzinfo=UTC)
    keyword = "https://discord.com/api/webhooks/11/any-buyback"
    company = "https://discord.com/api/webhooks/12/apple"
    with session_factory(clean_db).begin() as session:
        user_id = session.scalar(sa.select(User.id).where(User.email == "ops@example.com"))
        summary_id = add_buyback_filing(
            session, accession_no, discovered_at=datetime(2026, 10, 31, 12, tzinfo=UTC)
        )
        for cik, query, target in [(None, "buyback", keyword), (320193, None, company)]:
            session.add(
                Subscription(
                    user_id=user_id,
                    cik=cik,
                    query=query,
                    form_types=["8-K"],
                    channel=Channel.DISCORD,
                    target=target,
                    created_at=early,
                )
            )
    fakes = senders()
    event = FilingReady(
        accession_no=accession_no, cik=320193, form_type="8-K", summary_id=summary_id
    )
    NotificationHandler(session_factory(clean_db), fakes)(
        Received(Topic.FILINGS_READY, 0, 0, accession_no, event.model_dump_json().encode())
    )
    sent = {target for target, _ in fakes[Channel.DISCORD].sent}
    assert company in sent
    assert keyword not in sent


def test_keyword_alerts_match_the_filings_search_document(
    clean_db: Engine, world: dict[str, int]
) -> None:
    accession_no = "0000320193-26-000092"
    early = datetime(2026, 1, 1, tzinfo=UTC)
    hooks = {
        "any buyback": "https://discord.com/api/webhooks/7/any-buyback",
        "apple buyback": "https://discord.com/api/webhooks/8/apple-buyback",
        "any dividend": "https://discord.com/api/webhooks/9/any-dividend",
        "other company": "https://discord.com/api/webhooks/10/lennar-buyback",
    }
    with session_factory(clean_db).begin() as session:
        user_id = session.scalar(sa.select(User.id).where(User.email == "ops@example.com"))
        # Discovered the evening it was filed (00:30 UTC the next day): news.
        summary_id = add_buyback_filing(
            session, accession_no, discovered_at=datetime(2026, 10, 2, 0, 30, tzinfo=UTC)
        )
        for name, cik, query in [
            ("any buyback", None, "buybacks"),  # stemmed: matches "buyback"
            ("apple buyback", 320193, "buyback OR dividend"),
            ("any dividend", None, "dividend"),
            ("other company", 920760, "buyback"),
        ]:
            session.add(
                Subscription(
                    user_id=user_id,
                    cik=cik,
                    query=query,
                    channel=Channel.DISCORD,
                    target=hooks[name],
                    created_at=early,
                )
            )
    fakes = senders()
    event = FilingReady(
        accession_no=accession_no, cik=320193, form_type="8-K", summary_id=summary_id
    )
    NotificationHandler(session_factory(clean_db), fakes)(
        Received(Topic.FILINGS_READY, 0, 0, accession_no, event.model_dump_json().encode())
    )
    sent = {target for target, _ in fakes[Channel.DISCORD].sent}
    assert hooks["any buyback"] in sent
    assert hooks["apple buyback"] in sent
    assert hooks["any dividend"] not in sent  # the filing doesn't mention it
    assert hooks["other company"] not in sent  # a keyword alert on another company
    reasons = {
        target: alert.reason
        for target, alert in zip(sent_targets(fakes), fakes[Channel.DISCORD].alerts, strict=True)
    }
    assert (
        reasons[hooks["any buyback"]] == "Your alert: \u201cbuybacks\u201d (any watchlist company)"
    )
    assert reasons[hooks["apple buyback"]] == "Your alert: AAPL \u201cbuyback OR dividend\u201d"


# --- Unusual filings (ADR-0024) -----------------------------------------------------------------


def add_score(session: Session, accession_no: str, percentile: float | None) -> None:
    """The timeline score the parser saved for an Apple 8-K item 3.02."""
    session.add(
        TimelineScore(
            accession_no=accession_no,
            cik=320193,
            model_sha256="0" * 64,
            token="8-K 3.02",
            surprise=8.0,
            expected_per_year=0.1,
            percentile=percentile,
            compared_with=127,
            reason="The parser's words.",
        )
    )


UNUSUAL_HOOKS = {
    "apple unusual": "https://discord.com/api/webhooks/21/apple-unusual",
    "every unusual": "https://discord.com/api/webhooks/22/every-unusual",
    "apple all": "https://discord.com/api/webhooks/23/apple-all",
}


def add_unusual_alerts(session: Session) -> None:
    user_id = session.scalar(sa.select(User.id).where(User.email == "ops@example.com"))
    for name, cik in [("apple unusual", 320193), ("every unusual", None), ("apple all", 320193)]:
        session.add(
            Subscription(
                user_id=user_id,
                cik=cik,
                unusual_only=name != "apple all",
                channel=Channel.DISCORD,
                target=UNUSUAL_HOOKS[name],
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        )


@pytest.mark.parametrize(
    ("percentile", "expected"),
    [
        (0.995, ["apple unusual", "every unusual", "apple all"]),
        (0.97, ["apple all"]),  # unusual for a Form 4, not for an 8-K
        (None, ["apple all"]),  # too few earlier filings to compare it with
        ("no score", ["apple all"]),
    ],
)
def test_unusual_only_alerts_follow_each_forms_threshold(
    clean_db: Engine, world: dict[str, int], percentile: float | str | None, expected: list[str]
) -> None:
    accession_no = "0000320193-26-000094"
    with session_factory(clean_db).begin() as session:
        add_buyback_filing(
            session, accession_no, discovered_at=datetime(2026, 10, 2, 0, 30, tzinfo=UTC)
        )
        if not isinstance(percentile, str):  # "no score": its scoring failed, say
            add_score(session, accession_no, percentile)
        add_unusual_alerts(session)
    fakes = deliver(clean_db, accession_no, 320193, "8-K")
    names = {hook: name for name, hook in UNUSUAL_HOOKS.items()}
    sent = [names[target] for target, _ in fakes[Channel.DISCORD].sent]
    assert sent == expected
    alerts = dict(zip(sent, fakes[Channel.DISCORD].alerts, strict=True))
    if len(expected) == 1:
        assert alerts["apple all"].unusual is None
        return
    # Every alert about an unusual filing says why, in today's words, not the parser's.
    why = (
        "An 8-K, item 3.02 (Unregistered Sales of Equity Securities): at that moment the model "
        "expected about one every 10 years, more unusual than 99% of the company's 127 filings "
        "before."
    )
    assert {alert.unusual for alert in alerts.values()} == {why}
    assert alerts["apple unusual"].reason == "Your alert: AAPL \u00b7 unusual filings only"
    assert (
        alerts["every unusual"].reason
        == "Your alert: any watchlist company \u00b7 unusual filings only"
    )
    assert alerts["apple all"].reason is None


def test_alerts_on_every_company_skip_filings_discovered_long_after_filing(
    clean_db: Engine, world: dict[str, int]
) -> None:
    # A company joining the watchlist brings a month of filings, some unusual: an alert on every
    # company's unusual filings doesn't send old news, as a keyword alert doesn't.
    accession_no = "0000320193-26-000095"
    with session_factory(clean_db).begin() as session:
        add_buyback_filing(
            session, accession_no, discovered_at=datetime(2026, 10, 31, 12, tzinfo=UTC)
        )
        add_score(session, accession_no, 1.0)
        add_unusual_alerts(session)
    fakes = deliver(clean_db, accession_no, 320193, "8-K")
    assert [target for target, _ in fakes[Channel.DISCORD].sent] == [
        UNUSUAL_HOOKS["apple unusual"],
        UNUSUAL_HOOKS["apple all"],
    ]


# --- Amendments (ADR-0021) ---------------------------------------------------------------------

AMENDMENT = "0001193125-26-397100"  # a Form 4/A correcting FORM4


def deliver(engine: Engine, accession_no: str, cik: int, form_type: str) -> dict[Channel, Any]:
    with session_factory(engine)() as session:
        summary_id = session.scalar(
            sa.select(Summary.id).where(Summary.accession_no == accession_no)
        )
    assert summary_id is not None
    event = FilingReady(
        accession_no=accession_no, cik=cik, form_type=form_type, summary_id=summary_id
    )
    fakes = senders()
    NotificationHandler(session_factory(engine), fakes)(
        Received(Topic.FILINGS_READY, 0, 0, accession_no, event.model_dump_json().encode())
    )
    return fakes


def add_form4_amendment(engine: Engine, *, price: float) -> None:
    """FORM4's purchase of 1,000 shares at $80, restated by AMENDMENT at `price`."""

    def purchase(accession_no: str, at: float, superseded_by: str | None = None) -> Any:
        return Form4Transaction(
            accession_no=accession_no,
            line=1,
            is_derivative=False,
            security_title="Common Stock",
            code="P",
            shares=1_000,
            price_per_share=at,
            acquired_disposed="A",
            shares_owned_after=1_000,
            direct_or_indirect="D",
            superseded_by=superseded_by,
        )

    with session_factory(engine).begin() as session:
        session.add(
            Filing(
                accession_no=AMENDMENT,
                cik=1067983,
                form_type="4/A",
                filed_at=date(2026, 9, 25),
                primary_doc_url="https://www.sec.gov/xa.xml",
                raw_object_key="filings/xa.xml",
                status=FilingStatus.READY,
                amends_filed_at=date(2026, 9, 19),
                amends_accession_no=FORM4,
            )
        )
        session.flush()
        session.add_all(
            [
                Summary(
                    accession_no=AMENDMENT,
                    provider="template",
                    model="form4-template",
                    prompt_version=2,
                    summary={
                        "headline": "Amended: Berkshire bought LEN shares",
                        "summary": "This amends the Form 4 filed on Sep 19, 2026.",
                        "key_points": [],
                    },
                ),
                Form4Filing(
                    accession_no=AMENDMENT,
                    period_of_report=date(2026, 9, 17),
                    issuer_cik=920760,
                    issuer_name="LENNAR CORP",
                    issuer_ticker="LEN",
                    reporting_owners=["BERKSHIRE HATHAWAY INC"],
                    transaction_codes=["P"],
                    is_10b5_1=False,
                ),
            ]
        )
        session.flush()
        session.add_all(
            [purchase(FORM4, 80.0, superseded_by=AMENDMENT), purchase(AMENDMENT, price)]
        )


def test_form4_alerts_include_amendments(clean_db: Engine, world: dict[str, int]) -> None:
    add_form4_amendment(clean_db, price=85.0)  # the price corrected
    fakes = deliver(clean_db, AMENDMENT, 1067983, "4/A")

    assert fakes[Channel.SLACK].sent == [(SLACK, AMENDMENT)]  # Lennar's, for Form 4s
    assert fakes[Channel.SLACK].alerts[0].headline.startswith("Amended: ")
    assert fakes[Channel.SLACK].alerts[0].form_type == "4/A"
    states = notifications(clean_db)
    assert world["berkshire_8k_only"] not in states  # 8-Ks only: not a Form 4/A
    assert states[world["berkshire_discord"]] == (NotificationStatus.SENT, 1)  # every form


def test_an_amendment_that_changes_no_trade_alerts_nobody(
    clean_db: Engine, world: dict[str, int]
) -> None:
    add_form4_amendment(clean_db, price=80.0)  # the same trade restated, unchanged
    fakes = deliver(clean_db, AMENDMENT, 1067983, "4/A")

    assert all(not fake.sent for fake in fakes.values())
    with session_factory(clean_db)() as session:
        assert session.get_one(Filing, AMENDMENT).status is FilingStatus.NOTIFIED


def test_8k_alerts_and_item_filters_include_8k_amendments(
    clean_db: Engine, world: dict[str, int]
) -> None:
    accession_no = "0001140361-26-035325"  # Apple's 8-K/A about its new CEO's pay (5.02)
    officers = "https://discord.com/api/webhooks/7/officers"
    with session_factory(clean_db).begin() as session:
        user_id = session.scalar(sa.select(User.id).where(User.email == "ops@example.com"))
        session.add(
            Filing(
                accession_no=accession_no,
                cik=320193,
                form_type="8-K/A",
                filed_at=date(2026, 9, 1),
                primary_doc_url="https://www.sec.gov/aapl-8ka.htm",
                raw_object_key="filings/aapl-8ka.htm",
                status=FilingStatus.READY,
                amends_filed_at=date(2026, 4, 20),
            )
        )
        session.flush()
        session.add_all(
            [
                Summary(
                    accession_no=accession_no,
                    provider="ollama",
                    model="llama3.2:3b",
                    prompt_version=1,
                    summary={
                        "headline": "Amended: Apple sets pay",
                        "summary": "...",
                        "key_points": [],
                    },
                ),
                Form8KFiling(accession_no=accession_no, items=["5.02"]),
                Subscription(
                    user_id=user_id,
                    cik=320193,
                    form_types=["8-K"],
                    channel=Channel.DISCORD,
                    target=officers,
                    form8k_items=["5.02"],
                    created_at=datetime(2026, 1, 1, tzinfo=UTC),
                ),
            ]
        )
    fakes = deliver(clean_db, accession_no, 320193, "8-K/A")

    [alert] = fakes[Channel.DISCORD].alerts
    assert fakes[Channel.DISCORD].sent == [(officers, accession_no)]
    assert alert.reason == "Your alert: AAPL · 8-K: 5.02"  # the filters of the form it amends
    assert fakes[Channel.EMAIL].sent == [("ops@example.com", accession_no)]  # every form


def test_with_a_website_a_filing_alert_links_the_filings_page(
    clean_db: Engine, world: dict[str, int]
) -> None:
    fakes = senders()
    NotificationHandler(session_factory(clean_db), fakes, site_url="https://app.example.com/")(
        ready_event(world["summary_id"])
    )
    alert = fakes[Channel.DISCORD].alerts[0]
    assert alert.page_url == f"https://app.example.com/filings/{FORM4}"
    assert alert.url == "https://www.sec.gov/x.xml"  # the original, linked beside it
    assert NotificationHandler(session_factory(clean_db), fakes)._page("x") is None


def test_a_form_4_alert_links_the_readable_page_not_the_raw_xml(
    clean_db: Engine, world: dict[str, int]
) -> None:
    with session_factory(clean_db).begin() as session:
        session.get_one(Filing, FORM4).view_url = "https://www.sec.gov/xslF345X06/x.xml"
    fakes = senders()
    NotificationHandler(session_factory(clean_db), fakes)(ready_event(world["summary_id"]))
    assert fakes[Channel.DISCORD].alerts[0].url == "https://www.sec.gov/xslF345X06/x.xml"


def test_only_email_alerts_get_signed_unsubscribe_links(
    clean_db: Engine, world: dict[str, int]
) -> None:
    secret = "u" * 64
    fakes = senders()
    NotificationHandler(
        session_factory(clean_db),
        fakes,
        site_url="https://app.example.com",
        api_url="https://api.example.com/",
        unsubscribe_secret=secret,
    )(ready_event(world["summary_id"]))
    email = fakes[Channel.EMAIL].alerts[0]
    assert email.unsubscribe_url is not None
    assert email.unsubscribe_url.startswith("https://api.example.com/unsubscribe?token=")
    assert email.unsubscribe_page == email.unsubscribe_url.replace(
        "https://api.example.com", "https://app.example.com"
    )
    signed = email.unsubscribe_url.split("token=", 1)[1]
    assert unsubscribe.subscription_id(signed, secret) == world["berkshire_email"]
    # A webhook posts to a channel others can read: no link that would stop the owner's alert.
    assert fakes[Channel.DISCORD].alerts[0].unsubscribe_url is None
    assert fakes[Channel.SLACK].alerts[0].unsubscribe_url is None


def test_without_a_secret_emails_have_no_unsubscribe_link(
    clean_db: Engine, world: dict[str, int]
) -> None:
    fakes = senders()
    NotificationHandler(session_factory(clean_db), fakes, api_url="https://api.example.com")(
        ready_event(world["summary_id"])
    )
    assert fakes[Channel.EMAIL].alerts[0].unsubscribe_url is None


# --- Alerts that couldn't go out at first (filings_notifier.retries) ---

LIMITS = EmailLimits(total=90, per_user=20)


def notifier(
    engine: Engine, fakes: dict[Channel, FakeSender], limits: EmailLimits = LIMITS
) -> tuple[NotificationHandler, AlertRetrier]:
    sessions = session_factory(engine)
    filings = NotificationHandler(sessions, fakes, email_limits=limits)
    calls = CallNotificationHandler(sessions, fakes, email_limits=limits)
    return filings, AlertRetrier(sessions, filings, calls)


def make_due(engine: Engine, age: timedelta = timedelta(0)) -> None:
    """As if the pending alerts' next attempts were due, `age` after they were made."""
    with session_factory(engine).begin() as session:
        session.execute(
            sa.update(Notification)
            .where(Notification.status == NotificationStatus.PENDING)
            .values(retry_at=sa.func.now(), created_at=sa.func.now() - age)
        )


def test_the_wait_doubles_up_to_an_hour() -> None:
    minutes = [retry_delay(n).total_seconds() / 60 for n in (1, 2, 3, 6, 7, 500)]
    assert minutes == [1, 2, 4, 32, 60, 60]


def test_a_pending_alert_goes_out_once_it_is_due(clean_db: Engine, world: dict[str, int]) -> None:
    fakes = senders()
    fakes[Channel.SLACK].failures = [DeliveryError("down"), DeliveryError("down")]
    handler, retrier = notifier(clean_db, fakes)
    handler(ready_event(world["summary_id"]))

    retrier.run()  # not due yet
    assert notification(clean_db, world["lennar_slack"]).attempts == 1
    make_due(clean_db)
    retrier.run()  # still down
    again = notification(clean_db, world["lennar_slack"])
    assert (again.status, again.attempts) == (NotificationStatus.PENDING, 2)
    make_due(clean_db)
    retrier.run()
    retrier.run()
    assert fakes[Channel.SLACK].sent == [(SLACK, FORM4)]
    assert len(fakes[Channel.DISCORD].sent) == 1  # the settled ones are left alone
    assert notification(clean_db, world["lennar_slack"]).status is NotificationStatus.SENT
    # The same alert as the first time, reason included.
    assert fakes[Channel.SLACK].alerts[0].reason == "Your alert: LEN"
    assert fakes[Channel.SLACK].alerts[0].headline == "Berkshire bought LEN shares"


def test_an_old_alert_is_given_up(clean_db: Engine, world: dict[str, int]) -> None:
    fakes = senders()
    fakes[Channel.SLACK].failures = [DeliveryError("Slack returned 503")] * 2
    handler, retrier = notifier(clean_db, fakes)
    handler(ready_event(world["summary_id"]))
    make_due(clean_db, age=GIVE_UP_AFTER)
    retrier.run()
    given_up = notification(clean_db, world["lennar_slack"])
    assert given_up.status is NotificationStatus.FAILED
    assert (given_up.retry_at, given_up.last_error) == (None, "Slack returned 503")


def test_a_held_email_goes_out_when_the_limit_allows(
    clean_db: Engine, world: dict[str, int]
) -> None:
    sent_before(clean_db, world["user"], "23 hours")
    fakes = senders()
    handler, retrier = notifier(clean_db, fakes, EmailLimits(total=90, per_user=1))
    handler(ready_event(world["summary_id"]))
    make_due(clean_db)
    retrier.run()
    assert fakes[Channel.EMAIL].sent == []
    with session_factory(clean_db).begin() as session:  # the hour passes
        session.execute(
            sa.update(EmailSend).values(sent_at=sa.func.now() - sa.text("interval '25 hours'"))
        )
    make_due(clean_db)
    retrier.run()
    assert fakes[Channel.EMAIL].sent == [("ops@example.com", FORM4)]
    assert notification(clean_db, world["berkshire_email"]).attempts == 1  # waiting isn't trying


def test_an_email_that_may_have_gone_out_counts(clean_db: Engine, world: dict[str, int]) -> None:
    fakes = senders()
    fakes[Channel.EMAIL].failures = [UncertainDeliveryError("lost")]
    handler, _ = notifier(clean_db, fakes, EmailLimits(total=90, per_user=1))
    handler(ready_event(world["summary_id"]))
    handler(ready_event(world["summary_id"]))
    held = notification(clean_db, world["berkshire_email"])
    assert held.last_error == "your daily email limit (1) is reached"


def test_an_alert_that_cant_be_built_steps_aside(clean_db: Engine, world: dict[str, int]) -> None:
    fakes = senders()
    fakes[Channel.SLACK].failures = [DeliveryError("down")]
    handler, retrier = notifier(clean_db, fakes)
    handler(ready_event(world["summary_id"]))
    with session_factory(clean_db).begin() as session:
        session.execute(sa.delete(Summary))
    make_due(clean_db)
    retrier.run()
    waiting = notification(clean_db, world["lennar_slack"])
    assert waiting.status is NotificationStatus.PENDING
    assert waiting.retry_at is not None
    assert waiting.retry_at - waiting.created_at >= timedelta(minutes=59)
    make_due(clean_db, age=GIVE_UP_AFTER)
    retrier.run()
    assert notification(clean_db, world["lennar_slack"]).status is NotificationStatus.FAILED


def test_alerts_waiting_over_an_hour_are_measured(
    clean_db: Engine, world: dict[str, int], measured: Any
) -> None:
    fakes = senders()
    fakes[Channel.SLACK].failures = [DeliveryError("down")] * 3
    handler, retrier = notifier(clean_db, fakes)
    sent_before(clean_db, world["user"], "3 days")
    handler(ready_event(world["summary_id"]))
    retrier.run()
    waiting = "filings.notifications.waiting"
    assert measured.gauge(waiting) == {"discord": 0, "email": 0, "slack": 0}
    make_due(clean_db, age=timedelta(hours=2))
    retrier.run()
    assert measured.gauge(waiting) == {"discord": 0, "email": 0, "slack": 1}
    with session_factory(clean_db)() as session:  # and the email log's old rows are gone
        assert session.scalar(sa.select(sa.func.count()).select_from(EmailSend)) == 1


def test_a_deleted_alert_is_not_retried(clean_db: Engine, world: dict[str, int]) -> None:
    fakes = senders()
    fakes[Channel.DISCORD].failures = [DeliveryError("down")]
    handler, retrier = notifier(clean_db, fakes)
    handler(ready_event(world["summary_id"]))
    with session_factory(clean_db).begin() as session:
        session.execute(sa.delete(Subscription).where(Subscription.target == DISCORD))
    make_due(clean_db)
    retrier.run()
    assert fakes[Channel.DISCORD].sent == []


def test_a_pass_runs_at_intervals_and_survives_a_database_that_is_down() -> None:
    now = [1000.0]
    runs: list[float] = []

    class Down(AlertRetrier):
        def run(self) -> None:
            runs.append(now[0])
            raise sa.exc.OperationalError("SELECT 1", {}, Exception("connection refused"))

    retrier = Down(None, None, None, clock=lambda: now[0])  # type: ignore[arg-type]
    retrier.run_if_due()
    retrier.run_if_due()
    now[0] += INTERVAL_SECONDS
    retrier.run_if_due()
    assert runs == [1000.0, 1000.0 + INTERVAL_SECONDS]
