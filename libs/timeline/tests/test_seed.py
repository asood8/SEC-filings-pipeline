"""The one-time seed of `company_events` from the built dataset and the submissions archive
(ADR-0024, phase 3)."""

import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from filings_common.db import Company, CompanyEvent, EventSource, session_factory
from filings_timeline import seed
from filings_timeline.events import MARK_COLUMNS
from filings_timeline.vocab import TOKEN_IDS, TOKENS

APPLE, MICROSOFT, NOT_WATCHED = 320193, 789019, 1018724
END = datetime(2026, 10, 1, tzinfo=UTC)


def _at(text: str) -> int:
    return int(datetime.fromisoformat(text).timestamp())


def write_dataset(directory: Path) -> None:
    directory.mkdir()
    companies = [{"cik": APPLE}, {"cik": MICROSOFT}, {"cik": NOT_WATCHED}]
    (directory / "companies.json").write_text(json.dumps(companies))
    meta = {
        "tokens": list(TOKENS),
        "marks": {name: [] for name in MARK_COLUMNS},
        "splits": {"end": END.isoformat()},
    }
    (directory / "meta.json").write_text(json.dumps(meta))
    # company, time, token, accession, trade (the other marks 0)
    rows = [
        (0, _at("2026-07-30T20:30:00+00:00"), "8-K 2.02", 32019326000071, 0),
        (0, _at("2026-07-30T20:30:00+00:00"), "8-K 7.01", 32019326000071, 0),
        (0, _at("2026-08-08T21:00:00+00:00"), "4 sell", 112812826000001, 2),  # not in the list
        (0, _at("2026-08-20T22:00:00+00:00"), "4 buy", 112812826000002, 1),  # parsed already
        (1, _at("2026-07-29T20:05:00+00:00"), "10-Q", 95017026000001, 0),
        (2, _at("2026-07-01T12:00:00+00:00"), "10-Q", 101872426000001, 0),
    ]
    columns: dict[str, Any] = {
        "company": np.array([r[0] for r in rows], dtype=np.int32),
        "time": np.array([r[1] for r in rows], dtype=np.int64),
        "token": np.array([TOKEN_IDS[r[2]] for r in rows], dtype=np.int16),
        "accession": np.array([r[3] for r in rows], dtype=np.int64),
    }
    for name in MARK_COLUMNS:
        values = [r[4] if name == "trade" else 0 for r in rows]
        columns[name] = np.array(values, dtype=np.int8)
    np.savez_compressed(directory / "events.npz", allow_pickle=False, **columns)


def write_submissions(path: Path) -> None:
    filings = [
        # accession, form, filed, accepted, items
        ("0000320193-26-000071", "8-K", "2026-07-30", "2026-07-30T20:30:00.000Z", "2.02,7.01,9.01"),
        ("0001128128-26-000002", "4", "2026-08-20", "2026-08-20T22:00:00.000Z", ""),
        ("0000320193-26-000090", "10-K", "2026-10-31", "2026-10-31T20:01:02.000Z", ""),
        ("0000320193-26-000091", "4", "2026-11-02", "2026-11-02T21:30:00.000Z", ""),
        ("0000320193-26-000092", "8-K", "2026-11-03", "", "5.02"),  # no acceptance time
        ("0000320193-26-000093", "424B2", "2026-11-04", "2026-11-04T12:00:00.000Z", ""),
    ]
    recent = {
        "accessionNumber": [f[0] for f in filings],
        "form": [f[1] for f in filings],
        "filingDate": [f[2] for f in filings],
        "acceptanceDateTime": [f[3] for f in filings],
        "items": [f[4] for f in filings],
    }
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            f"CIK{APPLE:010d}.json", json.dumps({"filings": {"recent": recent, "files": []}})
        )


@pytest.fixture
def downloads(tmp_path: Path) -> tuple[Path, Path]:
    write_dataset(tmp_path / "dataset")
    write_submissions(tmp_path / "submissions.zip")
    return tmp_path / "dataset", tmp_path / "submissions.zip"


