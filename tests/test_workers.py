"""How the pipeline's long-running processes start and stop (their `main`): the parser, the
summarizer, the notifier and the outbox relay. Everything is real but the loop that takes messages
or events, which a test replaces, so nothing is connected to: SIGTERM must stop the loop, whatever
was opened must be closed, however the loop ended, and a leftover heartbeat must be gone before it
starts.
"""

import logging
import os
import signal
import tempfile
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import redis
from pymongo import MongoClient
from sqlalchemy.engine import Engine

from filings_common import relay
from filings_common.events import Topic
from filings_common.health import heartbeat_path
from filings_common.kafka import KafkaPublisher
from filings_common.mongo import ParsedFilingStore
from filings_common.telemetry import Telemetry
from filings_notifier import cli as notifier
from filings_notifier.handler import TopicHandler
from filings_parser import cli as parser
from filings_parser.handler import FilingHandler
from filings_summarizer import cli as summarizer
from filings_summarizer.handler import SummaryHandler

ENVIRONMENT = {
    "DATABASE_URL": "postgresql+psycopg://nobody:nothing@127.0.0.1:1/none",
    "KAFKA_BOOTSTRAP_SERVERS": "127.0.0.1:1",
    "MONGODB_URL": "mongodb://127.0.0.1:1",
    "REDIS_URL": "redis://127.0.0.1:1/0",
    "SUMMARIZER_SEPARATE_FORMS": "4",
}


@dataclass
class Loop:
    """Stands in for `run_consumer` (and the relay's `run_relay`): waits for the stop signal, or
    fails with `error`."""

    error: Exception | None = None
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = field(default_factory=list)
    beating: list[str] = field(default_factory=list)  # heartbeats found when it started
    closed_early: list[str] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)

    def __call__(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append((args, kwargs))
        self.beating += [p.name for p in Path(tempfile.gettempdir()).glob("*.heartbeat")]
        self.closed_early += self.closed
        if self.error is not None:
            raise self.error
        [stop] = [a for a in args if isinstance(a, threading.Event)]
        assert not stop.is_set() or len(self.calls) > 1  # another queue may have been stopped
        os.kill(os.getpid(), signal.SIGTERM)
        assert stop.wait(10), "SIGTERM didn't stop the loop"


@pytest.fixture
def loop(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Loop]:
    loop = Loop()
    for name, value in ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(tmp_path)  # away from a developer's .env
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))  # heartbeats

    for module in (parser, summarizer, notifier):
        monkeypatch.setattr(module, "run_consumer", loop)
        monkeypatch.setattr(module, "make_consumer", lambda servers, group, **_: (servers, group))
    monkeypatch.setattr(relay, "run_relay", loop)
    monkeypatch.setattr(relay, "ensure_topics", lambda *_, **__: [])
    monkeypatch.setattr(ParsedFilingStore, "ensure_indexes", lambda *_: None)

    def record(owner: type, method: str, name: str) -> None:
        real: Callable[..., Any] = getattr(owner, method)

        def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
            if name not in loop.closed:  # a Redis client closes itself again once unused
                loop.closed.append(name)
            return real(self, *args, **kwargs)

        monkeypatch.setattr(owner, method, wrapper)

    record(KafkaPublisher, "close", "publisher")
    record(MongoClient, "close", "mongo")
    record(redis.Redis, "close", "redis")
    record(Engine, "dispose", "database")
    record(Telemetry, "shutdown", "telemetry")

    # A worker that installs no handler fails its test, instead of the signal ending the test run.
    before = {sig: signal.signal(sig, lambda *_: None) for sig in (signal.SIGTERM, signal.SIGINT)}
    http_logger = logging.getLogger("httpx2")
    level = http_logger.level
    yield loop
    http_logger.setLevel(level)
    for sig, handler in before.items():
        signal.signal(sig, handler)


OPENED = [
    (parser, {"publisher", "mongo", "database", "telemetry"}),
    (summarizer, {"publisher", "mongo", "redis", "database", "telemetry"}),
    (notifier, {"publisher", "database", "telemetry"}),
    (relay, {"publisher", "database", "telemetry"}),
]
IDS = ["parser", "summarizer", "notifier", "relay"]


@pytest.mark.parametrize(("module", "opened"), OPENED, ids=IDS)
def test_sigterm_stops_a_worker_and_everything_is_closed(
    module: ModuleType, opened: set[str], loop: Loop
) -> None:
    stale = heartbeat_path(module.PROCESS_NAME)
    stale.write_text("1\n")  # left by the container before
    assert module.main() == 0
    assert loop.calls
    assert loop.beating == []
    assert loop.closed_early == []
    assert set(loop.closed) == opened
    assert loop.closed[-1] == "telemetry"  # last, so the shutdown's own spans and logs are sent


@pytest.mark.parametrize(("module", "opened"), OPENED, ids=IDS)
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_worker_whose_loop_fails_closes_everything_and_exits_with_an_error(
    module: ModuleType, opened: set[str], loop: Loop
) -> None:
    loop.error = RuntimeError("the broker is gone")
    if module is summarizer:  # its queues run in threads: the process ends with an exit code
        assert module.main() == 1
    else:
        with pytest.raises(RuntimeError, match="the broker is gone"):
            module.main()
    assert set(loop.closed) == opened
    assert loop.closed[-1] == "telemetry"


def test_the_parser_takes_new_filings(loop: Loop) -> None:
    parser.main()
    [((consumer, topics, handler, dead_letters, _), options)] = loop.calls
    assert consumer == ("127.0.0.1:1", "parser")
    assert topics == Topic.FILINGS_DISCOVERED
    assert isinstance(handler, FilingHandler)
    assert isinstance(dead_letters, KafkaPublisher)
    assert options["consumer_group"] == "parser"
    assert options["heartbeat"].path == heartbeat_path("filings-parser")


def test_the_notifier_takes_ready_filings_and_summarized_calls(loop: Loop) -> None:
    notifier.main()
    [((consumer, topics, handler, dead_letters, _), options)] = loop.calls
    assert consumer == ("127.0.0.1:1", "notifier")
    assert topics == [Topic.FILINGS_READY, Topic.CALLS_SUMMARIZED]
    assert isinstance(handler, TopicHandler)
    assert isinstance(dead_letters, KafkaPublisher)
    assert options["consumer_group"] == "notifier"
    assert options["max_attempts"] == notifier.MAX_ATTEMPTS
    assert options["heartbeat"].path == heartbeat_path("filings-notifier")
    assert callable(options["between_messages"])  # retries deliveries that failed


def test_the_summarizer_runs_a_consumer_per_queue(loop: Loop) -> None:
    summarizer.main()
    queues = {options["consumer_group"]: (args, options) for args, options in loop.calls}
    assert set(queues) == {"summarizer", "summarizer-form4"}
    for group, (args, options) in queues.items():
        consumer, topics, handler, dead_letters, _ = args
        assert consumer == ("127.0.0.1:1", group)
        assert topics == Topic.FILINGS_PARSED
        assert isinstance(handler, SummaryHandler)
        assert isinstance(dead_letters, KafkaPublisher)
        assert options["max_attempts"] == summarizer.MAX_ATTEMPTS
        assert options["heartbeat"].path == heartbeat_path(f"filings-{group}")
