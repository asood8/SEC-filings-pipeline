"""The nightly forecasts (filings_timeline.nightly, filings_parser.forecasts): one row a company a
day, calibrated, repeatable, pruned, and never for a model the calibration wasn't fitted for."""

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from filings_common.db import (
    Company,
    CompanyEvent,
    EventSource,
    TimelineForecast,
    session_factory,
)
from filings_common.forecasts import EARLIER_DAYS, LOOK_BACK_DAYS
from filings_parser import forecasts
from filings_timeline.forecast_check import calibrated
from filings_timeline.inference import model_sha256
from filings_timeline.nightly import KEEP_DAYS, Calibration, Nightly, prune, run

from .test_scoring import random_model

pytestmark = pytest.mark.integration

APPLE, MICROSOFT, ELSEWHERE = 320193, 789019, 1018724
NOW = datetime(2026, 12, 19, 4, 10, tzinfo=UTC)
SHIFT = {"NT 10-K": 0.5, "8-K 4.02": -0.2}


@pytest.fixture
def model_dir(tmp_path: Path) -> Path:
    path = random_model(tmp_path / "model")
    # At most 0.05 events a day, so the simulated futures stay short.
    config = json.loads((path / "config.json").read_text())
    (path / "config.json").write_text(json.dumps(config | {"max_log_rate": -3.0}))
    return path


def write_calibration(path: Path, model: str) -> Path:
    data = {
        "model_sha256": model,
        "method_version": 1,
        "horizon_days": 90.0,
        "samples": 8,
        "shift": SHIFT,
        "passed": ["NT 10-K"],
    }
    path.write_text(json.dumps(data))
    return path


@pytest.fixture
def calibration(tmp_path: Path, model_dir: Path) -> Calibration:
    return Calibration.load(write_calibration(tmp_path / "forecast.json", model_sha256(model_dir)))


@pytest.fixture
def sessions(clean_db: Engine) -> sessionmaker[Session]:
    sessions = session_factory(clean_db)
    rng = np.random.default_rng(0)
    tokens = ["10-K", "10-Q", "10-Q", "8-K 2.02", "8-K 5.02", "4 sell", "4 award"]
    with sessions.begin() as session:
        session.add_all(
            [
                Company(cik=APPLE, ticker="AAPL", name="Apple Inc.", on_watchlist=True),
                Company(cik=MICROSOFT, ticker="MSFT", name="Microsoft", on_watchlist=True),
                Company(cik=ELSEWHERE, ticker="AMZN", name="Amazon", on_watchlist=False),
            ]
        )
        session.flush()
        start = NOW - timedelta(days=3 * 365)
        for i, offset in enumerate(sorted(rng.uniform(0, 3 * 365 + 30, 80))):
            for cik in (APPLE, ELSEWHERE):
                session.add(
                    CompanyEvent(
                        cik=cik,
                        accession_no=f"0000{cik}-{i:05d}",
                        token=tokens[i % len(tokens)],
                        at=start + timedelta(days=float(offset)),  # some after NOW: ignored
                        source=EventSource.FILING_LIST,
                    )
                )
    return sessions


def forecasts_saved(sessions: sessionmaker[Session]) -> list[TimelineForecast]:
    """Newest first."""
    with sessions() as session:
        order = (TimelineForecast.cik, TimelineForecast.made_on.desc())
        return list(session.scalars(sa.select(TimelineForecast).order_by(*order)))


