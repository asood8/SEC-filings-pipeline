"""Shared pytest fixtures.

Integration tests (marked `integration`) use the local Compose stack from `make up`. When a service
is unreachable they are skipped, unless REQUIRE_SERVICES=1 (set in CI), which makes them fail.

Tests never export telemetry. Those that check spans or metrics record them in memory (the `spans`
and `measured` fixtures).
"""

import fcntl
import os
import tempfile
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

import pytest
import redis
import sqlalchemy as sa
from sqlalchemy.engine import Engine, make_url

if TYPE_CHECKING:
    from confluent_kafka import Consumer, Message, TopicPartition
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from pymongo.database import Database

# Tracing stays off in any process a test starts, whatever a developer's .env says: environment
# variables take precedence over .env, and a blank endpoint means "unset".
os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = ""

# Defaults match .env.example. Each test run uses its own Redis database (_redis_url) and a
# throwaway Postgres database.
TEST_REDIS_SERVER = "redis://localhost:6379"
TEST_POSTGRES_URL = os.environ.get(
    "TEST_POSTGRES_URL", "postgresql+psycopg://filings:filings-local-dev@localhost:5432/filings"
)
TEST_KAFKA_BOOTSTRAP = os.environ.get("TEST_KAFKA_BOOTSTRAP", "127.0.0.1:19092")
TEST_MONGODB_URL = os.environ.get(
    "TEST_MONGODB_URL", "mongodb://filings:filings-local-dev@localhost:27017/?authSource=admin"
)


def _unavailable(service: str, exc: Exception) -> NoReturn:
    message = f"{service} is not reachable ({exc.__class__.__name__}); start it with `make up`"
    if os.environ.get("REQUIRE_SERVICES") == "1":
        pytest.fail(message)
    pytest.skip(message)


@pytest.fixture(scope="session")
def _span_exporter() -> "InMemorySpanExporter":
    """Installs a tracer provider that keeps finished spans in memory, once per test run: a
    process's global tracer provider can only be set once."""
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    return exporter


@pytest.fixture
def spans(_span_exporter: "InMemorySpanExporter") -> Iterator["InMemorySpanExporter"]:
    """The spans the test finishes (`spans.get_finished_spans()`). Spans finished earlier, by
    other tests, are dropped first."""
    _span_exporter.clear()
    yield _span_exporter
    _span_exporter.clear()


@pytest.fixture(scope="session")
def _metric_reader() -> "InMemoryMetricReader":
    """Installs a meter provider (with the services' views) that a test can read, once per run.

    Counters and histograms are read as deltas: each read returns what was recorded since the
    previous one, so values recorded by earlier tests never leak into a test.
    """
    from opentelemetry import metrics
    from opentelemetry.sdk.metrics import Counter, Histogram, MeterProvider
    from opentelemetry.sdk.metrics.export import AggregationTemporality, InMemoryMetricReader

    from filings_common.telemetry import metric_views

    delta = AggregationTemporality.DELTA
    reader = InMemoryMetricReader(preferred_temporality={Counter: delta, Histogram: delta})
    metrics.set_meter_provider(MeterProvider(metric_readers=[reader], views=metric_views()))
    return reader


