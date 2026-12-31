import hashlib
import math
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from filings_timeline import features, inference
from filings_timeline.evaluate import evaluate
from filings_timeline.hazard import HazardModel
from filings_timeline.timeline import Timeline

TOLERANCE = 1e-4  # PyTorch computes in float32, the numpy model in float64


def _torch() -> Any:
    return pytest.importorskip("torch")


@pytest.fixture
def timeline(data_dir: Path) -> Timeline:
    return Timeline.load(data_dir / "dataset")


def _saved_model(timeline: Timeline, path: Path, **settings: object) -> Any:
    """A PyTorch model with every weight random (as after training, not as initialized), saved
    to `path`."""
    torch = _torch()
    from filings_timeline import neural

    config = neural.default_config(
        timeline, context=16, width=16, layers=2, heads=2, dropout=0.0, **settings
    )
    torch.manual_seed(0)
    model = neural.TimelineTransformer(config)
    with torch.no_grad():
        for value in model.parameters():
            value.normal_(std=0.4)
    neural.save(model.eval(), path)
    return model.eval()


def test_it_runs_without_pytorch(tmp_path: Path) -> None:
    code = """
import sys
sys.modules["torch"] = None  # any import of it fails
import numpy as np
from filings_timeline import evaluate, features, hazard, inference
config = inference.Config(sizes={"token": 3, "gap": 5}, tokens=("a", "b", "c"), context=8,
                          width=8, layers=1, heads=2)
rng = np.random.default_rng(0)
weights = {n: rng.normal(size=s) for n, s in inference.weight_shapes(config).items()}
model = inference.NumpyModel(config, weights)
hidden = model.hidden({"token": np.array([0, 2, 1]), "gap": np.array([0, 3, 4])},
                      np.array([0.0, 1.5, 9.0]))
assert model.log_hazard(hidden).shape == (3, 3, features.BINS)
assert "torch" not in [m for m in sys.modules if sys.modules[m] is not None]
print("ok")
"""
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "ok"


def test_training_and_the_gate_need_only_numpy_and_pytorch() -> None:
    """Kaggle's notebook installs this package without its dependencies."""
    _torch()
    code = """
import sys
sys.modules["filings_common"] = sys.modules["sqlalchemy"] = None  # any import of them fails
from filings_timeline import cli, gate, report, run, training
print("ok")
"""
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "ok"


def test_a_models_hash_never_changes(tmp_path: Path) -> None:
    """The gate's log, the saved scores and the forecasts name models by it."""
    (tmp_path / "config.json").write_bytes(b"{}")
    (tmp_path / "weights.npz").write_bytes(b"weights")
    assert inference.model_sha256(tmp_path) == (
        hashlib.sha256(b"config.json\0{}weights.npz\0weights").hexdigest()
    )


def test_the_weights_are_named_and_shaped_as_pytorchs(timeline: Timeline, tmp_path: Path) -> None:
    model = _saved_model(timeline, tmp_path / "neural")
    shapes = {name: tuple(value.shape) for name, value in model.state_dict().items()}
    assert shapes == inference.weight_shapes(model.config)


def test_it_computes_what_pytorch_computes(timeline: Timeline, tmp_path: Path) -> None:
    torch = _torch()
    from filings_timeline import neural

    model = _saved_model(timeline, tmp_path / "neural")
    numpy_model = inference.NumpyModel.load(tmp_path / "neural")
    assert numpy_model.config == model.config
    data = neural.Data(timeline, model.config.marks)
    window = timeline.windows()["validation"]
    chunks = inference.make_chunks(timeline, timeline.active(window)[:6], window, 16)
    batch = data.batch(chunks, window, torch.device("cpu"))
    with torch.no_grad():
        hidden = model.hidden(batch.inputs, batch.days, batch.valid)
        log_rate = model.log_hazard(hidden).numpy()
        marks = model.mark_logits(hidden, batch.next_token)
    for row, (begin, end) in enumerate(zip(chunks.begin, chunks.end, strict=True)):
        rows, length = slice(begin, end), end - begin
        inputs = {name: values[rows] for name, values in data.features.items()}
        mine = numpy_model.hidden(inputs, timeline.days[rows])
        assert np.abs(mine - hidden[row, :length].numpy()).max() < TOLERANCE
        assert np.abs(numpy_model.log_hazard(mine) - log_rate[row, :length]).max() < TOLERANCE
        next_token = batch.next_token[row, :length].numpy()
        for name, logits in numpy_model.mark_logits(mine, next_token).items():
            assert np.abs(logits - marks[name][row, :length].numpy()).max() < TOLERANCE


