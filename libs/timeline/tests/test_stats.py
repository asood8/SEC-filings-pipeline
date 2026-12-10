from pathlib import Path

from filings_timeline.build import build
from filings_timeline.cli import main
from filings_timeline.sources import RawFiles
from filings_timeline.stats import render, write_report


def test_the_report_covers_size_types_insiders_and_hours(raw: RawFiles, tmp_path: Path) -> None:
    build(raw, tmp_path / "dataset", min_periodic=1, log=lambda _: None)
    text = render(tmp_path / "dataset")
    assert "**33 events** from **1 companies**" in text
    for heading in (
        "## Events by year",
        "## Events by type",
        "## Gaps between a company's consecutive events",
        "## Insider filings",
        "## When 8-Ks are accepted (Eastern time)",
        "## Forms left out (most frequent)",
    ):
        assert heading in text
    assert "| 4 award | 12 |" in text
    assert "| 8-K 2.02 R |" in text  # routine types are marked
    assert "| 424B2 | 1 |" in text
    report = write_report(tmp_path / "dataset")
    assert report.read_text() == text


def test_build_and_stats_from_the_command_line(raw: RawFiles, tmp_path: Path) -> None:
    # The fixtures hold one 10-K and one 10-Q of American Tower's.
    assert main(["--data-dir", str(tmp_path), "build", "--min-periodic", "1"]) == 0
    assert (tmp_path / "dataset" / "events.npz").exists()
    assert main(["--data-dir", str(tmp_path), "stats"]) == 0
    assert (tmp_path / "dataset" / "report.md").exists()