class Measured:
    """What a test measured, by metric name. Attributes match when they include the given ones."""

    def __init__(self, reader: "InMemoryMetricReader") -> None:
        self._reader = reader
        self._points: dict[str, list[tuple[dict[str, Any], Any]]] = defaultdict(list)

    def read(self) -> dict[str, list[tuple[dict[str, Any], Any]]]:
        """Collect what was measured since the last read (observable gauges are measured now), and
        return it by metric name."""
        data = self._reader.get_metrics_data()
        new: dict[str, list[tuple[dict[str, Any], Any]]] = defaultdict(list)
        for resource in data.resource_metrics if data is not None else []:
            for scope in resource.scope_metrics:
                for metric in scope.metrics:
                    for point in metric.data.data_points:
                        new[metric.name].append((dict(point.attributes or {}), point))
        for name, points in new.items():
            self._points[name].extend(points)
        return new

    def _matching(self, name: str, attributes: Mapping[str, Any] | None) -> list[Any]:
        self.read()
        wanted = (attributes or {}).items()
        return [point for attrs, point in self._points[name] if wanted <= attrs.items()]

    def total(self, name: str, attributes: Mapping[str, Any] | None = None) -> float:
        """A counter's total."""
        return float(sum(point.value for point in self._matching(name, attributes)))

    def count(self, name: str, attributes: Mapping[str, Any] | None = None) -> int:
        """How many values a histogram recorded."""
        return int(sum(point.count for point in self._matching(name, attributes)))

    def gauge(self, name: str, attributes: Mapping[str, Any] | None = None) -> dict[str, float]:
        """An observable gauge's values now, by the value of its other attributes (joined with
        "/"): e.g. {"parser/filings.discovered/0": 3.0} for consumer lag by group, topic, and
        partition."""
        wanted = (attributes or {}).items()
        return {
            "/".join(str(v) for k, v in sorted(attrs.items()) if k not in dict(wanted)): point.value
            for attrs, point in self.read()[name]
            if wanted <= attrs.items()
        }

    def values(self, name: str) -> list[Any]:
        """Each data point's value, one per data point the SDK keeps: two data points whose
        attributes look alike (a StrEnum and its str value) are exported as two series with the
        same labels, of which Grafana keeps one."""
        return [point.value for point in self._matching(name, None)]

    def attribute_sets(self, name: str) -> list[dict[str, Any]]:
        """The distinct attribute sets (time series) a metric recorded."""
        self.read()
        unique = {tuple(sorted(attrs.items())) for attrs, _ in self._points[name]}
        return [dict(items) for items in sorted(unique)]

    def names(self) -> set[str]:
        self.read()
        return set(self._points)


@pytest.fixture
def measured(_metric_reader: "InMemoryMetricReader") -> Measured:
    """The metrics the test records. Measurements from earlier tests are dropped first."""
    _metric_reader.get_metrics_data()
    return Measured(_metric_reader)


