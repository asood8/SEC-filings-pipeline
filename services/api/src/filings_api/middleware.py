"""Per-client rate limiting and response caching, both shared through Redis, a CSRF check, and
limits on what a request may hold: a body's size, and text the database can store.

Rate limiting and caching fail open: if Redis is unreachable, requests are served uncached and
unlimited rather than failing. After an error, Redis is skipped for a few seconds, so an outage
costs one timeout rather than one per request.
"""

import ipaddress
import json
import logging
import math
import re
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Any
from urllib.parse import urlencode, urlsplit

import redis
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.routing import compile_path
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from filings_api.auth import SESSION_COOKIE_NAMES
from filings_common.ratelimit import RedisRateLimit

logger = logging.getLogger(__name__)

# The Kubernetes probes: never rate limited (they come from the node, often) or cached (they must
# see the current state). Not traced either (`app.instrument`).
PROBE_PATHS = frozenset({"/healthz", "/readyz"})
UNLIMITED_PATHS = PROBE_PATHS
UNCACHED_PATHS = PROBE_PATHS | {"/openapi.json", "/docs"}
# Per-user responses: never cached here, and marked no-store so browsers and proxies don't either.
PRIVATE_PATH_PREFIXES = (
    "/auth",
    "/me",
    "/subscriptions",
    "/unsubscribe",
    "/company-requests",
    "/admin",
)
# Authorized by a signed token in the URL, never by the session cookie, so a form body from a
# mail app's one-click unsubscribe (RFC 8058) is fine: there is nothing for another site to forge.
TOKEN_PATHS = frozenset({"/unsubscribe"})
CACHE_PREFIX = "api-cache:v1"
STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
MAX_BODY_BYTES = 64 * 1024  # the largest real body, a batch of alerts, is a few KB
# Rate limits count an IPv6 client by its /64: one home or server usually gets a whole /64
# (billions of addresses), so counting single addresses would give it a fresh bucket per address.
IPV6_CLIENT_PREFIX = 64


class RedisBackoff:
    """Shared by both middlewares: after a Redis error, stop calling Redis for `seconds`."""

    def __init__(self, seconds: float = 10.0, clock: Callable[[], float] = time.monotonic) -> None:
        self._seconds = seconds
        self._clock = clock
        self._until = 0.0

    def available(self) -> bool:
        return self._clock() >= self._until

    def failed(self) -> None:
        logger.warning(
            "Redis unavailable; serving without cache and rate limits for %.0fs", self._seconds
        )
        self._until = self._clock() + self._seconds


def client_key(address: str) -> str:
    """What the rate limit counts a client address as: an IPv4 address itself (also when written
    as IPv4-mapped IPv6), an IPv6 address its /64 network. Anything else as given."""
    try:
        ip = ipaddress.ip_address(address.strip())
    except ValueError:
        return address
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.IPv6Network((ip, IPV6_CLIENT_PREFIX), strict=False))
    return str(ip)


def client_id(request: Request, *, trust_proxy_headers: bool) -> str:
    if trust_proxy_headers and (forwarded := request.headers.get("CF-Connecting-IP")):
        return client_key(forwarded)
    return client_key(request.client.host) if request.client else "unknown"


class RateLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        limiter: RedisRateLimit | None = request.app.state.rate_limit
        backoff: RedisBackoff = request.app.state.redis_backoff
        if limiter is None or request.url.path in UNLIMITED_PATHS or not backoff.available():
            return await call_next(request)
        client = client_id(request, trust_proxy_headers=request.app.state.trust_proxy_headers)
        try:
            retry_after = limiter.check(client)
        except redis.RedisError:
            backoff.failed()
            retry_after = 0.0
        if retry_after > 0:
            return JSONResponse(
                {"detail": "rate limit exceeded"},
                status_code=429,
                headers={"Retry-After": str(math.ceil(retry_after))},
            )
        return await call_next(request)


def declared_query_parameters(app: FastAPI) -> dict[str, frozenset[str]]:
    """Each GET route's query parameters, by path template, as its OpenAPI schema lists them:
    the ones FastAPI reads. It ignores any others, so they can't change a response."""
    paths = app.openapi().get("paths", {})
    return {
        path: frozenset(p["name"] for p in get.get("parameters", []) if p.get("in") == "query")
        for path, operations in paths.items()
        if (get := operations.get("get")) is not None
    }


QueryParameterTable = list[tuple[re.Pattern[str], frozenset[str]]]


