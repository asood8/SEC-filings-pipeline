"""Daily check of MongoDB Atlas's free tier (`filings-atlas-usage`): how much of the free
cluster's 512 MB the parsed filings and call transcripts use.

A free (M0) cluster's limit is a hard cap: past it Atlas refuses writes ("you are over your space
quota"), so new filings would stop being parsed. Atlas counts a free cluster's data as the sum of
`dataSize` and `indexSize` from dbStats (uncompressed, unlike `storageSize`): this job reads the
same numbers for the app's database, the only one it writes, and records the fraction used as
the `filings.atlas.free_tier.used` gauge. An alert fires past half
(deploy/grafana/alerting/filings.yaml). Documents expire after DOCUMENT_RETENTION_DAYS, so the
use levels off at about that many days of filings (runbook, "Capacity planning").
"""

import argparse
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pymongo import MongoClient
from pymongo.database import Database
from pymongo.errors import PyMongoError

from filings_common import metrics
from filings_common.config import MongoSettings
from filings_common.telemetry import setup_telemetry

logger = logging.getLogger(__name__)

FREE_BYTES = 512 * 10**6  # 512 MB, read as 10^6 bytes: the smaller reading
WARN_AT = 0.5  # the alert rule's threshold too


@dataclass(frozen=True)
class AtlasUsage:
    data_bytes: int
    index_bytes: int

    @property
    def used_bytes(self) -> int:
        return self.data_bytes + self.index_bytes

    def free_tier_used(self) -> float:
        return self.used_bytes / FREE_BYTES


def usage_from(stats: Mapping[str, Any]) -> AtlasUsage:
    """Usage from a dbStats reply."""
    return AtlasUsage(int(stats["dataSize"]), int(stats["indexSize"]))


def measure(database: Database[dict[str, Any]]) -> AtlasUsage:
    return usage_from(database.command("dbStats"))


def report(usage: AtlasUsage) -> float:
    """Record the gauge and log the use; a warning past WARN_AT."""
    used = usage.free_tier_used()
    metrics.ATLAS_FREE_TIER_VALUES.replace(report, [(used, {})])
    level = logging.WARNING if used > WARN_AT else logging.INFO
    logger.log(
        level,
        "MongoDB Atlas: %.2f%% of the free tier (%.1f MB of 512 MB: %.1f MB data, %.1f MB indexes)",
        used * 100,
        usage.used_bytes / 10**6,
        usage.data_bytes / 10**6,
        usage.index_bytes / 10**6,
    )
    return used


def run(settings: MongoSettings, *, timeout_ms: int = 20_000) -> int:
    client: MongoClient[dict[str, Any]] = MongoClient(
        settings.mongodb_url.get_secret_value(), serverSelectionTimeoutMS=timeout_ms
    )
    try:
        usage = measure(client[settings.mongodb_database])
    except (PyMongoError, KeyError, ValueError) as exc:
        logger.error("couldn't read MongoDB Atlas's usage: %r", exc)
        return 1
    finally:
        client.close()
    report(usage)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    argparse.ArgumentParser(
        prog="filings-atlas-usage", description=__doc__.split("\n")[0]
    ).parse_args(argv)
    telemetry = setup_telemetry("filings-atlas-usage", distribution="filings-common")
    logging.getLogger("pymongo").setLevel(logging.WARNING)
    try:
        return run(MongoSettings())
    finally:
        telemetry.shutdown()  # a job exits right after: export the gauge first
