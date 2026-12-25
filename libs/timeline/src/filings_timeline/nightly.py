"""The watchlist's nightly forecasts (ADR-0024, phase 5): `filings-timeline-forecast`, a daily job
in the parser's image.

For each watchlist company, from its events in `company_events`: the model's chance of at least
one of each rare type in the next 90 days (`forecast.Forecaster`), shifted by the calibration
fitted on the validation years, saved in `timeline_forecasts` with the model's own number.

**The calibration** is `filings_common/timeline_forecast.json`, written by `filings-timeline
forecast-check` for one model (in filings_common so the API, which has no numpy, reads it too):
the job refuses a model it wasn't fitted for. Its `passed` lists the types that passed the check
on the test years; only those are ever shown. The others are saved too, to watch, and stay out
of sight.

**A month before.** The company page says whether a chance rose or fell since about a month
before. A company without a forecast from then (`filings_common.forecasts.EARLIER_DAYS`) also
gets the one the job would have made `LOOK_BACK_DAYS` days before, from the events before that
day: `made_on` is that day, and `made_at` when it was really made.

**Kept:** the last `KEEP_DAYS` days' forecasts, and every quarter's first day's, which are what
`forecast-check` compares with the 90 days after: a record of how the shown forecasts fare.
"""

import json
import logging
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from importlib.resources import files
from pathlib import Path
from typing import Any

import numpy as np
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from filings_common.db import Company, CompanyEvent, TimelineForecast
from filings_common.forecasts import EARLIER_DAYS, LOOK_BACK_DAYS
from filings_timeline.forecast import Forecaster
from filings_timeline.forecast_check import calibrated, calibrated_error
from filings_timeline.inference import NumpyModel
from filings_timeline.score import company_events, events_timeline, model_sha256
from filings_timeline.timeline import DAY_SECONDS
from filings_timeline.vocab import START, TOKENS

logger = logging.getLogger(__name__)

KEEP_DAYS = EARLIER_DAYS[1]
# Samples drawn together: the job's memory limit is 160 MiB, and 32 together reach ~200 MiB
# for a company with many events (the added events' keys and values).
BATCH = 8
OUTCOMES = ("forecast", "no history", "failed")


@dataclass(frozen=True)
class Calibration:
    """`timeline_forecast.json`: which model it fits, each type's shift, the types shown, and
    the numbers to show beside them."""

    model_sha256: str
    method_version: int
    horizon_days: float
    samples: int
    shift: dict[str, float]
    passed: tuple[str, ...] = ()
    data: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path | None = None) -> "Calibration":
        source = path or files("filings_common").joinpath("timeline_forecast.json")
        data = json.loads(source.read_text())
        return cls(
            model_sha256=data["model_sha256"],
            method_version=int(data["method_version"]),
            horizon_days=float(data["horizon_days"]),
            samples=int(data["samples"]),
            shift={name: float(value) for name, value in data["shift"].items()},
            passed=tuple(data.get("passed", ())),
            data=data,
        )


