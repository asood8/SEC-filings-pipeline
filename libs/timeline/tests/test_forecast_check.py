import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from filings_timeline import cli
from filings_timeline import forecast_check as check
from filings_timeline.timeline import Timeline
from filings_timeline.vocab import START

from .conftest import simulate_poisson
from .test_inference import random_model

TOKENS = ["10-K", "10-Q", "8-K 2.02", "NT 10-K", "8-K 4.02", "4 sell"]


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    """30 companies' Poisson filings from 2006 to October 2026, two of the forecast types among
    them, and a companies.json with three industries."""
    path = tmp_path / "dataset"
    path.mkdir(parents=True)
    end = (datetime(2026, 10, 1, tzinfo=UTC) - START).days
    company, days, token = simulate_poisson(
        np.random.default_rng(3),
        companies=30,
        rates=[0.003, 0.008, 0.011, 0.004, 0.002, 0.03],
        days=float(end),
    )
    np.savez_compressed(
        path / "events.npz",
        company=company.astype(np.int32),
        time=(START.timestamp() + days * 86_400).astype(np.int64),
        token=token.astype(np.int16),
        role=np.where(token == 5, 3, 0).astype(np.int8),
        accession=np.arange(len(days)),
    )
    meta = {
        "tokens": TOKENS,
        "marks": {"role": ["UNKNOWN", "CEO", "CFO", "OFFICER", "DIRECTOR"]},
        "splits": {
            "start": "2006-01-01T00:00:00+00:00",
            "end": "2026-10-01T00:00:00+00:00",
            "validation_start": "2022-01-01T00:00:00+00:00",
            "test_start": "2024-01-01T00:00:00+00:00",
        },
    }
    (path / "meta.json").write_text(json.dumps(meta))
    companies = [{"cik": i, "sic": ("2834", "6022", "")[i % 3]} for i in range(30)]
    (path / "companies.json").write_text(json.dumps(companies))
    return tmp_path


@pytest.fixture
def timeline(data_dir: Path) -> Timeline:
    return Timeline.load(data_dir / "dataset")


@pytest.fixture
def model_dir(timeline: Timeline, tmp_path: Path) -> Path:
    # Random weights with rates of at most 0.05 a day, so the simulated futures stay short.
    model = random_model(timeline, max_log_rate=-3.0)
    path = tmp_path / "model"
    path.mkdir()
    (path / "config.json").write_text(json.dumps(model.config.to_json()))
    weights: dict[str, Any] = dict(model.weights)
    np.savez(path / "weights.npz", **weights)
    return path


def day(on: date) -> float:
    return (datetime(on.year, on.month, on.day, tzinfo=UTC) - START).total_seconds() / 86_400


def test_the_quarters_whose_90_days_end_in_the_window(timeline: Timeline) -> None:
    starts = check.quarter_starts(timeline.windows()["validation"])
    assert [(START + timedelta(days=d)).date() for d in starts] == [
        date(y, m, 1) for y in (2022, 2023) for m in (1, 4, 7, 10)
    ]


def test_what_happened_is_counted_in_the_90_days(timeline: Timeline) -> None:
    company = np.array([0, 4, 4])
    cutoff = np.array([day(date(2022, 1, 1)), day(date(2022, 1, 1)), day(date(2023, 7, 1))])
    got = check.observed_after(timeline, company, cutoff)
    for row, (k, at) in enumerate(zip(company, cutoff, strict=True)):
        mine = timeline.company_of() == k
        inside = mine & (timeline.days >= at) & (timeline.days < at + 90)
        assert got[row].tolist() == np.bincount(timeline.token[inside], minlength=6).tolist()


def test_the_shift_corrects_chances_too_low() -> None:
    rng = np.random.default_rng(0)
    p = np.full(40_000, 0.01)
    had = rng.uniform(size=len(p)) < 0.03
    shift = check.fit_shift(p, had)
    assert check.calibrated(p[:1], np.array([shift]))[0] == pytest.approx(had.mean(), rel=0.01)


def test_the_shift_moves_a_chances_error_with_it() -> None:
    p, error, shift = np.array([0.02, 0.4, 0.4]), np.full(3, 1e-5), np.array([1.0, -0.5, 0.0])
    moved = check.calibrated(p + error, shift) - check.calibrated(p, shift)
    assert check.calibrated_error(p, error, shift) == pytest.approx(moved, rel=1e-3)
    assert np.isfinite(check.calibrated_error(np.array([0.0, 1.0]), np.zeros(2), np.ones(2))).all()


def test_auc_counts_ties_as_half() -> None:
    had = np.array([False, False, True, True])
    assert check.auc(np.array([0.1, 0.2, 0.3, 0.4]), had) == 1.0
    assert check.auc(np.array([0.4, 0.3, 0.2, 0.1]), had) == 0.0
    assert check.auc(np.full(4, 0.2), had) == 0.5
    assert check.auc(np.array([0.1, 0.3, 0.3, 0.4]), had) == pytest.approx(0.875)
    assert check.auc(np.full(4, 0.2), np.zeros(4, dtype=bool)) is None


