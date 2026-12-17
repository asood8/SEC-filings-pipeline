"""The parser process (`filings-parser`): consume `filings.discovered` until stopped."""

import signal
import threading
from typing import Any

from pymongo import MongoClient

from filings_common.config import (
    DatabaseSettings,
    DocumentRetentionSettings,
    KafkaSettings,
    MongoSettings,
    ObjectStoreSettings,
)
from filings_common.consumer import make_consumer, run_consumer
from filings_common.db import create_engine, session_factory
from filings_common.events import Topic
from filings_common.health import Heartbeat
from filings_common.kafka import KafkaPublisher
from filings_common.mongo import ParsedFilingStore
from filings_common.storage import object_store_from_settings
from filings_common.telemetry import setup_telemetry
from filings_parser.forms import PARSERS
from filings_parser.handler import FilingHandler
from filings_parser.scoring import TimelineScoring, TimelineSettings

PROCESS_NAME = "filings-parser"
CONSUMER_GROUP = "parser"


def main() -> int:
    heartbeat = Heartbeat.for_process(PROCESS_NAME)
    telemetry = setup_telemetry(PROCESS_NAME)
    kafka = KafkaSettings()
    mongo_settings = MongoSettings()

    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    engine = create_engine(DatabaseSettings().database_url.get_secret_value())
    mongo: MongoClient[dict[str, Any]] = MongoClient(mongo_settings.mongodb_url.get_secret_value())
    dead_letters = KafkaPublisher(kafka.bootstrap_servers)
    try:
        parsed = ParsedFilingStore(mongo[mongo_settings.mongodb_database])
        parsed.ensure_indexes(DocumentRetentionSettings().retention)
        handler = FilingHandler(
            session_factory(engine),
            object_store_from_settings(ObjectStoreSettings()),
            parsed,
            PARSERS,
            TimelineScoring.from_settings(TimelineSettings()),
        )
        run_consumer(
            make_consumer(kafka.bootstrap_servers, CONSUMER_GROUP),
            Topic.FILINGS_DISCOVERED,
            handler,
            dead_letters,
            stop,
            consumer_group=CONSUMER_GROUP,
            heartbeat=heartbeat,
        )
    finally:
        dead_letters.close()
        mongo.close()
        engine.dispose()
        telemetry.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
