import pytest

from filings_timeline import vocab
from filings_timeline.marks import Trade


def test_tokens_are_unique_and_their_ids_are_their_positions() -> None:
    assert len(set(vocab.TOKENS)) == len(vocab.TOKENS)
    assert all(vocab.TOKEN_IDS[token] == i for i, token in enumerate(vocab.TOKENS))


def test_every_routine_type_is_a_token() -> None:
    assert set(vocab.TOKENS) >= vocab.ROUTINE


def test_an_8k_gives_one_event_per_item_without_exhibits() -> None:
    assert vocab.filing_tokens("8-K", "2.02,9.01") == ["8-K 2.02"]
    assert vocab.filing_tokens("8-K", "5.02,1.01,9.01") == ["8-K 1.01", "8-K 5.02"]
    # A successor company's first 8-K reports items like any other.
    assert vocab.filing_tokens("8-K12B", "2.01,5.02") == ["8-K 2.01", "8-K 5.02"]


# Nothing, only exhibits, the numbering before August 2004.
@pytest.mark.parametrize("items", ["", "9.01", "5"])
def test_an_8k_with_no_current_item_is_one_plain_event(items: str) -> None:
    assert vocab.filing_tokens("8-K", items) == ["8-K"]


@pytest.mark.parametrize(
    ("form", "token"),
    [
        ("10-K", "10-K"),
        ("10-KSB", "10-K"),
        ("10QSB", "10-Q"),
        ("10-K/A", "10-K/A"),
        ("NT 10-Q", "NT 10-Q"),
        ("def 14a", "DEF 14A"),
        ("SC  TO-T", "SC TO-T"),
        ("25-NSE", "25-NSE"),
        ("4/A", "4/A"),
        ("10KSB", "10-K"),  # the same form without its hyphen
        ("NTN 10Q", "NT 10-Q"),
        ("DEFM14C", "DEFM14A"),  # a merger approved by written consent
        ("SC14D9C", "SC 14D9"),
        ("S-11", "S-1"),
    ],
)
def test_forms_and_their_older_names_map_to_one_token(form: str, token: str) -> None:
    assert vocab.filing_tokens(form) == [token]


@pytest.mark.parametrize(
    "form",
    [
        "424B2",
        "FWP",
        "SC 13G",
        "SC 13D/A",
        "SCHEDULE 13G",
        "UPLOAD",
        "CORRESP",
        "144",
        "ARS",
        "S-1/A",
        "4",
    ],
)
def test_forms_the_timeline_leaves_out(form: str) -> None:
    assert vocab.filing_tokens(form) == []


def test_a_form_4s_token_is_its_trade() -> None:
    assert vocab.form4_token(Trade.SELL) == "4 sell"
    assert {vocab.form4_token(t) for t in Trade} <= set(vocab.TOKENS)


def test_the_splits_are_in_order() -> None:
    assert vocab.START < vocab.VALIDATION_START < vocab.TEST_START