class Nightly:
    def __init__(self, model_dir: Path, calibration: Calibration):
        sha = model_sha256(model_dir)
        if sha != calibration.model_sha256:
            raise ValueError(
                f"the calibration was fitted for the model {calibration.model_sha256[:12]}, "
                f"not {sha[:12]}"
            )
        model = NumpyModel.load(model_dir)
        if tuple(model.config.tokens) != TOKENS:
            raise ValueError("the model's event types aren't this code's vocabulary")
        self.calibration = calibration
        self.model_sha256 = sha
        self.tokens = model.config.tokens
        self.token_ids = {token: i for i, token in enumerate(self.tokens)}
        self.targets = list(calibration.shift)
        self.forecaster = Forecaster(
            model, targets=self.targets, samples=calibration.samples, batch=BATCH
        )
        self.shift = np.array([calibration.shift.get(t, 0.0) for t in self.tokens])

    def forecast(
        self, session: Session, cik: int, now: datetime, *, as_of: datetime | None = None
    ) -> TimelineForecast | None:
        """Save the company's forecast for today (replacing one made earlier today), or for an
        earlier moment, `as_of`, from the events before it; None, and nothing saved, when it had
        no events yet."""
        at = as_of or now
        events = company_events(session, cik, CompanyEvent.at < at)
        if not events:
            return None
        timeline, _ = events_timeline(events, self.tokens, self.token_ids)
        cutoff = (at - START).total_seconds() / DAY_SECONDS
        made_on = at.date()
        rng = np.random.default_rng([cik, made_on.toordinal()])  # the same forecast on a rerun
        got = self.forecaster.forecast(timeline, 0, cutoff, self.calibration.horizon_days, rng)
        if got is None:
            return None
        ids = [self.token_ids[t] for t in self.targets]
        shifted = calibrated(got.probability[ids], self.shift[ids])
        errors = calibrated_error(got.probability[ids], got.error[ids], self.shift[ids])
        values = {
            "made_at": now,
            "model_sha256": self.model_sha256,
            "method_version": self.calibration.method_version,
            "probabilities": {t: float(p) for t, p in zip(self.targets, shifted, strict=True)},
            "errors": {t: float(e) for t, e in zip(self.targets, errors, strict=True)},
            "raw": {t: float(got.probability[k]) for t, k in zip(self.targets, ids, strict=True)},
            "stopped": got.stopped,
        }
        statement = pg_insert(TimelineForecast).values(cik=cik, made_on=made_on, **values)
        return session.execute(
            statement.on_conflict_do_update(
                index_elements=[TimelineForecast.cik, TimelineForecast.made_on], set_=values
            ).returning(TimelineForecast)
        ).scalar_one()

    def has_earlier(self, session: Session, cik: int, today: date) -> bool:
        """Whether the company has a forecast from about a month before today to compare with:
        made with this model and method, and with its standard errors."""
        nearest, farthest = EARLIER_DAYS
        return bool(
            session.scalar(
                sa.select(
                    sa.exists().where(
                        TimelineForecast.cik == cik,
                        TimelineForecast.made_on.between(
                            today - timedelta(days=farthest), today - timedelta(days=nearest)
                        ),
                        TimelineForecast.model_sha256 == self.model_sha256,
                        TimelineForecast.method_version == self.calibration.method_version,
                        TimelineForecast.errors.is_not(None),
                    )
                )
            )
        )


def watchlist(session: Session) -> list[int]:
    return list(
        session.scalars(sa.select(Company.cik).where(Company.on_watchlist).order_by(Company.cik))
    )


def run(
    sessions: sessionmaker[Session],
    nightly: Nightly,
    now: datetime,
    *,
    ciks: Sequence[int] = (),
    on_outcome: Callable[[str], None] | None = None,
) -> Counter[str]:
    """Forecast every watchlist company (or `ciks`), and as of a month before where that is
    missing, one transaction each: a company that fails is logged and counted, and the others go
    on."""
    with sessions() as session:
        todo = list(ciks) or watchlist(session)
    outcomes: Counter[str] = Counter()
    for cik in todo:
        try:
            with sessions.begin() as session:
                saved = nightly.forecast(session, cik, now)
            outcome = "forecast" if saved else "no history"
            with sessions.begin() as session:
                if saved and not nightly.has_earlier(session, cik, now.date()):
                    month_before = now - timedelta(days=LOOK_BACK_DAYS)
                    nightly.forecast(session, cik, now, as_of=month_before)
        except Exception:
            logger.warning("couldn't forecast the company %s", cik, exc_info=True)
            outcome = "failed"
        outcomes[outcome] += 1
        if on_outcome:
            on_outcome(outcome)
    return outcomes


def prune(session: Session, today: date) -> int:
    """Delete the forecasts made more than `KEEP_DAYS` days ago, except each quarter's
    first day's."""
    first_of_quarter = sa.and_(
        sa.extract("day", TimelineForecast.made_on) == 1,
        sa.extract("month", TimelineForecast.made_on).in_((1, 4, 7, 10)),
    )
    result = session.execute(
        sa.delete(TimelineForecast).where(
            TimelineForecast.made_on < today - timedelta(days=KEEP_DAYS), ~first_of_quarter
        )
    )
    return int(getattr(result, "rowcount", 0) or 0)
