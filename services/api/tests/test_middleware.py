import asyncio
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlalchemy.engine import Engine

from filings_api.app import api_redis_client
from filings_api.middleware import (
    MAX_BODY_BYTES,
    BodySizeLimitMiddleware,
    RedisBackoff,
    client_key,
    declared_query_parameters,
    is_private_path,
)
from filings_api.queries import SessionDep
from filings_common.db import create_engine, session_factory

ClientFactory = Callable[..., TestClient]

pytestmark = pytest.mark.integration


def test_rate_limit_rejects_after_the_burst_with_retry_after(make_client: ClientFactory) -> None:
    client = make_client(rate_limit_per_minute=60, rate_limit_burst=2)
    assert [client.get("/companies").status_code for _ in range(2)] == [200, 200]
    rejected = client.get("/companies")
    assert rejected.status_code == 429
    assert rejected.headers["Retry-After"] == "1"
    assert client.get("/healthz").status_code == 200  # probes are never limited


def test_trusted_proxy_header_identifies_the_client(make_client: ClientFactory) -> None:
    client = make_client(rate_limit_per_minute=60, rate_limit_burst=1, trust_proxy_headers=True)
    assert client.get("/companies", headers={"CF-Connecting-IP": "1.1.1.1"}).status_code == 200
    assert client.get("/companies", headers={"CF-Connecting-IP": "1.1.1.1"}).status_code == 429
    assert client.get("/companies", headers={"CF-Connecting-IP": "2.2.2.2"}).status_code == 200


def test_untrusted_proxy_header_is_ignored(make_client: ClientFactory) -> None:
    client = make_client(rate_limit_per_minute=60, rate_limit_burst=1)
    assert client.get("/companies", headers={"CF-Connecting-IP": "1.1.1.1"}).status_code == 200
    # A spoofed header doesn't buy a fresh bucket.
    assert client.get("/companies", headers={"CF-Connecting-IP": "2.2.2.2"}).status_code == 429


@pytest.mark.parametrize(
    ("address", "key"),
    [
        ("203.0.113.7", "203.0.113.7"),
        (" 203.0.113.7 ", "203.0.113.7"),
        ("::ffff:203.0.113.7", "203.0.113.7"),  # IPv4 written as IPv6 is still that IPv4 client
        ("2001:db8:1:2:aaaa:bbbb:cccc:dddd", "2001:db8:1:2::/64"),
        ("2001:db8:1:2::1", "2001:db8:1:2::/64"),
        ("2001:db8:1:3::1", "2001:db8:1:3::/64"),
        ("testclient", "testclient"),  # not an address: as given
    ],
)
def test_clients_are_counted_by_ipv4_address_or_ipv6_64(address: str, key: str) -> None:
    assert client_key(address) == key


def test_one_ipv6_network_shares_one_bucket(make_client: ClientFactory) -> None:
    client = make_client(rate_limit_per_minute=60, rate_limit_burst=1, trust_proxy_headers=True)

    def status(address: str) -> int:
        return client.get("/companies", headers={"CF-Connecting-IP": address}).status_code

    assert status("2001:db8:1:2::1") == 200
    # Another address in the same /64 is the same client: no fresh bucket.
    assert status("2001:db8:1:2:ffff:ffff:ffff:ffff") == 429
    assert status("2001:db8:1:3::1") == 200  # the next /64 is someone else


def test_cache_keys_ignore_parameters_the_route_does_not_read(make_client: ClientFactory) -> None:
    client = make_client(cache_ttl_seconds=60)
    first = client.get("/companies", params={"watchlist": "true"})
    # FastAPI ignores unknown parameters, so these are the same request: served from the cache
    # rather than each stored under a key of its own.
    junk = [client.get("/companies", params={"watchlist": "true", "x": n}) for n in range(3)]
    assert first.headers["X-Cache"] == "MISS"
    assert [r.headers["X-Cache"] for r in junk] == ["HIT"] * 3
    assert all(r.json() == first.json() for r in junk)
    # A parameter the route reads still makes a different key.
    assert client.get("/companies", params={"watchlist": "false"}).headers["X-Cache"] == "MISS"


def test_a_parameter_given_twice_is_cached_by_its_order(make_client: ClientFactory) -> None:
    client = make_client(cache_ttl_seconds=60)
    # The route reads the last one, so these are two different requests.
    watched = client.get("/companies?watchlist=false&watchlist=true")
    every = client.get("/companies?watchlist=true&watchlist=false")
    assert every.headers["X-Cache"] == "MISS"
    assert watched.json() == client.get("/companies?watchlist=true").json()
    assert every.json() == client.get("/companies?watchlist=false").json()
    assert watched.json() != every.json()


