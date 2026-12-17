import json
import zipfile
from pathlib import Path

import numpy as np
import pytest

torch = pytest.importorskip("torch")

from filings_timeline import baselines as b  # noqa: E402
from filings_timeline import inference, neural  # noqa: E402
from filings_timeline.cli import main  # noqa: E402
from filings_timeline.evaluate import evaluate  # noqa: E402
from filings_timeline.hazard import HazardModel  # noqa: E402
from filings_timeline.timeline import Timeline  # noqa: E402

TOKENS = ("8-K 1.01", "8-K 7.01", "4 sell", "10-Q")
CPU = torch.device("cpu")
torch.set_num_threads(1)


def _bursts(rng: np.random.Generator, companies: int = 60, days: float = 900.0) -> Timeline:
    """8-K 1.01s at 0.03 a day, each followed within half an hour by an 8-K 7.01 four times in
    five; Form 4 sales (with a role: officer or director) at 0.05 a day; 10-Qs at 0.01."""
    rows = []
    for company in range(companies):
        first = rng.uniform(0, days, rng.poisson(0.03 * days))
        follow = first[rng.uniform(size=len(first)) < 0.8] + rng.uniform(0, 1 / 48)
        sells = rng.uniform(0, days, rng.poisson(0.05 * days))
        quarters = rng.uniform(0, days, rng.poisson(0.01 * days))
        for kind, at in enumerate((first, follow, sells, quarters)):
            rows.append(np.column_stack([np.full(len(at), company), at, np.full(len(at), kind)]))
    table = np.concatenate(rows)
    table = table[np.lexsort((table[:, 2], table[:, 1], table[:, 0]))]
    token = table[:, 2].astype(np.intp)
    role = np.where(token == 2, rng.choice([3, 4], len(token)), 0)
    return Timeline.from_arrays(
        company=table[:, 0].astype(np.intp),
        days=table[:, 1],
        token=token,
        tokens=TOKENS,
        end=days,
        validation_start=500.0,
        test_start=700.0,
        marks={"role": role.astype(np.int8)},
    )


@pytest.fixture(scope="module")
def timeline() -> Timeline:
    return _bursts(np.random.default_rng(1))


def _model(timeline: Timeline, **settings: object) -> neural.TimelineTransformer:
    config = neural.default_config(
        timeline, context=16, width=16, layers=1, heads=2, dropout=0.0, **settings
    )
    torch.manual_seed(0)
    model = neural.TimelineTransformer(config, b.prior_rates(timeline, 500.0))
    with torch.no_grad():  # intensities that vary with the history, as after training
        torch.nn.init.normal_(model.hazard.weight, std=0.3)
    return model.eval()


def test_a_position_never_sees_later_events(timeline: Timeline) -> None:
    model = _model(timeline)
    data = neural.Data(timeline, model.config.marks)
    chunks = inference.make_chunks(timeline, np.array([0]), timeline.windows()["train"], 16)
    batch = data.batch(chunks.take(np.array([0])), timeline.windows()["train"], CPU)
    with torch.no_grad():
        before = model.hidden(batch.inputs, batch.days, batch.valid)
        changed = {name: values.clone() for name, values in batch.inputs.items()}
        changed["token"][0, 10:] = 3
        days = batch.days.clone()
        days[0, 10:] += 50.0
        after = model.hidden(changed, days, batch.valid)
    assert torch.allclose(before[0, :10], after[0, :10])
    assert not torch.allclose(before[0, 10:], after[0, 10:])


def test_windows_score_every_event_once_with_history(timeline: Timeline) -> None:
    window = timeline.windows()["validation"]
    companies = timeline.active(window)
    chunks = inference.make_chunks(timeline, companies, window, context=16)
    scored = np.concatenate(
        [np.arange(s, e) for s, e in zip(chunks.scored_from, chunks.end, strict=True)]
    )
    expected = []
    for c in companies:
        s, e = timeline.starts[c], timeline.starts[c + 1]
        days = timeline.days[s:e]
        last_before = s + np.searchsorted(days, window.start) - 1
        expected.append(np.arange(max(s, last_before), s + np.searchsorted(days, window.end)))
    assert np.array_equal(np.sort(scored), np.concatenate(expected))
    company_start = timeline.starts[np.searchsorted(timeline.starts, chunks.begin, "right") - 1]
    history = chunks.scored_from - chunks.begin
    assert np.all((history >= 8) | (chunks.begin == company_start))
    assert np.all(chunks.end - chunks.begin <= 16)


@pytest.mark.parametrize("name", ["validation", "test"])
def test_training_scores_what_the_baselines_code_scores(timeline: Timeline, name: str) -> None:
    model = _model(timeline)
    data = neural.Data(timeline, model.config.marks)
    window = timeline.windows()[name]
    companies = timeline.active(window)
    fast = neural.score(model, data, companies, window, CPU, batch=5)
    walker = HazardModel("neural", timeline, neural.hazards(model, data, CPU, batch=5), 7)
    walked = evaluate(walker, timeline, window, companies=companies)
    assert fast.events == walked.events
    assert fast.nll() == pytest.approx(walked.nll, rel=1e-5)
    assert fast.nll_nonroutine() == pytest.approx(walked.nll_nonroutine, rel=1e-5)
    assert fast.events_nonroutine == walked.nonroutine_events


