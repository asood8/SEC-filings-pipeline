"""Subscriptions CRUD. Most tests sign users in by overriding the `current_user` dependency;
one goes through Google sign-in and the real session cookie."""

import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from typing import Any, cast, get_args

import httpx2
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.engine import Engine

from filings_api.auth import current_user
from filings_api.queries import SessionDep
from filings_api.routes import subscriptions
from filings_api.routes.subscriptions import MAX_SUBSCRIPTIONS, _lock_user
from filings_api.schemas import AlertFormType
from filings_common.alert_filters import CALL_QA
from filings_common.db import (
    CallSummary,
    CallTranscript,
    Company,
    Filing,
    FilingStatus,
    Form4Filing,
    Form4Transaction,
    Notification,
    NotificationStatus,
    Subscription,
    User,
    session_factory,
)

pytestmark = pytest.mark.integration

ClientFactory = Callable[..., TestClient]
SignIn = Callable[[str], TestClient]

TOKEN = "s3cr3t-Token_abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJKLMNOPQRSTU1234"
DISCORD = f"https://discord.com/api/webhooks/112233445566778899/{TOKEN}"
DISCORD_MASKED = "https://discord.com/api/webhooks/112233445566778899/…1234"
SLACK = "https://hooks.slack.com/services/T0AB12CD3/B0EF45GH6/aBcDeFgHiJkLmNoPqRsT9876"
SLACK_MASKED = "https://hooks.slack.com/services/T0AB12CD3/B0EF45GH6/…9876"
ALICE_EMAIL = "Alice@example.com"


@pytest.fixture
def users(seeded: Engine) -> dict[str, int]:
    """Two users, and Berkshire on the watchlist (a ticker SEC writes with a dash)."""
    with session_factory(seeded).begin() as session:
        session.add(
            Company(cik=1067983, ticker="BRK-B", name="BERKSHIRE HATHAWAY INC", on_watchlist=True)
        )
        alice = User(email=ALICE_EMAIL, google_sub="google-alice")
        bob = User(email="bob@example.com", google_sub="google-bob")
        session.add_all([alice, bob])
        session.flush()
        return {"alice": alice.id, "bob": bob.id}


@pytest.fixture
def sign_in(make_client: ClientFactory, users: dict[str, int]) -> SignIn:
    """A client signed in as the named user."""

    def build(name: str) -> TestClient:
        client = make_client()
        user_id = users[name]

        def signed_in(session: SessionDep) -> User:
            return session.get_one(User, user_id)

        cast(FastAPI, client.app).dependency_overrides[current_user] = signed_in
        return client

    return build


def subscribe(client: TestClient, **fields: Any) -> httpx2.Response:
    body = {"ticker": "AAPL", "channel": "discord", "target": DISCORD} | fields
    return client.post("/subscriptions", json=body)


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/subscriptions", None),
        ("POST", "/subscriptions", {"ticker": "AAPL", "channel": "email"}),
        ("PATCH", "/subscriptions/1", {"form_types": ["4"]}),
        ("DELETE", "/subscriptions/1", None),
    ],
)
def test_requires_sign_in(
    make_client: ClientFactory, method: str, path: str, body: dict[str, Any] | None
) -> None:
    assert make_client().request(method, path, json=body).status_code == 401


def test_create_list_change_and_delete(sign_in: SignIn) -> None:
    alice = sign_in("alice")
    created = subscribe(alice, form_types=["8-K", "4", "8-K"])
    assert created.status_code == 201
    subscription = created.json()
    assert subscription["company"] == {"cik": 320193, "ticker": "AAPL", "name": "Apple Inc."}
    assert subscription["form_types"] == ["4", "8-K"]  # deduplicated and sorted
    # Every Form 4 by default.
    assert (subscription["form4_trades"], subscription["form4_min_value"]) == ("all", None)
    assert subscription["form8k_items"] == []  # every 8-K
    assert (subscription["channel"], subscription["target"]) == ("discord", DISCORD_MASKED)
    assert alice.get("/subscriptions").json() == [subscription]

    path = f"/subscriptions/{subscription['id']}"
    changes: list[tuple[dict[str, Any], dict[str, Any]]] = [
        ({"form_types": ["8-K"]}, {"form_types": ["8-K"]}),
        (
            {"form4_trades": "purchases", "form4_min_value": 100_000},
            {"form4_trades": "purchases", "form4_min_value": 100_000},
        ),
        # Omitted, the Form 4 filters keep their values.
        ({"channel": "slack", "target": SLACK}, {"channel": "slack", "target": SLACK_MASKED}),
        ({"channel": "email"}, {"channel": "email", "target": ALICE_EMAIL}),  # own address
        ({"form_types": []}, {"form_types": []}),  # every form
        ({"form4_min_value": None}, {"form4_min_value": None}),  # an explicit null removes it
        ({"form8k_items": ["5.02", "2.02", "2.02"]}, {"form8k_items": ["2.02", "5.02"]}),
        ({"form8k_items": []}, {"form8k_items": []}),
        ({"form4_trades": "all"}, {"form4_trades": "all"}),
        ({}, {}),
    ]
    for change, expected in changes:
        response = alice.patch(path, json=change)
        assert response.status_code == 200, change
        subscription |= expected
        assert response.json() == subscription
    assert alice.get("/subscriptions").json() == [subscription]

    deleted = alice.delete(path)
    assert (deleted.status_code, deleted.content) == (204, b"")
    assert alice.get("/subscriptions").json() == []
    assert alice.delete(path).status_code == 404


