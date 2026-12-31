import json
import logging
import smtplib
import ssl
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, ClassVar

import httpx2
import pytest

from filings_common.alert_filters import CALL_QA
from filings_common.parsed import InvestorCall
from filings_common.targets import mask_email
from filings_notifier.channels import (
    Alert,
    DeliveryError,
    DiscordSender,
    LogEmailSender,
    PermanentDeliveryError,
    SlackSender,
    SmtpEmailSender,
    UncertainDeliveryError,
)

DISCORD = "https://discord.com/api/webhooks/123456/abc-DEF_789"
SLACK = "https://hooks.slack.com/services/T000/B000/XXXXyyyy1234"
ALERT = Alert(
    accession_no="0000320193-26-000001",
    company_name="Apple Inc.",
    ticker="AAPL",
    form_type="8-K",
    filed_at=date(2026, 9, 28),
    headline="Apple names <new> CFO & more @everyone",
    summary="Apple appointed a new CFO.",
    key_points=["Effective October 1"],
    url="https://www.sec.gov/Archives/x.htm",
)
CALL = InvestorCall(
    kind="Earnings call",
    day=date(2026, 10, 29),
    starts_at=datetime(2026, 10, 29, 21, 0, tzinfo=UTC),
    webcast_url="https://investor.apple.com",
)


def recorder(
    *responses: httpx2.Response | Exception,
) -> tuple[httpx2.MockTransport, list[httpx2.Request]]:
    requests: list[httpx2.Request] = []
    pending = list(responses)

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        response = pending.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    return httpx2.MockTransport(handler), requests


def test_discord_payload_never_mentions_anyone() -> None:
    transport, requests = recorder(httpx2.Response(204))
    DiscordSender(transport=transport).send(DISCORD, ALERT)
    body = json.loads(requests[0].content)
    assert body["allowed_mentions"] == {"parse": []}
    embed = body["embeds"][0]
    assert (embed["title"], embed["url"]) == (ALERT.headline, ALERT.url)
    assert {"name": "Form", "value": "8-K", "inline": True} in embed["fields"]


def test_slack_payload_escapes_markup() -> None:
    transport, requests = recorder(httpx2.Response(200, text="ok"))
    SlackSender(transport=transport).send(SLACK, ALERT)
    payload = json.loads(requests[0].content)
    section = payload["blocks"][0]["text"]["text"]
    assert section.startswith(f"*<{ALERT.url}|Apple names &lt;new&gt; CFO &amp; more @everyone>*")
    assert payload["text"].startswith("[AAPL] Apple names &lt;new&gt; CFO &amp; more")


def test_every_channel_says_why_when_given_a_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    alert = replace(ALERT, reason="Your alert: LEN")
    transport, requests = recorder(httpx2.Response(204), httpx2.Response(200, text="ok"))
    DiscordSender(transport=transport).send(DISCORD, alert)
    SlackSender(transport=transport).send(SLACK, alert)
    discord, slack = (json.loads(r.content) for r in requests)
    assert discord["embeds"][0]["footer"]["text"].startswith("Your alert: LEN \u00b7 Automated")
    assert "Your alert: LEN \u00b7 Automated" in slack["blocks"][1]["elements"][0]["text"]
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    FakeSmtp.sent, FakeSmtp.refuse = [], False
    SmtpEmailSender(host="smtp", port=587, username="u", password="p", sender="a@example.com").send(
        "ops@example.com", alert
    )
    assert "\n\nYour alert: LEN\nAutomated summary" in FakeSmtp.sent[0].get_content()


UNUSUAL = (
    "An 8-K, item 3.02 (Unregistered Sales of Equity Securities): at that moment the model "
    "expected about one every 10 years, more unusual than 99% of the company's 127 filings before."
)


