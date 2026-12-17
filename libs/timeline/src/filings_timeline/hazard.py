"""A model whose intensities, after each event, are constant over ranges of time since it
(`features.HAZARD_EDGES`): the neural model's shape, for the walk and so for `evaluate`, the
code that scores every baseline (ADR-0024).

The intensities come from a function (the neural network, in training or production) that is
asked for the events a window needs, a batch of companies at a time: the company's last event
before the window and every event in it. numpy only.
"""

from collections.abc import Callable

import numpy as np

from filings_timeline import features
from filings_timeline.timeline import Timeline, Window
from filings_timeline.walk import Rows

# companies, window -> (timeline index of each event, its log intensities (events, types, BINS))
Hazards = Callable[[np.ndarray, Window], tuple[np.ndarray, np.ndarray]]


class HazardModel:
    """The walk's model, reading each company's intensities from the event before."""

    def __init__(self, name: str, timeline: Timeline, hazards: Hazards, batch_companies: int):
        self.name = name
        self.timeline = timeline
        self.hazards = hazards
        self.batch_companies = batch_companies

    def prepare(self, companies: np.ndarray, window: Window) -> None:
        """Get the intensities after every event of `companies` that `window` needs."""
        index, log_rate = self.hazards(companies, window)
        self.slot = np.full(len(self.timeline.days), -1, dtype=np.int64)
        self.slot[index] = np.arange(len(index))
        self.rate = np.exp(log_rate.astype(np.float64))

    def start(self, companies: int) -> None:
        self.previous_index = np.full(companies, -1, dtype=np.int64)
        self.previous = np.full(companies, np.nan)

    def _rates(self, rows: Rows) -> np.ndarray:
        slot = self.slot[self.previous_index[rows]]
        if np.any(slot < 0):
            raise ValueError("no intensities for an event the window needs")
        result: np.ndarray = self.rate[slot]
        return result

    def compensator(self, rows: Rows, lo: np.ndarray, hi: np.ndarray) -> np.ndarray:
        since = self.previous[rows]
        share = features.overlap(lo - since, hi - since)
        result: np.ndarray = np.einsum("nkb,nb->nk", self._rates(rows), share)
        return result

    def intensity(
        self, rows: Rows, at: np.ndarray, token: np.ndarray, index: np.ndarray
    ) -> np.ndarray:
        bucket = features.bucket_of(at - self.previous[rows])
        result: np.ndarray = self._rates(rows)[np.arange(len(at)), token, bucket]
        return result

    def observe(self, rows: slice, at: np.ndarray, token: np.ndarray, index: np.ndarray) -> None:
        self.previous_index[rows] = index
        self.previous[rows] = at
