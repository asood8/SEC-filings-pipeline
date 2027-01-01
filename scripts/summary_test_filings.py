"""Choose and fetch the 8-Ks of the summary test set (ADR-0025, step 1).

    uv run python scripts/summary_test_filings.py choose --out chosen.json
    uv run python scripts/summary_test_filings.py fetch chosen.json --out cases.jsonl

`choose` lists the 8-Ks and 8-K/As production has collected (the public API, read-only) and draws
150 filed from November 1, 2026 on, at most one per company. The draw goes through STRATA in
order, so the rarer items are over-represented, and has a fixed seed: the same filings give the
same choice. Filings already labeled in config/summary_eval.json are left out.

`fetch` downloads each chosen filing from SEC (its list of documents, the 8-K, its EX-99
exhibits) through the shared EDGAR client, so Valkey must be running (`make up`), and parses it
with the production parser. It writes one JSON object per line, what `filings-benchmark --cases`
reads to build exactly the prompt the summarizer would. Nothing touches the databases, the object
store, or any topic. An interrupted run goes on where it stopped.
"""

import argparse
import json
import random
import sys
import time
import urllib.parse
import urllib.request
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

import redis

from filings_common.amendments import is_amendment
from filings_common.config import EdgarSettings, RedisSettings
from filings_common.edgar import EdgarClient, archive_url
from filings_common.parsed import ITEM_TITLES
from filings_discovery.exhibits import ex99_exhibits, index_headers_url, parse_index_headers
from filings_parser import form8k
from filings_parser.documents import RawExhibit

REPO = Path(__file__).resolve().parents[1]
DEVELOPMENT_SET = REPO / "config" / "summary_eval.json"
API = "https://api.filingwire.app/filings"
SINCE = "2026-11-01"
SEED = 25  # the ADR's number

RARE_ITEMS = frozenset(
    ["1.02", "1.03", "1.05", "2.01", "2.04", "2.05", "2.06", "3.01", "3.02", "3.03", "5.01"]
)
# What to draw, in this order: a name, how many, and the items any of which qualifies (None: any
# filing). Amendments have a stratum of their own and aren't drawn in the others.
AMENDMENTS = "amendments"
STRATA: tuple[tuple[str, int, frozenset[str] | None], ...] = (
    (AMENDMENTS, 6, None),
    ("rare events", 36, RARE_ITEMS),
    ("votes", 14, frozenset(["5.07"])),
    ("bylaws and blackouts", 8, frozenset(["5.03", "5.04"])),
    ("officers and directors", 34, frozenset(["5.02"])),
    ("agreements and debt", 16, frozenset(["1.01", "2.03"])),
    ("results", 18, frozenset(["2.02"])),
    ("anything else", 18, None),
)
ITEMS = tuple(sorted(ITEM_TITLES))

Row = dict[str, Any]  # a filing as the API lists it, plus "items"


def _page(params: Mapping[str, str | int]) -> dict[str, Any]:
    # The API's host refuses Python's default User-Agent.
    request = urllib.request.Request(
        f"{API}?{urllib.parse.urlencode(params)}", headers={"User-Agent": "filingwire-scripts"}
    )
    for attempt in range(5):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                page: dict[str, Any] = json.load(response)
                return page
        except OSError:
            if attempt == 4:
                raise
            time.sleep(2 * (attempt + 1))
    raise AssertionError("unreachable")


def _listed(**params: str | int) -> Iterable[Row]:
    cursor: str | None = None
    while True:
        page = _page({**params, "limit": 100, **({"cursor": cursor} if cursor else {})})
        yield from page["items"]
        cursor = page["next_cursor"]
        if cursor is None:
            return


def collected(since: str = SINCE) -> list[Row]:
    """Every 8-K and 8-K/A production has from `since` on, with the items it reports."""
    rows: dict[str, Row] = {
        row["accession_no"]: {**row, "items": []} for row in _listed(form_type="8-K", since=since)
    }
    for item in ITEMS:
        for row in _listed(form_type="8-K", since=since, item=item):
            if row["accession_no"] in rows:
                rows[row["accession_no"]]["items"].append(item)
    return list(rows.values())