def test_each_watchlist_company_gets_a_calibrated_forecast(
    sessions: sessionmaker[Session], model_dir: Path, calibration: Calibration
) -> None:
    nightly = Nightly(model_dir, calibration)
    assert run(sessions, nightly, NOW) == {"forecast": 1, "no history": 1}
    saved, _month_before = forecasts_saved(sessions)
    assert (saved.cik, saved.made_on, saved.made_at) == (APPLE, NOW.date(), NOW)
    assert saved.model_sha256 == model_sha256(model_dir)
    assert set(saved.probabilities) == set(saved.raw) == set(SHIFT)
    for name, shift in SHIFT.items():
        raw = np.array([saved.raw[name]])
        assert saved.probabilities[name] == pytest.approx(calibrated(raw, np.array([shift]))[0])
        assert 0 < saved.raw[name] < 1
        assert saved.errors is not None
        assert 0 < saved.errors[name] < saved.probabilities[name]

    # A rerun the same day replaces the day's forecast, drawn the same way (an hour later, so
    # the numbers move by no more than that hour's).
    first = dict(saved.probabilities)
    assert run(sessions, nightly, NOW + timedelta(hours=1)) == {"forecast": 1, "no history": 1}
    again, _month_before = forecasts_saved(sessions)
    assert again.probabilities == pytest.approx(first, abs=1e-3)
    assert again.made_at == NOW + timedelta(hours=1)


def test_events_after_the_forecast_are_not_read(
    sessions: sessionmaker[Session], model_dir: Path, calibration: Calibration
) -> None:
    nightly = Nightly(model_dir, calibration)
    run(sessions, nightly, NOW, ciks=[APPLE])
    before, _ = forecasts_saved(sessions)
    with sessions.begin() as session:  # a filing tomorrow changes nothing today
        session.add(
            CompanyEvent(
                cik=APPLE,
                accession_no="0000320193-26-999999",
                token="8-K 1.01",
                at=NOW + timedelta(days=1),
                source=EventSource.FILING_LIST,
            )
        )
    run(sessions, nightly, NOW, ciks=[APPLE])
    after, _ = forecasts_saved(sessions)
    assert after.raw == before.raw


def test_a_company_without_one_gets_the_forecast_of_a_month_before(
    sessions: sessionmaker[Session], model_dir: Path, calibration: Calibration
) -> None:
    nightly = Nightly(model_dir, calibration)
    then = NOW - timedelta(days=LOOK_BACK_DAYS)
    # What the job would have saved had it run that day.
    with sessions() as session:
        made_then = nightly.forecast(session, APPLE, then)
        assert made_then is not None
        expected = dict(made_then.raw)
        session.rollback()

    assert run(sessions, nightly, NOW, ciks=[APPLE]) == {"forecast": 1}
    today, month_before = forecasts_saved(sessions)
    assert (month_before.made_on, month_before.made_at) == (then.date(), NOW)
    assert month_before.raw == expected
    assert month_before.raw != today.raw

    # The next nights compare with it, until it is too old: then another is made.
    nearest, farthest = EARLIER_DAYS
    for days in range(1, farthest - LOOK_BACK_DAYS + 2):
        run(sessions, nightly, NOW + timedelta(days=days), ciks=[APPLE])
        dates = [f.made_on for f in forecasts_saved(sessions) if f.made_on < NOW.date()]
        if days <= farthest - LOOK_BACK_DAYS:
            assert dates == [then.date()]
    assert dates == [(NOW + timedelta(days=days - LOOK_BACK_DAYS)).date(), then.date()]
    assert nearest <= LOOK_BACK_DAYS <= farthest


@pytest.mark.parametrize("model", ["another", "this one"])  # this one, from before errors
def test_a_month_before_it_cant_compare_with_is_made_again(
    sessions: sessionmaker[Session], model_dir: Path, calibration: Calibration, model: str
) -> None:
    nightly = Nightly(model_dir, calibration)
    then = NOW - timedelta(days=LOOK_BACK_DAYS)
    with sessions.begin() as session:
        session.add(
            TimelineForecast(
                cik=APPLE,
                made_on=then.date(),
                made_at=then,
                model_sha256=nightly.model_sha256 if model == "this one" else model,
                method_version=1,
                probabilities={},
                raw={},
                errors={} if model == "another" else None,
            )
        )
    run(sessions, nightly, NOW, ciks=[APPLE])
    _, month_before = forecasts_saved(sessions)
    assert month_before.model_sha256 == nightly.model_sha256
    assert month_before.errors


