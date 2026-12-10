from pathlib import Path

import httpx2
import pytest

from filings_timeline.sources import (
    INSIDER_PAGE,
    SUBMISSIONS_ARCHIVE,
    RawFiles,
    download,
    insider_quarters,
)

# Links as SEC's page has them: the files moved folders in 2026.
PAGE = """
<a href="/files/structureddata/data/insider-transactions-data-sets/2006q2_form345.zip">2006 Q2</a>
<a href="/files/structureddata/data/insider-transactions-data-sets/2006q1_form345.zip">2006 Q1</a>
<a href="/files/datastandardsinnovation/data/insider-transactions-data-sets/2026q3_form345.zip">
<a href="/files/insider_transactions_readme.pdf">readme</a>
"""


def test_quarters_are_read_from_the_page_oldest_first() -> None:
    quarters = insider_quarters(PAGE)
    assert list(quarters) == ["2006q1", "2006q2", "2026q3"]
    assert quarters["2026q3"] == (
        "https://www.sec.gov/files/datastandardsinnovation/data/"
        "insider-transactions-data-sets/2026q3_form345.zip"
    )


class FakeClient:
    """The EDGAR client's two calls, recording what was fetched."""

    def __init__(self, page: str = PAGE) -> None:
        self.page = page
        self.downloads: list[str] = []

    def get(self, url: str) -> httpx2.Response:
        assert url == INSIDER_PAGE
        return httpx2.Response(200, text=self.page)

    def download(self, url: str, path: Path) -> int:
        self.downloads.append(url.rsplit("/", 1)[-1])
        path.write_bytes(b"zip")
        return 3


def test_download_fetches_whatever_is_missing(tmp_path: Path) -> None:
    raw = RawFiles(tmp_path)
    raw.insiders.mkdir()
    raw.quarter("2006q1").write_bytes(b"already here")
    client = FakeClient()
    result = download(client, raw, log=lambda _: None)  # type: ignore[arg-type]
    assert client.downloads == [
        "2006q2_form345.zip",
        "2026q3_form345.zip",
        SUBMISSIONS_ARCHIVE.rsplit("/", 1)[-1],
    ]
    assert (result.kept, result.bytes) == (1, 9)
    assert raw.quarter("2006q1").read_bytes() == b"already here"


def test_refresh_fetches_again_the_two_files_sec_updates(tmp_path: Path) -> None:
    raw = RawFiles(tmp_path)
    client = FakeClient()
    download(client, raw, log=lambda _: None)  # type: ignore[arg-type]
    client.downloads.clear()
    download(client, raw, refresh=True, log=lambda _: None)  # type: ignore[arg-type]
    assert client.downloads == ["2026q3_form345.zip", "submissions.zip"]


def test_a_page_without_links_stops_the_download(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="has the page changed"):
        download(FakeClient(page="<html></html>"), RawFiles(tmp_path))  # type: ignore[arg-type]
