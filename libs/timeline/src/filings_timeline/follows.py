"""What tends to follow each kind of filing at large companies (ADR-0024, "What follows an
unusual filing"): `filings-timeline follows` counts it in the dataset and writes
`filings_common/timeline_follows.json`, which the API reads. Counting, no model.

**A case** is a company's first filing of a kind in at least a year (a Form 4 by its trade, an 8-K
by each item it reports), like the filings the timeline model calls unusual: rare for their
company. So a company counts at most once a year for a kind, and a busy one doesn't drown the rest.
An 8-K reporting several items is a case of each, unless one of them says what the others are
about (`filings_common.follows.DECISIVE`: a bankruptcy, a change in control, a delisting notice):
then it is a case of that one alone. Without this, 8-Ks on completed acquisitions looked likely
to be followed by the end of a listing: 17% were, but it was 89% of those that also reported
such an item (mostly by the company acquired) and 3%, the usual share, of the rest.

**What followed** is at least one filing of a later kind (`filings_common.follows.KINDS`) more
than a day and at most 90 days after: a filing the same day is usually the same news.

**Usually** is the share of large companies' 90-day stretches, one starting every 30 days, with
at least one such filing.

**Large companies**, because the watchlist is made of them and a small company's filings are
followed by very different ones (a late report comes in 10% of all companies' stretches, 1% of
large ones'). Today's watchlist can't be the sample: it is made of companies that did well. A
company counts as large for three years after an S-3ASR, the registration only "well-known
seasoned issuers" may use (about $700 million of stock in public hands), so it is judged by its
size at the time, whatever became of it.

**What is listed** (`stands_out`): only clear differences, picked on the training years
(2006-2021) and still there in the validation years (2022-2023). The numbers shown are both
periods' together. The test years aren't used.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import numpy as np

from filings_common.follows import DECISIVE, KINDS
from filings_timeline.timeline import YEAR_DAYS, Timeline
from filings_timeline.vocab import START

METHOD_VERSION = 1
HORIZON = 90.0  # days
GAP = 1.0  # days after the filing that don't count
STRETCH_EVERY = 30.0  # days between the starts of the stretches "usually" counts
LARGE_FORM = "S-3ASR"
LARGE_FOR = 3 * YEAR_DAYS  # how long a shelf registration lasts

# Kinds whose counts would describe some of their filings and mislead about the rest: Form 4s of
# another kind of transaction (codes D, J and others: often shares given up when the company is
# bought, but also a founder moving shares to a trust), and 8-Ks on a major agreement (a merger's,
# but also a loan's).
MIXED = frozenset({"4 other", "8-K 1.01"})

MIN_CASES = 100  # in the training years; with fewer, nothing is said about the kind
MIN_CHECKED = 10  # cases in the validation years
MIN_FOLLOWED = 10  # cases followed (or, for "less", expected to be)
MIN_SHARE = 0.05  # of the cases (or, for "less", usually)
ODDS = 2.0  # how far the odds are from usual, at least
OWN_ODDS = 1.5  # ... from what is usual for the same companies
SURE_ODDS = 1.5  # ... at the near end of the 95% interval
CHECK_ODDS = 1.5  # ... in the validation years
RESAMPLES = 1000


@dataclass(frozen=True)
class Cases:
    """One kind of filing's cases, by company."""

    cases: np.ndarray  # (companies,)
    followed: np.ndarray  # (companies, kinds): cases followed by each kind
    own: np.ndarray  # (companies, kinds): cases expected to be, at the company's own usual share

    @property
    def n(self) -> int:
        return int(self.cases.sum())

    @property
    def share(self) -> np.ndarray:
        result: np.ndarray = self.followed.sum(axis=0) / self.n
        return result

    @property
    def own_usual(self) -> np.ndarray:
        result: np.ndarray = self.own.sum(axis=0) / self.n
        return result

    def interval(self) -> tuple[np.ndarray, np.ndarray]:
        """The share's 95% interval, by resampling companies: one company's cases resemble
        each other."""
        rng = np.random.default_rng(0)
        k = len(self.cases)
        draws = rng.multinomial(k, np.full(k, 1 / k), size=RESAMPLES)
        shares = (draws @ self.followed) / np.maximum(draws @ self.cases, 1)[:, None]
        low, high = np.percentile(shares, [2.5, 97.5], axis=0)
        return low, high


