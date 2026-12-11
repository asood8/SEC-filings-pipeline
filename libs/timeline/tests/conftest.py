"""Raw SEC files for the tests, made from real data sliced small in tests/fixtures/timeline/:

- `insiders/<quarter>/`: the insider data sets' tables for American Tower's (CIK 1053507) Forms
  3, 4 and 5 of 2006 Q1 and 2026 Q3, plus one Form 4 of another issuer (GlobalFoundries).
- `submissions/`: American Tower's filing list from SEC's bulk archive, kept to July-September
  2026 (the recent page) and December 2005-March 2006 (its older page).

Each test zips them as SEC ships them.
"""

import zipfile
from collections.abc import Callable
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
