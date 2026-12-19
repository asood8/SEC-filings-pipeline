"""`filings-timeline-forecast`: the watchlist's nightly forecasts (ADR-0024, phase 5;
filings_timeline.nightly), a daily CronJob in the parser's image, which has the model
(`TIMELINE_MODEL_DIR`). One transaction a company; a company that fails doesn't stop the others,
and the job exits 1 if any did. No SEC calls, no events out.
"""

import argparse
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path

from filings_common import metrics, telemetry
from filings_common.config import DatabaseSettings
from filings_common.db import create_engine, session_factory
from filings_common.telemetry import setup_telemetry
from filings_parser.scoring import TimelineSettings

logger = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="filings-timeline-forecast",
        description="Forecast the watchlist companies' next 90 days with the timeline model.",
    )
    parser.add_argument("--cik", type=int, action="append", default=[], help="only these")
    parser.add_argument(
        "--calibration", type=Path, help="another calibration than filings_common's (trials)"
    )
    args = parser.parse_args(argv)
    handle = setup_telemetry("filings-timeline-forecast", distribution="filings-parser")
    try:
        return _run(args.cik, args.calibration)
    finally:
        handle.shutdown()  # a job exits right after: export the counts first


def _run(ciks: list[int], calibration: Path | None) -> int:
    from filings_timeline.nightly import OUTCOMES, Calibration, Nightly, prune, run

    settings = TimelineSettings()
    if not settings.timeline_model_dir:
        print("TIMELINE_MODEL_DIR is not set: nothing to forecast with", file=sys.stderr)
        return 2
    nightly = Nightly(Path(settings.timeline_model_dir), Calibration.load(calibration))
    metrics.start_at_zero(metrics.TIMELINE_FORECASTS, ({telemetry.OUTCOME: o} for o in OUTCOMES))
    engine = create_engine(DatabaseSettings().database_url.get_secret_value())
    try:
        sessions = session_factory(engine)
        now = datetime.now(UTC)
        outcomes = run(
            sessions,
            nightly,
            now,
            ciks=ciks,
            on_outcome=lambda o: metrics.TIMELINE_FORECASTS.add(1, {telemetry.OUTCOME: o}),
        )
        with sessions.begin() as session:
            pruned = prune(session, now.date())
    finally:
        engine.dispose()
    logger.info(
        "forecasts: %s; %d old ones deleted",
        ", ".join(f"{outcomes[o]} {o}" for o in OUTCOMES),
        pruned,
    )
    return 1 if outcomes["failed"] else 0
