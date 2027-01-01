"""The one HTTP client for SEC EDGAR.

Every SEC request goes through `EdgarClient`, which sends a declared User-Agent, takes a token from
the shared rate limiter before each attempt, and backs off on 429/5xx and network errors.
See https://www.sec.gov/os/accessing-edgar-data.

Each request is one CLIENT span, retries included, with the time spent waiting for the rate
limiter. SEC URLs are public, so they are recorded. Metrics count every attempt: its wait for the
rate limiter, its response's status class, and 429s on their own.
"""

import logging
import random
import time
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import Any, Self
from urllib.parse import urlsplit

import httpx2
import redis
from opentelemetry import trace
from opentelemetry.trace import SpanKind

from filings_common import metrics, telemetry
from filings_common.config import EdgarSettings
from filings_common.ratelimit import RateLimiter, RedisTokenBucket

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

SEC_WWW = "https://www.sec.gov"
SEC_DATA = "https://data.sec.gov"
# One bucket for every process that talks to SEC.
RATE_LIMIT_KEY = "ratelimit:sec"

RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
BACKOFF_BASE_SECONDS = 1.0
BACKOFF_MAX_SECONDS = 60.0
# The longest a Retry-After is obeyed: past it, the next run (ten minutes away) is soon enough.
RETRY_AFTER_MAX_SECONDS = 120.0
DOWNLOAD_CHUNK_BYTES = 1 << 20


def archive_url(cik: int, accession_no: str, filename: str) -> str:
    """URL of a document inside a filing's folder on EDGAR."""
    return f"{SEC_WWW}/Archives/edgar/data/{cik}/{accession_no.replace('-', '')}/{filename}"


class EdgarClient:
    def __init__(
        self,
        settings: EdgarSettings,
        limiter: RateLimiter,
        *,
        transport: httpx2.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self._limiter = limiter
        self._max_attempts = settings.max_attempts
        self._sleep = sleep
        self._rng = rng or random.Random()
        metrics.SEC_THROTTLED.add(0)  # a series to alert on, from the start
        self._http = httpx2.Client(
            headers={"User-Agent": settings.user_agent},
            timeout=settings.timeout_seconds,
            transport=transport,
            follow_redirects=True,
        )

    @classmethod
    def from_settings(cls, settings: EdgarSettings, redis_client: redis.Redis) -> Self:
        """The production wiring: rate-limited by the bucket shared through Redis."""
        limiter = RedisTokenBucket(
            redis_client,
            RATE_LIMIT_KEY,
            settings.rate_limit_per_second,
            settings.rate_limit_burst,
        )
        return cls(settings, limiter)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def get(self, url: str) -> httpx2.Response:
        """GET a URL, retrying transient failures. Raises httpx2.HTTPStatusError otherwise."""
        return self._send(url, lambda: self._http.get(url))

    def download(self, url: str, path: Path) -> int:
        """Stream a large file (one of SEC's bulk archives) to `path` without holding it in
        memory, with the same rate limit and retries as `get`. Returns its size in bytes.

        The body goes to `<path>.part` first and is renamed when complete, so an interrupted
        download never leaves a truncated file under the final name. A transfer that breaks
        midway is retried from the start, like any other network error.
        """
        part = path.with_name(path.name + ".part")

        def request() -> httpx2.Response:
            with self._http.stream("GET", url) as response:
                if response.status_code == 200:
                    with part.open("wb") as out:
                        for chunk in response.iter_bytes(DOWNLOAD_CHUNK_BYTES):
                            out.write(chunk)
                return response

        try:
            self._send(url, request)
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        part.replace(path)
        return path.stat().st_size

    def _send(self, url: str, request: Callable[[], httpx2.Response]) -> httpx2.Response:
        """Run `request` (one GET of `url`) until it succeeds, under the rate limit."""
        attributes = {
            "http.request.method": "GET",
            "url.full": url,
            "server.address": urlsplit(url).hostname or "",
        }
        with tracer.start_as_current_span(
            "GET", kind=SpanKind.CLIENT, attributes=attributes
        ) as span:
            waited = 0.0
            for attempt in range(1, self._max_attempts + 1):
                wait = self._limiter.acquire()
                metrics.SEC_RATE_LIMIT_WAIT.record(wait)
                waited += wait
                span.set_attributes(
                    {telemetry.RATE_LIMIT_WAIT: waited, "http.request.resend_count": attempt - 1}
                )
                last_attempt = attempt == self._max_attempts
                try:
                    response = request()
                except httpx2.TransportError as exc:
                    metrics.SEC_RESPONSES.add(1, {metrics.STATUS_CLASS: "error"})
                    if last_attempt:
                        raise
                    delay = self._backoff(attempt, retry_after=None)
                    logger.warning(
                        "SEC request failed (%s); retry %d in %.1fs", exc, attempt, delay
                    )
                    span.add_event("retry", {"error.type": telemetry.exception_type(exc)})
                    self._sleep(delay)
                    continue
                span.set_attribute("http.response.status_code", response.status_code)
                self._count(response.status_code)
                if response.status_code in RETRY_STATUSES and not last_attempt:
                    delay = self._backoff(attempt, retry_after=response.headers.get("Retry-After"))
                    logger.warning(
                        "SEC returned %d for %s; retry %d in %.1fs",
                        response.status_code,
                        url,
                        attempt,
                        delay,
                    )
                    span.add_event("retry", {"http.response.status_code": response.status_code})
                    self._sleep(delay)
                    continue
                response.raise_for_status()
                return response
        raise AssertionError("unreachable")  # the loop always returns or raises

    def get_json(self, url: str) -> Any:
        return self.get(url).json()

    def submissions(self, cik: int) -> dict[str, Any]:
        """A company's metadata and its most recent filings (up to 1,000, newest first)."""
        result: dict[str, Any] = self.get_json(f"{SEC_DATA}/submissions/CIK{cik:010d}.json")
        return result

    def company_tickers_exchange(self) -> dict[str, Any]:
        """SEC's ticker ↔ CIK ↔ exchange map for all listed companies."""
        result: dict[str, Any] = self.get_json(f"{SEC_WWW}/files/company_tickers_exchange.json")
        return result

    @staticmethod
    def _count(status_code: int) -> None:
        metrics.SEC_RESPONSES.add(1, {metrics.STATUS_CLASS: metrics.status_class(status_code)})
        if status_code == 429:
            metrics.SEC_THROTTLED.add(1)

    def _backoff(self, attempt: int, retry_after: str | None) -> float:
        # Exponential backoff with jitter so concurrent workers don't retry in lockstep.
        ceiling = min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * 2.0 ** (attempt - 1))
        delay = ceiling / 2 + self._rng.uniform(0, ceiling / 2)
        if retry_after is not None and retry_after.isdecimal():
            delay = max(delay, min(float(retry_after), RETRY_AFTER_MAX_SECONDS))
        return delay
