"""scripts/summary_test_filings.py: how the summary test set's 8-Ks are drawn and fetched (no SEC
calls), and that the benchmark builds the same prompt from its file."""

import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx2
import pytest

from filings_common.config import EdgarSettings
from filings_common.edgar import EdgarClient, archive_url
from filings_discovery.exhibits import index_headers_url
from filings_summarizer.benchmark import read_cases
from filings_summarizer.form8k_prompt import AMENDMENT_TASK, build_prompt

REPO = Path(__file__).parents[1]
FIXTURES = REPO / "tests" / "fixtures"
ADOBE = "0000796343-26-000147"


def _load() -> ModuleType:
    path = REPO / "scripts" / "summary_test_filings.py"
    spec = importlib.util.spec_from_file_location("summary_test_filings", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


script = _load()


def row(number: int, cik: int, *items: str, form_type: str = "8-K") -> dict[str, Any]:
    return {
        "accession_no": f"0000000001-26-{number:06d}",
        "cik": cik,
        "form_type": form_type,
        "items": list(items),
        "company_name": "ADOBE INC.",
        "ticker": "ADBE",
        "filed_at": "2026-11-10",
        "amends_filed_at": None,
    }


STRATA = (
    ("amendments", 1, None),
    ("votes", 2, frozenset(["5.07"])),
    ("anything else", 2, None),
)


def test_a_company_is_drawn_once_and_a_short_stratum_passes_its_places_on() -> None:
    rows = [
        row(1, 10, "5.07"),
        row(2, 10, "8.01"),  # the same company as the only vote
        row(3, 20, "2.02"),
        row(4, 30, "7.01"),
        row(5, 40, "8.01"),
        row(6, 50, "5.07", form_type="8-K/A"),  # an amendment is never drawn as a vote
        row(7, 60, "8.01"),  # already labeled
    ]
    chosen = script.choose(rows, exclude=[rows[6]["accession_no"]], strata=STRATA)
    assert [(r["cik"], r["stratum"]) for r in chosen[:2]] == [(50, "amendments"), (10, "votes")]
    assert sorted((r["cik"], r["stratum"]) for r in chosen[2:]) == [
        (20, "anything else"),
        (30, "anything else"),
        (40, "anything else"),
    ]


def test_the_draw_does_not_depend_on_the_order_the_api_lists_filings_in() -> None:
    rows = [row(n, n, "8.01") for n in range(1, 40)]
    first = script.choose(rows, strata=STRATA)
    assert script.choose(reversed(rows), strata=STRATA) == first
    assert script.choose(rows, strata=STRATA, seed=1) != first


def test_the_strata_add_up_to_the_150_filings_of_the_plan() -> None:
    assert sum(count for _, count, _ in script.STRATA) == 150


class NoLimit:
    def acquire(self) -> float:
        return 0.0


def edgar(routes: dict[str, bytes]) -> EdgarClient:
    def answer(request: httpx2.Request) -> httpx2.Response:
        content = routes.get(str(request.url))
        return httpx2.Response(404) if content is None else httpx2.Response(200, content=content)

    return EdgarClient(
        EdgarSettings(contact_email="test@example.com"),
        NoLimit(),
        transport=httpx2.MockTransport(answer),
    )


@pytest.fixture
def adobe() -> dict[str, bytes]:
    headers = (FIXTURES / "index_headers" / f"{ADOBE}-index-headers.html").read_bytes()
    page = headers.decode()
    primary = script.parse_index_headers(page)[0].filename
    exhibits = script.ex99_exhibits(script.parse_index_headers(page))
    assert exhibits  # the press release, at least
    return {
        index_headers_url(796343, ADOBE): headers,
        archive_url(796343, ADOBE, primary): (FIXTURES / "form8k" / f"{ADOBE}.htm").read_bytes(),
        **{
            archive_url(796343, ADOBE, e.filename): b"<p>Adobe reports record revenue.</p>"
            for e in exhibits
        },
    }


def test_a_fetched_filing_gives_the_prompt_the_summarizer_would_build(
    adobe: dict[str, bytes], tmp_path: Path
) -> None:
    filing = {**row(1, 796343, "2.02"), "accession_no": ADOBE}
    path = tmp_path / "cases.jsonl"
    path.write_text(json.dumps(script.fetch(edgar(adobe), filing)) + "\n")

    [case] = read_cases(path, limit=None)
    prompt = build_prompt(case.form, case.context)
    assert prompt.startswith(
        "Company: Adobe Inc. (ADBE)\nForm 8-K filed 2026-11-10\n\n## Item 2.02"
    )
    assert "## Exhibit EX-99.1" in prompt
    assert "Adobe reports record revenue." in prompt
    assert read_cases(path, limit=None, accessions=["0000000001-26-000009"]) == []


@pytest.mark.parametrize(
    ("original", "header"),
    [
        ("2026-10-05", "an amendment to the Form 8-K filed 2026-10-05"),
        (None, "an amendment to an earlier 8-K"),
    ],
)
def test_an_amendments_case_says_what_it_amends(
    original: str | None, header: str, tmp_path: Path
) -> None:
    case_row = {
        **row(1, 1, "5.02", form_type="8-K/A"),
        "amends_filed_at": original,
        "parsed": {"items": [{"number": "5.02", "title": "Officers", "text": "A pay package."}]},
    }
    path = tmp_path / "cases.jsonl"
    path.write_text(json.dumps(case_row) + "\n")
    [case] = read_cases(path, limit=5)
    prompt = build_prompt(case.form, case.context)
    assert header in prompt
    assert AMENDMENT_TASK in prompt
