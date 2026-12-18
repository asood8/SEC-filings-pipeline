"""How unusual a new filing is for its company, by the neural timeline model (ADR-0024, phase 3).

The model reads the company's last `context` events, the filing's included, and gives after each
event every type's intensity (expected events a day) for the time until the next one. A filing's
**surprise** is minus the log of the intensity its type had at the moment it arrived, given
everything before it: higher is more unusual. An 8-K is one event per item; its score is its
most surprising item's, and the items after the first are read with the first one known (the
model learned that items come together).

The surprise is compared with the company's own earlier events in the same window, each read by
the same rule. Only events with the context training gave them count: from the company's first
event, or with at least half a window before them (`inference.make_chunks`). The **percentile**
is the share of those that were less surprising.
"""

import hashlib
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import numpy as np
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from filings_common.db import CompanyEvent, TimelineScore
from filings_common.parsed import ITEM_TITLES
from filings_timeline import features
from filings_timeline.events import MARK_COLUMNS
from filings_timeline.inference import NumpyModel
from filings_timeline.marks import Plan
from filings_timeline.timeline import DAY_SECONDS, YEAR_DAYS, Timeline
from filings_timeline.vocab import INSIDER_FORMS, START, TOKENS

# The files that make up a model, hashed in this order: the gate's `model_sha256` (gate.py
# imports PyTorch, which production doesn't have; a test checks the two agree).
MODEL_FILES = ("config.json", "weights.npz")
# Fewer earlier events than this to compare with, and there is no percentile.
MIN_COMPARED = 20


def model_sha256(model_dir: Path) -> str:
    digest = hashlib.sha256()
    for name in MODEL_FILES:
        digest.update(name.encode() + b"\0" + (model_dir / name).read_bytes())
    return digest.hexdigest()


@dataclass(frozen=True)
class Event:
    accession_no: str
    token: str
    at: datetime
    marks: dict[str, int]


@dataclass(frozen=True)
class FilingScore:
    token: str  # the filing's most surprising event
    surprise: float  # nats: minus the log of its intensity (a day) when it arrived
    expected_per_year: float  # that intensity, a year
    percentile: float | None  # share of the company's earlier events that were less surprising
    compared_with: int  # how many earlier events that is
    details_surprise: float | None  # nats, a Form 3/4/5's details given its type
    reason: str


class Scorer:
    def __init__(self, model_dir: Path, *, vocabulary: Sequence[str] | None = TOKENS):
        """`vocabulary`: the event types the model must know, in order (production's, by
        default); None takes the model's own."""
        self.model = NumpyModel.load(model_dir)
        self.model_sha256 = model_sha256(model_dir)
        self.tokens = self.model.config.tokens
        if vocabulary is not None and tuple(vocabulary) != self.tokens:
            raise ValueError("the model's event types aren't this code's vocabulary")
        self.token_ids = {token: i for i, token in enumerate(self.tokens)}

    def score(self, events: Sequence[Event], accession_no: str) -> FilingScore | None:
        """The filing's score from its company's events (any order; later ones are ignored), or
        None when none of its events has an earlier one to be read after."""
        timeline, accession = _timeline(events, self.tokens, self.token_ids)
        mine = np.flatnonzero(accession == accession_no)
        if not len(mine):
            return None
        context = self.model.config.context
        last = int(mine[-1])
        start = max(0, last + 1 - context)
        rows = slice(start, last + 1)
        inputs = {name: values[rows] for name, values in features.compute(timeline).items()}
        days = timeline.days[rows]
        hidden = self.model.hidden(inputs, days)
        log_rate = self.model.log_hazard(hidden)  # (events, types, bins), after each event
        token = timeline.token[rows]
        # Each event's surprise, read from the event before it (the window's first has none).
        bucket = features.bucket_of(np.diff(days))
        surprise = np.full(len(days), np.nan)
        surprise[1:] = -log_rate[np.arange(len(days) - 1), token[1:], bucket]
        positions = mine - start
        positions = positions[positions >= 1]
        if not len(positions):
            return None
        chosen = int(positions[np.argmax(surprise[positions])])
        value = float(surprise[chosen])
        reference_from = 1 if start == 0 else context - context // 2
        earlier = surprise[reference_from : int(positions[0])]
        compared = int(np.isfinite(earlier).sum())
        percentile = float(np.mean(earlier < value)) if compared >= MIN_COMPARED else None
        name = self.tokens[int(token[chosen])]
        details = None
        if self.model.config.marks and _form(name) in INSIDER_FORMS:
            logits = self.model.mark_logits(hidden[chosen - 1 : chosen], token[chosen : chosen + 1])
            details = 0.0
            for column, values in logits.items():
                target = int(timeline.marks[column][start + chosen])
                details -= float(_log_softmax(values[0])[target])
        per_year = math.exp(-value) * YEAR_DAYS
        return FilingScore(
            token=name,
            surprise=value,
            expected_per_year=per_year,
            percentile=percentile,
            compared_with=compared,
            details_surprise=details,
            reason=reason(name, per_year, percentile, compared),
        )