def test_responses_are_never_cached(sign_in: SignIn) -> None:
    alice = sign_in("alice")
    created = subscribe(alice)
    path = f"/subscriptions/{created.json()['id']}"
    responses = [
        created,
        alice.get("/subscriptions"),
        alice.patch(path, json={"form_types": ["4"]}),
        alice.delete(path),
        alice.delete(path),  # 404
        subscribe(alice, ticker="NOPE"),  # 422
    ]
    assert [r.status_code for r in responses] == [201, 200, 200, 204, 404, 422]
    assert all(r.headers["Cache-Control"] == "no-store" for r in responses)


def test_tickers_are_normalized(sign_in: SignIn) -> None:
    response = subscribe(sign_in("alice"), ticker=" brk.b ")
    assert response.status_code == 201
    assert response.json()["company"]["ticker"] == "BRK-B"


def test_webhook_urls_are_stored_in_full_but_shown_masked(
    sign_in: SignIn, seeded: Engine, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    alice = sign_in("alice")
    created = subscribe(alice)
    slack = subscribe(alice, channel="slack", target=SLACK)
    listed = alice.get("/subscriptions")

    assert [s["target"] for s in listed.json()] == [DISCORD_MASKED, SLACK_MASKED]
    for response in (created, slack, listed):
        assert TOKEN not in response.text
        assert SLACK not in response.text
    assert TOKEN not in caplog.text
    with session_factory(seeded)() as session:
        assert set(session.scalars(sa.select(Subscription.target))) == {DISCORD, SLACK}


def test_no_new_email_alerts_where_the_site_sends_no_email(
    make_client: ClientFactory, users: dict[str, int], sign_in: SignIn
) -> None:
    # Production logs emails instead of sending them until a mail sender is set up
    # (API_EMAIL_ALERTS=false): an email alert there would never arrive.
    assert sign_in("alice").get("/me").json()["email_alerts"] is True
    client = make_client(email_alerts=False)
    alice = users["alice"]

    def signed_in(session: SessionDep) -> User:
        return session.get_one(User, alice)

    cast(FastAPI, client.app).dependency_overrides[current_user] = signed_in
    assert client.get("/me").json()["email_alerts"] is False

    refused = subscribe(client, channel="email", target=None)
    assert refused.status_code == 422
    assert "email alerts aren't available" in refused.json()["detail"]
    batch = client.post(
        "/subscriptions/batch",
        json={"tickers": ["AAPL"], "destinations": [{"channel": "email"}]},
    )
    assert batch.status_code == 422
    discord = subscribe(client)
    assert discord.status_code == 201
    to_email = client.patch(f"/subscriptions/{discord.json()['id']}", json={"channel": "email"})
    assert to_email.status_code == 422


def test_email_alerts_go_only_to_the_account_address(sign_in: SignIn) -> None:
    alice = sign_in("alice")
    default = subscribe(alice, channel="email", target=None)
    assert default.status_code == 201
    assert default.json()["target"] == ALICE_EMAIL  # shown in full
    any_case = subscribe(alice, ticker="MSFT", channel="email", target=" alice@EXAMPLE.com ")
    assert any_case.status_code == 201
    assert any_case.json()["target"] == ALICE_EMAIL

    stranger = subscribe(alice, ticker="BRK-B", channel="email", target="bob@example.com")
    assert stranger.status_code == 422
    assert "your account's email address" in stranger.json()["detail"]
    injected = f"{ALICE_EMAIL}\nBcc: victim@example.com"
    assert subscribe(alice, ticker="BRK-B", channel="email", target=injected).status_code == 422

    # Changing a subscription follows the same rule.
    email_path = f"/subscriptions/{default.json()['id']}"
    assert alice.patch(email_path, json={"target": "bob@example.com"}).status_code == 422
    webhook = subscribe(alice, ticker="BRK-B").json()
    switch = alice.patch(
        f"/subscriptions/{webhook['id']}", json={"channel": "email", "target": "bob@example.com"}
    )
    assert switch.status_code == 422
    # Moving to a webhook channel needs a webhook URL.
    to_slack = alice.patch(email_path, json={"channel": "slack"})
    assert to_slack.status_code == 422
    assert "target is required" in to_slack.json()["detail"]


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"ticker": "NOPE"}, "unknown ticker: NOPE"),
        ({"ticker": "ZZZZ"}, "ZZZZ is not on the watchlist"),
        ({"form_types": ["4", "10-K"]}, "Input should be '4', '8-K' or 'earnings-call'"),
        ({"channel": "sms"}, "Input should be 'discord', 'slack' or 'email'"),
        ({"target": None}, "target is required: a Discord webhook URL, https://discord.com/"),
        ({"cik": 320193}, "Extra inputs are not permitted"),  # refused, not silently ignored
        ({"ticker": ""}, "at least 1 character"),
        ({"form4_trades": "everything"}, "Input should be 'all', 'open_market' or 'purchases'"),
        ({"form4_min_value": 0}, "greater than or equal to 1"),
        ({"form8k_items": ["2.02", "2.2"]}, "unknown 8-K item(s): 2.2"),
    ],
)
def test_invalid_subscriptions_are_refused(
    sign_in: SignIn, fields: dict[str, Any], message: str
) -> None:
    response = subscribe(sign_in("alice"), **fields)
    assert response.status_code == 422
    assert message in response.text


