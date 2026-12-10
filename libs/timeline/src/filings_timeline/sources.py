"""The SEC bulk files the timeline dataset is built from, and downloading them.

- The submissions archive: every company's filing list, as SEC's submissions API serves it, in
  one zip rebuilt nightly (about 1.6 GB).
- The insider transactions data sets: one zip per quarter since 2006, linked from SEC's page,
  whose links have moved between folders over the years (so they are read from the page).

Every request goes through the shared EDGAR client: about 85 in all, instead of one per company.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin

from filings_common.edgar import SEC_WWW, EdgarClient

INSIDER_PAGE = f"{SEC_WWW}/data-research/sec-markets-data/insider-transactions-data-sets"
SUBMISSIONS_ARCHIVE = f"{SEC_WWW}/Archives/edgar/daily-index/bulkdata/submissions.zip"

_QUARTER_LINK = re.compile(r'href="([^"]*/(\d{4}q[1-4])_form345\.zip)"', re.IGNORECASE)


@dataclass(frozen=True)
class RawFiles:
    """Where the downloads live: `<data dir>/raw`."""

    root: Path

    @property
    def submissions(self) -> Path:
        return self.root / "submissions.zip"

    @property
    def insiders(self) -> Path:
        return self.root / "insiders"

    def quarter(self, quarter: str) -> Path:
        return self.insiders / f"{quarter}_form345.zip"

    def quarters(self) -> list[Path]:
        """The downloaded quarters, oldest first."""
        return sorted(self.insiders.glob("*_form345.zip"))


@dataclass
class Downloaded:
    fetched: list[str] = field(default_factory=list)
    kept: int = 0
    bytes: int = 0


def insider_quarters(page: str) -> dict[str, str]:
    """The quarters the insider data sets page links to ("2006q1"), with their URLs, oldest
    first."""
    links = {
        match[2].lower(): urljoin(INSIDER_PAGE, match[1]) for match in _QUARTER_LINK.finditer(page)
    }
    return dict(sorted(links.items()))


def download(
    client: EdgarClient,
    raw: RawFiles,
    *,
    refresh: bool = False,
    log: Callable[[str], None] = print,
) -> Downloaded:
    """Fetch whatever isn't downloaded yet. `refresh` fetches the submissions archive and the
    newest quarter again, the two files SEC updates."""
    raw.insiders.mkdir(parents=True, exist_ok=True)
    result = Downloaded()
    quarters = insider_quarters(client.get(INSIDER_PAGE).text)
    if not quarters:
        raise RuntimeError(f"no quarterly files linked from {INSIDER_PAGE}: has the page changed?")
    newest = next(reversed(quarters))
    wanted = [
        (url, raw.quarter(quarter), refresh and quarter == newest)
        for quarter, url in quarters.items()
    ]
    wanted.append((SUBMISSIONS_ARCHIVE, raw.submissions, refresh))
    for url, path, again in wanted:
        if path.exists() and not again:
            result.kept += 1
            continue
        size = client.download(url, path)
        result.fetched.append(path.name)
        result.bytes += size
        log(f"{path.name}: {size / 1e6:,.1f} MB")
    return result
