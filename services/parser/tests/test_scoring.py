"""The parser's timeline scores (filings_parser.scoring): written in the parse's transaction, and
never in the way of the filing."""

import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import sqlalchemy as sa
from pymongo.database import Database
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from filings_common.consumer import Received
from filings_common.db import (
    Company,
    CompanyEvent,
    EventSource,
    Filing,
    FilingStatus,
    OutboxEvent,
    TimelineScore,
    session_factory,
)
from filings_common.events import FilingDiscovered, Topic
from filings_common.mongo import ParsedFilingStore
from filings_common.storage import LocalObjectStore
from filings_parser import scoring
from filings_parser.documents import RawExhibit
from filings_parser.forms import FormParser
from filings_parser.handler import FilingHandler
from filings_timeline import features, inference
from filings_timeline.events import MARK_COLUMNS
from filings_timeline.timeline import Timeline
from filings_timeline.vocab import TOKENS

pytestmark = pytest.mark.integration

APPLE = 320193
ACCESSION = "0000320193-26-000101"
RAW_KEY = f"filings/{APPLE}/{ACCESSION}/8k.htm"
FILED = datetime(2026, 11, 3, 21, 5, tzinfo=UTC)


def random_model(path: Path) -> Path:
    """A small model over production's vocabulary, every weight random, saved as training
    saves one (numpy only: no PyTorch here)."""
    marks = {name: np.array([15]) for name in MARK_COLUMNS}  # room for every detail's values
    sizes = features.feature_sizes(
        Timeline.from_arrays(
            company=np.zeros(1, dtype=np.intp),
            days=np.zeros(1),
            token=np.zeros(1, dtype=np.intp),
            tokens=TOKENS,
            end=1.0,
            validation_start=0.0,
            test_start=0.0,
            marks=marks,
        )
    )
    config = inference.Config(
        sizes=sizes, tokens=TOKENS, marks=MARK_COLUMNS, context=64, width=16, layers=1, heads=2
    )
    rng = np.random.default_rng(0)
    weights: dict[str, Any] = {
        name: rng.normal(0, 0.4, shape) for name, shape in inference.weight_shapes(config).items()
    }
    path.mkdir()
    np.savez(path / "weights.npz", **weights)
    (path / "config.json").write_text(json.dumps(config.to_json()))
    return path


@pytest.fixture
def scoring_on(tmp_path: Path) -> scoring.TimelineScoring:
    return scoring.TimelineScoring(random_model(tmp_path / "model"))


def fake_8k(raw: bytes, exhibits: Sequence[RawExhibit] = ()) -> dict[str, Any]:
    return {"bytes": len(raw)}


PARSERS = {"8-K": FormParser(version=1, parse=fake_8k)}


def setup(engine: Engine, tmp_path: Path, *, history: int = 40) -> LocalObjectStore:
    with session_factory(engine).begin() as session:
        session.add(Company(cik=APPLE, ticker="AAPL", name="Apple Inc.", on_watchlist=True))
        session.flush()
        session.add(
            Filing(
                accession_no=ACCESSION,
                cik=APPLE,
                form_type="8-K",
                filed_at=FILED.date(),
                accepted_at=FILED,
                primary_doc_url="https://www.sec.gov/x/8k.htm",
                raw_object_key=RAW_KEY,
            )
        )
        cycle = ["10-Q", "8-K 2.02", "4 sell", "4 award"]
        session.add_all(
            CompanyEvent(
                cik=APPLE,
                accession_no=f"0000320193-25-{i:06d}",
                token=cycle[i % len(cycle)],
                at=FILED - timedelta(days=9 * (history - i)),
                source=EventSource.DATASET,
            )
            for i in range(history)
        )
        # Discovery recorded the 8-K's items from the company's list.
        session.add_all(
            CompanyEvent(
                cik=APPLE,
                accession_no=ACCESSION,
                token=token,
                at=FILED,
                source=EventSource.FILING_LIST,
            )
            for token in ("8-K 5.02", "8-K 7.01")
        )
    objects = LocalObjectStore(tmp_path / "objects")
    objects.put(RAW_KEY, b"<p>8-K</p>")
    return objects


def discovered() -> Received:
    event = FilingDiscovered(
        accession_no=ACCESSION,
        cik=APPLE,
        form_type="8-K",
        filed_at=FILED.date(),
        raw_object_key=RAW_KEY,
    )
    return Received(Topic.FILINGS_DISCOVERED, 0, 0, ACCESSION, event.model_dump_json().encode())


def handler(
    engine: Engine, mongo_db: Database[dict[str, Any]], objects: LocalObjectStore, scoring_on: Any
) -> FilingHandler:
    return FilingHandler(
        session_factory(engine), objects, ParsedFilingStore(mongo_db), PARSERS, scoring_on
    )


def outcome(sessions: Any) -> tuple[FilingStatus, list[str], list[tuple[str, int, str]]]:
    with sessions() as session:
        status = session.get_one(Filing, ACCESSION).status
        topics = [e.topic for e in session.scalars(sa.select(OutboxEvent))]
        scores = [
            (s.token, s.compared_with, s.model_sha256)
            for s in session.scalars(sa.select(TimelineScore))
        ]
    return status, topics, scores