def test_every_channel_says_why_a_filing_is_unusual(monkeypatch: pytest.MonkeyPatch) -> None:
    alert = replace(ALERT, unusual=UNUSUAL)
    transport, requests = recorder(httpx2.Response(204), httpx2.Response(200, text="ok"))
    DiscordSender(transport=transport).send(DISCORD, alert)
    SlackSender(transport=transport).send(SLACK, alert)
    discord, slack = (json.loads(r.content) for r in requests)
    assert {"name": "Unusual for AAPL", "value": UNUSUAL, "inline": False} in discord["embeds"][0][
        "fields"
    ]
    assert (
        "\n_Unusual for AAPL:_ An 8-K, item 3.02 (Unregistered Sales of Equity Securities): at"
        in slack["blocks"][0]["text"]["text"]
    )
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    FakeSmtp.sent, FakeSmtp.refuse = [], False
    SmtpEmailSender(host="smtp", port=587, username="u", password="p", sender="a@example.com").send(
        "ops@example.com", alert
    )
    assert f"\n\nUnusual for AAPL: {UNUSUAL}\n\n" in FakeSmtp.sent[0].get_content()


def test_an_ordinary_filing_says_nothing_about_it() -> None:
    transport, requests = recorder(httpx2.Response(204), httpx2.Response(200, text="ok"))
    DiscordSender(transport=transport).send(DISCORD, ALERT)
    SlackSender(transport=transport).send(SLACK, ALERT)
    assert "Unusual" not in requests[0].content.decode()
    assert "Unusual" not in requests[1].content.decode()


def test_slack_fallback_text_cant_mention_the_channel() -> None:
    transport, requests = recorder(httpx2.Response(200, text="ok"))
    SlackSender(transport=transport).send(SLACK, replace(ALERT, headline="Results <!channel>"))
    assert json.loads(requests[0].content)["text"].startswith("[AAPL] Results &lt;!channel&gt; ")


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx2.Response(429, json={"retry_after": 1.5}), DeliveryError),
        (httpx2.Response(503), DeliveryError),
        (httpx2.ConnectError("down"), DeliveryError),
        (httpx2.Response(404, json={"message": "Unknown Webhook"}), PermanentDeliveryError),
        (httpx2.Response(302, headers={"Location": "http://10.0.0.1/"}), PermanentDeliveryError),
    ],
)
def test_failures_are_classified(
    response: httpx2.Response | Exception, error: type[Exception]
) -> None:
    transport, requests = recorder(response)
    with pytest.raises(error) as excinfo:
        DiscordSender(transport=transport).send(DISCORD, ALERT)
    if error is DeliveryError:
        assert not isinstance(excinfo.value, PermanentDeliveryError)
    assert len(requests) == 1  # redirects are never followed


def test_invalid_targets_are_rejected_before_any_request() -> None:
    transport, requests = recorder()
    with pytest.raises(PermanentDeliveryError):
        SlackSender(transport=transport).send("https://example.com/hook", ALERT)
    with pytest.raises(PermanentDeliveryError):
        LogEmailSender().send("bad\naddress@example.com", ALERT)
    assert requests == []


@pytest.mark.parametrize(
    ("address", "masked"),
    [
        ("ada.lovelace@example.com", "a***@example.com"),
        ("a@example.com", "a***@example.com"),
        ("Ada+alerts@mail.example.co.uk", "A***@mail.example.co.uk"),
    ],
)
def test_email_addresses_are_masked(address: str, masked: str) -> None:
    assert mask_email(address) == masked


def test_the_log_backend_masks_the_recipient(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="filings_notifier.channels"):
        LogEmailSender().send("ada.lovelace@example.com", ALERT)
    [record] = caplog.records
    message = record.getMessage()
    assert "lovelace" not in message
    assert "to a***@example.com about 0000320193-26-000001: Apple names" in message


class FakeSmtp:
    sent: ClassVar[list[Any]] = []
    refuse: ClassVar[bool] = False
    tls: ClassVar[ssl.SSLContext | None] = None

    def __init__(self, host: str, port: int, timeout: float) -> None:
        self.host = host

    def __enter__(self) -> "FakeSmtp":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def starttls(self, *, context: ssl.SSLContext | None = None) -> None:
        FakeSmtp.tls = context

    def login(self, username: str, password: str) -> None:
        pass

    def send_message(self, message: Any) -> None:
        if FakeSmtp.refuse:
            raise smtplib.SMTPRecipientsRefused({message["To"]: (550, b"no such user")})
        FakeSmtp.sent.append(message)