@pytest.mark.parametrize(
    ("channel", "target"),
    [
        ("discord", "http://discord.com/api/webhooks/1/abc"),  # not https
        ("discord", "https://169.254.169.254/latest/meta-data/"),  # cloud metadata endpoint
        ("discord", "https://127.0.0.1/api/webhooks/1/abc"),
        ("discord", "https://[::1]/api/webhooks/1/abc"),
        ("discord", "https://10.0.0.5:8080/api/webhooks/1/abc"),
        ("discord", "https://localhost/api/webhooks/1/abc"),
        ("discord", "https://discord.com.evil.example/api/webhooks/1/abc"),  # look-alike hosts
        ("discord", "https://evildiscord.com/api/webhooks/1/abc"),
        ("discord", "https://discord.com@10.0.0.1/api/webhooks/1/abc"),  # userinfo trick
        ("discord", "https://discord.com:8443/api/webhooks/1/abc"),
        ("discord", "https://discord.com/api/webhooks/1/abc/../../../admin"),
        ("discord", "https://discord.com/api/webhooks/1/abc?next=http://10.0.0.1/"),
        ("discord", SLACK),  # the other service
        ("slack", "https://hooks.slack.com.evil.example/services/T0/B0/abc"),
        ("slack", "https://hooks.slack.com/services/T0/B0/abc#@10.0.0.1"),
        ("slack", "file:///etc/passwd"),
        ("slack", DISCORD),
    ],
)
def test_webhook_targets_must_be_official_webhook_urls(
    sign_in: SignIn, channel: str, target: str
) -> None:
    response = subscribe(sign_in("alice"), channel=channel, target=target)
    assert response.status_code == 422
    assert response.json()["detail"].startswith("target must be a ")
    assert "webhook URL, https://" in response.json()["detail"]


def test_users_only_see_and_change_their_own(sign_in: SignIn) -> None:
    alice, bob = sign_in("alice"), sign_in("bob")
    mine = subscribe(alice).json()
    path = f"/subscriptions/{mine['id']}"

    assert bob.get("/subscriptions").json() == []
    change = {"form_types": ["4"]}
    foreign, missing = bob.patch(path, json=change), bob.patch("/subscriptions/999999", json=change)
    assert (foreign.status_code, foreign.json()) == (404, {"detail": "subscription not found"})
    assert (missing.status_code, missing.json()) == (foreign.status_code, foreign.json())
    foreign, missing = bob.delete(path), bob.delete("/subscriptions/999999")
    assert (foreign.status_code, foreign.json()) == (404, {"detail": "subscription not found"})
    assert (missing.status_code, missing.json()) == (foreign.status_code, foreign.json())

    assert alice.get("/subscriptions").json() == [mine]  # untouched
    assert subscribe(bob).status_code == 201  # the same target is fine for another user


@pytest.mark.parametrize("subscription_id", [0, 2**63])  # not a Postgres bigint id
def test_out_of_range_ids_are_refused_cleanly(sign_in: SignIn, subscription_id: int) -> None:
    alice = sign_in("alice")
    assert alice.patch(f"/subscriptions/{subscription_id}", json={}).status_code == 422
    assert alice.delete(f"/subscriptions/{subscription_id}").status_code == 422


def test_subscriptions_are_capped_per_user(sign_in: SignIn) -> None:
    alice = sign_in("alice")
    for i in range(MAX_SUBSCRIPTIONS):
        target = f"https://discord.com/api/webhooks/{i}/{TOKEN}"
        assert subscribe(alice, target=target).status_code == 201
    over = subscribe(alice)
    assert over.status_code == 409
    assert f"maximum of {MAX_SUBSCRIPTIONS} subscriptions" in over.json()["detail"]
    assert len(alice.get("/subscriptions").json()) == MAX_SUBSCRIPTIONS
    assert subscribe(sign_in("bob")).status_code == 201  # per user

    first = alice.get("/subscriptions").json()[0]
    assert alice.delete(f"/subscriptions/{first['id']}").status_code == 204
    assert subscribe(alice).status_code == 201  # a slot freed up


def test_concurrent_creates_cannot_exceed_the_cap(sign_in: SignIn) -> None:
    alice = sign_in("alice")
    for i in range(MAX_SUBSCRIPTIONS - 2):
        target = f"https://discord.com/api/webhooks/{i}/{TOKEN}"
        assert subscribe(alice, target=target).status_code == 201
    clients = [sign_in("alice") for _ in range(8)]  # one per thread

    def create(n: int) -> int:
        target = f"https://discord.com/api/webhooks/{100 + n}/{TOKEN}"
        return subscribe(clients[n], target=target).status_code

    with ThreadPoolExecutor(len(clients)) as pool:
        statuses = sorted(pool.map(create, range(len(clients))))
    assert statuses == [201, 201] + [409] * 6
    assert len(alice.get("/subscriptions").json()) == MAX_SUBSCRIPTIONS


def test_duplicates_are_refused(sign_in: SignIn) -> None:
    alice = sign_in("alice")
    first = subscribe(alice, form_types=["4"]).json()
    again = subscribe(alice, form_types=["8-K"])  # other forms, but the same alert target
    assert again.status_code == 409
    assert "already have a subscription to AAPL" in again.json()["detail"]
    assert subscribe(alice, ticker="MSFT").status_code == 201  # another company is fine
    assert subscribe(alice, channel="email", target=None).status_code == 201
    assert subscribe(alice, channel="email", target=ALICE_EMAIL.upper()).status_code == 409

    # Changing a subscription into a copy of another is refused too.
    slack = subscribe(alice, channel="slack", target=SLACK).json()
    clash = alice.patch(
        f"/subscriptions/{slack['id']}", json={"channel": "discord", "target": DISCORD}
    )
    assert clash.status_code == 409
    # Restating its own target is not a clash.
    same = alice.patch(f"/subscriptions/{first['id']}", json={"target": DISCORD})
    assert same.status_code == 200


