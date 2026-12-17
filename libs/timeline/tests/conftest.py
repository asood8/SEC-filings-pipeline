"""Raw SEC files for the tests, made from real data sliced small in tests/fixtures/timeline/:

- `insiders/<quarter>/`: the insider data sets' tables for American Tower's (CIK 1053507) Forms
  3, 4 and 5 of 2006 Q1 and 2026 Q3, plus one Form 4 of another issuer (GlobalFoundries).
- `submissions/`: American Tower's filing list from SEC's bulk archive, kept to July-September
  2026 (the recent page) and December 2005-March 2006 (its older page).

Each test zips them as SEC ships them.
"""

import json
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest

from filings_timeline.sources import RawFiles

FIXTURES = Path(__file__).parents[3] / "tests" / "fixtures" / "timeline"


def zip_dir(source: Path, target: Path) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(source.iterdir()):
            archive.write(path, path.name)
    return target


@pytest.fixture
def raw(tmp_path: Path) -> RawFiles:
    files = RawFiles(tmp_path / "raw")
    for quarter in sorted((FIXTURES / "insiders").iterdir()):
        zip_dir(quarter, files.quarter(quarter.name))
    zip_dir(FIXTURES / "submissions", files.submissions)
    return files


def simulate_poisson(
    rng: np.random.Generator,
    *,
    companies: int,
    rates: list[float],
    days: float,
    factor: Callable[[np.ndarray], np.ndarray] | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Each company files each type k as a Poisson process at rates[k] per day (times
    `factor(t)` if given, which must be at most 3): company, day and type arrays, in order."""
    rows = []
    for company in range(companies):
        for k, rate in enumerate(rates):
            top = rate * (3.0 if factor else 1.0)
            at = np.sort(rng.uniform(0, days, rng.poisson(top * days)))
            if factor:
                at = at[rng.uniform(0, 3.0, len(at)) < factor(at)]
            rows.append(np.column_stack([np.full(len(at), company), at, np.full(len(at), k)]))
    table = np.concatenate(rows)
    table = table[np.lexsort((table[:, 2], table[:, 1], table[:, 0]))]
    return table[:, 0].astype(np.intp), table[:, 1], table[:, 2].astype(np.intp)


@pytest.fixture
def poisson() -> Callable[..., tuple[np.ndarray, np.ndarray, np.ndarray]]:
    return simulate_poisson


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    """A data directory with a small simulated dataset in `dataset/`, as the build writes it:
    40 companies' Poisson filings from 2006 to October 2026, with roles on the Form 4s."""
    return make_data_dir(tmp_path)


def make_data_dir(tmp_path: Path) -> Path:
    path = tmp_path / "dataset"
    tokens = ["10-K", "10-Q", "8-K 2.02", "8-K 1.01", "4 sell", "4 buy"]
    end = (datetime(2026, 10, 1, tzinfo=UTC) - datetime(2006, 1, 1, tzinfo=UTC)).days
    company, days, token = simulate_poisson(
        np.random.default_rng(9),
        companies=40,
        rates=[0.003, 0.008, 0.011, 0.004, 0.02, 0.005],
        days=float(end),
    )
    start = datetime(2006, 1, 1, tzinfo=UTC).timestamp()
    path.mkdir(parents=True)
    np.savez_compressed(
        path / "events.npz",
        company=company.astype(np.int32),
        time=(start + days * 86_400).astype(np.int64),
        token=token.astype(np.int16),
        role=np.where(token >= 4, 3, 0).astype(np.int8),
        accession=np.arange(len(days)),
    )
    meta = {
        "tokens": tokens,
        "marks": {"role": ["UNKNOWN", "CEO", "CFO", "OFFICER", "DIRECTOR"]},
        "splits": {
            "start": "2006-01-01T00:00:00+00:00",
            "end": "2026-10-01T00:00:00+00:00",
            "validation_start": "2022-01-01T00:00:00+00:00",
            "test_start": "2024-01-01T00:00:00+00:00",
        },
    }
    (path / "meta.json").write_text(json.dumps(meta))
    return tmp_path