def test_smtp_email(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    FakeSmtp.sent, FakeSmtp.refuse = [], False
    sender = SmtpEmailSender(
        host="smtp",
        port=587,
        username="u",
        password="p",
        sender="Filingwire <alerts@example.com>",
        reply_to="contact@example.com",
    )
    sender.send("ops@example.com", ALERT)
    [message] = FakeSmtp.sent
    assert message["Subject"] == f"[AAPL] {ALERT.headline}"
    assert message["Reply-To"] == "contact@example.com"
    # Date and Message-ID, which spam filters expect; the ID in the sender's own domain.
    assert parsedate_to_datetime(message["Date"]).utcoffset() == timedelta(0)
    assert message["Message-ID"].endswith("@example.com>")
    assert ALERT.url in message.get_content()
    # The mail server's certificate and name are checked (smtplib's default checks neither).
    assert FakeSmtp.tls is not None
    assert (FakeSmtp.tls.verify_mode, FakeSmtp.tls.check_hostname) == (ssl.CERT_REQUIRED, True)

    FakeSmtp.refuse = True
    with pytest.raises(PermanentDeliveryError, match=r"recipient refused \(SMTP 550\)") as error:
        sender.send("gone@example.com", ALERT)
    assert "gone@example.com" not in str(error.value)  # it ends up in logs


@pytest.mark.parametrize(
    ("stage", "raised", "error", "message"),
    [
        # Our login or sending address refused: our mistake to fix, and the alert waits for it.
        (
            "login",
            smtplib.SMTPAuthenticationError(535, b"Authentication credentials invalid"),
            DeliveryError,
            r"the mail server refused our login \(SMTP 535\)",
        ),
        (
            "send",
            smtplib.SMTPSenderRefused(550, b"not approved", "alerts@example.com"),
            DeliveryError,
            "SMTP 550",
        ),
        ("send", smtplib.SMTPDataError(451, b"try later"), DeliveryError, "SMTP 451"),
        ("send", smtplib.SMTPDataError(554, b"rejected"), PermanentDeliveryError, "SMTP 554"),
        # A mailbox that is busy, or a server that asks to try again (greylisting).
        (
            "send",
            smtplib.SMTPRecipientsRefused({"ops@example.com": (450, b"greylisted")}),
            DeliveryError,
            r"recipient refused \(SMTP 450\)",
        ),
        ("login", TimeoutError("timed out"), DeliveryError, "SMTP failed"),
        # Cut off while sending: it may have gone out, so it counts toward the daily limits.
        ("send", smtplib.SMTPServerDisconnected("lost"), UncertainDeliveryError, "SMTP failed"),
    ],
)
def test_smtp_failures_are_classified(
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    raised: Exception,
    error: type[DeliveryError],
    message: str,
) -> None:
    class Failing(FakeSmtp):
        def login(self, username: str, password: str) -> None:
            if stage == "login":
                raise raised

        def send_message(self, message: Any) -> None:
            raise raised

    monkeypatch.setattr(smtplib, "SMTP", Failing)
    with pytest.raises(DeliveryError, match=message) as excinfo:
        smtp_sender().send("ops@example.com", ALERT)
    assert type(excinfo.value) is error
    assert "ops@example.com" not in str(excinfo.value)


def test_an_email_accepted_before_the_connection_broke_was_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class RudeGoodbye(FakeSmtp):
        def __exit__(self, *exc: object) -> None:
            raise smtplib.SMTPResponseException(421, b"closing")

    monkeypatch.setattr(smtplib, "SMTP", RudeGoodbye)
    FakeSmtp.sent, FakeSmtp.refuse = [], False
    smtp_sender().send("ops@example.com", ALERT)  # no error: sending it again would be a duplicate
    assert len(FakeSmtp.sent) == 1


def smtp_sender() -> SmtpEmailSender:
    return SmtpEmailSender(
        host="smtp", port=587, username="u", password="p", sender="Filingwire <alerts@example.com>"
    )


def test_slack_text_never_passes_its_limit() -> None:
    transport, requests = recorder(httpx2.Response(200), httpx2.Response(200))
    sender = SlackSender(transport=transport)
    # Every character escapes to five, and the cut mustn't leave half of one.
    sender.send(SLACK, replace(ALERT, summary="&" * 2900, investor_call=CALL, unusual="Rare."))
    sender.send(SLACK, replace(ALERT, summary="x" * 2000))
    long, short = (json.loads(r.content)["blocks"][0]["text"]["text"] for r in requests)
    assert len(long) <= 3000
    summary = long.split("\n")[1]
    assert summary.endswith("&amp;\u2026")
    assert summary.removesuffix("\u2026").replace("&amp;", "") == ""
    assert "Rare." in long
    assert CALL.describe() in long
    assert short.endswith("x" * 2000)


def test_discord_shows_no_link_a_filing_wrote() -> None:
    transport, requests = recorder(httpx2.Response(204))
    text = "[Claim your refund](https://evil.example/pay)"
    DiscordSender(transport=transport).send(DISCORD, replace(ALERT, headline=text, summary=text))
    [embed] = json.loads(requests[0].content)["embeds"]
    for shown in (embed["title"], embed["description"]):
        assert "](" not in shown
        assert shown.replace("\u200b", "") == text  # the words and the address both show


def test_an_announced_call_is_in_every_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    alert = replace(ALERT, investor_call=CALL)
    line = "Earnings call: Oct 29, 2026, 5:00 pm ET, https://investor.apple.com"
    assert CALL.describe() == line

    transport, requests = recorder(httpx2.Response(204), httpx2.Response(200, text="ok"))
    DiscordSender(transport=transport).send(DISCORD, alert)
    SlackSender(transport=transport).send(SLACK, alert)
    fields = json.loads(requests[0].content)["embeds"][0]["fields"]
    assert fields[-1] == {
        "name": "Earnings call",
        "value": "Oct 29, 2026, 5:00 pm ET\nhttps://investor.apple.com",
        "inline": False,
    }
    assert json.loads(requests[1].content)["blocks"][0]["text"]["text"].endswith(f"\n{line}")

    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    FakeSmtp.sent, FakeSmtp.refuse = [], False
    SmtpEmailSender(host="smtp", port=587, username="u", password="p", sender="a@example.com").send(
        "ops@example.com", alert
    )
    assert f"{line}\n" in FakeSmtp.sent[0].get_content()


def test_no_call_no_call_field() -> None:
    transport, requests = recorder(httpx2.Response(204))
    DiscordSender(transport=transport).send(DISCORD, ALERT)
    names = [f["name"] for f in json.loads(requests[0].content)["embeds"][0]["fields"]]
    assert names == ["Company", "Form", "Filed"]


def test_a_line_break_in_a_headline_cant_break_the_email(monkeypatch: pytest.MonkeyPatch) -> None:
    # A Subject header can't hold a line break; building the message would raise and stall the
    # filing's other alerts. Alerts normally come from FilingSummary, which removes them.
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    FakeSmtp.sent, FakeSmtp.refuse = [], False
    alert = replace(ALERT, headline="Apple names a new CFO\nBcc: someone@example.com")
    SmtpEmailSender(host="smtp", port=587, username="u", password="p", sender="a@example.com").send(
        "ops@example.com", alert
    )
    [message] = FakeSmtp.sent
    assert message["Subject"] == "[AAPL] Apple names a new CFO Bcc: someone@example.com"
    assert message["Bcc"] is None


CALL_SOURCE = "https://www.microsoft.com/en-us/investor/events/fy-2027/earnings-fy-2027-q1"
CALL_ALERT = Alert(
    accession_no="",
    company_name="Microsoft",
    ticker="MSFT",
    form_type=CALL_QA,
    filed_at=date(2026, 10, 28),
    headline="Earnings call Q&A: Microsoft on AI capacity",
    summary="Analysts asked about capacity and capital.",
    key_points=["Capacity constrained through the year"],
    url=CALL_SOURCE,
    call_id=7,
)


# --- Earnings-call Q&A alerts (ADR-0022) ----------------------------------------------------------


def test_discord_shows_the_call_day_and_links_the_transcript() -> None:
    transport, requests = recorder(httpx2.Response(204))
    DiscordSender(transport=transport).send(DISCORD, CALL_ALERT)
    embed = json.loads(requests[0].content)["embeds"][0]
    assert (embed["title"], embed["url"]) == (CALL_ALERT.headline, CALL_SOURCE)
    assert {"name": "Earnings call", "value": "2026-10-28", "inline": True} in embed["fields"]
    assert not any(field["name"] in ("Form", "Filed") for field in embed["fields"])


def test_slack_and_email_name_the_call_not_a_form(monkeypatch: pytest.MonkeyPatch) -> None:
    transport, requests = recorder(httpx2.Response(200, text="ok"))
    SlackSender(transport=transport).send(SLACK, CALL_ALERT)
    context = json.loads(requests[0].content)["blocks"][1]["elements"][0]["text"]
    assert context.startswith("Microsoft (MSFT) · earnings call of 2026-10-28 · Automated")
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    FakeSmtp.sent, FakeSmtp.refuse = [], False
    SmtpEmailSender(host="smtp", port=587, username="u", password="p", sender="a@example.com").send(
        "ops@example.com", CALL_ALERT
    )
    email = FakeSmtp.sent[0]
    assert email["Subject"] == "[MSFT] Earnings call Q&A: Microsoft on AI capacity"
    body = email.get_content()
    assert "Microsoft (MSFT), earnings call of 2026-10-28\n" in body
    assert f"Full transcript, on the company's site: {CALL_SOURCE}" in body
    assert "Form " not in body


# --- Links to the website's pages (ALERTS_SITE_URL) -----------------------------------------------

PAGE = "https://app.example.com/filings/0000320193-26-000001"


def test_with_a_website_the_title_links_its_page_and_the_original_is_beside_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alert = replace(ALERT, page_url=PAGE)
    transport, requests = recorder(httpx2.Response(204), httpx2.Response(200, text="ok"))
    DiscordSender(transport=transport).send(DISCORD, alert)
    SlackSender(transport=transport).send(SLACK, alert)
    discord, slack = (json.loads(r.content) for r in requests)
    embed = discord["embeds"][0]
    assert embed["url"] == PAGE
    assert {"name": "Original filing", "value": ALERT.url, "inline": False} in embed["fields"]
    assert slack["blocks"][0]["text"]["text"].startswith(f"*<{PAGE}|")
    assert slack["blocks"][1]["elements"][1] == {
        "type": "mrkdwn",
        "text": f"<{ALERT.url}|Original filing>",
    }
    assert slack["text"].endswith(PAGE)
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    FakeSmtp.sent, FakeSmtp.refuse = [], False
    SmtpEmailSender(host="smtp", port=587, username="u", password="p", sender="a@example.com").send(
        "ops@example.com", alert
    )
    body = FakeSmtp.sent[0].get_content()
    assert f"On the website: {PAGE}\nApple Inc. (AAPL), Form 8-K" in body
    assert f"Original filing: {ALERT.url}" in body


def test_a_call_alerts_original_is_the_transcript() -> None:
    page = "https://app.example.com/calls/qa/7"
    transport, requests = recorder(httpx2.Response(204))
    DiscordSender(transport=transport).send(DISCORD, replace(CALL_ALERT, page_url=page))
    embed = json.loads(requests[0].content)["embeds"][0]
    assert embed["url"] == page
    assert {"name": "Full transcript", "value": CALL_SOURCE, "inline": False} in embed["fields"]


def test_without_a_website_nothing_extra_is_linked() -> None:
    transport, requests = recorder(httpx2.Response(204))
    DiscordSender(transport=transport).send(DISCORD, ALERT)
    fields = json.loads(requests[0].content)["embeds"][0]["fields"]
    assert not any(field["name"] == "Original filing" for field in fields)


def test_an_email_with_unsubscribe_links_offers_one_click(monkeypatch: pytest.MonkeyPatch) -> None:
    url = "https://api.example.com/unsubscribe?token=7.abc"
    page = "https://app.example.com/unsubscribe?token=7.abc"
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    FakeSmtp.sent, FakeSmtp.refuse = [], False
    sender = SmtpEmailSender(host="smtp", port=587, username="u", password="p", sender="a@x.com")
    sender.send("ops@example.com", replace(ALERT, unsubscribe_url=url, unsubscribe_page=page))
    sender.send("ops@example.com", ALERT)
    linked, plain = FakeSmtp.sent
    assert linked["List-Unsubscribe"] == f"<{url}>"
    assert linked["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"  # RFC 8058
    assert linked.get_content().endswith(f"\nStop these alerts: {page}\n")
    assert plain["List-Unsubscribe"] is None
    assert "Stop these alerts" not in plain.get_content()