def test_a_duplicate_that_slips_past_the_check_is_a_conflict(
    sign_in: SignIn, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As if a concurrent insert landed between the duplicate check and the commit: the unique
    # constraint on (user_id, cik, channel, target) catches it.
    monkeypatch.setattr(subscriptions, "_check_not_duplicate", lambda *args, **kwargs: None)
    alice = sign_in("alice")
    assert subscribe(alice).status_code == 201
    duplicate = subscribe(alice)
    assert duplicate.status_code == 409
    assert "already have a subscription to AAPL" in duplicate.json()["detail"]
    assert len(alice.get("/subscriptions").json()) == 1


def test_alert_history_is_deleted_with_the_subscription(
    sign_in: SignIn, seeded: Engine, ids: Any
) -> None:
    alice = sign_in("alice")
    subscription_id = subscribe(alice).json()["id"]
    with session_factory(seeded).begin() as session:
        session.add(Notification(subscription_id=subscription_id, accession_no=ids.apple_8k))

    assert alice.delete(f"/subscriptions/{subscription_id}").status_code == 204
    with session_factory(seeded)() as session:
        assert session.scalars(sa.select(Notification)).all() == []


def test_checks_use_the_email_as_read_under_the_lock(seeded: Engine, users: dict[str, int]) -> None:
    """A sign-in can change the account's email between `current_user` and the lock."""
    sessions = session_factory(seeded)
    with sessions() as session:
        alice = session.get_one(User, users["alice"])
        assert alice.email == ALICE_EMAIL
        with sessions.begin() as other:  # a concurrent sign-in with a new Google address
            other.get_one(User, users["alice"]).email = "alice@new.example"
        assert _lock_user(session, alice).email == "alice@new.example"


def test_signed_in_with_google_and_the_real_cookie(make_client: ClientFactory, google: Any) -> None:
    """End to end, without the override: Google sign-in, the session cookie, and the cross-site
    request checks in front of the subscription routes."""
    client = make_client()
    assert client.post("/auth/google", json={"credential": google.token()}).status_code == 200
    created = subscribe(client, channel="email", target=None)
    assert created.status_code == 201
    assert created.json()["target"] == "ada@example.com"  # the Google account's address
    path = f"/subscriptions/{created.json()['id']}"

    foreign = {"Origin": "https://evil.example"}
    assert client.patch(path, json={"form_types": ["4"]}, headers=foreign).status_code == 403
    assert client.delete(path, headers=foreign).status_code == 403
    form = client.post(
        "/subscriptions",
        content="ticker=AAPL&channel=email",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert form.status_code == 415
    website = {"Origin": "http://localhost:3000"}
    assert client.patch(path, json={"form_types": ["4"]}, headers=website).status_code == 200

    assert client.post("/auth/logout").status_code == 204
    assert client.get("/subscriptions").status_code == 401


def batch(client: TestClient, **fields: Any) -> httpx2.Response:
    body = {"tickers": ["AAPL"], "destinations": [{"channel": "discord", "target": DISCORD}]}
    return client.post("/subscriptions/batch", json=body | fields)


def test_batch_creates_every_combination(sign_in: SignIn) -> None:
    alice = sign_in("alice")
    response = batch(
        alice,
        tickers=["AAPL", "brk.b", "AAPL"],  # duplicates collapse
        form_types=["8-K"],
        destinations=[
            {"channel": "discord", "target": DISCORD},
            {"channel": "slack", "target": SLACK},
            {"channel": "email"},
        ],
    )
    assert response.status_code == 201, response.text
    created = response.json()["created"]
    combos = {(s["company"]["ticker"], s["channel"], s["target"]) for s in created}
    assert combos == {
        (ticker, channel, target)
        for ticker in ["AAPL", "BRK-B"]
        for channel, target in [
            ("discord", DISCORD_MASKED),
            ("slack", SLACK_MASKED),
            ("email", ALICE_EMAIL),
        ]
    }
    assert all(s["form_types"] == ["8-K"] for s in created)
    assert response.json()["existing"] == []
    assert len(alice.get("/subscriptions").json()) == 6


def test_batch_applies_the_filters_to_every_subscription(sign_in: SignIn) -> None:
    alice = sign_in("alice")
    response = batch(
        alice,
        tickers=["AAPL", "BRK-B"],
        form_types=["4"],
        form4_trades="open_market",
        form4_min_value=50_000,
        form8k_items=["5.02", "2.02"],
    )
    assert response.status_code == 201, response.text
    created = response.json()["created"]
    assert len(created) == 2
    assert {(s["form4_trades"], s["form4_min_value"]) for s in created} == {("open_market", 50_000)}
    assert all(s["form8k_items"] == ["2.02", "5.02"] for s in created)


def test_batch_leaves_existing_subscriptions_alone(sign_in: SignIn) -> None:
    alice = sign_in("alice")
    first = subscribe(alice, form_types=["4"]).json()
    response = batch(alice, tickers=["AAPL", "BRK-B"], form_types=["8-K"])
    assert response.status_code == 201
    assert response.json()["existing"] == [first]  # unchanged: still Form 4 only
    assert [s["company"]["ticker"] for s in response.json()["created"]] == ["BRK-B"]
    assert batch(alice, tickers=["AAPL", "BRK-B"]).json()["created"] == []  # safe to repeat


def test_batch_reuses_a_webhook_from_an_existing_subscription(
    sign_in: SignIn, seeded: Engine
) -> None:
    alice, bob = sign_in("alice"), sign_in("bob")
    source = subscribe(alice).json()
    copied = batch(
        alice, tickers=["BRK-B"], destinations=[{"channel": "discord", "target_from": source["id"]}]
    )
    assert copied.status_code == 201
    with session_factory(seeded)() as session:
        stored = session.scalars(sa.select(Subscription).where(Subscription.cik == 1067983)).one()
        assert stored.target == DISCORD  # the full URL, copied server-side

    others = batch(bob, destinations=[{"channel": "discord", "target_from": source["id"]}])
    assert others.status_code == 422  # not Bob's to copy
    wrong_channel = batch(alice, destinations=[{"channel": "slack", "target_from": source["id"]}])
    assert wrong_channel.status_code == 422
    both = batch(
        alice,
        tickers=["MSFT"],
        destinations=[{"channel": "discord", "target": DISCORD, "target_from": source["id"]}],
    )
    assert both.status_code == 422


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"tickers": ["AAPL", "NOPE", "ZZZZ"]}, "unknown ticker(s): NOPE"),
        ({"tickers": ["AAPL", "ZZZZ"]}, "not on the watchlist"),
        (
            {"destinations": [{"channel": "discord", "target": "https://evil.example/hook"}]},
            "Discord webhook URL",
        ),
        ({"destinations": [{"channel": "email", "target": "bob@example.com"}]}, "your account"),
    ],
)
def test_invalid_batches_create_nothing(
    sign_in: SignIn, fields: dict[str, Any], message: str
) -> None:
    alice = sign_in("alice")
    response = batch(alice, **fields)
    assert response.status_code == 422
    assert message in response.json()["detail"]
    assert alice.get("/subscriptions").json() == []


