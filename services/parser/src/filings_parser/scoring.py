"""The parser's timeline score of each filing (ADR-0024, phase 3; filings_timeline.score).

On when `TIMELINE_MODEL_DIR` names the model's folder (the parser image has the released model
in /opt/timeline-model). The score is written in the parse's transaction, before
`filings.parsed` goes out, so whatever reads the filing next can read its score too. Scoring
never holds a filing up: a failure is logged and counted, its writes are undone (a savepoint),
and the filing goes on without a score.
"""

import argparse
import logging
import sys
from collections import Counter
from collections.abc import Sequence
from datetime import date, timedelta
from pathlib import Path

import sqlalchemy as sa
from opentelemetry import trace
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.orm import Session, sessionmaker

from filings_common import metrics, telemetry
from filings_common.config import DatabaseSettings
from filings_common.db import Filing, TimelineScore, create_engine, session_factory
from filings_common.replay import PARSED_OR_LATER

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

OUTCOMES = ("scored", "unscored", "failed")


class TimelineSettings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore")

    timeline_model_dir: str = ""  # empty: no scoring


class TimelineScoring:
    def __init__(self, model_dir: Path):
        # numpy and the model load only when scoring is on.
        from filings_timeline.score import Scorer

        self._scorer = Scorer(model_dir)
        metrics.start_at_zero(metrics.TIMELINE_SCORES, ({telemetry.OUTCOME: o} for o in OUTCOMES))
        logger.info("timeline scores from the model %s", self._scorer.model_sha256)

    @classmethod
    def from_settings(cls, settings: TimelineSettings) -> "TimelineScoring | None":
        return cls(Path(settings.timeline_model_dir)) if settings.timeline_model_dir else None

    def score(self, session: Session, accession_no: str, cik: int) -> str:
        """Score the filing in `session`'s transaction; returns the outcome (`OUTCOMES`)."""
        from filings_timeline.score import save_score

        with tracer.start_as_current_span("timeline score"):
            try:
                with session.begin_nested():
                    saved = save_score(session, self._scorer, accession_no, prefer_cik=cik)
            except Exception:
                logger.warning(
                    "couldn't score %s with the timeline model; it goes on without a score",
                    accession_no,
                    exc_info=True,
                )
                metrics.TIMELINE_SCORES.add(1, {telemetry.OUTCOME: "failed"})
                return "failed"
        outcome = "scored" if saved else "unscored"
        metrics.TIMELINE_SCORES.add(1, {telemetry.OUTCOME: outcome})
        return outcome


def score_parsed(
    sessions: sessionmaker[Session],
    scoring: TimelineScoring,
    *,
    since: date,
    rescore: bool = False,
    accession_nos: Sequence[str] = (),
) -> Counter[str]:
    """Score the parsed filings filed since `since` (or those named) that have no score yet,
    or every one with `rescore`: the ones parsed before scoring was on, or before their
    company's timeline was seeded. One transaction a filing. No SEC calls, no events out."""
    query = sa.select(Filing.accession_no, Filing.cik).where(Filing.status.in_(PARSED_OR_LATER))
    if accession_nos:
        query = query.where(Filing.accession_no.in_(accession_nos))
    else:
        query = query.where(Filing.filed_at >= since)
    if not rescore:
        query = query.where(~sa.exists().where(TimelineScore.accession_no == Filing.accession_no))
    with sessions() as session:
        todo = session.execute(query.order_by(Filing.filed_at, Filing.accession_no)).all()
    outcomes: Counter[str] = Counter()
    for accession_no, cik in todo:
        with sessions.begin() as session:
            outcomes[scoring.score(session, accession_no, cik)] += 1
    return outcomes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="filings-timeline-score",
        description="Score parsed filings with the timeline model (TIMELINE_MODEL_DIR).",
    )
    parser.add_argument("--days", type=int, default=90, help="filed in the last N days")
    parser.add_argument("--accession", action="append", default=[], help="only these filings")
    parser.add_argument("--rescore", action="store_true", help="score filings that have a score")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    scoring = TimelineScoring.from_settings(TimelineSettings())
    if scoring is None:
        print("TIMELINE_MODEL_DIR is not set: nothing to score with", file=sys.stderr)
        return 2
    engine = create_engine(DatabaseSettings().database_url.get_secret_value())
    try:
        outcomes = score_parsed(
            session_factory(engine),
            scoring,
            since=date.today() - timedelta(days=args.days),
            rescore=args.rescore,
            accession_nos=args.accession,
        )
    finally:
        engine.dispose()
    print(", ".join(f"{outcomes[o]} {o}" for o in OUTCOMES))
    return 1 if outcomes["failed"] else 0