def outcomes(p: np.ndarray, had: np.ndarray) -> check.Outcomes:
    n = len(p)
    probability = np.zeros((n, len(TOKENS)))
    probability[:, TOKENS.index("NT 10-K")] = p
    observed = np.zeros((n, len(TOKENS)), dtype=np.int32)
    observed[:, TOKENS.index("NT 10-K")] = had
    return check.Outcomes(
        np.arange(n), np.zeros(n), probability, observed, np.zeros(n), tuple(TOKENS), "x", 32
    )


def judged(p: np.ndarray, had: np.ndarray, industry: float) -> dict[str, Any]:
    simple = {
        name: np.full((len(p), len(TOKENS)), industry)
        for name in ("all companies", "industry", "own past")
    }
    [row] = check.judge(outcomes(p, had), np.zeros(len(TOKENS)), simple, ["NT 10-K"])
    return row


def test_forecasts_that_rank_and_fit_pass() -> None:
    rng = np.random.default_rng(1)
    p = rng.choice([0.005, 0.05], size=20_000)
    had = rng.uniform(size=len(p)) < p
    row = judged(p, had, industry=float(had.mean()))
    assert row["passed"] is True
    assert row["observed_over_expected"] == pytest.approx(1.0, abs=0.1)


@pytest.mark.parametrize(
    ("change", "failed"),
    [
        ("too few", "enough events"),
        ("too high", "expected close to observed"),
        ("no better", "beats the industry's share"),
    ],
)
def test_the_checks_a_forecast_can_fail(change: str, failed: str) -> None:
    rng = np.random.default_rng(2)
    p = rng.choice([0.005, 0.05], size=20_000)
    had = rng.uniform(size=len(p)) < p
    industry = float(had.mean())
    if change == "too few":
        p, had = p[:300], had[:300]
    elif change == "too high":
        p = np.minimum(p * 3, 0.9)  # three times too high, while the industry's share is right
    else:
        p = np.full(len(p), float(had.mean()))  # the industry's share itself: no better
    row = judged(p, had, industry)
    assert row["checks"][failed] is False
    assert row["passed"] is False


def test_off_like_the_industry_is_close_enough() -> None:
    # A year where every forecast misses the same way: the model's level is no further off than
    # the industry's share, so that check passes.
    rng = np.random.default_rng(3)
    p = rng.choice([0.005, 0.05], size=20_000)
    had = rng.uniform(size=len(p)) < p * 2
    row = judged(p, had, industry=float(p.mean()))
    assert row["checks"]["expected close to observed"] is True


def test_the_test_years_judge_a_calibration_once() -> None:
    log = [{"model_sha256": "m", "calibration_id": "c"}]
    check.refuse_seen([], "m", "c", None)
    with pytest.raises(check.CheckError, match="already"):
        check.refuse_seen(log, "m", "c", "a reason")
    with pytest.raises(check.CheckError, match="--again"):
        check.refuse_seen(log, "m", "d", None)
    check.refuse_seen(log, "m", "d", "the shifts were refitted")


def test_a_calibrations_id_ignores_the_results_added_to_it() -> None:
    fitted = {"model_sha256": "m", "method_version": 1, "shift": {"NT 10-K": 0.2}}
    assert check.calibration_id(fitted) == check.calibration_id(fitted | {"test": [1, 2]})
    assert check.calibration_id(fitted) != check.calibration_id(fitted | {"shift": {}})


def test_the_command_checks_validation_then_the_test_years_once(
    data_dir: Path, model_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def command(*extra: str) -> int:
        return cli.main(
            [
                "--data-dir",
                str(data_dir),
                "forecast-check",
                "--model",
                str(model_dir),
                "--companies",
                "5",
                "--samples",
                "4",
                "--workers",
                "1",
                *extra,
            ]
        )

    assert command("--window", "test") == 2  # no calibration yet
    assert "validation years first" in capsys.readouterr().err
    assert command() == 0
    forecasts = data_dir / "models" / "forecasts"
    calibration = json.loads((forecasts / "calibration.json").read_text())
    assert set(calibration["shift"]) == {"NT 10-K", "8-K 4.02"}
    assert [r["type"] for r in calibration["validation"]] == ["NT 10-K", "8-K 4.02"]
    assert set(calibration["display_base_rates"]["overall"]) == {"NT 10-K", "8-K 4.02"}
    assert set(calibration["display_base_rates"]["industry"]) == {"28", "60"}
    assert "Forecasts on the validation years" in (forecasts / "validation.md").read_text()
    saved = check.Outcomes.load(forecasts / "validation.npz")
    assert len(set(saved.company.tolist())) <= 5

    assert command("--window", "test") == 0
    calibration = json.loads((forecasts / "calibration.json").read_text())
    assert [r["type"] for r in calibration["test"]] == ["NT 10-K", "8-K 4.02"]
    assert isinstance(calibration["passed"], list)
    assert calibration["tested_on"]["since"] >= calibration["fitted_on"]["until"]  # the later years
    [entry] = [
        json.loads(line)
        for line in (data_dir / "models" / "forecast-log.jsonl").read_text().splitlines()
    ]
    assert entry["calibration_id"] == check.calibration_id(calibration)
    capsys.readouterr()
    assert command("--window", "test") == 2
    assert "already" in capsys.readouterr().err