def test_batches_respect_the_cap_all_or_nothing(sign_in: SignIn, seeded: Engine) -> None:
    alice = sign_in("alice")
    with session_factory(seeded).begin() as session:
        tickers = [f"T{i:02d}" for i in range(MAX_SUBSCRIPTIONS)]
        session.add_all(
            Company(cik=9_000_000 + i, ticker=t, name=f"Test {t}", on_watchlist=True)
            for i, t in enumerate(tickers)
        )
    assert batch(alice, tickers=tickers[: MAX_SUBSCRIPTIONS - 1]).status_code == 201
    # The second-to-last already exists, so only the last is new: exactly the maximum.
    assert batch(alice, tickers=tickers[-2:]).status_code == 201
    too_many = batch(alice, tickers=["AAPL"])  # one more
    assert too_many.status_code == 409
    assert len(alice.get("/subscriptions").json()) == MAX_SUBSCRIPTIONS


def test_batch_requires_sign_in(make_client: ClientFactory) -> None:
    assert batch(make_client()).status_code == 401


def test_subscriptions_show_their_last_delivery(sign_in: SignIn, seeded: Engine, ids: Any) -> None:
    alice = sign_in("alice")
    apple = subscribe(alice).json()
    quiet = subscribe(alice, ticker="BRK-B").json()
    with session_factory(seeded).begin() as session:
        session.add_all(
            [
                Notification(
                    subscription_id=apple["id"],
                    accession_no=ids.form4,
                    status=NotificationStatus.SENT,
                    attempts=1,
                    sent_at=sa.func.now(),
                ),
                Notification(
                    subscription_id=apple["id"],
                    accession_no=ids.apple_8k,
                    status=NotificationStatus.FAILED,
                    attempts=1,
                    last_error="Discord rejected the alert: 404",
                ),
            ]
        )
    listed = {s["id"]: s for s in alice.get("/subscriptions").json()}
    last = listed[apple["id"]]["last_delivery"]
    assert (last["status"], last["accession_no"]) == ("failed", ids.apple_8k)  # the newest
    assert last["error"] == "Discord rejected the alert: 404"
    assert listed[quiet["id"]]["last_delivery"] is None

    patched = alice.patch(f"/subscriptions/{apple['id']}", json={"form_types": ["8-K"]}).json()
    assert patched["last_delivery"] == last


def test_a_last_delivery_about_an_earnings_call_names_the_call(
    sign_in: SignIn, seeded: Engine
) -> None:
    alice = sign_in("alice")
    apple = subscribe(alice).json()
    with session_factory(seeded).begin() as session:
        transcript = CallTranscript(
            cik=320193,
            call_date=date(2026, 10, 30),
            source_url="https://ir.example/aapl.pdf",
            text_sha256="x",
            words=9000,
            exchanges=8,
        )
        session.add(transcript)
        session.flush()
        session.add(
            Notification(
                subscription_id=apple["id"],
                transcript_id=transcript.id,
                status=NotificationStatus.SENT,
                attempts=1,
                sent_at=sa.func.now(),
            )
        )
        call_id = transcript.id
    last = alice.get("/subscriptions").json()[0]["last_delivery"]
    assert (last["status"], last["accession_no"], last["call_id"]) == ("sent", None, call_id)


def keyword_alert(client: TestClient, **fields: Any) -> httpx2.Response:
    body = {"query": "buyback", "channel": "discord", "target": DISCORD} | fields
    return client.post("/subscriptions", json=body)


