"""The timeline model's forecasts in words (filings_common.forecasts)."""

import math

import pytest

from filings_common import forecasts


@pytest.mark.parametrize(
    ("probability", "words"),
    [
        (0.0, "under 1%"),
        (0.0099, "under 1%"),
        (0.01, "1%"),
        (0.0149, "1%"),
        (0.015, "2%"),
        (0.5, "50%"),
        (0.985, "99%"),
        (0.99, "99%"),
        (0.9901, "over 99%"),
        (1.0, "over 99%"),
    ],
)
def test_chances_in_words(probability: float, words: str) -> None:
    assert forecasts.chance(probability) == words


def test_a_sentence_describes_filings() -> None:
    assert forecasts.sentence("8-K 1.03", 0.004, 90) == (
        "8-Ks reporting item 1.03 (Bankruptcy or Receivership) followed filing timelines like "
        "this one within 90 days in under 1% of cases."
    )
    assert forecasts.sentence("10-K/A", 0.12, 90).startswith("Amended annual reports (10-K/A) ")


@pytest.mark.parametrize(
    ("sic", "group"),
    [("3571", 35), ("0100", 1), ("6022", 60), ("", None), (None, None), ("x1", None)],
)
def test_industry_groups(sic: str | None, group: int | None) -> None:
    assert forecasts.industry_group(sic) == group


def test_base_rates_and_the_check_come_from_the_calibration() -> None:
    data = {
        "passed": ["NT 10-K"],
        "tested_on": {"since": "2024-01-01", "until": "2026-07-01"},
        "test": [{"type": "NT 10-K", "forecasts": 10, "observed": 2, "expected": 1.5}],
        "display_base_rates": {"overall": {"NT 10-K": 0.03}, "industry": {"35": {"NT 10-K": 0.01}}},
    }
    assert forecasts.shown_types(data) == ("NT 10-K",)
    assert forecasts.shown_types({}) == ()
    assert forecasts.base_rates("NT 10-K", 35, data) == (0.03, 0.01)
    assert forecasts.base_rates("NT 10-K", 36, data) == (0.03, None)  # no count for its group
    assert forecasts.base_rates("NT 10-K", None, data) == (0.03, None)
    check = forecasts.type_check("NT 10-K", data)
    assert check == forecasts.TypeCheck("2024-01-01", "2026-07-01", 10, 2, 1.5)
    assert forecasts.type_check("8-K 4.02", data) is None


@pytest.mark.parametrize(
    ("before", "now", "expected"),
    [
        (0.03, 0.05, "rising"),
        (0.05, 0.03, "falling"),
        (0.03, 0.0395, "steady"),  # less than a point
        (0.001, 0.0105, "steady"),  # ten times as likely, still less than a point
        (0.30, 0.37, "steady"),  # seven points, but less than half the odds
        (0.30, 0.40, "rising"),
        (0.60, 0.45, "falling"),
        (0.0, 0.02, "rising"),
        (1.0, 0.98, "falling"),
        (0.2, 0.2, "steady"),
    ],
)
def test_a_chance_rises_or_falls_only_clearly(before: float, now: float, expected: str) -> None:
    assert forecasts.trend(now, before, 0.001, 0.001) == expected


@pytest.mark.parametrize(
    ("error_now", "error_before", "expected"),
    [
        (0.006, 0.005, "rising"),  # the difference's error is 0.0078: 2 points are 2.6 of it
        (0.006, 0.006, "steady"),  # 0.0085: 2.4
        (0.0, 0.009, "steady"),  # the earlier one's counts as much
        (float("inf"), 0.0, "steady"),
    ],
)
def test_a_move_the_simulation_could_make_alone_is_steady(
    error_now: float, error_before: float, expected: str
) -> None:
    assert forecasts.trend(0.05, 0.03, error_now, error_before) == expected


def test_typical_moves_are_the_median_of_enough_companies() -> None:
    def pairs(n: int) -> list[tuple[dict[str, float], dict[str, float]]]:
        doubled = [({"NT 10-K": 2 / 3}, {"NT 10-K": 1 / 2})] * (n - 4)  # odds of 1, then of 2
        return [*doubled, *[({"NT 10-K": 0.999}, {"NT 10-K": 0.001, "25": 0.1})] * 4]

    assert forecasts.typical_moves(pairs(20)) == {"NT 10-K": pytest.approx(math.log(2))}
    assert forecasts.typical_moves(pairs(19)) == {}


@pytest.mark.parametrize(
    ("before", "now", "typical_odds", "expected"),
    [
        (0.02, 0.04, 2.0, True),  # all of it the typical move
        (0.02, 0.04, 1.5, True),
        (0.02, 0.04, 1.3, False),  # 1.57 times the odds left
        (0.02, 0.04, 0.5, False),  # against the others
        (0.04, 0.02, 0.5, True),
        (0.04, 0.02, 1.0, False),
        (0.04, 0.02, 2.0, False),
        (0.02, 0.04, 9.0, True),  # rose less than the others: theirs all the same
    ],
)
def test_a_move_is_shared_when_little_is_left_without_the_typical_one(
    before: float, now: float, typical_odds: float, expected: bool
) -> None:
    assert forecasts.shared(now, before, math.log(typical_odds)) is expected