def test_routes_outside_the_schema_are_not_cached(make_client: ClientFactory) -> None:
    client = make_client(cache_ttl_seconds=60)
    calls = {"n": 0}

    def hidden() -> JSONResponse:
        calls["n"] += 1
        return JSONResponse({"calls": calls["n"]})

    assert isinstance(client.app, FastAPI)
    client.app.add_api_route("/hidden", hidden, methods=["GET"], include_in_schema=False)
    assert [client.get("/hidden").json()["calls"] for _ in range(2)] == [1, 2]


def test_every_public_get_route_declares_its_query_parameters(client: TestClient) -> None:
    """The cache key keeps only these; a route reading request.query_params directly would see
    parameters the key leaves out, and cached responses would mix up requests."""
    assert isinstance(client.app, FastAPI)
    declared = declared_query_parameters(client.app)
    assert declared["/filings"] >= {"limit", "cursor", "form_type", "cik"}
    assert declared["/search"] >= {"q", "mode", "limit"}
    assert declared["/companies"] >= {"watchlist", "q", "cursor"}
    assert declared["/filings/{accession_no}"] == frozenset()


def test_statements_over_the_timeout_answer_503(make_client: ClientFactory, seeded: Engine) -> None:
    url = seeded.url.render_as_string(hide_password=False)
    engine = create_engine(url, hide_parameters=True, statement_timeout_seconds=0.1)
    try:
        client = make_client(sessions=session_factory(engine))

        def slow(session: SessionDep) -> dict[str, int]:
            session.execute(sa.text("SELECT pg_sleep(2)"))
            return {"done": 1}

        assert isinstance(client.app, FastAPI)
        client.app.add_api_route("/slow", slow, methods=["GET"])
        response = client.get("/slow")
        assert response.status_code == 503
        assert response.headers["Retry-After"] == "5"
        assert response.json() == {"detail": "the database took too long; try again shortly"}
        assert response.headers["X-Content-Type-Options"] == "nosniff"  # still a normal response
        assert client.get("/companies").status_code == 200  # the connection is fine afterwards
    finally:
        engine.dispose()


def test_responses_are_cached_per_url(make_client: ClientFactory) -> None:
    client = make_client(cache_ttl_seconds=60)
    first = client.get("/companies", params={"watchlist": "true"})
    second = client.get("/companies", params={"watchlist": "true"})
    other = client.get("/companies", params={"watchlist": "false"})
    assert (first.headers["X-Cache"], second.headers["X-Cache"]) == ("MISS", "HIT")
    assert second.json() == first.json()
    assert other.headers["X-Cache"] == "MISS"
    assert "X-Cache" not in client.get("/companies/NOPE").headers  # errors aren't cached


def test_redis_outage_fails_open_and_fast(make_client: ClientFactory) -> None:
    dead = api_redis_client("redis://localhost:1/0")  # nothing listens on port 1
    client = make_client(redis_client=dead, rate_limit_burst=1, cache_ttl_seconds=60)
    start = time.monotonic()
    assert [client.get("/companies").status_code for _ in range(5)] == [200] * 5
    # One failed connection, then Redis is skipped: not a timeout per request.
    assert time.monotonic() - start < 2


def test_backoff_skips_redis_for_a_while_after_an_error() -> None:
    now = [0.0]
    backoff = RedisBackoff(seconds=10, clock=lambda: now[0])
    assert backoff.available()
    backoff.failed()
    now[0] = 9.9
    assert not backoff.available()
    now[0] = 10.0
    assert backoff.available()


# --- Per-user responses never go through the shared cache ----------------------------------


def add_route(client: TestClient, path: str, headers: dict[str, str] | None = None) -> None:
    """A JSON endpoint that counts its calls, for checking what the cache serves."""
    assert isinstance(client.app, FastAPI)
    calls = {"n": 0}

    def endpoint() -> JSONResponse:
        calls["n"] += 1
        return JSONResponse({"calls": calls["n"]}, headers=headers)

    client.app.add_api_route(path, endpoint, methods=["GET"])


@pytest.mark.parametrize("credentials", [{"Cookie": "session=abc"}, {"Authorization": "Bearer x"}])
def test_requests_with_credentials_bypass_the_cache(
    make_client: ClientFactory, credentials: dict[str, str]
) -> None:
    client = make_client(cache_ttl_seconds=60)
    add_route(client, "/per-user")
    assert client.get("/per-user", headers=credentials).json() == {"calls": 1}
    assert client.get("/per-user").json() == {"calls": 2}  # nothing was stored for it...
    assert client.get("/per-user").headers["X-Cache"] == "HIT"
    response = client.get("/per-user", headers=credentials)  # ...and it isn't served from cache
    assert response.json() == {"calls": 3}
    assert "X-Cache" not in response.headers


