"""What an insider filing (Form 3, 4 or 5) says, reduced to a few small categories.

These are the "marks" of an insider event in a company's timeline (ADR-0024): the kind of trade,
who traded, how much, whether under a 10b5-1 plan, whether filed late. Each is a small integer,
0 meaning "doesn't apply or unknown", so a timeline is a few arrays of bytes.

The functions here take plain values (codes, titles, numbers), so the same rules can later run on
the pipeline's own Form 4s (phase 3) as on SEC's insider data sets.
"""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from enum import IntEnum


class Trade(IntEnum):
    """A Form 4's headline: the most telling kind of transaction it reports."""

    NONE = 0  # no transaction (a holdings-only report)
    BUY = 1  # P: open-market or private purchase
    SELL = 2  # S: open-market or private sale
    GIFT = 3  # G
    AWARD = 4  # A: grant or award from the company
    EXERCISE = 5  # M, X, O, C: exercise or conversion of a derivative
    TAX = 6  # F: shares withheld for tax or the exercise price
    OTHER = 7  # D, J, I, K, L, U, W, Z, E, H, V...


# Most telling first: a filing that exercises options and sells the shares is a sale; one that
# vests an award and withholds shares for tax is an award.
_TRADE_PRIORITY = (Trade.BUY, Trade.SELL, Trade.GIFT, Trade.AWARD, Trade.EXERCISE, Trade.TAX)
_CODE_TRADES = {
    "P": Trade.BUY,
    "S": Trade.SELL,
    "G": Trade.GIFT,
    "A": Trade.AWARD,
    "M": Trade.EXERCISE,
    "X": Trade.EXERCISE,
    "O": Trade.EXERCISE,
    "C": Trade.EXERCISE,
    "F": Trade.TAX,
}


class Role(IntEnum):
    """The most senior reporting owner's relationship to the company."""

    UNKNOWN = 0
    CEO = 1
    CFO = 2
    OFFICER = 3
    DIRECTOR = 4
    TEN_PERCENT_OWNER = 5
    OTHER = 6


class Value(IntEnum):
    """Dollar value of the headline trade's non-derivative lines."""

    UNKNOWN = 0  # no priced line (awards, gifts, and trades reported without a price)
    UNDER_10K = 1
    UNDER_100K = 2
    UNDER_1M = 3
    UNDER_10M = 4
    OVER_10M = 5


class Holdings(IntEnum):
    """For a buy or sell: the share of the insider's direct holdings it moved."""

    UNKNOWN = 0
    UNDER_1 = 1  # under 1%
    UNDER_10 = 2
    UNDER_50 = 3
    OVER_50 = 4  # half or more (a sale of everything included)


class Plan(IntEnum):
    """Whether the trades were under a Rule 10b5-1 trading plan."""

    NOT_STATED = 0  # no checkbox answer (the box exists since April 2023) and no mention
    PLAN = 1  # the box is ticked, or a footnote or the remarks mention a 10b5-1 plan
    NO_PLAN = 2  # the box is answered "no" and nothing mentions a plan


class Late(IntEnum):
    UNKNOWN = 0
    ON_TIME = 1
    LATE = 2  # marked late, or filed more than 5 days after the earliest trade


class Owners(IntEnum):
    UNKNOWN = 0
    ONE = 1
    SEVERAL = 2  # a joint filing (often funds and their managers)


@dataclass(frozen=True)
class Marks:
    trade: Trade = Trade.NONE
    role: Role = Role.UNKNOWN
    value: Value = Value.UNKNOWN
    holdings: Holdings = Holdings.UNKNOWN
    plan: Plan = Plan.NOT_STATED
    late: Late = Late.UNKNOWN
    owners: Owners = Owners.UNKNOWN


@dataclass(frozen=True)
class Line:
    """One transaction line of a Form 4 (table I or II)."""

    code: str
    derivative: bool = False
    shares: float | None = None
    price: float | None = None
    owned_after: float | None = None
    direct: bool = True
    transaction_date: date | None = None
    late: bool = False  # SEC's timeliness flag "L"


@dataclass(frozen=True)
class Owner:
    relationship: str  # SEC's comma-separated boxes: "Director,Officer,TenPercentOwner,Other"
    title: str = ""  # the officer title, as typed


# A filing is due two business days after the trade; five calendar days leaves room for a weekend
# and a holiday.
LATE_AFTER_DAYS = 5

_PLAN_MENTION = re.compile(r"10b5\s*-?\s*1", re.IGNORECASE)
_CEO = re.compile(r"\bC\.?\s?E\.?\s?O\b|chief\s+executive|principal\s+executive", re.IGNORECASE)
_CFO = re.compile(r"\bC\.?\s?F\.?\s?O\b|chief\s+financial|principal\s+financial", re.IGNORECASE)


