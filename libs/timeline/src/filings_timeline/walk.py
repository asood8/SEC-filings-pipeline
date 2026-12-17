"""Walk many companies' histories at once, event by event.

A point process model's intensity depends on everything a company filed before, so it is
computed in time order. Doing that one company at a time in Python would take hours on millions
of events; instead the walk takes the first event of every company, then the second of every
company that has one, and so on. Companies are sorted by how many events they have, most
first, so the companies still going at step s are always rows 0..n-1 of the models' state
arrays, and each step is a few numpy operations on all of them.

A model sees, for each step: the stretch of time since each company's previous event (to
integrate its intensity over), the new event (to give its intensity at that moment), and then
the event itself (to update its state). A company's first event starts its history: it isn't
scored. After its last event, the time to the end of the window is integrated too: predicting
silence is part of the likelihood.
"""

from typing import Protocol

import numpy as np

from filings_timeline.timeline import Timeline

Rows = slice | np.ndarray  # a model's state rows: slice(0, n) or the indices of some of them


class Model(Protocol):
    name: str

    def start(self, companies: int) -> None:
        """Make empty state for this many companies."""

    def compensator(self, rows: Rows, lo: np.ndarray, hi: np.ndarray) -> np.ndarray:
        """Each type's intensity integrated from `lo` to `hi` (days), shape (rows, types).
        No row has had an event in between."""
        ...

    def intensity(
        self, rows: Rows, at: np.ndarray, token: np.ndarray, index: np.ndarray
    ) -> np.ndarray:
        """The intensity of each row's event type at `at`, given the events before it.
        `index` is each event's position in the timeline."""
        ...

    def observe(self, rows: slice, at: np.ndarray, token: np.ndarray, index: np.ndarray) -> None:
        """Add an event to each row's history. `index` is its position in the timeline."""


class Sink(Protocol):
    def step(
        self,
        rows: np.ndarray,
        compensator: np.ndarray,
        token: np.ndarray,
        intensity: np.ndarray,
        index: np.ndarray,
    ) -> None:
        """Scored events: the compensator since each row's previous event (or the window's
        start), then the event's type and intensity."""

    def finish(self, rows: np.ndarray, compensator: np.ndarray) -> None:
        """The compensator from each company's last event to the end of the window."""


# A sink may also ask for the part of each stretch's compensator in its first `head_days`
# after the previous event: with a `head_days` attribute, `head(rows, compensator)` is called
# just before each `step` and `finish`, for the same rows.


def walk(
    timeline: Timeline,
    companies: np.ndarray,
    *,
    score_from: float,
    until: float,
    model: Model,
    sink: Sink,
) -> None:
    """Run `model` over the events of `companies` before `until`, scoring from `score_from`."""
    starts = timeline.starts[companies]
    counts = np.array(
        [
            np.searchsorted(timeline.days[s:e], until)
            for s, e in zip(starts, timeline.starts[companies + 1], strict=True)
        ],
        dtype=np.intp,
    )
    keep = counts > 0
    order = np.argsort(-counts[keep], kind="stable")
    starts, counts = starts[keep][order], counts[keep][order]
    size = len(counts)
    # going[s]: how many companies have more than s events (a prefix, since sorted)
    going = np.searchsorted(-counts, -np.arange(counts.max(initial=0)), side="left")

    head_days: float | None = getattr(sink, "head_days", None)
    model.start(size)
    previous = np.full(size, np.nan)
    for s, n in enumerate(going):
        index = starts[:n] + s
        at = timeline.days[index]
        token = timeline.token[index]
        if s:
            live = np.flatnonzero(at >= score_from)
            if len(live):
                rows: Rows = slice(0, n) if len(live) == n else live
                lo = np.maximum(previous[live], score_from)
                compensator = model.compensator(rows, lo, at[live])
                if head_days is not None:
                    end = np.maximum(np.minimum(at[live], previous[live] + head_days), lo)
                    sink.head(live, model.compensator(rows, lo, end))  # type: ignore[attr-defined]
                intensity = model.intensity(rows, at[live], token[live], index[live])
                sink.step(live, compensator, token[live], intensity, index[live])
        model.observe(slice(0, n), at, token, index)
        previous[:n] = at
    rows_all = np.arange(size)
    lo = np.maximum(previous, score_from)
    hi = np.full(size, max(until, score_from))
    if head_days is not None:
        end = np.maximum(np.minimum(hi, previous + head_days), lo)
        sink.head(rows_all, model.compensator(slice(0, size), lo, end))  # type: ignore[attr-defined]
    sink.finish(rows_all, model.compensator(slice(0, size), lo, hi))