def route_query_parameters(request: Request) -> frozenset[str] | None:
    """The query parameters the route serving this GET path reads; None for a path no route in
    the API's schema serves (the probes, or a 404).

    Matched against the schema's path templates, not the router: FastAPI nests included routers
    in internal objects. Should a path ever match several templates, the key keeps the
    parameters of all of them: an extra parameter in a key only costs a cache hit, while a
    missing one would serve one request's response to another."""
    app: FastAPI = request.app
    table: QueryParameterTable | None = app.state.query_parameters
    if table is None:
        table = app.state.query_parameters = [
            (compile_path(path)[0], names) for path, names in declared_query_parameters(app).items()
        ]
    path = request.scope["path"]
    matched = [names for pattern, names in table if pattern.match(path)]
    return frozenset().union(*matched) if matched else None


def cache_key(request: Request, parameters: frozenset[str]) -> str:
    """The path and the query parameters the route reads, sorted by name. Others are left out:
    they can't change the response, and keeping them would let anyone mint endless keys for one
    response (`?x=1`, `?x=2`, ...) and fill Redis. One given twice keeps its order, because the
    route reads the last."""
    read = [(k, v) for k, v in request.query_params.multi_items() if k in parameters]
    query = urlencode(sorted(read, key=lambda pair: pair[0]))
    return f"{CACHE_PREFIX}:{request.url.path}?{query}"


def is_private_path(path: str) -> bool:
    return any(path == prefix or path.startswith(f"{prefix}/") for prefix in PRIVATE_PATH_PREFIXES)


def _is_per_user(request: Request) -> bool:
    has_session = any(name in request.cookies for name in SESSION_COOKIE_NAMES)
    return has_session or "authorization" in request.headers


def _forbids_storing(response: Response) -> bool:
    directives = response.headers.get("cache-control", "").lower().split(",")
    return any(d.split("=", 1)[0].strip() in {"private", "no-store"} for d in directives)


class CacheMiddleware(BaseHTTPMiddleware):
    """Caches successful JSON GET responses for a short time. Data changes slowly (new filings
    arrive minutes apart), so a short TTL needs no invalidation.

    The cache key is only the path and the query parameters the route reads, so anything that
    could differ between users stays out of the cache: private paths, requests with a session
    cookie or an Authorization header, and responses that set a cookie or say Cache-Control
    private or no-store. Redis evicts the least recently used keys when it is full (its
    maxmemory-policy), so a flood of distinct requests only pushes older entries out.
    """

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if is_private_path(request.url.path):
            response = await call_next(request)
            response.headers["Cache-Control"] = "no-store"
            return response
        cache: redis.Redis | None = request.app.state.cache
        ttl: int = request.app.state.cache_ttl_seconds
        backoff: RedisBackoff = request.app.state.redis_backoff
        if (
            cache is None
            or ttl <= 0
            or request.method != "GET"
            or request.url.path in UNCACHED_PATHS
            or _is_per_user(request)
            or not backoff.available()
            or (parameters := route_query_parameters(request)) is None
        ):
            return await call_next(request)
        key = cache_key(request, parameters)
        try:
            cached = cache.get(key)
        except redis.RedisError:
            backoff.failed()
            return await call_next(request)
        if cached is not None:
            return Response(
                content=cached, media_type="application/json", headers={"X-Cache": "HIT"}
            )

        response = await call_next(request)
        if (
            response.status_code != 200
            or response.headers.get("content-type") != "application/json"
            or "set-cookie" in response.headers
            or _forbids_storing(response)
        ):
            return response
        body = b"".join([chunk async for chunk in response.body_iterator])  # type: ignore[attr-defined]
        try:
            cache.set(key, body, ex=ttl)
        except redis.RedisError:
            backoff.failed()
        headers = {k: v for k, v in response.headers.items() if k.lower() != "content-length"}
        headers["X-Cache"] = "MISS"
        return Response(
            content=body, status_code=200, headers=headers, media_type="application/json"
        )


def origin_allowed(request: Request, origin: str) -> bool:
    """The website's origins, and the API's own (for its /docs page)."""
    allowed: frozenset[str] = request.app.state.allowed_origins
    if origin in allowed:
        return True
    host = request.headers.get("host", "").lower()
    try:
        return bool(host) and urlsplit(origin).netloc.lower() == host
    except ValueError:  # not an address ("http://[")
        return False


def _has_body(headers: Headers) -> bool:
    length = headers.get("content-length", "").strip()
    return "transfer-encoding" in headers or length not in {"", "0"}


