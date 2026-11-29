"""The daily MongoDB Atlas free-tier check (filings_common.atlas_usage)."""

import logging
from typing import Any

import pytest
from pydantic import SecretStr

from filings_common.atlas_usage import FREE_BYTES, AtlasUsage, measure, report, run, usage_from
from filings_common.config import MongoSettings


def test_atlas_counts_data_and_indexes_not_compressed_storage() -> None:
    # A dbStats reply: storageSize (compressed on disk) is smaller, and isn't what Atlas caps.
    usage = usage_from({"dataSize": 200_000_000, "indexSize": 56_000_000, "storageSize": 9e7})
    assert usage == AtlasUsage(200_000_000, 56_000_000)
    assert usage.free_tier_used() == 0.5
    assert FREE_BYTES == 512_000_000


def test_report_records_the_gauge_and_warns_past_half(
    measured: Any, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="filings_common.atlas_usage"):
        assert report(AtlasUsage(100_000_000, 28_000_000)) == 0.25
        assert measured.gauge("filings.atlas.free_tier.used") == {"": 0.25}
        assert report(AtlasUsage(300_000_000, 7_200_000)) == 0.6
    assert measured.gauge("filings.atlas.free_tier.used") == {"": 0.6}
    messages = [(r.levelno, r.getMessage()) for r in caplog.records]
    assert messages == [
        (
            logging.INFO,
            "MongoDB Atlas: 25.00% of the free tier "
            "(128.0 MB of 512 MB: 100.0 MB data, 28.0 MB indexes)",
        ),
        (
            logging.WARNING,
            "MongoDB Atlas: 60.00% of the free tier "
            "(307.2 MB of 512 MB: 300.0 MB data, 7.2 MB indexes)",
        ),
    ]


@pytest.mark.integration
def test_a_real_database_is_measured(mongo_db: Any) -> None:
    mongo_db.filings.insert_many([{"text": "x" * 10_000} for _ in range(20)])
    usage = measure(mongo_db)
    assert usage.data_bytes > 200_000
    assert usage.index_bytes > 0  # the _id index


def test_an_unreachable_server_fails_the_run(caplog: pytest.LogCaptureFixture) -> None:
    settings = MongoSettings(
        _env_file=None,
        mongodb_url=SecretStr("mongodb://127.0.0.1:1/"),
        mongodb_database="filings",
    )
    with caplog.at_level(logging.ERROR, logger="filings_common.atlas_usage"):
        assert run(settings, timeout_ms=200) == 1
    assert [r.getMessage()[:36] for r in caplog.records] == ["couldn't read MongoDB Atlas's usage:"]