def test_keyword_alerts_on_every_company_or_one(sign_in: SignIn) -> None:
    alice = sign_in("alice")
    anywhere = keyword_alert(alice)
    assert anywhere.status_code == 201, anywhere.text
    assert (anywhere.json()["company"], anywhere.json()["query"]) == (None, "buyback")

    conflict = keyword_alert(alice, query=" buyback ")  # the same query, once trimmed
    assert conflict.status_code == 409
    assert "filings mentioning \u201cbuyback\u201d" in conflict.json()["detail"]

    # One company's matching filings, and its plain alert, are different subscriptions.
    apple = keyword_alert(alice, ticker="AAPL")
    assert apple.status_code == 201, apple.text
    assert (apple.json()["company"]["ticker"], apple.json()["query"]) == ("AAPL", "buyback")
    assert subscribe(alice).status_code == 201
    listed = alice.get("/subscriptions").json()
    assert [(s["company"] and s["company"]["ticker"], s["query"]) for s in listed] == [
        (None, "buyback"),
        ("AAPL", "buyback"),
        ("AAPL", None),
    ]
    # A keyword alert's other settings change like any other's.
    changed = alice.patch(f"/subscriptions/{anywhere.json()['id']}", json={"form_types": ["8-K"]})
    assert (changed.status_code, changed.json()["form_types"]) == (200, ["8-K"])


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"channel": "email"}, "give a ticker, a query, or unusual_only (or a combination)"),
        ({"query": "the", "channel": "email"}, "has no searchable words"),
        ({"query": "-routine", "channel": "email"}, "matches nearly everything"),
        ({"query": "merger OR -routine", "channel": "email"}, "matches nearly everything"),
        ({"query": "   ", "channel": "email"}, "at least 1 character"),
        ({"query": "x" * 101, "channel": "email"}, "at most 100 characters"),
    ],
)
def test_invalid_keyword_alerts_are_refused(
    sign_in: SignIn, body: dict[str, Any], message: str
) -> None:
    response = sign_in("alice").post("/subscriptions", json=body)
    assert response.status_code == 422
    assert message in response.text


def test_batch_makes_keyword_alerts_on_every_company(sign_in: SignIn) -> None:
    alice = sign_in("alice")
    response = batch(
        alice,
        tickers=[],
        query="resign OR retire",
        destinations=[{"channel": "discord", "target": DISCORD}, {"channel": "email"}],
    )
    assert response.status_code == 201, response.text
    created = response.json()["created"]
    assert [(s["company"], s["query"], s["channel"]) for s in created] == [
        (None, "resign OR retire", "discord"),
        (None, "resign OR retire", "email"),
    ]
    again = batch(alice, tickers=[], query="resign OR retire")
    assert [s["id"] for s in again.json()["existing"]] == [created[0]["id"]]
    assert batch(alice, tickers=[]).status_code == 422  # no tickers and no query


# --- Unusual filings only (ADR-0024) --------------------------------------------------------


def test_unusual_only_alerts_on_one_company_or_every_one(sign_in: SignIn) -> None:
    alice = sign_in("alice")
    everywhere = alice.post(
        "/subscriptions", json={"unusual_only": True, "channel": "discord", "target": DISCORD}
    )
    assert everywhere.status_code == 201, everywhere.text
    created = everywhere.json()
    assert (created["company"], created["query"], created["unusual_only"]) == (None, None, True)
    again = alice.post(
        "/subscriptions", json={"unusual_only": True, "channel": "discord", "target": DISCORD}
    )
    assert again.status_code == 409
    assert "every company" in again.json()["detail"]

    apple = subscribe(alice, unusual_only=True)
    assert (apple.status_code, apple.json()["unusual_only"]) == (201, True)
    # A company alert can stop being unusual-only; one on every company would then be
    # about everything, which isn't an alert this site offers.
    changed = alice.patch(f"/subscriptions/{apple.json()['id']}", json={"unusual_only": False})
    assert (changed.status_code, changed.json()["unusual_only"]) == (200, False)
    refused = alice.patch(f"/subscriptions/{created['id']}", json={"unusual_only": False})
    assert refused.status_code == 422
    assert "needs a query or unusual_only" in refused.json()["detail"]
    listed = alice.get("/subscriptions").json()
    assert [(s["company"] and s["company"]["ticker"], s["unusual_only"]) for s in listed] == [
        (None, True),
        ("AAPL", False),
    ]


def test_batch_makes_unusual_only_alerts_on_every_company(sign_in: SignIn) -> None:
    alice = sign_in("alice")
    response = batch(
        alice,
        tickers=[],
        unusual_only=True,
        destinations=[{"channel": "discord", "target": DISCORD}, {"channel": "email"}],
    )
    assert response.status_code == 201, response.text
    assert [
        (s["company"], s["query"], s["unusual_only"], s["channel"])
        for s in response.json()["created"]
    ] == [(None, None, True, "discord"), (None, None, True, "email")]


# --- Preview: which recent filings an alert would have sent ---------------------------------

BERKSHIRE_FORM4 = "0001067983-26-000007"  # Berkshire's own Form 4 about its Apple shares


