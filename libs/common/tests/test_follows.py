"""What tends to follow a filing, in words (filings_common.follows), and its counts' file."""

import json
from importlib.resources import files
from pathlib import Path
from typing import Any

import pytest

from filings_common import follows
from filings_common.forecasts import chance

DATA: dict[str, Any] = json.loads(
    files("filings_common").joinpath(follows.FOLLOWS_FILE).read_text()
)


def test_the_likeliest_come_first_and_those_less_often_last() -> None:
    found = follows.after("8-K 5.01")
    assert found is not None
    assert found.filings == "8-Ks reporting item 5.01 (Changes in Control of Registrant)"
    assert (found.since.year, found.until.isoformat(), found.horizon_days) == (
        2006,
        "2024-01-01",
        90,
    )
    first = found.kinds[0]
    assert first.words == "a notice ending a security's listing or registration (Form 25 or 15)"
    assert first.direction == "more"
    directions = [k.direction for k in found.kinds]
    assert directions == sorted(directions, reverse=True)  # "more" before "less"
    for direction in ("more", "less"):
        shares = [k.share for k in found.kinds if k.direction == direction]
        assert shares == sorted(shares, reverse=True)


def test_nothing_stood_out_isnt_too_few_to_say() -> None:
    gifts = follows.after("4 gift")
    assert gifts is not None
    assert (gifts.filings, gifts.kinds) == ("Form 4s reporting a gift", ())
    assert follows.after("8-K 1.05") is None  # reported since December 2023 only
    assert follows.after("4 other") is None  # mixes different news


@pytest.mark.parametrize(
    ("event", "items", "counted"),
    [
        ("8-K 2.01", ("2.01", "9.01"), "8-K 2.01"),
        ("8-K 2.01", ("2.01", "3.01", "5.01", "9.01"), "8-K 5.01"),  # the company bought
        ("8-K 3.01", ("1.03", "3.01"), "8-K 1.03"),
        ("8-K 5.01", (), "8-K 5.01"),
        ("8-K/A", ("5.01",), "8-K/A"),  # an amendment is its own kind
        ("4 buy", (), "4 buy"),
    ],
)
def test_a_decisive_item_is_what_a_filing_counts_as(
    event: str, items: tuple[str, ...], counted: str
) -> None:
    assert follows.counted_as(event, items) == counted
    assert follows.after(event, items) == follows.after(counted)


@pytest.mark.parametrize("event", sorted(DATA["after"]))
def test_every_kind_counted_is_worded(event: str) -> None:
    found = follows.after(event)
    assert found is not None
    assert not found.filings.startswith("Forms ")  # forecasts.filings' fallback
    assert found.cases >= found.companies > 0


def test_the_file_keeps_the_rules_for_what_is_listed() -> None:
    """Edited by hand or made by another version, it would show what doesn't stand out."""
    for row in DATA["after"].values():
        for kind in row["kinds"]:
            assert kind["kind"] in follows.KINDS
            assert max(kind["share"], kind["usual"]) >= 0.05
            assert (kind["share"] > kind["usual"]) == (kind["direction"] == "more")
            assert kind["trained"]["cases"] >= 100
            assert kind["checked"]["cases"] >= 10


def test_the_about_pages_example_is_the_counts() -> None:
    """The website can't import them, so its About page gives an example in words: change both."""
    page = Path(__file__).parents[3] / "web" / "src" / "pages" / "AboutPage.tsx"
    about = " ".join(page.read_text().split())
    found = follows.after("8-K 4.02")
    assert found is not None
    late = next(k for k in found.kinds if k.words == follows.KINDS["late report"].words)
    assert f"came in {chance(late.share)} of cases, against {chance(late.usual)} usually" in about
    assert f"from {found.since.year} to {found.until.year - 1}" in about
    for event in ("4 gift", "4 award"):  # "nothing stands out"
        quiet = follows.after(event)
        assert quiet is not None
        assert quiet.kinds == ()


def test_marked_events_point_to_another_filing() -> None:
    marked = follows.marked_events()
    assert {"8-K 5.04", "8-K 5.01", "8-K 4.02"} <= marked
    assert not marked & {"4 gift", "4 award", *follows_nothing()}
    for event in DATA["after"]:
        found = follows.after(event)
        assert found is not None
        more = [k.share for k in found.kinds if k.direction == "more"]
        assert (event in marked) == (max(more, default=0) >= 0.10), event
        top = follows.points_to(found)
        assert (top.share if top else None) == (max(more) if event in marked else None)
    assert follows.points_to(None) is None


def follows_nothing() -> set[str]:
    return {event for event, row in DATA["after"].items() if not row["kinds"]}