@pytest.mark.parametrize(
    "cache_control", ["private", "no-store", "private, max-age=60", "max-age=0, No-Store"]
)
def test_responses_marked_private_or_no_store_are_not_cached(
    make_client: ClientFactory, cache_control: str
) -> None:
    client = make_client(cache_ttl_seconds=60)
    add_route(client, "/private", headers={"Cache-Control": cache_control})
    assert [client.get("/private").json()["calls"] for _ in range(2)] == [1, 2]


def test_responses_that_set_cookies_are_not_cached(make_client: ClientFactory) -> None:
    client = make_client(cache_ttl_seconds=60)
    add_route(client, "/cookie", headers={"Set-Cookie": "a=b"})
    assert [client.get("/cookie").json()["calls"] for _ in range(2)] == [1, 2]


# Paths without real routes (GET /subscriptions itself is a real, signed-in route).
@pytest.mark.parametrize("path", ["/subscriptions/x", "/subscriptions/1", "/me/x", "/auth/x"])
def test_private_paths_are_never_cached_and_say_no_store(
    make_client: ClientFactory, path: str
) -> None:
    client = make_client(cache_ttl_seconds=60)
    add_route(client, path)
    responses = [client.get(path) for _ in range(2)]
    assert [r.json()["calls"] for r in responses] == [1, 2]
    assert all(r.headers["Cache-Control"] == "no-store" for r in responses)


def test_private_paths_say_no_store_with_caching_off(client: TestClient) -> None:
    assert client.get("/me").headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    ("path", "private"),
    [
        ("/me", True),
        ("/me/x", True),
        ("/auth/google", True),
        ("/subscriptions", True),
        ("/subscriptions/7", True),
        ("/meetings", False),
        ("/authors", False),
        ("/companies", False),
        ("/", False),
    ],
)
def test_private_path_prefixes_match_whole_segments(path: str, private: bool) -> None:
    assert is_private_path(path) is private


# --- CSRF: other sites can't make state-changing requests ----------------------------------


@pytest.mark.parametrize(
    ("origin", "status"),
    [
        (None, 204),  # not a browser
        ("http://localhost:3000", 204),  # the website
        ("https://testserver", 204),  # the API's own /docs page
        ("https://evil.example", 403),
        ("http://localhost:3000.evil.example", 403),
        ("null", 403),  # sandboxed frames and some redirects
    ],
)
def test_state_changing_requests_from_other_origins_are_refused(
    client: TestClient, origin: str | None, status: int
) -> None:
    headers = {"Origin": origin} if origin else {}
    response = client.post("/auth/logout", headers=headers)
    assert response.status_code == status
    if status == 403:
        assert response.json() == {"detail": "origin not allowed"}