@pytest.fixture
def ready(seeded: Engine, users: dict[str, int], monkeypatch: pytest.MonkeyPatch) -> None:
    """The seeded filings summarized, plus a Form 4 Berkshire filed with Apple as the issuer, and
    one still waiting for its summary."""
    monkeypatch.setattr(subscriptions, "_today", lambda: date(2026, 10, 22))
    with session_factory(seeded).begin() as session:
        for accession_no, filed in [
            (BERKSHIRE_FORM4, date(2026, 10, 1)),
            ("0000320193-26-000077", date(2026, 10, 2)),
        ]:
            session.add(
                Filing(
                    accession_no=accession_no,
                    cik=1067983 if accession_no == BERKSHIRE_FORM4 else 320193,
                    form_type="4",
                    filed_at=filed,
                    primary_doc_url=f"https://www.sec.gov/Archives/{accession_no}.htm",
                    raw_object_key=f"filings/x/{accession_no}/doc",
                )
            )
        session.flush()
        session.add(
            Form4Filing(
                accession_no=BERKSHIRE_FORM4,
                period_of_report=date(2026, 9, 30),
                issuer_cik=320193,
                issuer_name="Apple Inc.",
                issuer_ticker="AAPL",
                reporting_owners=["BERKSHIRE HATHAWAY INC"],
                transaction_codes=["P"],
                is_10b5_1=False,
            )
        )
        session.flush()
        session.add(
            Form4Transaction(
                accession_no=BERKSHIRE_FORM4,
                line=1,
                is_derivative=False,
                security_title="Common Stock",
                transaction_date=date(2026, 9, 30),
                code="P",
                shares=1000,
                price_per_share=250.0,
                acquired_disposed="A",
                direct_or_indirect="D",
            )
        )
        session.execute(
            sa.update(Filing)
            .where(Filing.accession_no != "0000320193-26-000077")
            .values(status=FilingStatus.READY)
        )


def preview(client: TestClient, **params: Any) -> Any:
    response = client.get("/subscriptions/preview", params=params)
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    return response.json()


def accessions(body: Any) -> list[str]:
    return [item["accession_no"] for item in body["items"]]


@pytest.mark.usefixtures("ready")
def test_preview_lists_what_a_company_alert_would_have_sent(sign_in: SignIn, ids: Any) -> None:
    body = preview(sign_in("alice"), tickers="AAPL")
    # Apple's own filings and the Form 4 Berkshire filed about Apple; not the one still waiting
    # for its summary.
    assert accessions(body) == [BERKSHIRE_FORM4, ids.form4, ids.apple_8k]
    assert (body["since"], body["matched"], body["capped"]) == ("2026-07-24", 3, False)
    assert body["items"][0]["ticker"] == "BRK-B"


@pytest.mark.usefixtures("ready")
@pytest.mark.parametrize(
    ("params", "expected"),
    [
        # Purchases only: Cook's sales go; the 8-K stays (other forms ignore the setting).
        ({"form4_trades": "purchases"}, [BERKSHIRE_FORM4, "apple_8k"]),
        # $250,000 bought is under a $1 million minimum; Cook's sales pass it because one is
        # priced only in a footnote (alerted rather than missed, as in the notifier).
        ({"form4_trades": "open_market", "form4_min_value": 1_000_000}, ["form4", "apple_8k"]),
        ({"form_types": "8-K", "form8k_items": "2.02"}, []),  # Apple's 8-K reports 5.02
        ({"form_types": "8-K", "form8k_items": ["2.02", "5.02"]}, ["apple_8k"]),
        ({"query": "chief financial officer"}, ["apple_8k"]),
        ({"days": 21}, [BERKSHIRE_FORM4]),  # filed on or after October 1
    ],
)
def test_preview_applies_the_alert_filters(
    sign_in: SignIn, ids: Any, params: dict[str, Any], expected: list[str]
) -> None:
    body = preview(sign_in("alice"), tickers="AAPL", **params)
    assert accessions(body) == [getattr(ids, a, a) for a in expected]


@pytest.mark.usefixtures("ready")
def test_preview_counts_amendments_as_their_form(sign_in: SignIn, ids: Any, seeded: Engine) -> None:
    # Two Form 4/As of Berkshire's Form 4 about Apple: one corrects the price, one restates the
    # trade unchanged (the notifier alerts nobody about that one).
    corrected, unchanged = "0001193125-26-000301", "0001193125-26-000302"
    with session_factory(seeded).begin() as session:
        for accession_no, price in ((corrected, 251.0), (unchanged, 250.0)):
            session.add(
                Filing(
                    accession_no=accession_no,
                    cik=1067983,
                    form_type="4/A",
                    filed_at=date(2026, 10, 3),
                    primary_doc_url=f"https://www.sec.gov/Archives/{accession_no}.htm",
                    raw_object_key=f"filings/x/{accession_no}/doc",
                    status=FilingStatus.READY,
                    amends_accession_no=BERKSHIRE_FORM4,
                )
            )
            session.flush()
            session.add(
                Form4Filing(
                    accession_no=accession_no,
                    period_of_report=date(2026, 9, 30),
                    issuer_cik=320193,
                    issuer_name="Apple Inc.",
                    issuer_ticker="AAPL",
                    reporting_owners=["BERKSHIRE HATHAWAY INC"],
                    transaction_codes=["P"],
                    is_10b5_1=False,
                )
            )
            session.flush()
            session.add(
                Form4Transaction(
                    accession_no=accession_no,
                    line=1,
                    is_derivative=False,
                    security_title="Common Stock",
                    transaction_date=date(2026, 9, 30),
                    code="P",
                    shares=1000,
                    price_per_share=price,
                    acquired_disposed="A",
                    direct_or_indirect="D",
                )
            )
        # The parser marks the original's line replaced by the last amendment to restate it.
        session.execute(
            sa.update(Form4Transaction)
            .where(Form4Transaction.accession_no == BERKSHIRE_FORM4)
            .values(superseded_by=unchanged)
        )

    body = preview(sign_in("alice"), tickers="AAPL", form_types="4")
    assert accessions(body) == [corrected, BERKSHIRE_FORM4, ids.form4]
    assert accessions(preview(sign_in("alice"), tickers="AAPL", form_types="8-K")) == [ids.apple_8k]


