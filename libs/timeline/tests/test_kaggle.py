import json
import runpy
import shutil
import tempfile
import zipfile
from pathlib import Path

import pytest

from filings_timeline import kaggle
from filings_timeline.cli import main

from .conftest import make_data_dir


def _fake_models(data_dir: Path) -> None:
    models = data_dir / "models"
    models.mkdir()
    (models / "hawkes.npz").write_bytes(b"hawkes")
    (models / "evaluation.json").write_text("{}")


def _fake_wheel(path: Path) -> Path:
    wheel = path / "filings_timeline-0.1.0-py3-none-any.whl"
    wheel.write_bytes(b"wheel")
    return wheel


def test_the_percent_format_becomes_a_notebook() -> None:
    notebook = kaggle.to_notebook(
        "# %% [markdown]\n# # Title\n#\n# Text.\n\n# %%\nx = 1\n\ny = 2\n\n\n# %%\nprint(x)\n"
    )
    cells = notebook["cells"]
    assert isinstance(cells, list)
    assert [c["cell_type"] for c in cells] == ["markdown", "code", "code"]
    assert cells[0]["source"] == ["# Title\n", "\n", "Text."]
    assert cells[1]["source"] == ["x = 1\n", "\n", "y = 2"]
    assert cells[1]["outputs"] == []
    assert cells[1]["execution_count"] is None
    assert "outputs" not in cells[0]
    assert len({c["id"] for c in cells}) == 3
    assert (notebook["nbformat"], notebook["nbformat_minor"]) == (4, 5)


def test_every_cell_of_the_training_notebook_compiles() -> None:
    notebook = kaggle.to_notebook(kaggle.NOTEBOOK_SOURCE.read_text())
    cells = notebook["cells"]
    assert isinstance(cells, list)
    assert cells[0]["cell_type"] == "markdown"
    code = [c for c in cells if c["cell_type"] == "code"]
    assert len(code) >= 5
    for cell in code:
        compile("".join(cell["source"]), "cell", "exec")


def test_the_package(data_dir: Path, tmp_path: Path) -> None:
    _fake_models(data_dir)
    wheel = _fake_wheel(tmp_path)
    out = tmp_path / "kaggle"
    manifest = kaggle.package(data_dir, out, owner="someone", wheel=wheel)
    dataset = out / "dataset"
    names = {"events.npz", "meta.json", "hawkes.npz", "evaluation.json", wheel.name}
    assert {p.name for p in dataset.iterdir()} == names | {"manifest.json", "dataset-metadata.json"}
    files = manifest["files"]
    assert isinstance(files, dict)
    assert set(files) == names
    for name, entry in files.items():
        assert entry["sha256"] == kaggle.sha256(dataset / name)
        assert entry["bytes"] == (dataset / name).stat().st_size
    assert json.loads((dataset / "manifest.json").read_text()) == manifest
    assert manifest["wheel"] == wheel.name
    metadata = json.loads((dataset / "dataset-metadata.json").read_text())
    assert metadata["id"] == "someone/filingwire-timeline"

    kernel = json.loads((out / "notebook" / "kernel-metadata.json").read_text())
    assert kernel["id"] == "someone/filingwire-timeline-training"
    assert kernel["dataset_sources"] == ["someone/filingwire-timeline"]
    assert (kernel["enable_gpu"], kernel["enable_internet"], kernel["is_private"]) == (
        "true",
        "false",
        "true",
    )
    assert kernel["machine_shape"] == "NvidiaTeslaT4"
    notebook = json.loads((out / "notebook" / kernel["code_file"]).read_text())
    assert notebook == kaggle.to_notebook(kaggle.NOTEBOOK_SOURCE.read_text())


def test_the_package_needs_the_dataset_and_the_baselines(data_dir: Path, tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match=r"models/hawkes\.npz"):
        kaggle.package(data_dir, tmp_path / "out", wheel=_fake_wheel(tmp_path))


def test_the_package_never_writes_over_a_folder(data_dir: Path, tmp_path: Path) -> None:
    _fake_models(data_dir)
    (tmp_path / "out" / "notebook").mkdir(parents=True)
    with pytest.raises(FileExistsError):
        kaggle.package(data_dir, tmp_path / "out", wheel=_fake_wheel(tmp_path))


def test_the_owner_must_be_a_username(data_dir: Path, tmp_path: Path) -> None:
    _fake_models(data_dir)
    with pytest.raises(ValueError, match="username"):
        kaggle.package(data_dir, tmp_path / "out", owner="a/b", wheel=_fake_wheel(tmp_path))