def test_it_scores_what_pytorch_scores(timeline: Timeline, tmp_path: Path) -> None:
    torch = _torch()
    from filings_timeline import neural

    model = _saved_model(timeline, tmp_path / "neural")
    numpy_model = inference.NumpyModel.load(tmp_path / "neural")
    data = neural.Data(timeline, model.config.marks)
    window = timeline.windows()["validation"]
    companies = timeline.active(window)
    index, rates = neural.hazards(model, data, torch.device("cpu"))(companies, window)
    index_np, rates_np = inference.hazards(numpy_model, timeline)(companies, window)
    order, order_np = np.argsort(index), np.argsort(index_np)
    assert np.array_equal(index[order], index_np[order_np])
    assert np.abs(rates[order] - rates_np[order_np]).max() < TOLERANCE

    results = [
        evaluate(HazardModel("neural", timeline, h, 7), timeline, window, companies=companies)
        for h in (
            neural.hazards(model, data, torch.device("cpu")),
            inference.hazards(numpy_model, timeline),
        )
    ]
    assert results[0].events == results[1].events
    assert results[1].nll == pytest.approx(results[0].nll, rel=1e-5)
    assert results[1].nll_nonroutine == pytest.approx(results[0].nll_nonroutine, rel=1e-5)


def test_no_intensity_goes_past_the_cap(timeline: Timeline, tmp_path: Path) -> None:
    _saved_model(timeline, tmp_path / "neural", max_log_rate=0.5)
    model = inference.NumpyModel.load(tmp_path / "neural")
    model.weights["hazard.bias"] = np.full_like(model.weights["hazard.bias"], 9.0)
    rows = slice(0, 12)
    inputs = {name: values[rows] for name, values in features.compute(timeline).items()}
    log_rate = model.log_hazard(model.hidden(inputs, timeline.days[rows]))
    assert log_rate.max() == 0.5


def test_weights_saved_by_older_numpy_load(timeline: Timeline, tmp_path: Path) -> None:
    _saved_model(timeline, tmp_path / "neural")
    path = tmp_path / "neural" / "weights.npz"
    with zipfile.ZipFile(path, "a") as archive, archive.open(f"{inference.STRAY}.npy", "w") as f:
        np.lib.format.write_array(f, np.array(False))  # what Kaggle's numpy 2.1.3 wrote there
    model = inference.NumpyModel.load(tmp_path / "neural")
    assert inference.STRAY not in model.weights


def test_weights_that_dont_fit_are_refused(timeline: Timeline, tmp_path: Path) -> None:
    _saved_model(timeline, tmp_path / "neural")
    model = inference.NumpyModel.load(tmp_path / "neural")
    weights = dict(model.weights)
    del weights["norm.bias"]
    weights["extra.weight"] = np.zeros(3)
    weights["hazard.bias"] = np.zeros(5)
    with pytest.raises(ValueError, match="the weights don't fit") as refused:
        inference.NumpyModel(model.config, weights)
    message = str(refused.value)
    assert "missing norm.bias" in message
    assert "unexpected extra.weight" in message
    assert "hazard.bias has shape (5,)" in message


def test_the_error_function_is_close_enough() -> None:
    x = np.linspace(-6, 6, 4001)
    exact = np.array([math.erf(v) for v in x])
    assert np.abs(inference._erf(x) - exact).max() < 1.5e-7


def random_model(timeline: Timeline, seed: int = 0, **settings: Any) -> inference.NumpyModel:
    """A small numpy model with every weight random (no PyTorch needed)."""
    config = inference.Config(
        sizes=features.feature_sizes(timeline),
        tokens=timeline.tokens,
        marks=tuple(timeline.marks),
        **({"context": 16, "width": 16, "layers": 2, "heads": 2} | settings),
    )
    rng = np.random.default_rng(seed)
    shapes = inference.weight_shapes(config)
    return inference.NumpyModel(
        config, {name: rng.normal(0, 0.4, shape) for name, shape in shapes.items()}
    )


def test_events_read_one_at_a_time_are_read_as_if_together(timeline: Timeline) -> None:
    model = random_model(timeline)
    every = features.compute(timeline)
    first = int(timeline.starts[0])

    def window(rows: list[int]) -> tuple[dict[str, np.ndarray], np.ndarray]:
        at = np.array(rows) + first
        return {name: values[at] for name, values in every.items()}, timeline.days[at]

    # Every sample reads the same 6 events, then its own: more than the 16 the memory first
    # has room for, so it grows; the third sample adds another sample's events in another order.
    added = [list(range(6, 30)), list(range(6, 30)), [6, 8, 9, *range(11, 32)]]
    hidden, memory = model.remember(*window(list(range(6))), samples=len(added))
    np.testing.assert_allclose(hidden, model.hidden(*window(list(range(6)))), atol=1e-12)
    for step in range(len(added[0])):
        inputs = {
            name: values[[first + rows[step] for rows in added]] for name, values in every.items()
        }
        days = timeline.days[[first + rows[step] for rows in added]]
        got = model.extend(memory, inputs, days)
        for sample, rows in enumerate(added):
            together = model.hidden(*window([*range(6), *rows[: step + 1]]))
            np.testing.assert_allclose(got[sample], together[-1], atol=1e-10)
    # Keeping some samples keeps their own events.
    kept = memory.take(np.array([2]))
    inputs = {name: values[[first + 40]] for name, values in every.items()}
    got = model.extend(kept, inputs, timeline.days[[first + 40]])
    together = model.hidden(*window([*range(6), *added[2], 40]))
    np.testing.assert_allclose(got[0], together[-1], atol=1e-10)
