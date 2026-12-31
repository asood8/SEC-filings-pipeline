"""The notifier process (`filings-notifier`): consume `filings.ready` until stopped."""

import logging
import signal
import threading
from typing import Any, Literal

from pydantic import AnyHttpUrl, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from filings_common.config import DatabaseSettings, KafkaSettings, UnsubscribeSettings
from filings_common.consumer import make_consumer, run_consumer
from filings_common.db import Channel, create_engine, session_factory
from filings_common.events import Topic
from filings_common.health import Heartbeat
from filings_common.kafka import KafkaPublisher
from filings_common.telemetry import setup_telemetry
from filings_notifier.channels import (
    DiscordSender,
    LogEmailSender,
    Sender,
    SlackSender,
    SmtpEmailSender,
)
from filings_notifier.delivery import EmailLimits
from filings_notifier.handler import CallNotificationHandler, NotificationHandler, TopicHandler
from filings_notifier.retries import AlertRetrier

PROCESS_NAME = "filings-notifier"
CONSUMER_GROUP = "notifier"
# Deliveries that fail are kept and retried (filings_notifier.retries), so what reaches the consume
# loop is the database being away. Over a minute of attempts (1 + 2 + ... + 32 s) outlasts its
# restart; three attempts, the default, take three seconds.
MAX_ATTEMPTS = 7
logger = logging.getLogger("filings_notifier")


class AlertSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ALERTS_", env_file=".env", extra="ignore")

    # The website's public address (https://app.<domain>), once it has one: each alert's title
    # then links the filing's or call's page there, with the original beside it. Unset, alerts
    # link the original only.
    site_url: AnyHttpUrl | None = None
    # The API's public address (https://api.<domain>): email alerts' one-click unsubscribe links
    # point there, signed with UNSUBSCRIBE_SECRET. Unset (or no secret): no links.
    api_url: AnyHttpUrl | None = None

    @field_validator("site_url", "api_url", mode="before")
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        return None if value == "" else value  # ALERTS_SITE_URL= in config.env until the domain


class EmailSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="EMAIL_", env_file=".env", extra="ignore")

    # "log" (development) logs emails instead of sending them.
    backend: Literal["log", "smtp"] = "log"
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    sender: str | None = None
    # Where replies go: the sender's address takes no mail (production: the site's contact address).
    reply_to: str | None = None
    # Emails sent in any 24 hours, at most: under Email Delivery's free 100 a day (ADR-0012). And
    # to one account, so that none can use up everyone's.
    daily_limit: int = Field(default=90, ge=1)
    daily_limit_per_user: int = Field(default=20, ge=1)


def email_sender(settings: EmailSettings) -> Sender:
    if settings.backend == "log":
        return LogEmailSender()
    if not (
        settings.smtp_host and settings.smtp_username and settings.smtp_password and settings.sender
    ):
        raise ValueError(
            "EMAIL_BACKEND=smtp needs EMAIL_SMTP_HOST, _USERNAME, _PASSWORD, and EMAIL_SENDER"
        )
    return SmtpEmailSender(
        host=settings.smtp_host,
        port=settings.smtp_port,
        username=settings.smtp_username,
        password=settings.smtp_password.get_secret_value(),
        sender=settings.sender,
        reply_to=settings.reply_to or None,
    )


def main() -> int:
    heartbeat = Heartbeat.for_process(PROCESS_NAME)
    telemetry = setup_telemetry(PROCESS_NAME)
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    kafka = KafkaSettings()
    email = EmailSettings()
    senders: dict[Channel, Sender] = {
        Channel.DISCORD: DiscordSender(),
        Channel.SLACK: SlackSender(),
        Channel.EMAIL: email_sender(email),
    }

    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    engine = create_engine(DatabaseSettings().database_url.get_secret_value())
    dead_letters = KafkaPublisher(kafka.bootstrap_servers)
    try:
        sessions = session_factory(engine)
        alerts = AlertSettings()
        secret = UnsubscribeSettings().secret
        links: dict[str, Any] = {
            "site_url": str(alerts.site_url) if alerts.site_url is not None else None,
            "api_url": str(alerts.api_url) if alerts.api_url is not None else None,
            "unsubscribe_secret": secret.get_secret_value() if secret is not None else None,
            "email_limits": EmailLimits(email.daily_limit, email.daily_limit_per_user),
        }
        filings = NotificationHandler(sessions, senders, **links)
        calls = CallNotificationHandler(sessions, senders, **links)
        run_consumer(
            make_consumer(kafka.bootstrap_servers, CONSUMER_GROUP),
            [Topic.FILINGS_READY, Topic.CALLS_SUMMARIZED],
            TopicHandler({Topic.FILINGS_READY: filings, Topic.CALLS_SUMMARIZED: calls}),
            dead_letters,
            stop,
            max_attempts=MAX_ATTEMPTS,
            consumer_group=CONSUMER_GROUP,
            heartbeat=heartbeat,
            between_messages=AlertRetrier(sessions, filings, calls).run_if_due,
        )
    finally:
        dead_letters.close()
        engine.dispose()
        telemetry.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
