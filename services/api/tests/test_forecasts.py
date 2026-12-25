"""GET /companies/{ticker}/forecast: the newest nightly forecast made with the calibration in use,
only for the types that passed the check, each beside its base rates and the check's numbers."""

from datetime import UTC, date, datetime
from typing import Any

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.engine import Engine

from filings_common import forecasts
from filings_common.db import Company, TimelineForecast, session_factory

pytestmark = pytest.mark.integration

MODEL = "a" * 64
APPLE, MICROSOFT = 320193, 789019


def calibration(passed: list[str]) -> dict[str, Any]:
    return {
        "model_sha256": MODEL,
        "method_version": 1,
        "horizon_days": 90,
        "samples": 32,
        "shift": {"NT 10-K": 0.1, "8-K 4.02": -0.2, "15-12G": 0.0},
        "passed": passed,
        "tested_on": {"since": "2024-01-01", "until": "2026-07-01"},
        "test": [
            {"type": "NT 10-K", "forecasts": 50_000, "observed": 410, "expected": 398.5},
            {"type": "8-K 4.02", "forecasts": 50_000, "observed": 120, "expected": 131.2},
        ],
        "display_base_rates": {
            "overall": {"NT 10-K": 0.031, "8-K 4.02": 0.004, "15-12G": 0.02},
            "industry": {"35": {"NT 10-K": 0.012, "8-K 4.02": 0.003}},
        },
    }


@pytest.fixture
def forecast_rows(seeded: Engine) -> None:
    sessions = session_factory(seeded)
    with sessions.begin() as session:
        session.execute(sa.update(Company).where(Company.cik == APPLE).values(sic="3571"))

        def row(cik: int, day: date, model: str, nt: float, method: int = 1) -> TimelineForecast:
            return TimelineForecast(
                cik=cik,
                made_on=day,
                made_at=datetime(day.year, day.month, day.day, 8, 12, tzinfo=UTC),
                model_sha256=model,
                method_version=method,
                probabilities={"NT 10-K": nt, "8-K 4.02": 0.0042, "15-12G": 0.5},
                raw={"NT 10-K": nt, "8-K 4.02": 0.004, "15-12G": 0.5},
                errors={"NT 10-K": 0.004, "8-K 4.02": 0.001, "15-12G": 0.1},
            )

        session.add_all(
            [
                row(APPLE, date(2026, 12, 17), MODEL, 0.2),
                row(APPLE, date(2026, 12, 18), MODEL, 0.0371),
                # Newer, but from another model or method: not what the check checked.
                row(APPLE, date(2026, 12, 19), "b" * 64, 0.9),
                row(APPLE, date(2026, 12, 20), MODEL, 0.9, method=2),
                row(MICROSOFT, date(2026, 12, 18), MODEL, 0.5),
            ]
        )
    with sessions.begin() as session:  # Microsoft has no SIC code
        session.execute(sa.update(Company).where(Company.cik == MICROSOFT).values(sic=None))


def use(monkeypatch: pytest.MonkeyPatch, data: dict[str, Any]) -> None:
    monkeypatch.setattr(forecasts, "calibration", lambda: data)