@pytest.mark.usefixtures("ready")
def test_preview_of_a_keyword_alert_on_every_company(sign_in: SignIn, ids: Any) -> None:
    body = preview(sign_in("alice"), query="revenue")
    assert accessions(body) == [ids.msft_8k]


@pytest.mark.usefixtures("ready")
def test_preview_reports_when_it_checked_only_the_newest(
    sign_in: SignIn, ids: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(subscriptions, "PREVIEW_CANDIDATES", 2)
    body = preview(sign_in("alice"), tickers="AAPL")
    assert (accessions(body), body["matched"], body["capped"]) == (
        [BERKSHIRE_FORM4, ids.form4],
        2,
        True,
    )


@pytest.mark.usefixtures("ready")
@pytest.mark.parametrize(
    ("params", "detail"),
    [
        ({}, "give tickers, a query, or unusual_only (or a combination)"),
        ({"tickers": "NOPE"}, "unknown ticker(s): NOPE"),
        ({"tickers": "ZZZZ"}, "not on the watchlist"),
        ({"query": "the"}, "has no searchable words"),
        ({"query": "-routine"}, "matches nearly everything"),
        ({"tickers": "AAPL", "days": 366}, "less than or equal to 365"),
        ({"tickers": "AAPL", "channel": "discord"}, "Extra inputs are not permitted"),
    ],
)
def test_preview_refuses_settings_an_alert_couldnt_have(
    sign_in: SignIn, params: dict[str, Any], detail: str
) -> None:
    response = sign_in("alice").get("/subscriptions/preview", params=params)
    assert response.status_code == 422
    assert detail in response.text


def test_preview_needs_sign_in(client: TestClient) -> None:
    assert client.get("/subscriptions/preview", params={"tickers": "AAPL"}).status_code == 401


def test_an_alert_can_ask_for_earnings_call_qa(sign_in: SignIn, seeded: Engine) -> None:
    alice = sign_in("alice")
    created = subscribe(alice, form_types=["earnings-call", "8-K", "8-K"])
    assert created.status_code == 201
    assert created.json()["form_types"] == ["8-K", "earnings-call"]  # sorted, once each
    assert CALL_QA in get_args(AlertFormType)  # the notifier's name for it
    assert subscribe(alice, form_types=["10-K"]).status_code == 422


@pytest.fixture
def summarized_calls(seeded: Engine) -> dict[str, int]:
    """Apple's July call (summarized twice) and May call (before the 90 days)."""
    ids = {}
    with session_factory(seeded).begin() as session:
        for key, day in [("july", date(2026, 7, 30)), ("may", date(2026, 5, 1))]:
            transcript = CallTranscript(
                cik=320193,
                call_date=day,
                source_url=f"https://ir.example/{key}.pdf",
                text_sha256="x",
                words=9000,
                exchanges=8,
            )
            session.add(transcript)
            session.flush()
            ids[key] = transcript.id
            for version, headline in [(1, "Old headline"), (2, f"Apple's {key} call")]:
                session.add(
                    CallSummary(
                        transcript_id=transcript.id,
                        provider="ollama",
                        model="m",
                        prompt_version=version,
                        takeaways={"headline": headline, "summary": "s", "key_points": []},
                        exchanges=[],
                        ungrounded_numbers=[],
                        ungrounded_names=[],
                        created_at=datetime(2026, 8, version, tzinfo=UTC),
                    )
                )
    return ids


@pytest.mark.usefixtures("ready")
def test_preview_of_unusual_filings_only(
    sign_in: SignIn, ids: Any, add_score: Callable[..., None]
) -> None:
    add_score(ids.form4, 0.97, token="4 sell")  # a Form 4 from the 95th percentile
    add_score(ids.apple_8k, 0.97)  # an 8-K only from the 99th
    add_score(ids.msft_8k, 1.0)
    alice = sign_in("alice")
    assert accessions(preview(alice, tickers="AAPL", unusual_only=True)) == [ids.form4]
    # Every company's: the alert this needs no ticker for.
    everywhere = preview(alice, unusual_only=True)
    assert accessions(everywhere) == [ids.form4, ids.msft_8k]
    assert everywhere["items"][1]["timeline_score"]["unusual"] is True


@pytest.mark.usefixtures("ready")
def test_preview_lists_the_summarized_calls_an_alert_would_have_sent(
    sign_in: SignIn, summarized_calls: dict[str, int]
) -> None:
    alice = sign_in("alice")
    body = preview(alice, tickers="AAPL")  # every form: call Q&A included
    assert body["calls_matched"] == 1  # not the May call, before the 90 days
    assert body["calls"] == [
        {
            "id": summarized_calls["july"],
            "ticker": "AAPL",
            "company_name": "Apple Inc.",
            "call_date": "2026-07-30",
            "headline": "Apple's july call",  # the current summary's
        }
    ]
    calls_only = preview(alice, tickers="AAPL", form_types="earnings-call")
    assert (calls_only["matched"], calls_only["calls_matched"]) == (0, 1)
    assert preview(alice, tickers="AAPL", form_types="8-K")["calls"] == []
    # A keyword alert matches filings' search documents only, as in the notifier.
    assert preview(alice, tickers="AAPL", query="buyback")["calls"] == []
    # Calls aren't scored: an unusual-only alert gets none, as in the notifier.
    assert preview(alice, tickers="AAPL", unusual_only=True)["calls"] == []
    assert preview(alice, tickers="AAPL", days=365)["calls_matched"] == 2
