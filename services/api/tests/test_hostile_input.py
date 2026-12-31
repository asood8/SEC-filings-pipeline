"""No request may crash the API: every parameter and body field of every operation, given text and
numbers no client means to send."""

import base64
import json
from collections.abc import Callable
from typing import Any, cast
from urllib.parse import quote

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.engine import Engine

from filings_api.app import create_app
from filings_api.auth import current_user
from filings_api.middleware import SECURITY_HEADERS
from filings_api.queries import SessionDep
from filings_common.config import ApiSettings
from filings_common.db import User, session_factory

pytestmark = pytest.mark.integration

ClientFactory = Callable[..., TestClient]
DISCORD = "https://discord.com/api/webhooks/1/abcdefgh"


def cursor(value: Any) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode()


TEXTS = [
    "\0",
    "a\0b",
    "\ud800",
    str(2**63),
    "-1",
    "1e309",
    "\\",
    "%",
    "\u202e",
    "",
    "A" * 300,
    "0001-01-01",
    "2026-02-30",
    cursor([None, None]),
    cursor(["x", "y"]),
    cursor(["AAPL", 2**70]),
    cursor(["\0", 1]),
    cursor(["2026-01-01", "\ud800"]),
    cursor([{"a": 1}, [1]]),
    cursor("[" * 5000),
]
VALUES: list[Any] = [*TEXTS[:4], None, -1, 2**70, [], {}, ["\0"], ["\ud800"], [None], {"a": 1}]
REQUIRED = {"side": "buy", "q": "stock", "ticker": "AAPL", "token": "x"}
BODY = {
    "ticker": "AAPL",
    "tickers": ["AAPL"],
    "channel": "discord",
    "target": DISCORD,
    "destinations": [{"channel": "discord", "target": DISCORD}],
    "credential": "x",
    "token": "x",
}


@pytest.fixture
def client(make_client: ClientFactory, seeded: Engine) -> TestClient:
    """Signed in as an admin, so every operation is reached. Errors come back as responses."""
    with session_factory(seeded).begin() as session:
        user = User(email="ada@example.com", google_sub="google-ada", is_admin=True)
        session.add(user)
        session.flush()
        user_id = user.id
    app = cast(FastAPI, make_client().app)

    def signed_in(session: SessionDep) -> User:
        return session.get_one(User, user_id)

    app.dependency_overrides[current_user] = signed_in
    return TestClient(app, raise_server_exceptions=False, follow_redirects=False)


def _operations(client: TestClient) -> list[tuple[str, str, dict[str, Any], dict[str, Any]]]:
    """Each operation's method, path, definition, and JSON body schema."""
    spec = client.get("/openapi.json").json()

    def body_of(operation: dict[str, Any]) -> dict[str, Any]:
        content = operation.get("requestBody", {}).get("content", {})
        schema: dict[str, Any] = content.get("application/json", {}).get("schema", {})
        while "$ref" in schema:
            schema = spec["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]]
        return schema

    return [
        (method, path, operation, body_of(operation))
        for path, operations in spec["paths"].items()
        for method, operation in operations.items()
        if (method, path) != ("delete", "/me")  # it would end the test's session
    ]


def _send(
    client: TestClient, method: str, path: str, operation: dict[str, Any], given: dict[str, str]
) -> Callable[[Any], httpx2.Response]:
    query = []
    for parameter in operation.get("parameters", []):
        name = parameter["name"]
        if name not in given:
            continue
        text = quote(given[name].encode("utf-8", "surrogatepass"), safe="")
        if parameter["in"] == "path":
            path = path.replace("{" + name + "}", text or "%20")
        else:
            query.append(f"{name}={text}")
    url = f"{path}?{'&'.join(query)}" if query else path

    def send(body: Any) -> httpx2.Response:
        if body is None:
            return client.request(method, url)
        headers = {"Content-Type": "application/json"}
        return client.request(method, url, content=json.dumps(body), headers=headers)

    return send


def test_no_request_crashes_the_api(client: TestClient) -> None:
    crashed = []
    sent = 0
    for method, path, operation, schema in _operations(client):
        parameters = operation.get("parameters", [])
        required = {p["name"]: REQUIRED.get(p["name"], "1") for p in parameters if p["required"]}
        fields = schema.get("properties", {})
        body = {k: v for k, v in BODY.items() if k in fields} if fields else None
        for parameter in parameters:
            for text in TEXTS:
                given = required | {parameter["name"]: text}
                response = _send(client, method, path, operation, given)(body)
                sent += 1
                if response.status_code >= 500:
                    crashed.append((method, path, parameter["name"], text[:20]))
        for name in fields:
            for value in VALUES:
                assert body is not None
                changed = body | {name: value}
                if name == "query":
                    changed.pop("ticker", None)  # a keyword alert on every company
                response = _send(client, method, path, operation, required)(changed)
                sent += 1
                if response.status_code >= 500:
                    crashed.append((method, path, f"body.{name}", repr(value)[:20]))
    assert sent > 1_000
    assert crashed == []


@pytest.mark.parametrize(
    ("body", "status"),
    [
        (b'{"query": "a\\u0000b", "channel": "discord"}', 400),
        (b'{"query": "\\ud800", "channel": "discord"}', 400),
        (b'{"query": "\xed\xa0\x80", "channel": "discord"}', 400),  # the same, written raw
        (b'{"a\\u0000": 1}', 400),
        (b"[" * 20_000, 400),
        (b'{"query": ', 422),  # not JSON: the route says so
    ],
)
def test_text_that_cant_be_stored_is_refused(client: TestClient, body: bytes, status: int) -> None:
    headers = {"Content-Type": "application/json"}
    assert client.post("/subscriptions", content=body, headers=headers).status_code == status


def test_a_whole_emoji_is_fine(client: TestClient) -> None:
    body = json.dumps({"ticker": "AAPL", "note": "\U0001f600"})  # sent as two escaped halves
    headers = {"Content-Type": "application/json"}
    response = client.post("/company-requests", content=body, headers=headers)
    assert response.status_code != 400


def test_an_origin_that_isnt_an_address_is_refused(client: TestClient) -> None:
    response = client.post("/auth/logout", headers={"Origin": "http://["})
    assert response.status_code == 403


def test_an_unexpected_error_still_carries_the_security_headers() -> None:
    def broken() -> Any:
        raise RuntimeError("not for clients to see")

    app = create_app(broken, settings=ApiSettings(_env_file=None))  # type: ignore[arg-type]
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/companies")
    assert response.status_code == 500
    assert response.json() == {"detail": "internal server error"}
    for name, value in SECURITY_HEADERS.items():
        assert response.headers[name] == value