def trade(codes: Iterable[str]) -> Trade:
    """The headline kind of a filing's transaction codes (both tables)."""
    kinds = {_CODE_TRADES.get(code.strip().upper(), Trade.OTHER) for code in codes if code.strip()}
    if not kinds:
        return Trade.NONE
    return next((kind for kind in _TRADE_PRIORITY if kind in kinds), Trade.OTHER)


def role(owners: Sequence[Owner]) -> Role:
    """The most senior relationship among a filing's reporting owners."""
    roles = [_owner_role(owner) for owner in owners]
    known = [r for r in roles if r is not Role.UNKNOWN]
    return min(known) if known else Role.UNKNOWN


def _owner_role(owner: Owner) -> Role:
    boxes = {box.strip().lower() for box in owner.relationship.split(",")}
    if "officer" in boxes:
        if _CEO.search(owner.title):
            return Role.CEO
        if _CFO.search(owner.title):
            return Role.CFO
        return Role.OFFICER
    if "director" in boxes:
        return Role.DIRECTOR
    if "tenpercentowner" in boxes:
        return Role.TEN_PERCENT_OWNER
    if "other" in boxes:
        return Role.OTHER
    return Role.UNKNOWN


def value(lines: Sequence[Line], headline: Trade) -> Value:
    """The dollar value of the headline trade's priced, non-derivative lines."""
    total = 0.0
    priced = False
    for line in _headline_lines(lines, headline):
        if line.shares and line.price:
            total += line.shares * line.price
            priced = True
    if not priced:
        return Value.UNKNOWN
    for bucket, ceiling in (
        (Value.UNDER_10K, 1e4),
        (Value.UNDER_100K, 1e5),
        (Value.UNDER_1M, 1e6),
        (Value.UNDER_10M, 1e7),
    ):
        if total < ceiling:
            return bucket
    return Value.OVER_10M


def holdings(lines: Sequence[Line], headline: Trade) -> Holdings:
    """For a buy or sell, the share of direct holdings it moved: a sale's shares over what was
    held before it (sold + held after), a purchase's over what is held after it."""
    if headline not in (Trade.BUY, Trade.SELL):
        return Holdings.UNKNOWN
    direct = [line for line in _headline_lines(lines, headline) if line.direct]
    traded = sum(line.shares or 0.0 for line in direct)
    after = [line.owned_after for line in direct if line.owned_after is not None]
    if traded <= 0 or not after:
        return Holdings.UNKNOWN
    if headline is Trade.SELL:
        fraction = traded / (traded + min(after))
    else:
        fraction = traded / max(after) if max(after) > 0 else 1.0
    for bucket, ceiling in ((Holdings.UNDER_1, 0.01), (Holdings.UNDER_10, 0.1)):
        if fraction < ceiling:
            return bucket
    return Holdings.UNDER_50 if fraction < 0.5 else Holdings.OVER_50


def plan(checkbox: bool | None, texts: Iterable[str]) -> Plan:
    """10b5-1: the checkbox, or a mention in the footnotes or remarks. Footnotes that mention a
    plan only to say a trade wasn't under one are rare (under 0.5% of mentions in 2015 Q2 and
    2025 Q2), so any mention counts as a plan."""
    if checkbox or any(_PLAN_MENTION.search(text) for text in texts):
        return Plan.PLAN
    return Plan.NO_PLAN if checkbox is False else Plan.NOT_STATED


def late(lines: Sequence[Line], filed: date) -> Late:
    dates = [line.transaction_date for line in lines if line.transaction_date is not None]
    if not lines:
        return Late.UNKNOWN
    if any(line.late for line in lines):
        return Late.LATE
    if dates and (filed - min(dates)).days > LATE_AFTER_DAYS:
        return Late.LATE
    return Late.ON_TIME if dates else Late.UNKNOWN


def owners(count: int) -> Owners:
    if count <= 0:
        return Owners.UNKNOWN
    return Owners.ONE if count == 1 else Owners.SEVERAL


def marks(
    lines: Sequence[Line],
    reporting_owners: Sequence[Owner],
    *,
    filed: date,
    checkbox: bool | None,
    texts: Iterable[str],
) -> Marks:
    """Every mark of one insider filing."""
    headline = trade(line.code for line in lines)
    return Marks(
        trade=headline,
        role=role(reporting_owners),
        value=value(lines, headline),
        holdings=holdings(lines, headline),
        plan=plan(checkbox, texts),
        late=late(lines, filed),
        owners=owners(len(reporting_owners)),
    )


def _headline_lines(lines: Sequence[Line], headline: Trade) -> list[Line]:
    return [
        line
        for line in lines
        if not line.derivative
        and _CODE_TRADES.get(line.code.strip().upper(), Trade.OTHER) is headline
    ]
