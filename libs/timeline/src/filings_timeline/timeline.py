"""The dataset in memory: every company's events as arrays, with times in days since 2006.

Events are stored by company, and by time within a company (ties by token), as the build wrote
them. `starts[c]:starts[c + 1]` are company c's events.
"""

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import numpy as np

from filings_timeline.marks import Plan
from filings_timeline.vocab import ROUTINE, START

DAY_SECONDS = 86_400
YEAR_DAYS = 365.25


@dataclass(frozen=True)
class Window:
    """A stretch of time a model is scored on: [start, end), in days since 2006."""

    name: str
    start: float
    end: float


@dataclass(frozen=True)
class Timeline:
    days: np.ndarray  # float64: days since 2006-01-01 UTC
    token: np.ndarray  # intp: position in `tokens`
    marks: dict[str, np.ndarray]  # Form 3/4/5 details by column, 0 for other events
    starts: np.ndarray  # intp, one more than the number of companies
    tokens: tuple[str, ...]
    end: float  # where the data ends (exclusive)
    validation_start: float
    test_start: float

    @classmethod
    def load(cls, dataset: Path) -> "Timeline":
        meta = json.loads((dataset / "meta.json").read_text())
        with np.load(dataset / "events.npz") as saved:
            columns = {name: saved[name] for name in saved.files}
        company = columns.pop("company")
        marks = {name: columns[name] for name in meta["marks"]}
        if "plan" in marks:
            # The 10b5-1 checkbox (April 2023) made "not under a plan" explicit; before it, a
            # filing that said nothing usually meant the same. Models see plan or no plan,
            # which means the same in every year.
            marks["plan"] = (marks["plan"] == Plan.PLAN).astype(np.int8)
        splits = meta["splits"]
        return cls.from_arrays(
            company=company,
            days=(columns["time"] - START.timestamp()) / DAY_SECONDS,
            token=columns["token"],
            marks=marks,
            tokens=tuple(meta["tokens"]),
            end=_days(splits["end"]),
            validation_start=_days(splits["validation_start"]),
            test_start=_days(splits["test_start"]),
        )

    @classmethod
    def from_arrays(
        cls,
        *,
        company: np.ndarray,
        days: np.ndarray,
        token: np.ndarray,
        tokens: tuple[str, ...],
        end: float,
        validation_start: float,
        test_start: float,
        marks: dict[str, np.ndarray] | None = None,
    ) -> "Timeline":
        """Events in company order, and in time order within each company."""
        company = np.asarray(company)
        if len(company) and np.any(np.diff(company) < 0):
            raise ValueError("events must be grouped by company, in order")
        companies = int(company.max()) + 1 if len(company) else 0
        starts = np.searchsorted(company, np.arange(companies + 1)).astype(np.intp)
        return cls(
            days=np.asarray(days, dtype=np.float64),
            token=np.asarray(token, dtype=np.intp),
            marks={name: np.asarray(values) for name, values in (marks or {}).items()},
            starts=starts,
            tokens=tokens,
            end=float(end),
            validation_start=float(validation_start),
            test_start=float(test_start),
        )

    @property
    def companies(self) -> int:
        return len(self.starts) - 1

    @property
    def types(self) -> int:
        return len(self.tokens)

    def token_id(self, name: str) -> int | None:
        return self.tokens.index(name) if name in self.tokens else None

    def routine(self) -> np.ndarray:
        """Per type: True for the routine types, left out of the gate."""
        return np.array([token in ROUTINE for token in self.tokens])

    def company_of(self) -> np.ndarray:
        """The company of every event."""
        return np.repeat(np.arange(self.companies), np.diff(self.starts))

    def windows(self) -> dict[str, Window]:
        return {
            "train": Window("train", 0.0, self.validation_start),
            "validation": Window("validation", self.validation_start, self.test_start),
            "test": Window("test", self.test_start, self.end),
        }

    def active(self, window: Window, *, lookback: float = YEAR_DAYS) -> np.ndarray:
        """The companies scored on a window: those with an event in the year before it starts.
        Chosen from the past only, so a company that stops filing during the window still
        counts, and one that starts filing in it doesn't (it has no history to go on)."""
        recent = (self.days >= window.start - lookback) & (self.days < window.start)
        return np.unique(self.company_of()[recent])


def _days(iso: str) -> float:
    return (datetime.fromisoformat(iso).timestamp() - START.timestamp()) / DAY_SECONDS