def test_the_wheel_has_the_package(tmp_path: Path) -> None:
    wheel = kaggle._build_wheel(tmp_path)
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
    assert "filings_timeline/neural.py" in names
    assert "filings_timeline/cli.py" in names
    assert not any(name.startswith("tests/") for name in names)


TINY = ["--epochs", "1", "--steps-per-epoch", "2", "--width", "16", "--layers", "1"]
TINY += ["--heads", "2", "--context", "32", "--threads", "1"]


def _run_notebook(
    out: Path,
    working: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    runs: list[list[str]] | None = None,
    gate: bool = False,
    hours: float = 8.0,
) -> None:
    monkeypatch.setenv("FILINGS_KAGGLE_INPUT", str(out))
    monkeypatch.setenv("FILINGS_KAGGLE_WORKING", str(working))
    monkeypatch.setenv("FILINGS_KAGGLE_ALLOW_CPU", "1")
    monkeypatch.setenv("FILINGS_KAGGLE_RUNS", json.dumps(runs or [TINY]))
    monkeypatch.setenv("FILINGS_KAGGLE_GATE", "1" if gate else "0")
    monkeypatch.setenv("FILINGS_KAGGLE_HOURS", str(hours))
    monkeypatch.setattr(tempfile, "tempdir", str(working.parent))
    runpy.run_path(str(kaggle.NOTEBOOK_SOURCE), run_name="__main__")