def test_a_parsed_filing_is_scored_before_it_is_announced(
    clean_db: Engine,
    mongo_db: Database[dict[str, Any]],
    tmp_path: Path,
    scoring_on: scoring.TimelineScoring,
    measured: Any,
) -> None:
    objects = setup(clean_db, tmp_path)
    parse = handler(clean_db, mongo_db, objects, scoring_on)
    parse(discovered())
    parse(discovered())  # a redelivery scores it again, in place

    status, topics, scores = outcome(session_factory(clean_db))
    assert status is FilingStatus.PARSED
    assert topics == [Topic.FILINGS_PARSED]
    assert len(scores) == 1
    token, compared, sha = scores[0]
    assert token in ("8-K 5.02", "8-K 7.01")
    # The window starts at the company's first event: every event after it counts.
    assert compared == 39
    assert sha == scoring_on._scorer.model_sha256
    assert measured.total("filings.timeline.scores", {"filings.outcome": "scored"}) == 2
    with session_factory(clean_db)() as session:
        row = session.scalars(sa.select(TimelineScore)).one()
    assert row.cik == APPLE
    assert row.percentile is not None
    assert row.reason.startswith("An 8-K, item ")


def test_a_filing_without_events_goes_on_unscored(
    clean_db: Engine,
    mongo_db: Database[dict[str, Any]],
    tmp_path: Path,
    scoring_on: scoring.TimelineScoring,
    measured: Any,
) -> None:
    objects = setup(clean_db, tmp_path)
    with session_factory(clean_db).begin() as session:
        session.execute(sa.delete(CompanyEvent).where(CompanyEvent.accession_no == ACCESSION))
    handler(clean_db, mongo_db, objects, scoring_on)(discovered())
    assert outcome(session_factory(clean_db)) == (
        FilingStatus.PARSED,
        [Topic.FILINGS_PARSED],
        [],
    )
    assert measured.total("filings.timeline.scores", {"filings.outcome": "unscored"}) == 1


def test_a_failed_score_is_undone_and_the_filing_goes_on(
    clean_db: Engine,
    mongo_db: Database[dict[str, Any]],
    tmp_path: Path,
    scoring_on: scoring.TimelineScoring,
    measured: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    objects = setup(clean_db, tmp_path)

    def half_done(session: Session, scorer: Any, accession_no: str, **_: Any) -> None:
        session.add(
            TimelineScore(
                accession_no=accession_no,
                cik=APPLE,
                model_sha256="x",
                token="8-K 5.02",
                surprise=1.0,
                expected_per_year=1.0,
                compared_with=0,
                reason="half done",
            )
        )
        session.flush()
        raise RuntimeError("the model broke")

    import filings_timeline.score

    monkeypatch.setattr(filings_timeline.score, "save_score", half_done)
    handler(clean_db, mongo_db, objects, scoring_on)(discovered())
    assert outcome(session_factory(clean_db)) == (
        FilingStatus.PARSED,
        [Topic.FILINGS_PARSED],
        [],
    )
    assert measured.total("filings.timeline.scores", {"filings.outcome": "failed"}) == 1


def test_scoring_is_off_without_a_model() -> None:
    assert scoring.TimelineScoring.from_settings(scoring.TimelineSettings()) is None


def test_the_last_days_score_compares_with_the_days_before(
    clean_db: Engine, tmp_path: Path, scoring_on: scoring.TimelineScoring
) -> None:
    # Too little history to compare with: a score, without a percentile.
    setup(clean_db, tmp_path, history=5)
    with session_factory(clean_db).begin() as session:
        scoring_on.score(session, ACCESSION, APPLE)
    with session_factory(clean_db)() as session:
        row = session.scalars(sa.select(TimelineScore)).one()
    # The first event has none before it to be read after.
    assert (row.compared_with, row.percentile) == (4, None)
    assert "more unusual" not in row.reason


def test_the_backfill_scores_parsed_filings_without_a_score(
    clean_db: Engine, tmp_path: Path, scoring_on: scoring.TimelineScoring
) -> None:
    setup(clean_db, tmp_path)
    sessions = session_factory(clean_db)
    since = FILED.date() - timedelta(days=30)
    # Not parsed yet: left alone.
    assert scoring.score_parsed(sessions, scoring_on, since=since) == {}
    with sessions.begin() as session:
        session.get_one(Filing, ACCESSION).status = FilingStatus.READY
    assert scoring.score_parsed(sessions, scoring_on, since=since) == {"scored": 1}
    assert scoring.score_parsed(sessions, scoring_on, since=since) == {}  # scored already
    assert scoring.score_parsed(sessions, scoring_on, since=since, rescore=True) == {"scored": 1}
    later = FILED.date() + timedelta(days=1)
    assert scoring.score_parsed(sessions, scoring_on, since=later, rescore=True) == {}
    assert scoring.score_parsed(
        sessions, scoring_on, since=later, rescore=True, accession_nos=[ACCESSION]
    ) == {"scored": 1}


def test_the_backfill_command_needs_a_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TIMELINE_MODEL_DIR", raising=False)
    assert scoring.main(["--days", "1"]) == 2