def _is_json(content_type: str | None) -> bool:
    media_type = (content_type or "").split(";", 1)[0].strip().lower()
    return media_type == "application/json" or media_type.endswith("+json")


class CsrfMiddleware(BaseHTTPMiddleware):
    """Defense in depth against cross-site request forgery, on top of the SameSite=Lax cookie.

    - A state-changing request whose Origin header names another site is refused (403). Browsers
      send Origin with every cross-origin POST, PUT, PATCH, and DELETE; other clients (curl,
      scripts) usually send none, and aren't affected.
    - Request bodies must be JSON (415 otherwise). A page on another site can send form or plain
      text bodies without asking, but cross-origin JSON needs a CORS preflight first, which only
      the configured origins pass.
    """

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if request.method in STATE_CHANGING_METHODS:
            origin = request.headers.get("origin")
            if origin is not None and not origin_allowed(request, origin):
                return JSONResponse({"detail": "origin not allowed"}, status_code=403)
            if (
                request.url.path not in TOKEN_PATHS
                and _has_body(request.headers)
                and not _is_json(request.headers.get("content-type"))
            ):
                return JSONResponse({"detail": "request body must be JSON"}, status_code=415)
        return await call_next(request)


class BodySizeLimitMiddleware:
    """Refuses a request body over `max_bytes` (413) before the app reads it.

    Without a limit, the API reads a whole body into memory and then parses it, so one request as
    large as the proxy passes (100 MB through Cloudflare) could get the pod killed for running out
    of memory. A declared Content-Length is checked first; a chunked body is counted as it
    arrives. Plain ASGI, because a BaseHTTPMiddleware can't hold the body back from the app.
    """

    def __init__(self, app: ASGIApp, max_bytes: int = MAX_BODY_BYTES) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not _has_body(headers := Headers(scope=scope)):
            await self.app(scope, receive, send)
            return
        length = headers.get("content-length", "").strip()
        if length.isdigit() and int(length) > self.max_bytes:
            await self._refuse(scope, receive, send)
            return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return  # the client went away
            body += message.get("body", b"")
            if len(body) > self.max_bytes:
                await self._refuse(scope, receive, send)
                return
            if not message.get("more_body", False):
                break
        replayed = False

        async def replay() -> Message:
            """The body, read already, then whatever comes next (a disconnect)."""
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, send)

    async def _refuse(self, scope: Scope, receive: Receive, send: Send) -> None:
        response = JSONResponse({"detail": "request body too large"}, status_code=413)
        await response(scope, receive, send)


def _storable(value: Any) -> bool:
    """Whether every string in a parsed JSON value can be stored and sent on: Postgres's text
    holds no NUL character, and half of a surrogate pair ("\\ud800") has no UTF-8 form."""
    waiting = [value]
    while waiting:
        item = waiting.pop()
        if isinstance(item, str):
            if "\0" in item or any("\ud800" <= c <= "\udfff" for c in item):
                return False
        elif isinstance(item, dict):
            waiting += [*item.keys(), *item.values()]
        elif isinstance(item, list):
            waiting += item
    return True


class StorableTextMiddleware(BaseHTTPMiddleware):
    """Refuses (400) a request whose path, query, or JSON body holds text no field can mean and
    the database can't store, so that no route has to check for it.

    Inside BodySizeLimitMiddleware, so a body is at most its limit and already read. A body that
    isn't valid JSON is left to the route, which says so.
    """

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        query = request.scope.get("query_string", b"")
        # Decoding a path or query replaces half pairs (U+FFFD), but keeps a NUL.
        ok = "\0" not in request.scope["path"] and b"%00" not in query and b"\0" not in query
        if ok and request.method in STATE_CHANGING_METHODS and _has_body(request.headers):
            with suppress(ValueError, RecursionError):
                ok = _storable(json.loads(await request.body()))
        if not ok:
            return JSONResponse(
                {"detail": "the request holds characters that can't be stored"}, status_code=400
            )
        return await call_next(request)


# Sent with every response. The API serves JSON (and its own docs page), so none of these limits a
# legitimate client; they stop browsers from guessing content types, framing the API in another
# site, leaking full URLs (which can carry search terms) in the Referer header, or calling the API
# over plain HTTP. (Browsers already use HTTPS for every .app domain, whose TLD is on their HSTS
# preload list; the header covers clients without that list. Over plain HTTP they ignore it.)
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Strict-Transport-Security": "max-age=63072000; includeSubDomains",
}


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        return response
