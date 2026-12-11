import json
from pathlib import Path

import numpy as np
import pytest

from filings_timeline.build import build
from filings_timeline.marks import Plan
from filings_timeline.sources import RawFiles
from filings_timeline.timeline import Timeline


@pytest.fixture
def loaded(raw: RawFiles, tmp_path: Path) -> Timeline:
    build(raw, tmp_path / "dataset", min_periodic=1, log=lambda _: None)
    return Timeline.load(tmp_path / "dataset")


def test_the_dataset_loads_with_days_since_2006(loaded: Timeline, tmp_path: Path) -> None:
    meta = json.loads((tmp_path / "dataset" / "meta.json").read_text())
    assert loaded.companies == 1
    assert len(loaded.days) == meta["counts"]["events"] == 33
    assert loaded.days[0] == pytest.approx(24 + 22.5 / 24 - 0.0059, abs=0.01)  # 2006-01-25 22:28Z
    assert np.all(np.diff(loaded.days) >= 0)
    assert loaded.end == pytest.approx(7578.0)  # 2026-10-01
    assert loaded.tokens[loaded.token[0]] == "5"


def test_models_see_a_10b5_1_plan_or_not(loaded: Timeline, tmp_path: Path) -> None:
    with np.load(tmp_path / "dataset" / "events.npz") as saved:
        stored = saved["plan"]
    assert {Plan.NOT_STATED, Plan.PLAN, Plan.NO_PLAN} <= set(stored.tolist())
    assert np.array_equal(loaded.marks["plan"], stored == Plan.PLAN)


def test_windows_and_the_companies_scored_on_them() -> None:
    timeline = Timeline.from_arrays(
        company=np.array([0, 0, 1, 2, 2]),
        days=np.array([100.0, 900.0, 950.0, 300.0, 1200.0]),
        token=np.zeros(5),
        tokens=("X",),
        end=1500.0,
        validation_start=1000.0,
        test_start=1300.0,
    )
    windows = timeline.windows()
    assert [(w.start, w.end) for w in windows.values()] == [
        (0.0, 1000.0),
        (1000.0, 1300.0),
        (1300.0, 1500.0),
    ]
    # Active: an event in the year before the window starts. Company 2's last event before
    # the validation years was 700 days earlier, so it isn't scored there; company 0's last
    # event was 400 days before the test years, so it isn't scored on them.
    assert timeline.active(windows["validation"]).tolist() == [0, 1]
    assert timeline.active(windows["test"]).tolist() == [1, 2]


def test_events_out_of_company_order_are_refused() -> None:
    with pytest.raises(ValueError, match="grouped by company"):
        Timeline.from_arrays(
            company=np.array([1, 0]),
            days=np.array([1.0, 2.0]),
            token=np.zeros(2),
            tokens=("X",),
            end=10.0,
            validation_start=5.0,
            test_start=8.0,
        )
