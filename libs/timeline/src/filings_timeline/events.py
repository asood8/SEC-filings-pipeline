"""A company's timeline events as production records them (ADR-0024, phase 3): the same rules
the dataset was built with (`build`), for filings one at a time. Plain Python, so discovery and
the parser use it without numpy.

- **From a company's own filing list** (discovery): every filing the timeline counts, by form
  and 8-K items (`listed_tokens`), timed by SEC's acceptance time (`acceptance`).
- **Forms 3, 4 and 5:** the dataset takes them from SEC's insider data sets, by issuer, with
  their details. Production parses Forms 4 and 4/A (the parser records their events with
  details, `insider_event`), but never fetches Forms 3 and 5: they are recorded from the
  company's list, without details. On 400 validation companies, scoring with those details
  left out cost 0.07 nats per non-routine event (ADR-0024, "Phase 3: events in production").
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import Any

from filings_timeline import marks as m
from filings_timeline.vocab import INSIDER_FORMS, filing_tokens, form4_token

# A filing without an acceptance time is timed on its filing date at this hour (UTC): after the
# close, when most insider filings arrive.
FALLBACK_TIME = time(21, 0)

PARSED_INSIDER_FORMS = frozenset({"4", "4/A"})  # the parser records these, with details

MARK_COLUMNS = ("trade", "role", "value", "holdings", "plan", "late", "owners")


@dataclass(frozen=True)
class InsiderEvent:
    token: str
    marks: m.Marks

    def mark_values(self) -> dict[str, int]:
        """The details as small integers, by `MARK_COLUMNS` name."""
        return {column: int(getattr(self.marks, column)) for column in MARK_COLUMNS}


@dataclass(frozen=True)
class ListedFiling:
    """One filing in a company's list (SEC's submissions files)."""

    accession_no: str
    form: str
    filed: date
    accepted: str  # SEC's acceptance time as given; "" when it has none
    items: str  # an 8-K's items, comma-separated ("2.02,9.01")


def listed_filings(page: Mapping[str, Any]) -> list[ListedFiling]:
    """The filings of one page of a company's list: `filings.recent` of its submissions file,
    or one of the older pages it names (the same columns). Paper filings included (the timeline
    counts them, at their filing date); a filing with an unreadable date is skipped."""
    count = len(page["accessionNumber"])
    listed = []
    for accession_no, form, filed, accepted, items in zip(
        page["accessionNumber"],
        page["form"],
        page["filingDate"],
        page.get("acceptanceDateTime") or [""] * count,
        page.get("items") or [""] * count,
        strict=True,
    ):
        try:
            filed_at = date.fromisoformat(filed)
        except ValueError:
            continue
        listed.append(ListedFiling(accession_no, form, filed_at, accepted or "", items or ""))
    return listed


def normalize_form(form: str) -> str:
    return " ".join(form.upper().split())


def listed_tokens(form: str, items: str = "") -> list[str]:
    """The tokens of one filing in a company's own list, as production records them: [] for a
    form the timeline leaves out, and for Forms 4 and 4/A, which the parser records."""
    form = normalize_form(form)
    if form in PARSED_INSIDER_FORMS:
        return []
    return filing_tokens(form, items)


def acceptance(text: str, filed: date) -> tuple[datetime, bool]:
    """SEC's acceptance time ("2026-12-03T23:35:15.000Z") in UTC, and whether it was missing
    (then the filing date at `FALLBACK_TIME`)."""
    if text:
        try:
            when = datetime.fromisoformat(text)
        except ValueError:
            pass
        else:
            return (when if when.tzinfo else when.replace(tzinfo=UTC)).astimezone(UTC), False
    return datetime.combine(filed, FALLBACK_TIME, UTC), True


def insider_event(
    form: str,
    lines: Sequence[m.Line],
    owners: Sequence[m.Owner],
    *,
    filed: date,
    checkbox: bool | None,
    texts: Iterable[str],
) -> InsiderEvent:
    """A Form 3, 4 or 5's event: a Form 4's token is its headline trade, the others' their
    form (as `build` makes them from the insider data sets)."""
    form = normalize_form(form)
    if form not in INSIDER_FORMS:
        raise ValueError(f"not an insider form: {form}")
    details = m.marks(lines, owners, filed=filed, checkbox=checkbox, texts=texts)
    token = form4_token(details.trade) if form == "4" else filing_tokens(form)[0]
    return InsiderEvent(token, details)
