"""What the pipeline's long-running processes share around their loop (`filings_common.consumer`,
`filings_common.outbox`): stopping when told to, and opening and closing what each of them needs.

    def main() -> int:
        heartbeat = Heartbeat.for_process(PROCESS_NAME)  # first: see Heartbeat
        with worker(PROCESS_NAME) as w:
            run_consumer(make_consumer(w.bootstrap_servers, GROUP), ..., w.publisher, w.stop)
        return 0
"""

import signal
import threading
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass

from sqlalchemy.orm import Session, sessionmaker

from filings_common.config import DatabaseSettings, KafkaSettings
from filings_common.db import create_engine, session_factory
from filings_common.kafka import KafkaPublisher
from filings_common.telemetry import setup_telemetry


@dataclass(frozen=True)
class Worker:
    stop: threading.Event  # set when the process is told to stop
    bootstrap_servers: str
    sessions: sessionmaker[Session]
    publisher: KafkaPublisher  # a consumer's dead letters


def stop_on_signals() -> threading.Event:
    """An event that SIGTERM (how Kubernetes stops a pod) and Ctrl+C set, so that a loop finishes
    what it is doing and returns. Call it in the main thread."""
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    return stop


@contextmanager
def worker(process_name: str) -> Iterator[Worker]:
    """Sets up logging and telemetry, the stop signals, the database and the Kafka publisher, and
    closes them however the block ends: telemetry last, so it exports what the others logged."""
    with ExitStack() as cleanup:
        cleanup.callback(setup_telemetry(process_name).shutdown)
        stop = stop_on_signals()
        engine = create_engine(DatabaseSettings().database_url.get_secret_value())
        cleanup.callback(engine.dispose)
        kafka = KafkaSettings()
        publisher = KafkaPublisher(kafka.bootstrap_servers)
        cleanup.callback(publisher.close)
        yield Worker(stop, kafka.bootstrap_servers, session_factory(engine), publisher)
