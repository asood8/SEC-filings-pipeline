"""The timeline model's forecasts in words (filings_common.forecasts)."""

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