def choose(
    rows: Iterable[Row],
    *,
    exclude: Iterable[str] = (),
    strata: Sequence[tuple[str, int, frozenset[str] | None]] = STRATA,
    seed: int = SEED,
) -> list[Row]:
    """Draw each stratum's filings in turn, never a second one of a company. Each chosen row gets
    its stratum's name. A stratum with too few companies left gives its places to the last one."""
    rng = random.Random(seed)
    excluded = set(exclude)
    pool = sorted(
        (r for r in rows if r["accession_no"] not in excluded), key=lambda r: str(r["accession_no"])
    )
    chosen: list[Row] = []
    companies: set[int] = set()
    missing = 0
    for index, (name, count, items) in enumerate(strata):
        wanted = count + (missing if index == len(strata) - 1 else 0)
        candidates = [
            row
            for row in pool
            if is_amendment(row["form_type"]) == (name == AMENDMENTS)
            and (items is None or items.intersection(row["items"]))
        ]
        rng.shuffle(candidates)
        drawn = 0
        for row in candidates:
            if drawn == wanted:
                break
            if row["cik"] not in companies:
                companies.add(row["cik"])
                chosen.append({**row, "stratum": name})
                drawn += 1
        missing += count - drawn if index < len(strata) - 1 else 0
    return chosen


def fetch(edgar: EdgarClient, row: Row) -> dict[str, Any]:
    """One filing, downloaded and parsed as discovery and the parser do it."""
    cik, accession_no, form_type = row["cik"], row["accession_no"], row["form_type"]
    documents = parse_index_headers(edgar.get(index_headers_url(cik, accession_no)).text)
    primary = next(d for d in documents if d.type.upper() == form_type)
    raw = edgar.get(archive_url(cik, accession_no, primary.filename)).content
    exhibits = [
        RawExhibit(
            d.type.upper(),
            d.filename,
            d.description,
            edgar.get(archive_url(cik, accession_no, d.filename)).content,
        )
        for d in ex99_exhibits(documents)
    ]
    parse = form8k.parse_amendment if is_amendment(form_type) else form8k.parse
    return {
        "accession_no": accession_no,
        "form_type": form_type,
        "company_name": row["company_name"],
        "ticker": row["ticker"],
        "filed_at": row["filed_at"],
        "amends_filed_at": row["amends_filed_at"],
        "parsed": parse(raw, exhibits),
    }


def _labeled(path: Path) -> list[str]:
    return [f["accession_no"] for f in json.loads(path.read_text(encoding="utf-8"))["filings"]]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    choosing = commands.add_parser("choose", help="draw the filings")
    choosing.add_argument("--out", type=Path, required=True)
    fetching = commands.add_parser("fetch", help="download and parse the drawn filings")
    fetching.add_argument("chosen", type=Path)
    fetching.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    if args.command == "choose":
        rows = choose(collected(), exclude=_labeled(DEVELOPMENT_SET))
        args.out.write_text(json.dumps(rows, indent=1), encoding="utf-8")
        for name, count, _ in STRATA:
            print(f"{name}: {sum(r['stratum'] == name for r in rows)} of {count}")
        print(f"{len(rows)} filings")
        return 0

    chosen: list[Row] = json.loads(args.chosen.read_text(encoding="utf-8"))
    done = set()
    if args.out.exists():
        with args.out.open(encoding="utf-8") as lines:
            done = {json.loads(line)["accession_no"] for line in lines}
    failed = 0
    redis_client = redis.Redis.from_url(RedisSettings().redis_url)
    with (
        EdgarClient.from_settings(EdgarSettings(), redis_client) as edgar,
        args.out.open("a", encoding="utf-8") as out,
    ):
        for row in chosen:
            if row["accession_no"] in done:
                continue
            try:
                case = fetch(edgar, row)
            except Exception as exc:  # one bad filing mustn't stop the rest; it is reported
                print(f"{row['accession_no']}: {exc!r}", file=sys.stderr)
                failed += 1
                continue
            out.write(json.dumps(case) + "\n")
            out.flush()
    print(f"{len(chosen) - failed} of {len(chosen)} filings in {args.out}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