def test_other_origins_cannot_delete_the_account(client: TestClient, google: Any) -> None:
    client.post("/auth/google", json={"credential": google.token()})
    assert client.delete("/me", headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.get("/me").status_code == 200


def test_reads_from_other_origins_are_not_refused(client: TestClient) -> None:
    assert client.get("/companies", headers={"Origin": "https://evil.example"}).status_code == 200


@pytest.mark.parametrize(
    ("content_type", "status"),
    [
        ("application/x-www-form-urlencoded", 415),
        ("multipart/form-data; boundary=x", 415),
        ("text/plain", 415),
        (None, 415),
        ("application/json", 401),  # past the check; the made-up credential is rejected
        ("application/json; charset=utf-8", 401),
    ],
)
def test_request_bodies_must_be_json(
    client: TestClient, content_type: str | None, status: int
) -> None:
    headers = {"Content-Type": content_type} if content_type else {}
    response = client.post("/auth/google", content=b'{"credential": "x"}', headers=headers)
    assert response.status_code == status


def test_bodyless_requests_need_no_content_type(client: TestClient) -> None:
    assert client.post("/auth/logout").status_code == 204
    assert client.delete("/me").status_code == 401  # past the check; not signed in


# --- Request body size ---------------------------------------------------------------------

JSON = {"Content-Type": "application/json"}


def test_oversized_bodies_are_refused(client: TestClient) -> None:
    body = b'{"credential": "' + b"x" * MAX_BODY_BYTES + b'"}'
    origin = {"Origin": "http://localhost:3000"}
    response = client.post("/auth/google", content=body, headers=JSON | origin)
    assert response.status_code == 413
    assert response.json() == {"detail": "request body too large"}
    assert response.headers["Access-Control-Allow-Origin"] == origin["Origin"]  # readable


def test_chunked_bodies_are_counted_too(client: TestClient) -> None:
    def chunks() -> Iterator[bytes]:
        yield b'{"credential": "'
        for _ in range(MAX_BODY_BYTES // 1024 + 1):
            yield b"x" * 1024
        yield b'"}'

    assert client.post("/auth/google", content=chunks(), headers=JSON).status_code == 413


def test_bodies_up_to_the_limit_reach_the_app(client: TestClient) -> None:
    body = b'{"credential": "x"}'
    body += b" " * (MAX_BODY_BYTES - len(body))  # JSON allows trailing whitespace
    response = client.post("/auth/google", content=body, headers=JSON)
    assert response.status_code == 401  # read and parsed; the made-up credential is rejected


@pytest.mark.parametrize(("chunks", "status"), [(3, 200), (5, 413)])
def test_a_streamed_body_is_held_back_until_it_fits(chunks: int, status: int) -> None:
    seen: list[bytes] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        seen.append((await receive())["body"])
        await JSONResponse({})(scope, receive, send)

    async def run() -> list[Any]:
        messages = [
            {"type": "http.request", "body": b"x" * 10, "more_body": n < chunks - 1}
            for n in range(chunks)
        ]
        sent: list[Any] = []

        async def receive() -> Any:
            return messages.pop(0)

        async def send(message: Any) -> None:
            sent.append(message)

        scope = {"type": "http", "method": "POST", "headers": [(b"transfer-encoding", b"chunked")]}
        await BodySizeLimitMiddleware(app, max_bytes=40)(scope, receive, send)
        return sent

    assert asyncio.run(run())[0]["status"] == status
    assert seen == ([b"x" * 30] if status == 200 else [])  # whole, or never reaches the app


# --- CORS ----------------------------------------------------------------------------------


def preflight(client: TestClient, origin: str) -> Any:
    return client.options(
        "/auth/google",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )


def test_cors_lets_the_website_send_credentials(client: TestClient) -> None:
    response = preflight(client, "http://localhost:3000")
    assert response.status_code == 200
    assert response.headers["Access-Control-Allow-Origin"] == "http://localhost:3000"
    assert response.headers["Access-Control-Allow-Credentials"] == "true"
    simple = client.get("/companies", headers={"Origin": "http://localhost:3000"})
    assert simple.headers["Access-Control-Allow-Origin"] == "http://localhost:3000"


def test_cors_ignores_other_origins(client: TestClient) -> None:
    assert preflight(client, "https://evil.example").status_code == 400
    simple = client.get("/companies", headers={"Origin": "https://evil.example"})
    assert "Access-Control-Allow-Origin" not in simple.headers


def test_cors_headers_reach_rate_limited_responses(make_client: ClientFactory) -> None:
    client = make_client(rate_limit_per_minute=60, rate_limit_burst=1)
    origin = "http://localhost:3000"
    assert [preflight(client, origin).status_code for _ in range(3)] == [200] * 3
    client.get("/companies", headers={"Origin": origin})
    limited = client.get("/companies", headers={"Origin": origin})
    assert limited.status_code == 429  # the preflights didn't spend the budget; this did
    assert limited.headers["Access-Control-Allow-Origin"] == origin


def test_cached_responses_get_each_origins_own_cors_headers(make_client: ClientFactory) -> None:
    origins = ["http://localhost:3000", "https://app.example.com"]
    client = make_client(cache_ttl_seconds=60, cors_origins=origins)
    first = client.get("/companies", headers={"Origin": origins[0]})
    second = client.get("/companies", headers={"Origin": origins[1]})
    assert second.headers["X-Cache"] == "HIT"
    assert first.headers["Access-Control-Allow-Origin"] == origins[0]
    assert second.headers["Access-Control-Allow-Origin"] == origins[1]


@pytest.mark.parametrize("path", ["/healthz", "/filings", "/nope", "/me"])
def test_every_response_carries_the_security_headers(client: TestClient, path: str) -> None:
    response = client.get(path)
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["Strict-Transport-Security"] == "max-age=63072000; includeSubDomains"


def test_preflights_carry_the_security_headers(client: TestClient) -> None:
    response = client.options(
        "/subscriptions",
        headers={"Origin": "http://localhost:3000", "Access-Control-Request-Method": "POST"},
    )
    assert response.status_code == 200
    assert response.headers["X-Content-Type-Options"] == "nosniff"
