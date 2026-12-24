"""What tends to come after a filing like this one (ADR-0024, "What follows an unusual filing"):
for each kind of filing on the watchlist, which later filings came within 90 days more often, or
less often, than they usually do at large companies.

`timeline_follows.json` holds the counts, made by `filings-timeline follows` from the timeline
dataset (filings_timeline.follows has the method and the rules for what is listed). The API shows
them on unusual filings, where "unusual" alone doesn't say what it could mean. They are counts of
past filings by many companies, not a forecast for the company, and they're worded that way:

- Filings, never conduct: "an 8-K on a change in control (item 5.01) followed in 14% of cases",
  never "the company may be taken over".
- Each share beside the usual one, whole percentages, small ones as "under 1%".
- Never in alerts, and no list of companies by what may follow. Filings can be filtered to the
  marked ones (`marked_events`), newest first, never ordered by a share.
"""

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from functools import cache
from importlib.resources import files
from typing import Any, Literal

from filings_common.forecasts import filings as filings_of

FOLLOWS_FILE = "timeline_follows.json"


@dataclass(frozen=True)
class Kind:
    """Later filings counted together: any of `events` (timeline tokens)."""

    words: str  # one such filing, as it reads after "followed by"
    events: tuple[str, ...]


# What a reader could call a direction, chosen before counting. Left out: scheduled filings
# (annual and quarterly reports, results, the annual meeting's), which follow everything, and
# those that say little (8-K items 7.01 and 8.01, registrations, insiders' awards and tax).
KINDS: dict[str, Kind] = {
    "late report": Kind("a notice of a late report (NT 10-K or NT 10-Q)", ("NT 10-K", "NT 10-Q")),
    "amended report": Kind(
        "an amended annual or quarterly report (10-K/A or 10-Q/A)", ("10-K/A", "10-Q/A")
    ),
    "non-reliance": Kind(
        "an 8-K saying past financial statements can't be relied on (item 4.02)", ("8-K 4.02",)
    ),
    "auditor change": Kind("an 8-K on a change of auditor (item 4.01)", ("8-K 4.01",)),
    "listing notice": Kind(
        "an 8-K on a delisting notice, a missed listing rule, or a listing's transfer (item 3.01)",
        ("8-K 3.01",),
    ),
    "listing ends": Kind(
        "a notice ending a security's listing or registration (Form 25 or 15)",
        ("25-NSE", "25", "15-12B", "15-12G", "15-15D"),
    ),
    "bankruptcy": Kind("an 8-K on bankruptcy or receivership (item 1.03)", ("8-K 1.03",)),
    "debt due early": Kind("an 8-K on debt coming due early (item 2.04)", ("8-K 2.04",)),
    "restructuring": Kind("an 8-K on exit or restructuring costs (item 2.05)", ("8-K 2.05",)),
    "impairment": Kind("an 8-K on a material impairment (item 2.06)", ("8-K 2.06",)),
    "new debt": Kind("an 8-K on new debt (item 2.03)", ("8-K 2.03",)),
    "stock sold": Kind("an 8-K on an unregistered sale of stock (item 3.02)", ("8-K 3.02",)),
    "agreement": Kind("an 8-K on a new major agreement (item 1.01)", ("8-K 1.01",)),
    "agreement ends": Kind("an 8-K on a major agreement ending (item 1.02)", ("8-K 1.02",)),
    "deal completed": Kind("an 8-K on a completed acquisition or sale (item 2.01)", ("8-K 2.01",)),
    "merger": Kind(
        "a merger or tender offer filing (such as Form 425 or DEFM14A)",
        ("425", "DEFM14A", "PREM14A", "SC TO-T", "SC TO-C", "SC 14D9", "SC 13E3"),
    ),
    "control change": Kind("an 8-K on a change in control (item 5.01)", ("8-K 5.01",)),
    "shareholder campaign": Kind(
        "proxy material from a contested vote or a shareholder campaign (such as DFAN14A)",
        ("DFAN14A", "DEFC14A", "PREC14A", "PX14A6G"),
    ),
    "officer change": Kind(
        "an 8-K on directors or officers leaving or joining (item 5.02)", ("8-K 5.02",)
    ),
    "insider purchase": Kind("an insider's purchase (Form 4)", ("4 buy",)),
    "insider sale": Kind("an insider's sale (Form 4)", ("4 sell",)),
}