@pytest.fixture(scope="session")
def _redis_url() -> Iterator[str]:
    """A database of the local Valkey that no other test run on this machine is using (never 0, the
    development one), or TEST_REDIS_URL. Runs side by side would otherwise clear each other's rate
    limits and caches. A locked file marks a database as taken: the system drops the lock with the
    process, however it ends."""
    if chosen := os.environ.get("TEST_REDIS_URL"):
        yield chosen
        return
    for number in range(15, 0, -1):
        with (Path(tempfile.gettempdir()) / f"filings-tests-redis-{number}.lock").open("w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            yield f"{TEST_REDIS_SERVER}/{number}"
            return
    pytest.fail("15 other test runs are using all of Valkey's databases")


@pytest.fixture(scope="session")
def redis_client(_redis_url: str) -> Iterator[redis.Redis]:
    client = redis.Redis.from_url(_redis_url)
    try:
        client.ping()
    except redis.ConnectionError as exc:
        _unavailable("Valkey", exc)
    yield client
    client.close()


@pytest.fixture(scope="session")
def kafka_bootstrap() -> str:
    from confluent_kafka import KafkaException
    from confluent_kafka.admin import AdminClient

    try:
        AdminClient({"bootstrap.servers": TEST_KAFKA_BOOTSTRAP}).list_topics(timeout=5)
    except KafkaException as exc:
        _unavailable("Redpanda", exc)
    return TEST_KAFKA_BOOTSTRAP


@pytest.fixture
def next_message() -> Callable[["Consumer", float], "Message"]:
    """Poll a real consumer until a message comes, skipping error events as run_consumer
    does: a poll can return one instead of a message (offset None), as CI has shown on a
    topic created a moment before. Fails with the errors seen if no message comes in time."""

    def poll(consumer: "Consumer", timeout: float = 10.0) -> "Message":
        deadline = time.monotonic() + timeout
        errors: list[str] = []
        while (left := deadline - time.monotonic()) > 0:
            message = consumer.poll(min(left, 1.0))
            if message is None:
                continue
            if message.error() is not None:
                errors.append(str(message.error()))
                continue
            return message
        pytest.fail(f"no message within {timeout} s; error events: {errors or 'none'}")

    return poll


# A new group's coordinator still loading, or moving: worth asking again.
_COORDINATOR_NOT_READY = (
    "NOT_COORDINATOR",
    "COORDINATOR_LOAD_IN_PROGRESS",
    "COORDINATOR_NOT_AVAILABLE",
)


@pytest.fixture
def assign_when_ready() -> Callable[["Consumer", list["TopicPartition"]], None]:
    """Assign partitions to a consumer of a new group once the group's coordinator answers.

    assign() without offsets asks the group's coordinator for the committed ones, once. On a
    broker that has just started (CI's), a new group's coordinator can still be loading: that
    one lookup fails with NOT_COORDINATOR and the partitions wait for offsets that never come
    (CI, 2026-12-17: one error event, then no message in 10 s). committed() asks the same
    question and can be asked again, so it is asked until it answers, for up to 30 s.
    """
    from confluent_kafka import KafkaError, KafkaException

    def assign(consumer: "Consumer", partitions: list["TopicPartition"]) -> None:
        deadline = time.monotonic() + 30
        while True:
            try:
                consumer.committed(partitions, timeout=5)
                break
            except KafkaException as exc:
                error: KafkaError = exc.args[0]
                retry = (
                    error.name() in _COORDINATOR_NOT_READY or error.code() == KafkaError._TIMED_OUT
                )
                if not retry or time.monotonic() > deadline:
                    raise
                time.sleep(0.5)
        consumer.assign(partitions)

    return assign


@pytest.fixture
def mongo_db() -> Iterator["Database[dict[str, Any]]"]:
    """A throwaway MongoDB database, dropped after the test."""
    from pymongo import MongoClient
    from pymongo.errors import PyMongoError

    client: MongoClient[dict[str, Any]] = MongoClient(
        TEST_MONGODB_URL, serverSelectionTimeoutMS=3000
    )
    try:
        client.admin.command("ping")
    except PyMongoError as exc:
        client.close()
        _unavailable("MongoDB", exc)
    name = f"filings_test_{uuid.uuid4().hex[:12]}"
    try:
        yield client[name]
    finally:
        client.drop_database(name)
        client.close()


@pytest.fixture(scope="session")
def migrated_db_url() -> Iterator[str]:
    """A fresh Postgres database with all Alembic migrations applied, dropped after the run."""
    from filings_common.db import run_migrations

    server = make_url(TEST_POSTGRES_URL)
    admin = sa.create_engine(server, isolation_level="AUTOCOMMIT")
    name = f"filings_test_{uuid.uuid4().hex[:12]}"
    try:
        with admin.connect() as conn:
            conn.execute(sa.text(f'CREATE DATABASE "{name}"'))
    except sa.exc.OperationalError as exc:
        admin.dispose()
        _unavailable("Postgres", exc)
    url = server.set(database=name).render_as_string(hide_password=False)
    try:
        run_migrations(url)
        yield url
    finally:
        with admin.connect() as conn:
            conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture(scope="session")
def db_engine(migrated_db_url: str) -> Iterator[Engine]:
    engine = sa.create_engine(migrated_db_url)
    yield engine
    engine.dispose()


@pytest.fixture
def clean_db(db_engine: Engine) -> Engine:
    """The migrated test database, emptied before the test."""
    from filings_common.db import Base

    tables = ", ".join(f'"{t.name}"' for t in Base.metadata.sorted_tables)
    with db_engine.begin() as conn:
        conn.execute(sa.text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    return db_engine
