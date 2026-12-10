"""A report on the timeline dataset (`report.md`), to check it before training on it: its size by
year and split, how often each event happens, what insider filings look like, the gaps between
events, and how much was left out or timed only by date."""

import json
import random
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

from filings_timeline.marks import Plan
from filings_timeline.vocab import ROUTINE, TEST_START, VALIDATION_START

EASTERN = ZoneInfo("America/New_York")
HOUR_SAMPLE = 200_000  # 8-Ks whose acceptance hour is shown (all of them would be slow)


def write_report(dataset: Path) -> Path:
    report = dataset / "report.md"
    report.write_text(render(dataset))
    return report


def render(dataset: Path) -> str:
    meta: dict[str, Any] = json.loads((dataset / "meta.json").read_text())
    companies: list[dict[str, Any]] = json.loads((dataset / "companies.json").read_text())
    with np.load(dataset / "events.npz") as saved:
        events = {name: saved[name] for name in saved.files}
    tokens: list[str] = meta["tokens"]
    counts = meta["counts"]
    time = events["time"]
    token = events["token"]
    company = events["company"]
    years = time.astype("datetime64[s]").astype("datetime64[Y]").astype(np.int64) + 1970
    insider = np.isin(token, [i for i, t in enumerate(tokens) if _is_insider(t)])
    routine = np.isin(token, [i for i, t in enumerate(tokens) if t in ROUTINE])
    validation = int(VALIDATION_START.timestamp())
    test = int(TEST_START.timestamp())
    split = np.where(time < validation, 0, np.where(time < test, 1, 2))

    out = [
        "# Timeline dataset report",
        "",
        f"Built {meta['built_at']} (vocabulary v{meta['vocab_version']}) from "
        f"{len(meta['sources'])} SEC files. Regenerate with `filings-timeline stats`.",
        "",
        "## Size",
        "",
        f"- **{counts['events']:,} events** from **{counts['companies']:,} companies**.",
        f"- Read {counts['insider_filings']:,} insider filings from {counts['issuers']:,} issuers.",
        *(f"- Left out: {reason}: {n:,}." for reason, n in counts["left_out"].items()),
        "",
        _table(
            ["Split", "Years", "Events", "Companies", "Non-routine events", "Insider events"],
            [
                [
                    name,
                    span,
                    f"{int((split == s).sum()):,}",
                    f"{len(np.unique(company[split == s])):,}",
                    _share(int((~routine & (split == s)).sum()), int((split == s).sum())),
                    _share(int((insider & (split == s)).sum()), int((split == s).sum())),
                ]
                for s, (name, span) in enumerate(
                    [("train", "2006-2021"), ("validation", "2022-2023"), ("test", "2024-")]
                )
            ],
        ),
        "",
        "## Events by year",
        "",
        _table(
            ["Year", "Events", "Company filings", "Insider filings", "Companies"],
            [
                [
                    str(year),
                    f"{int((years == year).sum()):,}",
                    f"{int(((years == year) & ~insider).sum()):,}",
                    f"{int(((years == year) & insider).sum()):,}",
                    f"{len(np.unique(company[years == year])):,}",
                ]
                for year in range(int(years.min()), int(years.max()) + 1)
            ],
        ),
        "",
        "## Events by type",
        "",
        "Routine types (left out of the evaluation gate) are marked R.",
        "",
        _token_table(tokens, token, company, len(time)),
        "",
        "## Companies",
        "",
        _company_lines(companies, company, time),
        "",
        "## Gaps between a company's consecutive events",
        "",
        _gap_lines(company, time),
        "",
        "## Insider filings",
        "",
        _insider_tables(meta, events, tokens),
        "",
        "## When 8-Ks are accepted (Eastern time)",
        "",
        "A check that acceptance times are read in the right time zone: 8-Ks should cluster",
        "before the open and after the close.",
        "",
        _hour_table(tokens, token, time),
        "",
        "## Forms left out (most frequent)",
        "",
        _table(
            ["Form", "Filings since 2006"],
            [[form, f"{n:,}"] for form, n in list(counts["forms_left_out"].items())[:30]],
        ),
        "",
    ]
    return "\n".join(out)


def _is_insider(token: str) -> bool:
    return token.split(" ")[0] in {"3", "3/A", "4", "4/A", "5", "5/A"}


def _token_table(tokens: Sequence[str], token: np.ndarray, company: np.ndarray, total: int) -> str:
    counts = np.bincount(token, minlength=len(tokens))
    rows = []
    for index in (int(i) for i in np.argsort(-counts, kind="stable")):
        name = tokens[index]
        n = int(counts[index])
        with_it = len(np.unique(company[token == index])) if n else 0
        rows.append(
            [
                name + (" R" if name in ROUTINE else ""),
                f"{n:,}",
                _share(n, total),
                f"{with_it:,}",
            ]
        )
    return _table(["Event", "Count", "Share", "Companies"], rows)