@pytest.mark.usefixtures("forecast_rows")
def test_only_the_types_that_passed_with_their_base_rates_and_check(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    use(monkeypatch, calibration(["NT 10-K", "8-K 4.02"]))
    got = client.get("/companies/aapl/forecast").json()
    assert got["ticker"] == "AAPL"
    assert got["made_at"] == "2026-12-18T08:12:00Z"
    assert got["horizon_days"] == 90
    assert got["industry_group"] == "Industrial and commercial machinery and computer equipment"
    late, restated = got["forecasts"]  # 15-12G didn't pass: not shown
    assert late == {
        "type": "NT 10-K",
        "filings": "notices that an annual report will be late (NT 10-K)",
        "chance": 0.0371,
        "chance_text": "4%",
        "sentence": "Notices that an annual report will be late (NT 10-K) followed filing "
        "timelines like this one within 90 days in 4% of cases.",
        "all_companies": 0.031,
        "all_companies_text": "3%",
        "industry": 0.012,
        "industry_text": "1%",
        "earlier": None,  # no forecast from a month before
        "earlier_text": None,
        "trend": None,
        "trend_shared": None,
        "checked": {
            "since": "2024-01-01",
            "until": "2026-07-01",
            "forecasts": 50_000,
            "observed": 410,
            "expected": 398.5,
        },
    }
    assert restated["type"] == "8-K 4.02"
    assert restated["chance_text"] == "under 1%"
    assert restated["sentence"].startswith("8-Ks reporting item 4.02 (Non-Reliance on ")


@pytest.mark.usefixtures("forecast_rows")
def test_a_chance_says_whether_it_rose_or_fell_in_a_month(
    client: TestClient, seeded: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    def row(
        day: date, late: float, restated: float, model: str = MODEL, errors: bool = True
    ) -> TimelineForecast:
        return TimelineForecast(
            cik=APPLE,
            made_on=day,
            made_at=datetime(2026, 12, 18, 8, 12, tzinfo=UTC),
            model_sha256=model,
            method_version=1,
            probabilities={"NT 10-K": late, "8-K 4.02": restated},
            raw={},
            errors={"NT 10-K": 0.004, "8-K 4.02": 0.001} if errors else None,
        )

    with session_factory(seeded).begin() as session:  # the newest is December 18's
        session.add_all(
            [
                row(date(2026, 11, 12), 0.9, 0.9),  # 36 days before: too far
                row(date(2026, 11, 13), 0.9, 0.9),  # 35 days, but not the nearest
                row(date(2026, 11, 18), 0.0200, 0.0061),
                row(date(2026, 11, 19), 0.9, 0.9, model="b" * 64),  # another model's
                row(date(2026, 11, 20), 0.9, 0.9, errors=False),  # from before they were kept
                row(date(2026, 11, 21), 0.9, 0.9),  # 27 days: too near
            ]
        )
    use(monkeypatch, calibration(["NT 10-K", "8-K 4.02"]))
    got = client.get("/companies/AAPL/forecast").json()
    assert got["compared_with"] == "2026-11-18"
    assert [(f["earlier"], f["earlier_text"], f["trend"]) for f in got["forecasts"]] == [
        (0.02, "2%", "rising"),  # to 3.71%
        (0.0061, "under 1%", "steady"),
    ]
    # Too few companies to say how their chances typically moved.
    assert [f["trend_shared"] for f in got["forecasts"]] == [None, None]


@pytest.mark.usefixtures("forecast_rows")
@pytest.mark.parametrize(("others", "shared"), [((0.02, 0.036), True), ((0.02, 0.021), False)])
def test_a_rise_most_companies_had_is_marked_shared(
    client: TestClient,
    seeded: Engine,
    monkeypatch: pytest.MonkeyPatch,
    others: tuple[float, float],
    shared: bool,
) -> None:
    before, now = others
    with session_factory(seeded).begin() as session:
        ciks = range(9_000_001, 9_000_026)
        session.add_all(Company(cik=cik, ticker=f"T{cik}", name=f"Test {cik}") for cik in ciks)
        session.flush()
        made = [(APPLE, date(2026, 11, 18), 0.02)]
        made += [(cik, date(2026, 11, 18), before) for cik in ciks]
        made += [(cik, date(2026, 12, 18), now) for cik in ciks]
        # Not their newest of that month, so not counted.
        made += [(cik, date(2026, 11, 16), 0.9) for cik in ciks]
        session.add_all(
            TimelineForecast(
                cik=cik,
                made_on=day,
                made_at=datetime(2026, 12, 18, 8, 12, tzinfo=UTC),
                model_sha256=MODEL,
                method_version=1,
                probabilities={"NT 10-K": chance},
                raw={},
                errors={"NT 10-K": 0.004},
            )
            for cik, day, chance in made
        )
    use(monkeypatch, calibration(["NT 10-K"]))
    [late] = client.get("/companies/AAPL/forecast").json()["forecasts"]
    assert (late["trend"], late["trend_shared"]) == ("rising", shared)


@pytest.mark.usefixtures("forecast_rows")
def test_a_forecast_from_before_errors_were_kept_compares_with_nothing(
    client: TestClient, seeded: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    with session_factory(seeded).begin() as session:
        session.execute(
            sa.update(TimelineForecast)
            .where(TimelineForecast.made_on == date(2026, 12, 18))
            .values(errors=None)
        )
        session.execute(
            sa.update(TimelineForecast)
            .where(TimelineForecast.made_on == date(2026, 12, 17))
            .values(made_on=date(2026, 11, 18))
        )
    use(monkeypatch, calibration(["NT 10-K"]))
    got = client.get("/companies/AAPL/forecast").json()
    assert got["compared_with"] is None
    assert [(f["earlier"], f["trend"]) for f in got["forecasts"]] == [(None, None)]


@pytest.mark.usefixtures("forecast_rows")
def test_without_an_sic_code_there_is_no_industry_share(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    use(monkeypatch, calibration(["NT 10-K"]))
    got = client.get("/companies/MSFT/forecast").json()
    assert got["industry_group"] is None
    [late] = got["forecasts"]
    assert (late["chance_text"], late["all_companies_text"], late["industry"]) == (
        "50%",
        "3%",
        None,
    )


@pytest.mark.usefixtures("forecast_rows")
@pytest.mark.parametrize("data", [calibration([]), {}])  # nothing passed; no calibration at all
def test_nothing_is_shown_before_a_type_passes(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, data: dict[str, Any]
) -> None:
    use(monkeypatch, data)
    got = client.get("/companies/AAPL/forecast").json()
    assert (got["made_at"], got["compared_with"], got["forecasts"]) == (None, None, [])


@pytest.mark.usefixtures("forecast_rows")
def test_a_company_without_a_forecast_and_an_unknown_one(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    use(monkeypatch, calibration(["NT 10-K"]))
    assert client.get("/companies/ZZZZ/forecast").json()["forecasts"] == []
    assert client.get("/companies/NOPE/forecast").status_code == 404
