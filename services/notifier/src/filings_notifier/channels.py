"""Alert delivery channels: Discord and Slack webhooks, and email.

Targets come from users. Every sender checks its target first with the shared validation in
`filings_common.targets` (official Discord or Slack webhook URLs only, email addresses without extra
headers), and redirects are never followed, so the notifier can't be pointed at internal addresses.

Failures are classified so retries stay sensible: `DeliveryError` is transient (rate limits,
server errors, network trouble, and anything wrong on our side, such as a refused mail login: retry
later); `PermanentDeliveryError` means the target rejected the alert (a deleted webhook, a refused
recipient: retrying would never help).

Alert text comes from filings, so it is untrusted: Slack's markup is escaped, and Discord's
"[words](address)" links are broken up, since they would show one thing and open another.
"""

import logging
import re
import smtplib
import ssl
from dataclasses import dataclass
from datetime import date
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
from typing import Any, Protocol

import httpx2

from filings_common.db import Channel
from filings_common.parsed import InvestorCall
from filings_common.summaries import DISCLAIMER
from filings_common.targets import mask_email, target_is_valid

logger = logging.getLogger(__name__)


class DeliveryError(Exception):
    """Transient: retrying later may succeed."""


class UncertainDeliveryError(DeliveryError):
    """Transient, but the alert may have gone out: the connection failed while it was sent."""


class PermanentDeliveryError(DeliveryError):
    """The target rejected the alert; retrying won't help."""


@dataclass(frozen=True)
class Alert:
    """An alert about a filing, or about an earnings call's Q&A summary (`call_id` set; ADR-0022):
    then `form_type` is alert_filters.CALL_QA, `filed_at` the call's day, `url` the transcript
    on the company's site, and `accession_no` empty."""

    accession_no: str
    company_name: str
    ticker: str
    form_type: str
    filed_at: date
    headline: str
    summary: str
    key_points: list[str]
    url: str  # the filing on sec.gov
    # The upcoming call an 8-K announces: when, and the webcast link.
    investor_call: InvestorCall | None = None
    # Why this subscription sent it, when the alert alone doesn't say (alert_filters.alert_reason).
    reason: str | None = None
    call_id: int | None = None  # the transcript, for an earnings call's Q&A
    # The website's page for it, once the site has a public address (ALERTS_SITE_URL): the
    # alert's title links it, and `url` (the original) is linked beside it.
    page_url: str | None = None
    # Email only (ADR-0012): the API's one-click unsubscribe URL (the List-Unsubscribe header)
    # and the website's page that confirms it (a link in the body), both carrying a signed token.
    unsubscribe_url: str | None = None
    unsubscribe_page: str | None = None
    # Why the filing is unusual for its company, when the timeline model found it so
    # (filings_common.unusual, ADR-0024): "An 8-K, item 3.02 (...): at that moment ...".
    unusual: str | None = None

    @property
    def unusual_label(self) -> str:
        return f"Unusual for {self.ticker}"

    @property
    def link(self) -> str:
        """Where the alert's title points: the website's page, else the original."""
        return self.page_url or self.url

    @property
    def original_label(self) -> str:
        return "Full transcript" if self.call_id is not None else "Original filing"

    @property
    def subject(self) -> str:
        """What the alert is about, for logs: the accession number, or the call."""
        return self.accession_no if self.call_id is None else f"call {self.call_id}"


class Sender(Protocol):
    def send(self, target: str, alert: Alert) -> None: ...


def _post(http: httpx2.Client, url: str, payload: dict[str, Any], service: str) -> httpx2.Response:
    try:
        response = http.post(url, json=payload)
    except httpx2.TransportError as exc:
        raise DeliveryError(f"{service} unreachable: {exc!r}") from exc
    if response.status_code == 429 or response.status_code >= 500:
        raise DeliveryError(f"{service} returned {response.status_code}")
    if not response.is_success:  # 4xx, or a redirect we deliberately don't follow
        raise PermanentDeliveryError(f"{service} rejected the alert: {response.status_code}")
    return response


def _discord_text(text: str) -> str:
    """`text` with no Markdown link in it: Discord needs the "](" of "[words](address)" together,
    so an invisible space between the two leaves the words and the address as plain text."""
    return text.replace("](", "]\u200b(")


