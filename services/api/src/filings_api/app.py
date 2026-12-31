"""The API: filings, companies, insider trades, and search (public), plus Google sign-in and
alert subscriptions. Docs at /docs."""

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any
from urllib.parse import unquote

import redis
import sqlalchemy as sa
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.trace import Span
from redis.backoff import NoBackoff
from redis.retry import Retry
from sqlalchemy.orm import Session, sessionmaker

from filings_api.docs_page import docs_page
from filings_api.embedding_cache import QueryEmbeddingCache
from filings_api.google import GoogleIdTokenVerifier, GoogleSigningKeys
from filings_api.middleware import (
    PROBE_PATHS,
    SECURITY_HEADERS,
    BodySizeLimitMiddleware,
    CacheMiddleware,
    CsrfMiddleware,
    RateLimitMiddleware,
    RedisBackoff,
    SecurityHeadersMiddleware,
    StorableTextMiddleware,
)
from filings_api.readiness import DatabaseReadiness
from filings_api.routes import (
    auth,
    calls,
    companies,
    company_requests,
    feeds,
    filings,
    insider_trades,
    search,
    subscriptions,
    unsubscribe,
)

# Imported for filings.process.up: the API then reports from its start, before it has measured a
# request (health checks aren't measured).
from filings_common import metrics  # noqa: F401
from filings_common.config import (
    ApiSettings,
    DatabaseSettings,
    EmbeddingSettings,
    GoogleSignInSettings,
    RedisSettings,
    UnsubscribeSettings,
)
from filings_common.db import QUERY_CANCELED, create_engine, session_factory
from filings_common.embeddings import Embedder, embedder_from_settings
from filings_common.ratelimit import RedisRateLimit
from filings_common.telemetry import Telemetry, setup_telemetry

logger = logging.getLogger(__name__)

RATE_LIMIT_PREFIX = "ratelimit:api"

DESCRIPTION = """
Recent SEC filings from a watchlist of public companies, with plain-English summaries: Form 4
insider trades and Form 8-K current reports.

Summaries are generated automatically and may contain errors. They are not investment advice;
each filing links to the original on sec.gov.
"""


def api_redis_client(url: str) -> redis.Redis:
    """A Redis client that gives up fast. The API only uses Redis for caching and rate limits,
    so a slow Redis must not make requests slow: short timeouts, and no retries."""
    return redis.Redis.from_url(
        url, socket_connect_timeout=0.5, socket_timeout=0.5, retry=Retry(NoBackoff(), 0)
    )


def instrument(app: FastAPI) -> None:
    """Trace each request with a SERVER span, and measure it, except health checks (probes would
    flood traces).

    The span records the method, route, URL, and status, never request headers or bodies, which
    carry the session cookie, Google ID tokens, and webhook URLs. Query strings hold only search
    terms and filters, except /unsubscribe's, a signed token that works as a credential: that
    route's query is recorded as redacted. Should header capture ever be turned on
    (OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_*), cookie and authorization values are still
    redacted.

    Metrics: `http.server.request.duration` by method, route, and status, and
    `http.server.active_requests`. They follow the stable HTTP semantic conventions, which the
    instrumentation only uses when asked: its older default has no route, and labels requests by
    their Host header, which any client can set to anything.
    """
    os.environ.setdefault("OTEL_SEMCONV_STABILITY_OPT_IN", "http")  # read when first instrumenting
    FastAPIInstrumentor.instrument_app(
        app,
        excluded_urls=",".join(sorted(PROBE_PATHS)),
        exclude_spans=["receive", "send"],
        http_capture_headers_sanitize_fields=["cookie", "authorization"],
        server_request_hook=_redact_tokens,
    )


def _has_token(path: str, query: str) -> bool:
    """Whether a request's query may hold an unsubscribe token: any spelling of the path counts
    ("/unsubscribe/", "/Unsubscribe"), even one no route serves."""
    return bool(query) and "unsubscribe" in unquote(path).lower()


