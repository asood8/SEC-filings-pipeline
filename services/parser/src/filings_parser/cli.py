"""The parser process (`filings-parser`): consume `filings.discovered` until stopped."""

from typing import Any

from pymongo import MongoClient

from filings_common.config import DocumentRetentionSettings, MongoSettings, ObjectStoreSettings
from filings_common.consumer import make_consumer, run_consumer
from filings_common.events import Topic
from filings_common.health import Heartbeat
from filings_common.mongo import ParsedFilingStore
from filings_common.storage import object_store_from_settings
from filings_common.worker import worker
from filings_parser.forms import PARSERS
from filings_parser.handler import FilingHandler
from filings_parser.scoring import TimelineScoring, TimelineSettings

PROCESS_NAME = "filings-parser"
CONSUMER_GROUP = "parser"


def main() -> int:
    heartbeat = Heartbeat.for_process(PROCESS_NAME)
    mongo_settings = MongoSettings()
    with (
        worker(PROCESS_NAME) as w,
        MongoClient[dict[str, Any]](mongo_settings.mongodb_url.get_secret_value()) as mongo,
    ):
        parsed = ParsedFilingStore(mongo[mongo_settings.mongodb_database])
        parsed.ensure_indexes(DocumentRetentionSettings().retention)
        handler = FilingHandler(
            w.sessions,
            object_store_from_settings(ObjectStoreSettings()),
            parsed,
            PARSERS,
            TimelineScoring.from_settings(TimelineSettings()),
        )
        run_consumer(
            make_consumer(w.bootstrap_servers, CONSUMER_GROUP),
            Topic.FILINGS_DISCOVERED,
            handler,
            w.publisher,
            w.stop,
            consumer_group=CONSUMER_GROUP,
            heartbeat=heartbeat,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