def test_pruning_keeps_what_the_next_nights_compare_with(
    sessions: sessionmaker[Session], model_dir: Path, calibration: Calibration
) -> None:
    nightly = Nightly(model_dir, calibration)
    run(sessions, nightly, NOW, ciks=[APPLE])
    for days in range(EARLIER_DAYS[1] - LOOK_BACK_DAYS + 1):
        today = NOW.date() + timedelta(days=days)
        with sessions.begin() as session:
            prune(session, today)
            assert nightly.has_earlier(session, APPLE, today)


def test_a_company_new_a_month_ago_has_nothing_to_compare_with(
    sessions: sessionmaker[Session], model_dir: Path, calibration: Calibration
) -> None:
    with sessions.begin() as session:
        session.add(
            CompanyEvent(
                cik=MICROSOFT,
                accession_no="0000789019-26-000001",
                token="10-Q",
                at=NOW - timedelta(days=3),
                source=EventSource.FILING_LIST,
            )
        )
    assert run(sessions, Nightly(model_dir, calibration), NOW, ciks=[MICROSOFT]) == {"forecast": 1}
    assert [f.made_on for f in forecasts_saved(sessions)] == [NOW.date()]


def test_a_calibration_for_another_model_is_refused(model_dir: Path, tmp_path: Path) -> None:
    other = Calibration.load(write_calibration(tmp_path / "other.json", "0" * 64))
    with pytest.raises(ValueError, match="calibration was fitted for the model 000000000000"):
        Nightly(model_dir, other)


def test_old_forecasts_go_except_each_quarters_first(
    sessions: sessionmaker[Session],
) -> None:
    today = date(2026, 12, 19)
    days = [
        today,
        today - timedelta(days=KEEP_DAYS),  # kept: KEEP_DAYS days ago
        today - timedelta(days=KEEP_DAYS + 1),
        date(2026, 10, 1),  # a quarter's first: kept
        date(2026, 10, 2),
        date(2026, 7, 1),
        date(2026, 6, 1),  # a month's first, not a quarter's
    ]
    with sessions.begin() as session:
        for made_on in days:
            session.add(
                TimelineForecast(
                    cik=APPLE,
                    made_on=made_on,
                    made_at=datetime(made_on.year, made_on.month, made_on.day, tzinfo=UTC),
                    model_sha256="m",
                    method_version=1,
                    probabilities={},
                    raw={},
                )
            )
    with sessions.begin() as session:
        assert prune(session, today) == 3
    assert sorted(f.made_on for f in forecasts_saved(sessions)) == sorted(
        [today, today - timedelta(days=KEEP_DAYS), date(2026, 10, 1), date(2026, 7, 1)]
    )


def test_a_company_that_fails_doesnt_stop_the_others(
    sessions: sessionmaker[Session], model_dir: Path, calibration: Calibration
) -> None:
    nightly = Nightly(model_dir, calibration)
    with sessions.begin() as session:  # an event type the model doesn't know
        session.add(
            CompanyEvent(
                cik=MICROSOFT,
                accession_no="0000789019-26-000001",
                token="X-17A-5",
                at=NOW - timedelta(days=3),
                source=EventSource.FILING_LIST,
            )
        )
    assert run(sessions, nightly, NOW) == {"forecast": 1, "failed": 1}


def test_the_command_needs_a_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TIMELINE_MODEL_DIR", raising=False)
    assert forecasts.main([]) == 2


def test_the_command_forecasts_the_watchlist(
    sessions: sessionmaker[Session],
    clean_db: Engine,
    model_dir: Path,
    calibration: Calibration,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TIMELINE_MODEL_DIR", str(model_dir))
    monkeypatch.setenv("DATABASE_URL", clean_db.url.render_as_string(hide_password=False))
    monkeypatch.setattr(Calibration, "load", classmethod(lambda cls, path=None: calibration))
    assert forecasts.main([]) == 0
    assert {f.cik for f in forecasts_saved(sessions)} == {APPLE}
