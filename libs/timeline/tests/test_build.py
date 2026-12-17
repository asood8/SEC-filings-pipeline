import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from filings_timeline import marks as m
from filings_timeline.build import build, data_end, insider_table
from filings_timeline.events import MARK_COLUMNS
from filings_timeline.sources import RawFiles
from filings_timeline.vocab import START, TOKENS

AMERICAN_TOWER = 1053507


@pytest.fixture
def dataset(raw: RawFiles, tmp_path: Path) -> Path:
    # The fixtures keep one 10-K and one 10-Q of American Tower's: enough for a test.
    build(raw, tmp_path / "dataset", min_periodic=1, log=lambda _: None)
    return tmp_path / "dataset"


def _events(dataset: Path) -> list[dict[str, Any]]:
    with np.load(dataset / "events.npz") as saved:
        columns = {name: saved[name] for name in saved.files}
    return [
        {
            "time": datetime.fromtimestamp(int(columns["time"][i]), UTC),
            "token": TOKENS[columns["token"][i]],
            "accession": int(columns["accession"][i]),
            **{column: int(columns[column][i]) for column in MARK_COLUMNS},
        }
        for i in range(len(columns["time"]))
    ]


def test_the_company_is_its_issuers_with_a_filing_list(dataset: Path) -> None:
    companies = json.loads((dataset / "companies.json").read_text())
    assert [(c["cik"], c["tickers"], c["events"]) for c in companies] == [
        (AMERICAN_TOWER, ["AMT"], 33)
    ]
    meta = json.loads((dataset / "meta.json").read_text())
    # GlobalFoundries' Form 4 is in the insider data, but its filing list isn't in the archive.
    assert meta["counts"]["left_out"] == {"no filing list in the submissions archive": 1}


def test_events_are_in_time_order_from_2006(dataset: Path) -> None:
    events = _events(dataset)
    keys = [(e["time"], TOKENS.index(e["token"])) for e in events]
    assert keys == sorted(keys)
    assert events[0]["time"] >= START  # the older page reaches back to December 2005


def test_an_8k_gives_an_event_per_item_at_its_acceptance_time(dataset: Path) -> None:
    credit_agreement = [e for e in _events(dataset) if e["accession"] == 119312526390605]
    assert [e["token"] for e in credit_agreement] == ["8-K 1.01", "8-K 2.03"]
    assert credit_agreement[0]["time"] == datetime(2026, 9, 14, 20, 16, 17, tzinfo=UTC)


def test_insider_events_come_with_their_marks_and_acceptance_time(dataset: Path) -> None:
    purchase = next(e for e in _events(dataset) if e["accession"] == 105350726000139)
    assert purchase["token"] == "4 buy"
    assert purchase["time"] == datetime(2026, 8, 25, 20, 23, 18, tzinfo=UTC)
    assert (purchase["role"], purchase["plan"]) == (m.Role.DIRECTOR, m.Plan.NO_PLAN)


def test_a_directors_appointment_is_followed_by_their_form_3(dataset: Path) -> None:
    tokens = [e["token"] for e in _events(dataset) if e["time"].month == 9]
    assert tokens[-3:] == ["8-K 5.02", "8-K 8.01", "3"]


def test_the_company_s_own_filings_have_no_marks(dataset: Path) -> None:
    own = [e for e in _events(dataset) if e["token"].split()[0] not in {"3", "4", "5", "4/A"}]
    assert own
    assert all(e[column] == 0 for e in own for column in MARK_COLUMNS)


def test_forms_left_out_are_counted(dataset: Path) -> None:
    meta = json.loads((dataset / "meta.json").read_text())
    assert meta["counts"]["forms_left_out"] == {
        "SC 13G/A": 3,
        "144": 2,
        "424B2": 1,
        "FWP": 1,
        "424B5": 1,
    }
    assert meta["tokens"] == list(TOKENS)
    assert meta["marks"]["plan"] == ["NOT_STATED", "PLAN", "NO_PLAN"]