@pytest.fixture(scope="module")
def packaged(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The package of a simulated dataset with fitted baselines, made once for the module."""
    pytest.importorskip("torch")
    root = tmp_path_factory.mktemp("packaged")
    data_dir = make_data_dir(root)
    assert main(["--data-dir", str(data_dir), "baselines", "--iterations", "3"]) == 0
    kaggle.package(data_dir, root / "out", wheel=_fake_wheel(root))
    return root / "out"


def test_the_notebook_refuses_a_changed_file(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_models(data_dir)
    kaggle.package(data_dir, tmp_path / "out", wheel=_fake_wheel(tmp_path))
    (tmp_path / "out" / "dataset" / "meta.json").write_text("{}")
    with pytest.raises(RuntimeError, match=r"meta\.json doesn't match"):
        _run_notebook(tmp_path / "out", tmp_path / "working", monkeypatch)


@pytest.mark.parametrize(
    ("runs", "message"),
    [
        ([], "list of option lists"),
        (["--width", "16"], "list of option lists"),
        ([["--out", "elsewhere"]], "sets --out"),
    ],
)
def test_the_notebook_refuses_runs_it_cannot_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runs: list[object], message: str
) -> None:
    monkeypatch.setenv("FILINGS_KAGGLE_RUNS", json.dumps(runs))
    monkeypatch.setenv("FILINGS_KAGGLE_INPUT", str(tmp_path))
    with pytest.raises(RuntimeError, match=message):
        runpy.run_path(str(kaggle.NOTEBOOK_SOURCE), run_name="__main__")


def test_the_notebook_keeps_the_best_run_and_records_them(
    packaged: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = [[*TINY, "--seed", "1"], [*TINY, "--seed", "2", "--learning-rate", "0.01"]]
    _run_notebook(packaged, tmp_path / "working", monkeypatch, runs=runs)
    working = tmp_path / "working"
    assert {p.name for p in (working / "runs").iterdir()} == {"run-1", "run-2"}
    neural = working / "neural"
    assert {p.name for p in neural.iterdir()} == {
        "weights.npz",
        "config.json",
        "training.json",
        "neural.md",
        "run.json",
    }
    run = json.loads((neural / "run.json").read_text())
    assert [r["arguments"] for r in run["runs"]] == runs
    scores = [r["nll_nonroutine"] for r in run["runs"]]
    kept = run["kept"]
    assert scores[kept - 1] == min(scores)
    assert kaggle.sha256(neural / "weights.npz") == kaggle.sha256(
        working / "runs" / f"run-{kept}" / "weights.npz"
    )
    assert run["gate"] is None  # off: the test years untouched
    assert not (working / "gate-log.jsonl").exists()
    assert run["device"] == "cpu"
    assert set(run["outputs"]) == {"weights.npz", "config.json", "training.json", "neural.md"}
    assert run["outputs"]["weights.npz"] == kaggle.sha256(neural / "weights.npz")
    training = json.loads((neural / "training.json").read_text())
    assert training["hawkes_validation"]["model"] == "hawkes"  # from evaluation.json


def test_the_notebook_gates_the_kept_model(
    packaged: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_notebook(packaged, tmp_path / "working", monkeypatch, gate=True)
    neural = tmp_path / "working" / "neural"
    gate = json.loads((neural / "gate.json").read_text())
    run = json.loads((neural / "run.json").read_text())
    assert run["gate"] == {"passed": gate["passed"], "third_condition": gate["third_condition"]}
    assert {"gate.json", "gate.md"} <= set(run["outputs"])
    [logged] = (tmp_path / "working" / "gate-log.jsonl").read_text().splitlines()
    assert json.loads(logged)["model_sha256"] == gate["model_sha256"]


def test_the_notebook_starts_no_run_past_its_hours(
    packaged: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = [[*TINY, "--seed", "1"], [*TINY, "--seed", "2"]]
    _run_notebook(packaged, tmp_path / "working", monkeypatch, runs=runs, hours=0.0)
    run = json.loads((tmp_path / "working" / "neural" / "run.json").read_text())
    assert [r["run"] for r in run["runs"]] == [1]  # the first always runs


def test_the_notebook_compares_runs_only_on_the_same_companies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = [TINY, [*TINY, "--validation-sample=5"]]
    monkeypatch.setenv("FILINGS_KAGGLE_RUNS", json.dumps(runs))
    monkeypatch.setenv("FILINGS_KAGGLE_INPUT", str(tmp_path))
    with pytest.raises(RuntimeError, match="same --validation-sample"):  # before any training
        runpy.run_path(str(kaggle.NOTEBOOK_SOURCE), run_name="__main__")


def test_the_package_carries_the_gate_log(data_dir: Path, tmp_path: Path) -> None:
    _fake_models(data_dir)
    (data_dir / "models" / "gate-log.jsonl").write_text('{"model_sha256": "abc"}\n')
    manifest = kaggle.package(data_dir, tmp_path / "out", wheel=_fake_wheel(tmp_path))
    files = manifest["files"]
    assert isinstance(files, dict)
    assert "gate-log.jsonl" in files


def test_the_notebook_refuses_a_second_model_before_training(
    packaged: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy = Path(shutil.copytree(packaged, tmp_path / "out"))
    (copy / "dataset" / "gate-log.jsonl").write_text('{"model_sha256": "abc"}\n')
    _repackage_manifest(copy / "dataset")
    with pytest.raises(RuntimeError, match="--again"):
        _run_notebook(copy / "dataset", tmp_path / "working", monkeypatch, gate=True)
    assert not (tmp_path / "working" / "runs").exists()  # nothing was trained


def test_the_notebook_gates_a_second_model_with_a_reason(
    packaged: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy = Path(shutil.copytree(packaged, tmp_path / "out"))
    (copy / "dataset" / "gate-log.jsonl").write_text('{"model_sha256": "abc"}\n')
    _repackage_manifest(copy / "dataset")
    monkeypatch.setenv("FILINGS_KAGGLE_AGAIN", "the first was trained on the wrong dataset")
    _run_notebook(copy / "dataset", tmp_path / "working", monkeypatch, gate=True)
    lines = (tmp_path / "working" / "gate-log.jsonl").read_text().splitlines()
    assert len(lines) == 2  # the packaged log, then this model
    assert json.loads(lines[1])["again"] == "the first was trained on the wrong dataset"
    assert "model 2 scored there" in (tmp_path / "working" / "neural" / "gate.md").read_text()


def _repackage_manifest(dataset: Path) -> None:
    """Add the files changed by a test to the manifest, as `package` would have."""
    manifest = json.loads((dataset / "manifest.json").read_text())
    for path in dataset.iterdir():
        if path.name not in ("manifest.json", "dataset-metadata.json"):
            manifest["files"][path.name] = {
                "sha256": kaggle.sha256(path),
                "bytes": path.stat().st_size,
            }
    (dataset / "manifest.json").write_text(json.dumps(manifest))


def test_the_package_command(
    data_dir: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_models(data_dir)
    wheel = _fake_wheel(tmp_path)
    assert main(["--data-dir", str(data_dir), "package", "--wheel", str(wheel)]) == 0
    printed = capsys.readouterr().out
    assert "--owner" in printed  # no username given: the ids hold a placeholder
    kernel = json.loads((data_dir / "kaggle" / "notebook" / "kernel-metadata.json").read_text())
    assert kernel["id"] == f"{kaggle.PLACEHOLDER_OWNER}/filingwire-timeline-training"
