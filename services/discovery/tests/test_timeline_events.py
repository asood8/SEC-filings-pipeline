"""Discovery's timeline events (ADR-0024, phase 3): the filings in a company's list, by the
rules the timeline dataset was built with."""

import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from filings_common.db import CompanyEvent, EventSource, session_factory
from filings_discovery.job import record_events
from filings_discovery.submissions import listed_filings
from filings_timeline import build, events
from filings_timeline.vocab import INSIDER_FORMS, TOKENS

FIXTURES = Path(__file__).parents[3] / "tests" / "fixtures" / "timeline" / "submissions"


def _listed_events(submissions: dict[str, Any]) -> set[tuple[int, str]]:
    found = set()
    for filing in listed_filings(submissions):
        at, _ = events.acceptance(filing.accepted, filing.filed_at)
        for token in events.listed_tokens(filing.form_type, filing.items):
            found.add((int(at.timestamp()), token))
    return found


def test_a_real_filing_list_gives_the_datasets_events() -> None:
    submissions = json.loads((FIXTURES / "CIK0001053507.json").read_text())
    page = submissions["filings"]["recent"]
    filings = list(build._page_filings(page))
    summary = build.Summary()
    end = datetime(2027, 1, 1, tzinfo=UTC)
    theirs = {
        (when, TOKENS[token])
        for when, token, _, _ in build.company_events(
            filings, np.zeros(0, dtype=build._INSIDER_DTYPE), summary, end=end
        )
    }
    mine = _listed_events(submissions)
    # The dataset takes Forms 3 and 5 from SEC's insider data sets instead (with details).
    assert {e for e in mine if e[1] not in INSIDER_FORMS} == theirs
    assert theirs  # the list has some, and not only insider forms
    assert any(token == "3" for _, token in mine)


@pytest.mark.integration
def test_events_are_recorded_once_from_the_lookback(
    clean_db: Engine, make_submissions: Any
) -> None:
    submissions = make_submissions(
        ("0000320193-26-000101", "8-K", "2026-11-03", "a.htm"),
        ("0000320193-26-000102", "4", "2026-11-04", "b.xml"),
        ("0000320193-26-000103", "10-Q", "2026-11-05", "c.htm"),
        ("0000320193-26-000104", "424B2", "2026-11-05", "d.htm"),
        ("0000320193-26-000099", "10-K", "2026-08-01", "e.htm"),  # before the lookback
    )
    recent = submissions["filings"]["recent"]
    recent["items"] = ["5.02,9.01", "", "", "", ""]
    recent["acceptanceDateTime"][2] = ""  # timed by its filing date
    sessions = session_factory(clean_db)
    listed = listed_filings(submissions)

    assert record_events(sessions, 320193, listed, since=date(2026, 9, 1)) == 2
    assert record_events(sessions, 320193, listed, since=date(2026, 9, 1)) == 0
    with sessions() as session:
        rows = session.execute(
            sa.select(
                CompanyEvent.accession_no,
                CompanyEvent.token,
                CompanyEvent.at,
                CompanyEvent.timed_by_date,
                CompanyEvent.source,
                CompanyEvent.trade,
            ).order_by(CompanyEvent.accession_no)
        ).all()
    assert [tuple(r) for r in rows] == [
        (
            "0000320193-26-000101",
            "8-K 5.02",
            datetime(2026, 11, 3, 16, 5, 12, tzinfo=UTC),
            False,
            EventSource.FILING_LIST,
            0,
        ),
        (
            "0000320193-26-000103",
            "10-Q",
            datetime(2026, 11, 5, 21, 0, tzinfo=UTC),
            True,
            EventSource.FILING_LIST,
            0,
        ),
    ]