class DiscordSender:
    def __init__(self, *, timeout: float = 10.0, transport: httpx2.BaseTransport | None = None):
        self._http = httpx2.Client(timeout=timeout, transport=transport, follow_redirects=False)

    def send(self, target: str, alert: Alert) -> None:
        if not target_is_valid(Channel.DISCORD, target):
            raise PermanentDeliveryError("not a Discord webhook URL")
        payload = {
            "username": "Filingwire",
            # Never let summary text mention @everyone, roles, or users.
            "allowed_mentions": {"parse": []},
            "embeds": [
                {
                    "title": _discord_text(alert.headline)[:256],
                    "url": alert.link,
                    "description": _discord_text(alert.summary)[:4000],
                    "fields": [
                        {
                            "name": "Company",
                            "value": f"{alert.company_name} ({alert.ticker})",
                            "inline": True,
                        },
                        *_discord_what(alert),
                        *_discord_unusual_field(alert),
                        *_discord_call_field(alert.investor_call),
                        *_discord_original_field(alert),
                    ],
                    "footer": {"text": _with_reason(DISCLAIMER, alert.reason)},
                }
            ],
        }
        _post(self._http, target, payload, "Discord")


def _discord_what(alert: Alert) -> list[dict[str, Any]]:
    if alert.call_id is not None:
        return [{"name": "Earnings call", "value": alert.filed_at.isoformat(), "inline": True}]
    return [
        {"name": "Form", "value": alert.form_type, "inline": True},
        {"name": "Filed", "value": alert.filed_at.isoformat(), "inline": True},
    ]


def _discord_unusual_field(alert: Alert) -> list[dict[str, Any]]:
    if alert.unusual is None:
        return []
    return [{"name": alert.unusual_label, "value": alert.unusual[:1024], "inline": False}]


def _discord_original_field(alert: Alert) -> list[dict[str, Any]]:
    """With the title on the website's page, the original (sec.gov, the transcript) linked too."""
    if alert.page_url is None:
        return []
    return [{"name": alert.original_label, "value": alert.url, "inline": False}]


def _what(alert: Alert) -> str:
    """The alert's subject in words: "Form 8-K · filed 2026-10-13", or the earnings call's day."""
    if alert.call_id is not None:
        return f"earnings call of {alert.filed_at.isoformat()}"
    return f"Form {alert.form_type} · filed {alert.filed_at.isoformat()}"


def _with_reason(text: str, reason: str | None) -> str:
    return f"{reason} \u00b7 {text}" if reason else text


def _discord_call_field(call: InvestorCall | None) -> list[dict[str, Any]]:
    if call is None:
        return []
    value = call.when() + (f"\n{call.webcast_url}" if call.webcast_url else "")
    return [{"name": call.kind, "value": _discord_text(value)[:1024], "inline": False}]


def _slack_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


SLACK_SECTION_MAX = 3000  # Slack refuses a longer text (its limit for a section block)


def _slack_section(alert: Alert) -> str:
    """The alert's main block. A summary too long for it is cut, and ends in an ellipsis."""
    before = f"*<{alert.link}|{_slack_escape(alert.headline)}>*\n"
    after = f"\n_{alert.unusual_label}:_ {_slack_escape(alert.unusual)}" if alert.unusual else ""
    if alert.investor_call:
        after += f"\n{_slack_escape(alert.investor_call.describe())}"
    summary = _slack_escape(alert.summary)
    room = SLACK_SECTION_MAX - len(before) - len(after)
    if len(summary) > room:
        # Not in the middle of an escaped character ("&am").
        summary = re.sub(r"&[a-z]*$", "", summary[: max(0, room - 1)]) + "\u2026"
    return (before + summary + after)[:SLACK_SECTION_MAX]


class SlackSender:
    def __init__(self, *, timeout: float = 10.0, transport: httpx2.BaseTransport | None = None):
        self._http = httpx2.Client(timeout=timeout, transport=transport, follow_redirects=False)

    def send(self, target: str, alert: Alert) -> None:
        if not target_is_valid(Channel.SLACK, target):
            raise PermanentDeliveryError("not a Slack webhook URL")
        context = (
            f"{alert.company_name} ({alert.ticker}) · {_what(alert)} · "
            f"{_with_reason(DISCLAIMER, alert.reason)}"
        )
        original = (
            [{"type": "mrkdwn", "text": f"<{alert.url}|{alert.original_label}>"}]
            if alert.page_url is not None
            else []
        )
        payload = {
            # The notification's text, also read as markup: escaped like the blocks.
            "text": f"[{alert.ticker}] {_slack_escape(alert.headline)} {alert.link}",
            "blocks": [
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": _slack_section(alert)},
                },
                {
                    "type": "context",
                    "elements": [
                        {"type": "mrkdwn", "text": _slack_escape(context)},
                        *original,
                    ],
                },
            ],
        }
        _post(self._http, target, payload, "Slack")


