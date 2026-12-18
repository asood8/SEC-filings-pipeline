"""Scoring a new filing against its company's timeline (filings_timeline.score)."""

from datetime import timedelta
from pathlib import Path

import numpy as np
import pytest

from filings_timeline import features, inference, score
from filings_timeline.timeline import YEAR_DAYS, Timeline, Window
from filings_timeline.vocab import START


@pytest.fixture
def timeline(data_dir: Path) -> Timeline:
    return Timeline.load(data_dir / "dataset")


def saved_model(timeline: Timeline, path: Path, context: int) -> Path:
    """A model with every weight random, as after training."""
    torch = pytest.importorskip("torch")
    from filings_timeline import neural

    config = neural.default_config(
        timeline, context=context, width=16, layers=2, heads=2, dropout=0.0
    )
    torch.manual_seed(0)
    model = neural.TimelineTransformer(config)
    with torch.no_grad():
        for value in model.parameters():
            value.normal_(std=0.4)
    neural.save(model.eval(), path)
    return path


def company_events(timeline: Timeline, company: int) -> list[score.Event]:
    lo, hi = int(timeline.starts[company]), int(timeline.starts[company + 1])
    return [
        score.Event(
            accession_no=f"acc-{i}",
            token=timeline.tokens[int(timeline.token[i])],
            at=START + timedelta(days=float(timeline.days[i])),
            marks={name: int(values[i]) for name, values in timeline.marks.items()},
        )
        for i in range(lo, hi)
    ]


def test_the_surprise_is_minus_the_log_intensity_the_evaluation_reads(
    timeline: Timeline, tmp_path: Path
) -> None:
    # A context longer than the company, so the evaluation's window is the scorer's.
    model_dir = saved_model(timeline, tmp_path / "model", context=1024)
    scorer = score.Scorer(model_dir, vocabulary=None)
    model = inference.NumpyModel.load(model_dir)
    lo, hi = int(timeline.starts[0]), int(timeline.starts[1])
    assert hi - lo < 1024
    index, log_rate = inference.hazards(model, timeline)(
        np.array([0]), Window("all", 0.0, timeline.end)
    )
    after = dict(zip(index.tolist(), log_rate, strict=True))
    events = company_events(timeline, 0)
    for j in (lo + 5, lo + 100, hi - 1):
        result = scorer.score(events, f"acc-{j}")
        assert result is not None
        gap = timeline.days[j] - timeline.days[j - 1]
        expected = -after[j - 1][timeline.token[j], features.bucket_of(np.array([gap]))[0]]
        assert result.surprise == pytest.approx(float(expected), abs=1e-9)
        assert result.expected_per_year == pytest.approx(np.exp(-expected) * YEAR_DAYS)
        assert result.token == timeline.tokens[int(timeline.token[j])]
    # Events after the filing don't change its score.
    j = lo + 100
    alone = scorer.score(events[: j - lo + 1], f"acc-{j}")
    assert alone == scorer.score(events, f"acc-{j}")


def test_the_percentile_compares_earlier_events_read_with_training_context(
    timeline: Timeline, tmp_path: Path
) -> None:
    scorer = score.Scorer(saved_model(timeline, tmp_path / "model", context=64), vocabulary=None)
    events = company_events(timeline, 0)
    target = len(events) - 1
    result = scorer.score(events, f"acc-{int(timeline.starts[0]) + target}")
    assert result is not None
    # The window is the last 64 events; the 31 with half a window before them count, the
    # filing itself not.
    assert result.compared_with == 31
    assert result.percentile is not None
    assert 0.0 <= result.percentile <= 1.0
    # Near the company's start the window begins with its first event: every earlier event
    # but the first is read with all the company's history.
    early = scorer.score(events, f"acc-{int(timeline.starts[0]) + 30}")
    assert early is not None
    assert early.compared_with == 29


def test_a_filings_events_are_scored_together(timeline: Timeline, tmp_path: Path) -> None:
    # Windows from the company's first event, so adding an item doesn't move them.
    scorer = score.Scorer(saved_model(timeline, tmp_path / "model", context=1024), vocabulary=None)
    events = company_events(timeline, 0)[:200]
    last = events[-1]
    # A second event of the same filing, at the same moment: an 8-K with two items.
    items = [
        score.Event("8-K", "8-K 2.02", last.at + timedelta(days=3), {}),
        score.Event("8-K", "8-K 1.01", last.at + timedelta(days=3), {}),
    ]
    both = scorer.score([*events, *items], "8-K")
    assert both is not None
    # The earlier item in the dataset's order (by token) is read after the history; the
    # other with it known. The filing takes the more surprising.
    first = min(items, key=lambda e: scorer.token_ids[e.token])
    alone = scorer.score([*events, first], "8-K")
    assert alone is not None
    assert both.surprise >= alone.surprise
    second = max(items, key=lambda e: scorer.token_ids[e.token])
    if both.token == first.token:
        assert both.surprise == pytest.approx(alone.surprise, abs=1e-12)
    else:
        assert both.token == second.token


def test_a_companys_first_event_and_unknown_filings_have_no_score(
    timeline: Timeline, tmp_path: Path
) -> None:
    scorer = score.Scorer(saved_model(timeline, tmp_path / "model", context=64), vocabulary=None)
    events = company_events(timeline, 0)
    assert scorer.score(events, f"acc-{int(timeline.starts[0])}") is None
    assert scorer.score(events, "not-there") is None
    with pytest.raises(ValueError, match="doesn't know"):
        scorer.score([*events, score.Event("x", "S-1", events[-1].at, {})], "x")


def test_form4_details_are_scored_given_the_type(timeline: Timeline, tmp_path: Path) -> None:
    scorer = score.Scorer(saved_model(timeline, tmp_path / "model", context=64), vocabulary=None)
    events = company_events(timeline, 0)
    form4 = next(e for e in reversed(events) if e.token.startswith("4 "))
    other = next(e for e in reversed(events) if e.token == "10-Q")
    scored = scorer.score(events, form4.accession_no)
    assert scored is not None
    assert scored.details_surprise is not None
    assert scored.details_surprise > 0
    plain = scorer.score(events, other.accession_no)
    assert plain is not None
    assert plain.details_surprise is None


def test_a_model_with_another_vocabulary_is_refused(timeline: Timeline, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="vocabulary"):
        score.Scorer(saved_model(timeline, tmp_path / "model", context=64))


def test_the_model_hash_is_the_gates(timeline: Timeline, tmp_path: Path) -> None:
    model_dir = saved_model(timeline, tmp_path / "model", context=64)
    from filings_timeline import gate

    assert score.model_sha256(model_dir) == gate.model_sha256(model_dir)
    assert score.MODEL_FILES == gate.MODEL_FILES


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
    assert score.expected_rate(per_year) == text


def test_reasons_name_the_event() -> None:
    assert score.reason("8-K 5.02", 0.25, 0.97, 127) == (
        "An 8-K, item 5.02 (Departure of Directors or Certain Officers; Election of Directors; "
        "Appointment of Certain Officers; Compensatory Arrangements of Certain Officers): at "
        "that moment the model expected about one every 4 years, more unusual than 97% of the "
        "company's 127 filings before."
    )
    assert score.reason("4 buy", 2.0, None, 3) == (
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
    assert score.compared_with(percentile, 127) == text