# 8-K items that say what the rest of the filing is about, the most telling first. An 8-K that
# reports one counts as that and nothing else: a company just bought reports the "completed
# acquisition" too (item 2.01), and then leaves the exchange, while its buyer, reporting the same
# item, doesn't.
DECISIVE = ("8-K 1.03", "8-K 5.01", "8-K 3.01")

# From this share of cases up, what came more often than usual is a direction worth a mark in
# lists (the website's ▲ line) and worth filtering by: `points_to`.
MARKED_FROM = 0.10

Direction = Literal["more", "less"]

# The filings counted, by event: 8-K items are worded as the forecasts word them.
_CASES = {
    "8-K": "8-Ks reporting nothing but exhibits",
    "8-K/A": "amended 8-Ks (8-K/A)",
    "4/A": "amended Form 4s (4/A)",
    "4 buy": "Form 4s reporting a purchase",
    "4 sell": "Form 4s reporting a sale",
    "4 gift": "Form 4s reporting a gift",
    "4 award": "Form 4s reporting an award",
    "4 exercise": "Form 4s reporting an option exercise",
    "4 tax": "Form 4s reporting shares withheld for tax",
    "4 none": "Form 4s reporting no transaction",
}


@dataclass(frozen=True)
class Following:
    """A kind of filing that came after more or less often than usual."""

    words: str
    direction: Direction
    share: float  # of the cases, with at least one within the horizon
    usual: float  # of large companies' stretches as long, with at least one


@dataclass(frozen=True)
class Follows:
    """What came after filings of one kind; `kinds` is empty when nothing stood out."""

    filings: str  # the filings counted, in words
    horizon_days: int
    since: date
    until: date
    cases: int
    companies: int
    kinds: tuple[Following, ...]


@cache
def _data() -> dict[str, Any]:
    source = files("filings_common").joinpath(FOLLOWS_FILE)
    data: dict[str, Any] = json.loads(source.read_text())
    return data


def counted_as(event: str, items: Iterable[str] = ()) -> str:
    """The event a filing is counted under: `event`, its most unusual, unless it is an 8-K that
    also reports (`items`: "5.01") a decisive one."""
    if not event.startswith("8-K "):
        return event
    reported = {event, *(f"8-K {item}" for item in items)}
    return next((decisive for decisive in DECISIVE if decisive in reported), event)


def after(event: str, items: Iterable[str] = ()) -> Follows | None:
    """What came after filings like the one whose most unusual event is `event` ("8-K 5.04",
    "4 buy") and which reports the 8-K `items`: those that came more often than usual first,
    each likeliest first. None when there were too few, or the kind mixes different news."""
    data = _data()
    event = counted_as(event, items)
    row = data["after"].get(event)
    if row is None:
        return None
    kinds = [
        Following(KINDS[k["kind"]].words, k["direction"], k["share"], k["usual"])
        for k in row["kinds"]
    ]
    return Follows(
        filings=_CASES.get(event) or filings_of(event),
        horizon_days=round(data["horizon_days"]),
        since=date.fromisoformat(data["since"]),
        until=date.fromisoformat(data["until"]),
        cases=row["cases"],
        companies=row["companies"],
        kinds=tuple(sorted(kinds, key=lambda k: (k.direction == "less", -k.share))),
    )


def points_to(found: Follows | None) -> Following | None:
    """The likeliest filing that came more often than usual, when it came in enough of the cases
    to give a direction (MARKED_FROM): what lists mark with an arrow."""
    if found is None or not found.kinds:
        return None
    top = found.kinds[0]  # those more often than usual come first, each likeliest first
    return top if top.direction == "more" and top.share >= MARKED_FROM else None


@cache
def marked_events() -> frozenset[str]:
    """The events (as `counted_as` gives them) that lists mark."""
    return frozenset(event for event in _data()["after"] if points_to(after(event)) is not None)
