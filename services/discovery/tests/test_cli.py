import logging
import os
import signal
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker

from filings_common.db import Company, session_factory
from filings_common.edgar import EdgarClient
from filings_discovery import cli
from filings_discovery.cli import main
from filings_discovery.config import DiscoverySettings
from filings_discovery.transcripts import FetchReport


@pytest.fixture(autouse=True)
def restore_sigterm() -> Iterator[None]:
    """main() installs a SIGTERM handler: keep it out of the other tests."""
    previous = signal.getsignal(signal.SIGTERM)
    yield
    signal.signal(signal.SIGTERM, previous)


def test_missing_watchlist_fails_before_any_network_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DISCOVERY_WATCHLIST_PATH", str(tmp_path / "missing.toml"))
    assert main(["load-companies"]) == 2


class FakeTelemetry:
    def __init__(self) -> None:
        self.shut_down = False
        self.sigterm_handler_while_exporting: object = None

    def shutdown(self) -> None:
        self.shut_down = True
        self.sigterm_handler_while_exporting = signal.getsignal(signal.SIGTERM)


def test_sigterm_stops_a_run_but_still_exports_its_telemetry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    telemetry = FakeTelemetry()
    monkeypatch.setattr(cli, "setup_telemetry", lambda name: telemetry)

    def slow_run(command: str) -> int:
        os.kill(os.getpid(), signal.SIGTERM)  # as Kubernetes at the job's deadline
        time.sleep(5)  # interrupted by the handler
        raise AssertionError("SIGTERM did not stop the run")

    monkeypatch.setattr(cli, "_run", slow_run)
    start = time.monotonic()
    with pytest.raises(SystemExit) as exited:
        main(["run"])
    assert exited.value.code == 128 + signal.SIGTERM
    assert time.monotonic() - start < 2
    assert telemetry.shut_down  # the spans buffered so far were exported...
    # ...and a second SIGTERM couldn't have interrupted that (it is ignored, PID 1 or not).
    assert telemetry.sigterm_handler_while_exporting == signal.SIG_IGN


def test_a_failed_transcript_site_does_not_fail_the_fetch_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The nightly job summarizes only after the fetch step succeeds: one site's DNS failure
    # (PepsiCo's, 2026-11-27) must not hold back the summaries of the transcripts just stored.
    class Closable:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def __getitem__(self, name: str) -> object:
            return object()

        def __enter__(self) -> "Closable":
            return self

        def __exit__(self, *exc: object) -> None:
            pass

        def close(self) -> None:
            pass

    class Store:
        def __init__(self, db: object) -> None:
            pass

        def ensure_indexes(self, retention: object) -> None:
            pass

    monkeypatch.setenv("MONGODB_URL", "mongodb://unused")  # not a developer's .env
    monkeypatch.setattr(cli, "load_sources", lambda path: ["PEP", "JLL"])
    monkeypatch.setattr(cli, "MongoClient", Closable)
    monkeypatch.setattr(cli, "TranscriptStore", Store)
    monkeypatch.setattr(cli, "SiteClient", Closable)
    monkeypatch.setattr(
        cli,
        "fetch_transcripts",
        lambda *args, **kwargs: FetchReport(stored=["JLL"], failed=["PEP"]),
    )
    settings = DiscoverySettings()
    assert cli._fetch_transcripts(settings, sessionmaker()) == 0


class FakeEdgar:
    def __init__(self, document: dict[str, Any]) -> None:
        self.document = document

    def company_tickers_exchange(self) -> dict[str, Any]:
        return self.document


@pytest.mark.integration
def test_an_unknown_ticker_loads_the_rest_and_is_counted_for_the_alert(
    clean_db: Engine,
    company_tickers: dict[str, Any],
    measured: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sessions = session_factory(clean_db)
    edgar = cast(EdgarClient, FakeEdgar(company_tickers))
    assert cli._load_companies(edgar, sessions, ["AAPL", "MSFT"]) == 0
    assert measured.gauge("filings.watchlist.unknown_tickers") == {"": 0}

    # SEC drops MSFT (taken private): the rest still loads, and Microsoft stays on the
    # watchlist until the file changes.
    company_tickers["data"] = [row for row in company_tickers["data"] if row[2] != "MSFT"]
    company_tickers["data"].append([2000001, "New Listing Inc", "NEWCO", "NYSE"])
    with caplog.at_level(logging.ERROR, logger="filings_discovery"):
        assert cli._load_companies(edgar, sessions, ["AAPL", "MSFT", "NEWCO"]) == 0
    assert "tickers not found in SEC's ticker map: MSFT." in caplog.text
    assert measured.gauge("filings.watchlist.unknown_tickers") == {"": 1}
    with sessions() as session:
        on = set(session.scalars(sa.select(Company.cik).where(Company.on_watchlist)))
    assert on == {320193, 789019, 2000001}