def test_a_company_with_too_few_reports_is_left_out(raw: RawFiles, tmp_path: Path) -> None:
    summary = build(raw, tmp_path / "dataset", min_periodic=3, log=lambda _: None)
    assert summary.companies == 0
    assert summary.left_out["fewer than 3 annual or quarterly reports since 2006"] == 1


def test_an_insider_filing_missing_from_the_list_is_timed_by_its_date(
    raw: RawFiles, tmp_path: Path
) -> None:
    """Rebuilt with American Tower's recent page empty: its 2026 insider filings are still
    there, at 21:00 UTC on their filing dates."""
    archive = tmp_path / "trimmed"
    archive.mkdir()
    for path in (Path(__file__).parents[3] / "tests/fixtures/timeline/submissions").iterdir():
        data = json.loads(path.read_text())
        if "filings" in data:
            data["filings"]["recent"] = {k: [] for k in data["filings"]["recent"]}
        (archive / path.name).write_text(json.dumps(data))
    import zipfile

    raw.submissions.unlink()
    with zipfile.ZipFile(raw.submissions, "w") as z:
        for path in archive.iterdir():
            z.write(path, path.name)
    summary = build(raw, tmp_path / "dataset", min_periodic=1, log=lambda _: None)
    purchase = next(e for e in _events(tmp_path / "dataset") if e["accession"] == 105350726000139)
    assert purchase["time"] == datetime(2026, 8, 25, 21, 0, tzinfo=UTC)
    reason = "insider filings timed by filing date (not in the filing list)"
    assert summary.left_out[reason] == 4


def test_quarters_are_cached_and_the_cache_reused(raw: RawFiles) -> None:
    logged: list[str] = []
    first = insider_table(raw, log=logged.append)
    assert len(logged) == 2  # each quarter read from its zip
    assert all(p.with_suffix(".npz").exists() for p in raw.quarters())
    logged.clear()
    again = insider_table(raw, log=logged.append)
    assert logged == []
    assert np.array_equal(first, again)


def test_a_cache_from_other_code_is_read_again(raw: RawFiles) -> None:
    """Token ids are positions in the vocabulary: a cache written before a token was added
    would give every Form 4 the wrong type."""
    first = insider_table(raw, log=lambda _: None)
    cache = raw.quarter("2026q3").with_suffix(".npz")
    with np.load(cache) as saved:
        stale = saved["filings"].copy()
    stale["token"] += 1
    np.savez_compressed(cache, filings=stale, key=np.array("an older vocabulary"))
    logged: list[str] = []
    assert np.array_equal(insider_table(raw, log=logged.append), first)
    assert logged == ["2026q3_form345.zip: 5 insider filings"]


@pytest.mark.parametrize(
    ("quarter", "end"),
    [("2026q3", datetime(2026, 10, 1, tzinfo=UTC)), ("2026q4", datetime(2027, 1, 1, tzinfo=UTC))],
)
def test_the_dataset_ends_where_the_newest_insider_data_ends(
    tmp_path: Path, quarter: str, end: datetime
) -> None:
    raw = RawFiles(tmp_path)
    raw.insiders.mkdir()
    for name in ("2006q1", quarter):
        raw.quarter(name).write_bytes(b"")
    assert data_end(raw) == end


def test_filings_after_the_newest_insider_data_are_left_out(raw: RawFiles, tmp_path: Path) -> None:
    """Without the 2026 Q3 insider data, the dataset stops at the end of 2006 Q1: American
    Tower's 2026 filings would sit beside a gap where their Form 4s should be."""
    raw.quarter("2026q3").unlink()
    summary = build(raw, tmp_path / "dataset", min_periodic=1, log=lambda _: None)
    events = _events(tmp_path / "dataset")
    assert max(e["time"] for e in events) < datetime(2006, 4, 1, tzinfo=UTC)
    # The items of four 8-Ks of July-September 2026, and the 10-Q.
    assert summary.left_out["events from 2006-04-01, after the newest insider data"] == 7
    meta = json.loads((tmp_path / "dataset" / "meta.json").read_text())
    assert meta["splits"]["end"] == "2006-04-01T00:00:00+00:00"