def _company_lines(companies: list[dict[str, Any]], company: np.ndarray, time: np.ndarray) -> str:
    per_company = np.bincount(company)
    first = np.full(len(per_company), np.iinfo(np.int64).max)
    last = np.zeros(len(per_company), dtype=np.int64)
    np.minimum.at(first, company, time)
    np.maximum.at(last, company, time)
    years = (last - first) / (365.25 * 86400)
    still = sum(c["last"] >= "2026-01-01" for c in companies)
    p = np.percentile
    return "\n".join(
        [
            f"- Events per company: median {p(per_company, 50):,.0f}, "
            f"10th percentile {p(per_company, 10):,.0f}, 90th {p(per_company, 90):,.0f}, "
            f"most {per_company.max():,}.",
            f"- Years of history: median {p(years, 50):.1f}, 10th percentile {p(years, 10):.1f}.",
            f"- {still:,} of {len(companies):,} companies filed in 2026; the rest stopped earlier"
            " (acquired, delisted, gone private or bankrupt).",
        ]
    )


def _gap_lines(company: np.ndarray, time: np.ndarray) -> str:
    same = company[1:] == company[:-1]
    gaps = (time[1:] - time[:-1])[same]
    if not len(gaps):
        return "- No gaps (every company has one event)."
    zero = int((gaps == 0).sum())
    positive = gaps[gaps > 0] / 86400
    return "\n".join(
        [
            f"- {_share(zero, len(gaps))} of gaps are zero: events of the same filing (an 8-K's"
            " items) or filings accepted in the same second.",
            f"- The others: median {np.median(positive):.1f} days, 90th percentile"
            f" {np.percentile(positive, 90):.1f} days, 99th {np.percentile(positive, 99):.0f}"
            " days.",
        ]
    )


def _insider_tables(meta: dict[str, Any], events: dict[str, np.ndarray], tokens: list[str]) -> str:
    """For each Form 4 trade kind, how its marks are spread."""
    parts = []
    trades = [i for i, t in enumerate(tokens) if t.startswith("4 ")]
    form4 = np.isin(events["token"], trades)
    if not form4.any():
        return "No Form 4 events."
    names = meta["marks"]
    for column in ("role", "value", "holdings", "plan", "late", "owners"):
        rows = []
        for index in trades:
            selected = events["token"] == index
            n = int(selected.sum())
            if not n:
                continue
            values = np.bincount(events[column][selected], minlength=len(names[column]))
            rows.append([tokens[index], f"{n:,}", *(_share(int(v), n) for v in values)])
        parts += [f"**{column}**", "", _table(["Form 4", "Count", *names[column]], rows), ""]
    sales = form4 & (events["token"] == tokens.index("4 sell"))
    plan, time = events["plan"][sales], events["time"][sales]
    # Form 4 has had a 10b5-1 checkbox since April 2023; before, only footnotes say so.
    checkbox = int(datetime(2023, 4, 1, tzinfo=UTC).timestamp())
    for label, selected in (("before April 2023", time < checkbox), ("since", time >= checkbox)):
        n = int(selected.sum())
        counts = np.bincount(plan[selected], minlength=len(Plan))
        parts.append(
            f"- Sales {label}: {_share(int(counts[Plan.PLAN]), n)} under a 10b5-1 plan,"
            f" {_share(int(counts[Plan.NO_PLAN]), n)} marked as not under one,"
            f" {_share(int(counts[Plan.NOT_STATED]), n)} not stated."
        )
    return "\n".join(parts)


def _hour_table(tokens: Sequence[str], token: np.ndarray, time: np.ndarray) -> str:
    eight_k = np.flatnonzero(
        np.isin(token, [i for i, t in enumerate(tokens) if t.startswith("8-K")])
    )
    if not len(eight_k):
        return "No 8-Ks."
    rng = random.Random(0)
    sample = rng.sample(list(eight_k), min(HOUR_SAMPLE, len(eight_k)))
    hours = np.bincount(
        [datetime.fromtimestamp(int(time[i]), UTC).astimezone(EASTERN).hour for i in sample],
        minlength=24,
    )
    return _table(
        ["Hour (ET)", "8-K events"],
        [[f"{h:02d}:00", _share(int(hours[h]), len(sample))] for h in range(24) if hours[h]],
    )


def _share(part: int, whole: int) -> str:
    return f"{100 * part / whole:.1f}%" if whole else "-"


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join(lines)