@dataclass(frozen=True)
class Counts:
    after: dict[str, Cases]
    usual: np.ndarray  # (kinds,)
    stretches: int


def is_trigger(token: str) -> bool:
    """The filings the site collects, Forms 4 and 8-K and their amendments, but not the kinds
    that mix different news (`MIXED`)."""
    if token in MIXED:
        return False
    return token in {"8-K", "8-K/A", "4/A"} or token.startswith(("8-K ", "4 "))


def count(timeline: Timeline, start: float, end: float) -> Counts:
    """The cases and stretches of [start, end), all of whose 90 days are within it."""
    names = np.array(timeline.tokens)
    kinds = [np.isin(names, k.events)[timeline.token] for k in KINDS.values()]
    large_form = timeline.token_id(LARGE_FORM)
    triggers = {i for i, token in enumerate(timeline.tokens) if is_trigger(token)}
    found: dict[int, list[tuple[int, np.ndarray, np.ndarray]]] = {}
    had, stretches = np.zeros(len(kinds)), 0
    for c in range(timeline.companies):
        s, e = int(timeline.starts[c]), int(timeline.starts[c + 1])
        days, token = timeline.days[s:e], timeline.token[s:e]
        shelf = days[token == large_form]
        if not len(shelf):
            continue
        later = [days[kind[s:e]] for kind in kinds]
        # An 8-K's items share its time.
        decided = [days[token == timeline.token_id(d)] for d in DECISIVE]
        grid = np.arange(max(start, days[0]), end - HORIZON, STRETCH_EVERY)
        grid = grid[_any_in(days, grid - YEAR_DAYS, grid) & _large(shelf, grid)]
        if not len(grid):
            continue
        usual = _followed(later, grid)
        had += usual.sum(axis=0)
        stretches += len(grid)
        for kind_id in triggers.intersection(token.tolist()):
            at = _first_in_a_year(days, days[token == kind_id])
            at = at[(at >= start) & (at < end - HORIZON)]
            at = at[_large(shelf, at)]
            name = timeline.tokens[kind_id]
            if name.startswith("8-K "):
                rank = DECISIVE.index(name) if name in DECISIVE else len(DECISIVE)
                at = at[~np.isin(at, np.concatenate([[], *decided[:rank]]))]
            if len(at):
                followed = _followed(later, at).sum(axis=0)
                own = usual.mean(axis=0) * len(at)
                found.setdefault(kind_id, []).append((len(at), followed, own))
    return Counts(
        after={
            timeline.tokens[kind_id]: Cases(
                np.array([r[0] for r in rows]),
                np.array([r[1] for r in rows], dtype=np.float64),
                np.array([r[2] for r in rows]),
            )
            for kind_id, rows in sorted(found.items())
        },
        usual=had / max(stretches, 1),
        stretches=stretches,
    )


def _any_in(sorted_days: np.ndarray, after: np.ndarray, until: np.ndarray) -> np.ndarray:
    """Whether any of `sorted_days` is in (after, until], for each pair."""
    result: np.ndarray = np.searchsorted(sorted_days, until, "right") > np.searchsorted(
        sorted_days, after, "right"
    )
    return result


def _large(shelf: np.ndarray, at: np.ndarray) -> np.ndarray:
    return _any_in(shelf, at - LARGE_FOR, at)


def _followed(later: Sequence[np.ndarray], at: np.ndarray) -> np.ndarray:
    return np.stack([_any_in(days, at + GAP, at + HORIZON) for days in later], axis=1)


def _first_in_a_year(days: np.ndarray, at: np.ndarray) -> np.ndarray:
    """Of the days `at` a kind was filed, those at least a year after the one before and after
    the company's first event (earlier ones could have come before the data starts)."""
    at = np.unique(at)
    before = np.concatenate([[days[0]], at[:-1]])
    result: np.ndarray = at[at - before >= YEAR_DAYS]
    return result