def _email_message(
    target: str, alert: Alert, sender: str, reply_to: str | None = None
) -> EmailMessage:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = target
    if reply_to is not None:
        message["Reply-To"] = reply_to  # the sending address takes no mail
    # RFC 5322 wants both, and mail providers' spam checks count a message without them.
    message["Date"] = formatdate(usegmt=True)
    message["Message-ID"] = make_msgid(domain=parseaddr(sender)[1].rpartition("@")[2] or None)
    # One line: a line break would make the header invalid (FilingSummary already removes them).
    message["Subject"] = " ".join(f"[{alert.ticker}] {alert.headline}".split())
    if alert.unsubscribe_url is not None:
        # RFC 8058: mail apps show an Unsubscribe button that POSTs here, with no page to visit.
        message["List-Unsubscribe"] = f"<{alert.unsubscribe_url}>"
        message["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    points = "\n".join(f"- {p}" for p in alert.key_points)
    call = f"{alert.investor_call.describe()}\n\n" if alert.investor_call else ""
    unusual = f"{alert.unusual_label}: {alert.unusual}\n\n" if alert.unusual else ""
    if alert.call_id is not None:
        about = (
            f"{alert.company_name} ({alert.ticker}), earnings call of "
            f"{alert.filed_at.isoformat()}\nFull transcript, on the company's site: {alert.url}"
        )
    else:
        about = (
            f"{alert.company_name} ({alert.ticker}), Form {alert.form_type}, "
            f"filed {alert.filed_at.isoformat()}\nOriginal filing: {alert.url}"
        )
    if alert.page_url is not None:
        about = f"On the website: {alert.page_url}\n{about}"
    message.set_content(
        f"{alert.headline}\n\n{alert.summary}\n\n{points}\n\n{unusual}{call}{about}\n\n"
        + (f"{alert.reason}\n" if alert.reason else "")
        + f"{DISCLAIMER}\n"
        + (f"\nStop these alerts: {alert.unsubscribe_page}\n" if alert.unsubscribe_page else "")
    )
    return message


class SmtpEmailSender:
    """Email over SMTP with STARTTLS (Oracle Cloud Email Delivery in production)."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        sender: str,
        reply_to: str | None = None,
        timeout: float = 20.0,
    ) -> None:
        self._host, self._port, self._timeout = host, port, timeout
        self._username, self._password, self._sender = username, password, sender
        self._reply_to = reply_to

    def send(self, target: str, alert: Alert) -> None:
        if not target_is_valid(Channel.EMAIL, target):
            raise PermanentDeliveryError("not a valid email address")
        message = _email_message(target, alert, self._sender, self._reply_to)
        sending = accepted = False
        try:
            with smtplib.SMTP(self._host, self._port, timeout=self._timeout) as smtp:
                # A verifying context: smtplib's default accepts any certificate, which would hand
                # the credentials and the alert to anyone on the network path.
                smtp.starttls(context=ssl.create_default_context())
                smtp.login(self._username, self._password)
                sending = True
                smtp.send_message(message)
                accepted = True
        except (smtplib.SMTPException, OSError) as exc:
            if accepted:  # only the goodbye failed; sending it again would be a duplicate
                logger.info("SMTP connection closed badly after an email: %s", type(exc).__name__)
                return
            raise _smtp_error(exc, sending=sending) from exc


def _smtp_error(exc: Exception, *, sending: bool) -> DeliveryError:
    """Permanent only when the server refuses this recipient or this message for good. A refused
    login or sender is our mistake: the alert waits until it is fixed."""
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        # The codes only: the refusal is keyed by the recipient's (personal) address.
        codes = [code for code, _ in exc.recipients.values()]
        refused = f"recipient refused (SMTP {', '.join(map(str, codes))})"
        permanent = all(500 <= code < 600 for code in codes)
        return PermanentDeliveryError(refused) if permanent else DeliveryError(refused)
    if isinstance(exc, smtplib.SMTPNotSupportedError):
        return PermanentDeliveryError("the mail server can't send to this address")
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return DeliveryError(f"the mail server refused our login (SMTP {exc.smtp_code})")
    if isinstance(exc, smtplib.SMTPResponseException):
        rejected = isinstance(exc, smtplib.SMTPDataError) and 500 <= exc.smtp_code < 600
        kind = PermanentDeliveryError if rejected else DeliveryError
        return kind(f"SMTP {exc.smtp_code}")
    return (UncertainDeliveryError if sending else DeliveryError)(f"SMTP failed: {exc!r}")


class LogEmailSender:
    """Development stand-in: logs the email instead of sending it, with the recipient masked
    (logs are kept and shipped where personal addresses don't belong)."""

    def send(self, target: str, alert: Alert) -> None:
        if not target_is_valid(Channel.EMAIL, target):
            raise PermanentDeliveryError("not a valid email address")
        logger.info(
            "email (not sent: EMAIL_BACKEND=log) to %s about %s: %s",
            mask_email(target),
            alert.subject,
            alert.headline,
        )