@pytest.mark.integration
def test_seed_writes_the_watchlists_history_once(
    clean_db: Engine, downloads: tuple[Path, Path]
) -> None:
    sessions = session_factory(clean_db)
    with sessions.begin() as session:
        session.add_all(
            [
                Company(cik=APPLE, ticker="AAPL", name="Apple Inc.", on_watchlist=True),
                Company(cik=MICROSOFT, ticker="MSFT", name="Microsoft", on_watchlist=True),
                Company(cik=NOT_WATCHED, ticker="X", name="Not watched"),
            ]
        )
        session.flush()
        # The parser recorded this Form 4 (as another trade than the dataset has).
        session.add(
            CompanyEvent(
                cik=APPLE,
                accession_no="0001128128-26-000002",
                token="4 sell",
                at=datetime(2026, 8, 20, 22, tzinfo=UTC),
                source=EventSource.FORM4,
            )
        )
    first = seed.seed(sessions, *downloads, log=lambda _: None)
    second = seed.seed(sessions, *downloads, log=lambda _: None)

    assert (first.companies, first.not_in_dataset, first.written) == (2, 0, 6)
    assert second.written == 0
    with sessions() as session:
        rows = session.execute(
            sa.select(
                CompanyEvent.cik,
                CompanyEvent.accession_no,
                CompanyEvent.token,
                CompanyEvent.at,
                CompanyEvent.timed_by_date,
                CompanyEvent.source,
                CompanyEvent.trade,
            ).order_by(CompanyEvent.cik, CompanyEvent.at, CompanyEvent.token)
        ).all()
    utc = UTC
    assert [tuple(r) for r in rows] == [
        (APPLE, "0000320193-26-000071", "8-K 2.02", datetime(2026, 7, 30, 20, 30, tzinfo=utc),
         False, EventSource.DATASET, 0),
        (APPLE, "0000320193-26-000071", "8-K 7.01", datetime(2026, 7, 30, 20, 30, tzinfo=utc),
         False, EventSource.DATASET, 0),
        # Not in the company's list: the dataset timed it by its filing date.
        (APPLE, "0001128128-26-000001", "4 sell", datetime(2026, 8, 8, 21, tzinfo=utc),
         True, EventSource.DATASET, 2),
        # The parser's row stays the only one of its filing.
        (APPLE, "0001128128-26-000002", "4 sell", datetime(2026, 8, 20, 22, tzinfo=utc),
         False, EventSource.FORM4, 0),
        # After the dataset's end: the filing list, without Forms 4 (the parser's) and the
        # forms the timeline leaves out.
        (APPLE, "0000320193-26-000090", "10-K", datetime(2026, 10, 31, 20, 1, 2, tzinfo=utc),
         False, EventSource.FILING_LIST, 0),
        (APPLE, "0000320193-26-000092", "8-K 5.02", datetime(2026, 11, 3, 21, tzinfo=utc),
         True, EventSource.FILING_LIST, 0),
        # Not in the archive: the dataset's rows only.
        (MICROSOFT, "0000950170-26-000001", "10-Q", datetime(2026, 7, 29, 20, 5, tzinfo=utc),
         True, EventSource.DATASET, 0),
    ]  # fmt: skip


def test_seed_refuses_a_dataset_built_with_another_vocabulary(
    downloads: tuple[Path, Path],
) -> None:
    dataset, _ = downloads
    meta = json.loads((dataset / "meta.json").read_text())
    meta["tokens"] = meta["tokens"][::-1]
    with pytest.raises(ValueError, match="vocabulary"):
        seed.check_vocabulary(meta)
    meta["tokens"] = list(TOKENS)
    meta["marks"] = {"trade": []}
    with pytest.raises(ValueError, match="marks"):
        seed.check_vocabulary(meta)


def test_accession_numbers_are_written_as_sec_writes_them() -> None:
    assert seed.accession_text(119312526397059) == "0001193125-26-397059"
