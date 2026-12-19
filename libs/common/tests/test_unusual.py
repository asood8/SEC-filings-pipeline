"""Timeline scores in words, and which filings count as unusual (filings_common.unusual)."""

from datetime import date
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from filings_common import unusual
from filings_common.db import Company, Filing, TimelineScore, session_factory


@pytest.mark.parametrize(
    ("per_year", "text"),
    [
        (0.1, "about one every 10 years"),
        (1 / 99.4, "about one every 99 years"),
        (1 / 100, "less than one a century"),
        (1 / 54_437_609, "less than one a century"),
        (1e-300, "less than one a century"),
        (0.8, "about one a year"),
        (3.04, "about 3.0 a year"),
        (52, "about 52 a year"),
        (1100, "about 3 a day"),
    ],
)
def test_expected_rates_in_words(per_year: float, text: str) -> None:
    assert unusual.expected_rate(per_year) == text


def test_reasons_name_the_event() -> None:
    assert unusual.reason("8-K 5.02", 0.25, 0.97, 127) == (
        "An 8-K, item 5.02 (Departure of Directors or Certain Officers; Election of Directors; "
        "Appointment of Certain Officers; Compensatory Arrangements of Certain Officers): at "
        "that moment the model expected about one every 4 years, more unusual than 97% of the "
        "company's 127 filings before."
    )
    assert unusual.reason("4 buy", 2.0, None, 3) == (
        "A Form 4 purchase: at that moment the model expected about 2.0 a year."
    )


@pytest.mark.parametrize(
    ("percentile", "text"),
    [
        (1.0, "more unusual than any of the company's 127 filings before"),
        (0.996, "more unusual than 99% of the company's 127 filings before"),
        (0.5, "more unusual than 50% of the company's 127 filings before"),
        (0.29, "more unusual than 29% of the company's 127 filings before"),
        (0.57, "more unusual than 57% of the company's 127 filings before"),
        (0.0, "more unusual than 0% of the company's 127 filings before"),
    ],
)
def test_how_unusual_is_rounded_down(percentile: float, text: str) -> None:
    assert unusual.compared_with(percentile, 127) == text


@pytest.mark.parametrize(
    ("form_type", "percentile", "expected"),
    [
        ("8-K", 1.0, True),
        ("8-K", 0.99, True),
        ("8-K", 125 / 127, False),  # 0.984: unusual for a Form 4, not for an 8-K
        ("8-K/A", 0.99, True),
        ("8-K/A", 0.98, False),
        ("4", 0.95, True),
        ("4", 0.984, True),
        ("4", 0.94, False),
        ("4/A", 0.95, True),
        ("4/A", 0.9, False),
        ("8-K", None, False),  # no percentile: never unusual
        ("10-K", 1.0, False),  # no threshold for forms the pipeline doesn't collect
    ],
)
def test_each_form_has_its_threshold(
    form_type: str, percentile: float | None, expected: bool
) -> None:
    assert unusual.is_unusual(form_type, percentile) is expected


def test_the_thresholds_in_words() -> None:
    assert unusual.thresholds_in_words() == (
        "the 99th percentile for 8-Ks, the 95th percentile for Form 4s"
    )


def test_the_about_page_states_the_thresholds() -> None:
    """The website can't import them, so its About page says them in words: change both."""
    about = Path(__file__).parents[3] / "web" / "src" / "pages" / "AboutPage.tsx"
    text = " ".join(about.read_text().split())
    for form, name in [("8-K", "8-Ks"), ("4", "Form 4s")]:
        top = round((1 - unusual.UNUSUAL_FROM[form]) * 100)
        assert f"the top {top}% for {name}" in text


def test_the_sql_agrees_with_python(clean_db: Engine) -> None:
    cases = [
        (form, percentile)
        for form in ("4", "4/A", "8-K", "8-K/A")
        for percentile in (None, 0.0, 0.9, 0.95, 125 / 127, 0.99, 126 / 127, 1.0)
    ]
    sessions = session_factory(clean_db)
    with sessions.begin() as session:
        session.add(Company(cik=1, ticker="X", name="X Corp", on_watchlist=True))
        session.flush()
        for n, (form, percentile) in enumerate(cases):
            accession_no = f"0000000001-26-{n:06d}"
            session.add(
                Filing(
                    accession_no=accession_no,
                    cik=1,
                    form_type=form,
                    filed_at=date(2026, 12, 1),
                    primary_doc_url=f"https://www.sec.gov/Archives/{accession_no}.htm",
                    raw_object_key=f"filings/1/{accession_no}/doc",
                )
            )
            session.flush()
            session.add(
                TimelineScore(
                    accession_no=accession_no,
                    cik=1,
                    model_sha256="0" * 64,
                    token="8-K 1.01" if form.startswith("8-K") else "4 sell",
                    surprise=5.0,
                    expected_per_year=1.0,
                    percentile=percentile,
                    compared_with=127,
                    reason="",
                )
            )
    with sessions() as session:
        found = set(
            session.scalars(
                sa.select(Filing.accession_no)
                .join(TimelineScore, TimelineScore.accession_no == Filing.accession_no)
                .where(unusual.unusual_clause())
            )
        )
    expected = {
        f"0000000001-26-{n:06d}"
        for n, (form, percentile) in enumerate(cases)
        if unusual.is_unusual(form, percentile)
    }
    assert found == expected
    assert len(expected) == 2 * 3 + 2 * 5  # 8-Ks and 8-K/As from 0.99, Form 4s and 4/As from 0.95