def save_score(
    session: Session, scorer: Scorer, accession_no: str, *, prefer_cik: int | None = None
) -> TimelineScore | None:
    """Score the filing from its company's events in `company_events` and save it in
    `timeline_scores` (replacing an earlier score). None, and nothing saved, when the filing has
    no event (a form the timeline leaves out) or none with an earlier event before it. A filing
    in two companies' timelines (co-registrants) is read in `prefer_cik`'s if it is one."""
    found = session.execute(
        sa.select(CompanyEvent.cik, sa.func.max(CompanyEvent.at))
        .where(CompanyEvent.accession_no == accession_no)
        .group_by(CompanyEvent.cik)
        .order_by(CompanyEvent.cik)
    ).all()
    if not found:
        return None
    cik, last = next(((c, at) for c, at in found if c == prefer_cik), found[0])
    rows = session.execute(
        sa.select(CompanyEvent).where(CompanyEvent.cik == cik, CompanyEvent.at <= last)
    ).scalars()
    events = [
        Event(r.accession_no, r.token, r.at, {m: getattr(r, m) for m in MARK_COLUMNS}) for r in rows
    ]
    result = scorer.score(events, accession_no)
    if result is None:
        return None
    values = {
        "cik": cik,
        "model_sha256": scorer.model_sha256,
        "token": result.token,
        "surprise": result.surprise,
        "expected_per_year": result.expected_per_year,
        "percentile": result.percentile,
        "compared_with": result.compared_with,
        "details_surprise": result.details_surprise,
        "reason": result.reason,
    }
    statement = pg_insert(TimelineScore).values(accession_no=accession_no, **values)
    return session.execute(
        statement.on_conflict_do_update(
            index_elements=[TimelineScore.accession_no],
            set_={**values, "scored_at": sa.func.now()},
        ).returning(TimelineScore)
    ).scalar_one()


def describe(token: str) -> str:
    """The event in words: "an 8-K, item 5.02 (Departure of ...)", "a Form 4 sale"."""
    if token.startswith("8-K "):
        item = token.removeprefix("8-K ")
        title = ITEM_TITLES.get(item)
        return f"an 8-K, item {item}" + (f" ({title})" if title else "")
    kinds = {
        "buy": "purchase",
        "sell": "sale",
        "gift": "gift",
        "award": "award",
        "exercise": "option exercise",
        "tax": "tax withholding",
        "other": "transaction",
        "none": "filing",
    }
    if token.startswith("4 "):
        return f"a Form 4 {kinds.get(token.removeprefix('4 '), 'filing')}"
    return f"a Form {token}"


# The training data covers 2006 to 2026: a rate rarer than once a century is the model
# extrapolating, and its exact figure (once every 54 million years, say) means nothing.
CENTURY_YEARS = 100


def expected_rate(per_year: float) -> str:
    if per_year >= 2 * YEAR_DAYS:
        return f"about {per_year / YEAR_DAYS:.0f} a day"
    if per_year >= 1:
        return f"about {per_year:.0f} a year" if per_year >= 10 else f"about {per_year:.1f} a year"
    years = 1 / per_year
    if years >= CENTURY_YEARS:
        return "less than one a century"
    return f"about one every {years:.0f} years" if years >= 1.5 else "about one a year"


def compared_with(percentile: float, compared: int) -> str:
    """How unusual, against the company's earlier filings. Rounded down, so "100%" is never said
    of a filing some earlier one outdid."""
    if percentile >= 1:
        return f"more unusual than any of the company's {compared} filings before"
    # The tolerance keeps 0.29 at 29%: in floating point, 0.29 * 100 is 28.999999999999996.
    percent = math.floor(percentile * 100 + 1e-9)
    return f"more unusual than {percent}% of the company's {compared} filings before"


def reason(token: str, per_year: float, percentile: float | None, compared: int) -> str:
    text = describe(token)
    said = (
        f"{text[0].upper()}{text[1:]}: at that moment the model expected {expected_rate(per_year)}"
    )
    if percentile is None:
        return said + "."
    return f"{said}, {compared_with(percentile, compared)}."


def _form(token: str) -> str:
    return "4" if token.startswith("4 ") else token


def _log_softmax(values: np.ndarray) -> np.ndarray:
    shifted = values - values.max()
    result: np.ndarray = shifted - np.log(np.exp(shifted).sum())
    return result


def _timeline(
    events: Sequence[Event], tokens: tuple[str, ...], token_ids: dict[str, int]
) -> tuple[Timeline, np.ndarray]:
    """One company's events as a Timeline, in the dataset's order (time, then token)."""
    unknown = {e.token for e in events} - token_ids.keys()
    if unknown:
        raise ValueError(f"event types the model doesn't know: {sorted(unknown)}")
    order = sorted(events, key=lambda e: (e.at, token_ids[e.token]))
    days = np.array([(e.at.timestamp() - START.timestamp()) / DAY_SECONDS for e in order])
    marks = {
        name: np.array([e.marks.get(name, 0) for e in order], dtype=np.int64)
        for name in MARK_COLUMNS
    }
    # As Timeline.load: models see plan or no plan.
    marks["plan"] = (marks["plan"] == Plan.PLAN).astype(np.int64)
    timeline = Timeline.from_arrays(
        company=np.zeros(len(order), dtype=np.intp),
        days=days,
        token=np.array([token_ids[e.token] for e in order], dtype=np.intp),
        tokens=tokens,
        end=float(days[-1]) + 1 if len(days) else 0.0,
        validation_start=0.0,
        test_start=0.0,
        marks=marks,
    )
    return timeline, np.array([e.accession_no for e in order])
