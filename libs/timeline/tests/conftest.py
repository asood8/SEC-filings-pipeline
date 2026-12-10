"""Raw SEC files for the tests, made from real data sliced small in tests/fixtures/timeline/:

- `insiders/<quarter>/`: the insider data sets' tables for American Tower's (CIK 1053507) Forms
  3, 4 and 5 of 2006 Q1 and 2026 Q3, plus one Form 4 of another issuer (GlobalFoundries).
- `submissions/`: American Tower's filing list from SEC's bulk archive, kept to July-September
  2026 (the recent page) and December 2005-March 2006 (its older page).

Each test zips them as SEC ships them.
"""

import zipfile
from pathlib import Path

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