def _redact_tokens(span: Span, scope: dict[str, Any]) -> None:
    """A signed unsubscribe token in the query works as a credential: keep it out of traces."""
    query = scope.get("query_string", b"").decode("latin-1")
    if _has_token(scope.get("path", ""), query) and span.is_recording():
        span.set_attribute("url.query", "token=REDACTED")


class AccessLogTokenFilter(logging.Filter):
    """Keeps unsubscribe tokens out of uvicorn's access log, as `_redact_tokens` keeps them out of
    traces. Its line `%s - "%s %s HTTP/%s" %d` has the path and query as one argument."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                _without_token(arg) if isinstance(arg, str) else arg for arg in record.args
            )
        return True


def _without_token(value: str) -> str:
    path, query = value.split("?", 1) if "?" in value else (value, "")
    return f"{path}?token=REDACTED" if _has_token(path, query) else value


def redact_access_log() -> None:
    """Add `AccessLogTokenFilter` to uvicorn's access logger, once per process."""
    access_log = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, AccessLogTokenFilter) for f in access_log.filters):
        access_log.addFilter(AccessLogTokenFilter())


def create_app(
    sessions: sessionmaker[Session] | None = None,
    *,
    redis_client: redis.Redis | None = None,
    embedder: Embedder | None = None,
    settings: ApiSettings | None = None,
    google_verifier: GoogleIdTokenVerifier | None = None,
    unsubscribe_secret: str | None = None,
) -> FastAPI:
    """Build the app. Given `sessions` (tests), it uses exactly the dependencies passed in;
    otherwise it connects to everything from the environment on startup, and sets up logging and
    tracing for the process."""
    settings = settings or ApiSettings()
    telemetry = setup_telemetry("filings-api") if sessions is None else Telemetry()
    logging.getLogger("httpx2").setLevel(logging.WARNING)  # one line per embedding call is noise
    redact_access_log()

    def configure(
        app: FastAPI,
        client: redis.Redis | None,
        emb: Embedder | None,
        verifier: GoogleIdTokenVerifier | None,
    ) -> None:
        app.state.embedder = emb
        app.state.google_verifier = verifier
        app.state.cache = client
        app.state.query_embeddings = (
            QueryEmbeddingCache(client, app.state.redis_backoff)
            if client is not None and settings.cache_ttl_seconds > 0
            else None
        )
        app.state.rate_limit = (
            RedisRateLimit(
                client,
                RATE_LIMIT_PREFIX,
                settings.rate_limit_per_minute / 60,
                settings.rate_limit_burst,
            )
            if client is not None
            else None
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if sessions is not None:
            app.state.sessions = sessions
            configure(app, redis_client, embedder, google_verifier)
            yield
            return
        engine = create_engine(
            DatabaseSettings().database_url.get_secret_value(),
            hide_parameters=True,
            statement_timeout_seconds=settings.statement_timeout_seconds,
        )
        client = api_redis_client(RedisSettings().redis_url)
        google_keys = GoogleSigningKeys()
        client_id = GoogleSignInSettings().client_id
        if client_id is None:
            logger.warning("GOOGLE_CLIENT_ID is not set: sign-in is disabled")
        app.state.sessions = session_factory(engine)
        configure(
            app,
            client,
            embedder_from_settings(EmbeddingSettings()),
            GoogleIdTokenVerifier(client_id, google_keys) if client_id else None,
        )
        yield
        google_keys.close()
        client.close()
        engine.dispose()
        telemetry.shutdown()

    # /docs is served below with a pinned, integrity-checked Swagger UI; ReDoc isn't offered.
    app = FastAPI(
        title="Filingwire API",
        version="0.2.0",
        description=DESCRIPTION,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
    )
    app.state.sessions = None
    app.state.embedder = None
    app.state.google_verifier = None
    app.state.cache = None
    app.state.query_embeddings = None
    app.state.rate_limit = None
    app.state.query_parameters = None  # filled on first use (middleware.route_query_parameters)
    app.state.redis_backoff = RedisBackoff()
    app.state.readiness = DatabaseReadiness()
    app.state.cache_ttl_seconds = settings.cache_ttl_seconds
    app.state.trust_proxy_headers = settings.trust_proxy_headers
    app.state.session_lifetime = timedelta(days=settings.session_lifetime_days)
    app.state.email_alerts = settings.email_alerts
    app.state.cookie_secure = settings.cookie_secure
    app.state.allowed_origins = frozenset(settings.cors_origins)
    # Signs the email alerts' unsubscribe links (routes/unsubscribe); tests pass their own.
    if sessions is None:
        configured = UnsubscribeSettings().secret
        unsubscribe_secret = configured.get_secret_value() if configured is not None else None
    app.state.unsubscribe_secret = unsubscribe_secret
    # Starlette runs the last-added middleware first, so requests pass through these bottom-up:
    # CORS, then the rate limit, the body size limit, the CSRF check, the text check, and the
    # cache. An oversized body still spends the client's rate limit.
    app.add_middleware(CacheMiddleware)
    app.add_middleware(StorableTextMiddleware)
    app.add_middleware(CsrfMiddleware)
    app.add_middleware(BodySizeLimitMiddleware)
    app.add_middleware(RateLimitMiddleware)
    # CORS goes outermost, deliberately:
    # - It answers preflight requests itself, so they don't spend the client's rate limit.
    # - Its headers reach every response, including 429s and 403s; without them the website
    #   couldn't read those errors.
    # - Its headers depend on the request's Origin and are added outside the cache, so a cached
    #   response never carries another site's Access-Control-Allow-Origin.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,  # exact origins only; the settings reject "*"
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Content-Type"],
    )
    # Outside everything, so even CORS preflights and cached responses carry them.
    app.add_middleware(SecurityHeadersMiddleware)

    @app.exception_handler(sa.exc.OperationalError)
    async def database_timeout(request: Request, exc: sa.exc.OperationalError) -> JSONResponse:
        """A statement the API's statement timeout cancelled: 503, so the client tries again
        later. Any other database error is a 500, as before."""
        if getattr(exc.orig, "sqlstate", None) != QUERY_CANCELED:
            raise exc
        logger.warning(
            "database statement cancelled after the timeout: %s %s",
            request.method,
            request.url.path,
        )
        return JSONResponse(
            {"detail": "the database took too long; try again shortly"},
            status_code=503,
            headers={"Retry-After": "5"},
        )

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception) -> JSONResponse:
        """The 500 for an error no route expected. Starlette sends it from outside the
        middlewares (then raises the error on, for the log), so it adds their headers itself."""
        return JSONResponse(
            {"detail": "internal server error"}, status_code=500, headers=SECURITY_HEADERS
        )

    @app.get("/docs", include_in_schema=False)
    def docs() -> HTMLResponse:
        """Interactive API docs (Swagger UI)."""
        return docs_page(f"{app.title} docs", app.openapi_url or "/openapi.json")

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict[str, str]:
        """Liveness: the process answers. Nothing else, so a database outage never gets the API
        restarted (that is what /readyz is for)."""
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    async def readyz(request: Request) -> JSONResponse:
        """Readiness: whether this replica can serve, which takes Postgres. While it fails,
        Kubernetes sends the replica no traffic, and a rollout waits for it."""
        readiness: DatabaseReadiness = request.app.state.readiness
        if await readiness.problem(request.app.state.sessions) is not None:
            # Only the logs say why: /readyz is reachable from outside.
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return JSONResponse({"status": "ok"})

    app.include_router(filings.router)
    app.include_router(companies.router)
    app.include_router(insider_trades.router)
    app.include_router(calls.router)
    app.include_router(feeds.router)
    app.include_router(search.router)
    app.include_router(auth.router)
    app.include_router(subscriptions.router)
    app.include_router(unsubscribe.router)
    app.include_router(company_requests.router)
    if telemetry.enabled:
        instrument(app)
    return app