def _odds_ratio(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = (a * (1 - b)) / ((1 - a) * b)
    result: np.ndarray = np.where(np.isnan(ratio), 1.0, ratio)
    return result


def stands_out(
    train: Cases, usual: np.ndarray, check: Cases, check_usual: np.ndarray
) -> np.ndarray:
    """(kinds,): 1 for the kinds that followed clearly more often than usual, -1 for clearly
    less often, 0 for the rest."""
    share, own = train.share, train.own_usual
    low, high = train.interval()
    checked = _odds_ratio(check.share, check_usual)
    more = (
        (train.followed.sum(axis=0) >= MIN_FOLLOWED)
        & (share >= MIN_SHARE)
        & (_odds_ratio(share, usual) >= ODDS)
        & (_odds_ratio(share, own) >= OWN_ODDS)
        & (_odds_ratio(low, usual) >= SURE_ODDS)
        & (checked >= CHECK_ODDS)
    )
    less = (
        (usual * train.n >= MIN_FOLLOWED)
        & (usual >= MIN_SHARE)
        & (_odds_ratio(share, usual) <= 1 / ODDS)
        & (_odds_ratio(share, own) <= 1 / OWN_ODDS)
        & (_odds_ratio(high, usual) <= 1 / SURE_ODDS)
        & (checked <= 1 / CHECK_ODDS)
    )
    direction: np.ndarray = more.astype(np.int64) - less.astype(np.int64)
    return direction


def build(timeline: Timeline) -> dict[str, Any]:
    """`timeline_follows.json`: every kind with enough cases, and what stood out after it."""
    train = count(timeline, 0.0, timeline.validation_start)
    check = count(timeline, timeline.validation_start, timeline.test_start)
    both = count(timeline, 0.0, timeline.test_start)
    names = list(KINDS)
    after = {}
    for token, cases in train.after.items():
        checked = check.after.get(token)
        if cases.n < MIN_CASES or checked is None or checked.n < MIN_CHECKED:
            continue
        direction = stands_out(cases, train.usual, checked, check.usual)
        shown = both.after[token]
        after[token] = {
            "cases": shown.n,
            "companies": len(shown.cases),
            "kinds": [
                {
                    "kind": names[j],
                    "direction": "more" if direction[j] > 0 else "less",
                    "share": round(float(shown.share[j]), 4),
                    "usual": round(float(both.usual[j]), 4),
                    "trained": _period(cases, train.usual, j),
                    "checked": _period(checked, check.usual, j),
                }
                for j in np.flatnonzero(direction).tolist()
            ],
        }
    return {
        "method_version": METHOD_VERSION,
        "horizon_days": HORIZON,
        "since": _date(0.0),
        "until": _date(timeline.test_start),
        "checked_since": _date(timeline.validation_start),
        "stretches": both.stretches,
        "after": after,
    }


def _period(cases: Cases, usual: np.ndarray, kind: int) -> dict[str, Any]:
    return {
        "cases": cases.n,
        "followed": int(cases.followed[:, kind].sum()),
        "usual": round(float(usual[kind]), 4),
    }


def _date(days: float) -> str:
    return (START + timedelta(days=days)).date().isoformat()


def render(data: Mapping[str, Any]) -> str:
    """A markdown table of `build`'s result."""
    lines = [
        f"After a large company's first filing of a kind in a year, {data['since']} to "
        f"{data['until']}: what came within {data['horizon_days']:.0f} days clearly more or less "
        "often than usual.",
        "",
        "| After | Cases | Followed by | Share | Usually | 2006-2021 | 2022-2023 |",
        "|---|---:|---|---:|---:|---:|---:|",
    ]
    quiet = []
    for token, row in data["after"].items():
        if not row["kinds"]:
            quiet.append(f"{token} ({row['cases']:,})")
        for i, k in enumerate(row["kinds"]):
            periods = [
                f"{p['followed']}/{p['cases']} ({p['usual']:.1%})"
                for p in (k["trained"], k["checked"])
            ]
            lines.append(
                f"| {token if i == 0 else ''} | {format(row['cases'], ',') if i == 0 else ''} "
                f"| {'less: ' if k['direction'] == 'less' else ''}{k['kind']} "
                f"| {k['share']:.1%} | {k['usual']:.1%} | {' | '.join(periods)} |"
            )
    return "\n".join([*lines, "", f"Nothing stood out after: {', '.join(quiet)}.", ""])


def write(data: Mapping[str, Any]) -> str:
    return json.dumps(data, indent=1) + "\n"
