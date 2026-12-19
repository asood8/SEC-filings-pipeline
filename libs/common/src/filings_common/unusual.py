"""Unusual filings (ADR-0024, phase 4): the timeline model's scores in words, and which filings
count as unusual.

The parser saves each filing's score as numbers (`timeline_scores`, by `filings_timeline.score`).
The API words them when they're read, so a change of wording ships with a deploy instead of a
rescoring of every filing.

**The thresholds.** A filing's percentile compares it with all of its company's recent filings,
most of them Form 4s, so 8-Ks rank higher by nature: in production's first 90 days of scores,
13% of 8-Ks and 3% of Form 4s were at or above the 95th percentile. Each form has its own
threshold so that each flags a similar share: by those scores (the 8-K share extrapolated from the
dev database), about two filings a day across the 499 watchlist companies, one or two a year for
a typical company. Amendments count as their form; they are rare,
so they often clear it (most 8-K/As and about half of the 4/As in those 90 days).

A filing without a percentile (fewer than 20 earlier filings to compare it with) is never unusual:
its surprise alone, measured against a nearly empty history, means nothing (ADR-0024, "Phase 3 in
production").
"""

import math

import sqlalchemy as sa

from filings_common.amendments import base_form, matching_forms
from filings_common.db import Filing, TimelineScore
from filings_common.parsed import ITEM_TITLES

# A filing is unusual at or above its form's percentile (amendments as their form). The website's
# About page states them too (a test checks it).
UNUSUAL_FROM: dict[str, float] = {"8-K": 0.99, "4": 0.95}

YEAR_DAYS = 365.25  # as filings_timeline.timeline.YEAR_DAYS
# The training data covers 2006 to 2026: a rate rarer than once a century is the model
# extrapolating, and its exact figure (once every 54 million years, say) means nothing.
CENTURY_YEARS = 100

_FORM4_KINDS = {
    "buy": "purchase",
    "sell": "sale",
    "gift": "gift",
    "award": "award",
    "exercise": "option exercise",
    "tax": "tax withholding",
    "other": "transaction",
    "none": "filing",
}


def is_unusual(form_type: str, percentile: float | None) -> bool:
    """Whether a filing of `form_type` with this percentile counts as unusual."""
    threshold = UNUSUAL_FROM.get(base_form(form_type))
    return threshold is not None and percentile is not None and percentile >= threshold


def unusual_clause() -> sa.ColumnElement[bool]:
    """`is_unusual` in SQL, for a query that joins `timeline_scores` to `filings`."""
    return sa.or_(
        *(
            sa.and_(
                Filing.form_type.in_(matching_forms(form)), TimelineScore.percentile >= threshold
            )
            for form, threshold in UNUSUAL_FROM.items()
        )
    )


def thresholds_in_words() -> str:
    """ "the 99th percentile for 8-Ks, the 95th percentile for Form 4s", for documentation."""
    names = {"8-K": "8-Ks", "4": "Form 4s"}
    return ", ".join(
        f"the {round(threshold * 100)}th percentile for {names[form]}"
        for form, threshold in UNUSUAL_FROM.items()
    )


def describe(token: str) -> str:
    """The event in words: "an 8-K, item 5.02 (Departure of ...)", "a Form 4 sale"."""
    if token.startswith("8-K "):
        item = token.removeprefix("8-K ")
        title = ITEM_TITLES.get(item)
        return f"an 8-K, item {item}" + (f" ({title})" if title else "")
    if token.startswith("4 "):
        return f"a Form 4 {_FORM4_KINDS.get(token.removeprefix('4 '), 'filing')}"
    return f"a Form {token}"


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
    """ "An 8-K, item 3.02 (...): at that moment the model expected about one every 10 years,
    more unusual than 99% of the company's 127 filings before." """
    text = describe(token)
    said = (
        f"{text[0].upper()}{text[1:]}: at that moment the model expected {expected_rate(per_year)}"
    )
    if percentile is None:
        return said + "."
    return f"{said}, {compared_with(percentile, compared)}."