def test_it_learns_that_one_8k_follows_another(timeline: Timeline) -> None:
    config = neural.default_config(
        timeline,
        context=32,
        width=32,
        layers=1,
        heads=2,
        dropout=0.0,
        batch=8,
        epochs=30,
        warmup=10,
        learning_rate=3e-3,
        patience=30,
    )
    data = neural.Data(timeline, config.marks)
    train_companies = np.arange(timeline.companies)
    validation = timeline.active(timeline.windows()["validation"])
    prior = b.prior_rates(timeline, 500.0)
    _, record = neural.train(
        data, config, train_companies, validation, device=CPU, prior_rate=prior, log=lambda _: None
    )
    rate = evaluate(b.RateModel(prior, 1e12, None), timeline, timeline.windows()["validation"])
    trained = record.epochs[record.best_epoch - 1].validation_nll
    # The 8-K 7.01s (a quarter of the events) come within the hour after an 8-K 1.01.
    assert trained < rate.nll - 0.5
    assert record.epochs[-1].train_nll < record.epochs[0].train_nll
    assert record.epochs[record.best_epoch - 1].validation_marks_nll is not None


def test_saved_weights_give_the_same_intensities(timeline: Timeline, tmp_path: Path) -> None:
    model = _model(timeline)
    neural.save(model, tmp_path / "neural")
    loaded = neural.load(tmp_path / "neural")
    data = neural.Data(timeline, model.config.marks)
    window = timeline.windows()["test"]
    companies = np.arange(5)
    index, rates = neural.hazards(model, data, CPU)(companies, window)
    index_again, rates_again = neural.hazards(loaded, data, CPU)(companies, window)
    assert np.array_equal(index, index_again)
    assert np.allclose(rates, rates_again)
    assert loaded.config == model.config
    with np.load(tmp_path / "neural" / "weights.npz") as saved:
        assert inference.STRAY not in saved.files


def test_weights_saved_by_older_numpy_still_load(timeline: Timeline, tmp_path: Path) -> None:
    # Older numpy (Kaggle's 2.1.3) saved savez's allow_pickle=False as one more array.
    model = _model(timeline)
    neural.save(model, tmp_path / "neural")
    path = tmp_path / "neural" / "weights.npz"
    with zipfile.ZipFile(path, "a") as archive, archive.open(f"{inference.STRAY}.npy", "w") as f:
        np.lib.format.write_array(f, np.array(False))  # what savez wrote there
    with np.load(path) as saved:
        assert inference.STRAY in saved.files
    loaded = neural.load(tmp_path / "neural")
    for name, value in model.state_dict().items():
        assert torch.equal(loaded.state_dict()[name], value)


def test_the_train_command(data_dir: Path) -> None:
    arguments = ["--epochs", "1", "--steps-per-epoch", "3", "--width", "16", "--layers", "1"]
    arguments += ["--heads", "2", "--context", "32", "--device", "cpu", "--threads", "1"]
    assert main(["--data-dir", str(data_dir), "train", *arguments]) == 0
    out = data_dir / "models" / "neural"
    assert {p.name for p in out.iterdir()} == {
        "weights.npz",
        "config.json",
        "training.json",
        "neural.md",
    }
    summary = json.loads((out / "training.json").read_text())
    assert summary["validation"]["model"] == "neural"
    assert summary["validation"]["window"] == "validation"
    assert summary["training"]["epochs"][0]["epoch"] == 1
    assert summary["hawkes_validation"] is None  # no baselines fitted in this directory
    assert "## Training" in (out / "neural.md").read_text()
    assert neural.load(out).config.width == 16


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"context": 1}, "context must be at least 2"),
        ({"context": 0}, "context must be at least 2"),
        ({"width": 30, "heads": 4}, "multiple of heads"),
        ({"dropout": 1.0}, "dropout"),
        ({"epochs": 0}, "epochs must be at least 1"),
        ({"max_log_rate": -30.0}, "max_log_rate must be above"),
    ],
)
def test_settings_that_cannot_work_are_refused(
    timeline: Timeline, settings: dict[str, object], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        neural.default_config(timeline, **settings)


def test_no_intensity_goes_past_the_cap(timeline: Timeline, tmp_path: Path) -> None:
    model = _model(timeline, max_log_rate=2.0)
    with torch.no_grad():
        model.hazard.bias.fill_(9.0)  # far past the cap everywhere
    data = neural.Data(timeline, model.config.marks)
    index, rates = neural.hazards(model, data, CPU)(np.arange(5), timeline.windows()["test"])
    assert len(index)
    assert rates.max() == pytest.approx(2.0)
    # A model saved before the setting existed keeps the cap it was trained with.
    neural.save(_model(timeline), tmp_path / "old")
    saved = json.loads((tmp_path / "old" / "config.json").read_text())
    del saved["max_log_rate"]
    (tmp_path / "old" / "config.json").write_text(json.dumps(saved))
    assert neural.load(tmp_path / "old").config.max_log_rate == 15.0


def test_a_window_too_short_to_move_is_refused(timeline: Timeline) -> None:
    with pytest.raises(ValueError, match="at least 2 events"):
        inference.make_chunks(timeline, np.array([0]), timeline.windows()["test"], context=1)
