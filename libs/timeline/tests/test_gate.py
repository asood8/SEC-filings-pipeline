import json
import shutil
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

torch = pytest.importorskip("torch")

from filings_timeline import report  # noqa: E402
from filings_timeline.cli import main  # noqa: E402
from filings_timeline.evaluate import Result  # noqa: E402
from filings_timeline.gate import GateError, run_gate  # noqa: E402
from filings_timeline.inference import model_sha256  # noqa: E402
from filings_timeline.report import Condition, NoBarError, gate_conditions, render  # noqa: E402
from filings_timeline.timeline import Timeline  # noqa: E402
from filings_timeline.training import run_training  # noqa: E402

from .conftest import make_data_dir  # noqa: E402

CPU = torch.device("cpu")
TINY = ["--epochs", "1", "--steps-per-epoch", "2", "--width", "16", "--layers", "1"]
TINY += ["--heads", "2", "--context", "32", "--threads", "1"]


@pytest.fixture(scope="module")
def fitted(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Baselines fitted and a tiny neural model trained, once for the module."""
    data_dir = make_data_dir(tmp_path_factory.mktemp("gate"))
    assert main(["--data-dir", str(data_dir), "baselines", "--iterations", "3"]) == 0
    assert main(["--data-dir", str(data_dir), "train", *TINY]) == 0
    return data_dir


@pytest.fixture
def data_dir(fitted: Path, tmp_path: Path) -> Path:
    """A copy of the fitted directory, for one test to change."""
    return Path(shutil.copytree(fitted, tmp_path / "data"))


def _result(model: str, window: str = "test", **values: float | None) -> Result:
    base = Result(
        model=model,
        window=window,
        companies=10,
        events=100,
        nonroutine_events=50,
        nll=1.0,
        nll_nonroutine=2.0,
        nll_after_quiet=7.0,
        nll_after_quiet_from_hour=6.5,
        nll_in_burst=-2.0,
        events_after_quiet=20,
        calibration=0.1,
        counts_off=0.1,
        types=[],
    )
    return replace(base, **values)  # type: ignore[arg-type]


def test_the_bar_comes_from_the_classical_models_on_test() -> None:
    classical = [
        _result("rate", nll_nonroutine=5.0, nll_after_quiet=6.9, nll_after_quiet_from_hour=6.8),
        _result("hawkes", nll_nonroutine=1.7, nll_after_quiet=7.0, nll_after_quiet_from_hour=6.1),
        _result("hawkes", window="validation", nll_nonroutine=0.1),  # not the test years
    ]
    whole = gate_conditions(classical, "whole stretch")
    assert [(c.measure, c.counts) for c in whole] == [
        ("nll_nonroutine", True),
        ("calibration", True),
        ("nll_after_quiet", True),
        ("nll_after_quiet_from_hour", False),
    ]
    assert [round(c.bar, 6) for c in whole] == [1.65, 0.11, 6.9, 6.1]
    assert "rate" in whole[2].source  # the best classical model there, not always Hawkes
    from_hour = gate_conditions(classical, "from one hour on")
    assert [(c.measure, c.counts) for c in from_hour][2:] == [
        ("nll_after_quiet_from_hour", True),
        ("nll_after_quiet", False),
    ]
    assert gate_conditions([_result("rate")]) == []  # no Hawkes: no bar


def test_a_condition_without_a_value_fails() -> None:
    condition = Condition("Calibration error", "calibration", 0.2, "Hawkes")
    assert condition.passed(_result("neural", calibration=0.2))
    assert not condition.passed(_result("neural", calibration=0.21))
    assert not condition.passed(_result("neural", calibration=None))


def test_the_baselines_report_shows_the_bar(fitted: Path) -> None:
    text = (fitted / "models" / "baselines.md").read_text()
    saved = json.loads((fitted / "models" / "evaluation.json").read_text())["results"]
    conditions = gate_conditions([Result.from_json(r) for r in saved])
    for c in conditions:
        assert f"**{c.bar:.4f}**" in text
    assert "Shown, not counted (the third condition's other form" in text


def test_the_gate_scores_the_test_years_once(data_dir: Path) -> None:
    timeline = Timeline.load(data_dir / "dataset")
    model, models = data_dir / "models" / "neural", data_dir / "models"
    lines: list[str] = []
    verdict = run_gate(timeline, model, models, device=CPU, log=lines.append)

    window = timeline.windows()["test"]
    assert (verdict.result.model, verdict.result.window) == ("neural", "test")
    assert verdict.result.companies == len(timeline.active(window))
    summary = json.loads((model / "gate.json").read_text())
    assert summary["model_sha256"] == model_sha256(model)
    assert summary["third_condition"] == report.THIRD_CONDITION == "from one hour on"
    counted = [c for c in summary["conditions"] if c["counts"]]
    assert [c["measure"] for c in counted][2] == "nll_after_quiet_from_hour"
    assert len(counted) == 3
    assert summary["passed"] == verdict.passed == all(c["passed"] for c in counted)
    hawkes = next(
        r
        for r in json.loads((models / "evaluation.json").read_text())["results"]
        if (r["model"], r["window"]) == ("hawkes", "test")
    )
    assert counted[0]["bar"] == pytest.approx(hawkes["nll_nonroutine"] - report.GATE_NATS)
    page = (model / "gate.md").read_text()
    assert ("Passed." if verdict.passed else "Failed.") in page
    assert "The third condition (after a quiet hour) is scored from one hour on." in page
    assert lines[-1] == f"the gate: {'passed' if verdict.passed else 'failed'}"

    [logged] = (models / "gate-log.jsonl").read_text().splitlines()
    assert json.loads(logged)["model_sha256"] == model_sha256(model)
    with pytest.raises(GateError, match="once"):
        run_gate(timeline, model, models, device=CPU, log=lines.append)
    assert len((models / "gate-log.jsonl").read_text().splitlines()) == 1


def test_the_gate_needs_a_model_chosen_on_validation(data_dir: Path) -> None:
    timeline = Timeline.load(data_dir / "dataset")
    model, models = data_dir / "models" / "neural", data_dir / "models"
    (model / "training.json").unlink()
    with pytest.raises(GateError, match=r"training\.json is missing"):
        run_gate(timeline, model, models, device=CPU)
    assert not (models / "gate-log.jsonl").exists()


def test_the_gate_needs_the_baselines(data_dir: Path) -> None:
    timeline = Timeline.load(data_dir / "dataset")
    model, models = data_dir / "models" / "neural", data_dir / "models"
    (models / "evaluation.json").unlink()
    with pytest.raises(GateError, match="baselines"):
        run_gate(timeline, model, models, device=CPU)


def test_the_gate_refuses_a_model_of_another_dataset(data_dir: Path) -> None:
    timeline = Timeline.load(data_dir / "dataset")
    model, models = data_dir / "models" / "neural", data_dir / "models"
    config = json.loads((model / "config.json").read_text())
    config["tokens"] = [*config["tokens"][:-1], "S-1"]
    (model / "config.json").write_text(json.dumps(config))
    with pytest.raises(GateError, match="other filing types"):
        run_gate(timeline, model, models, device=CPU)
    assert not (model / "gate.json").exists()


def test_the_gate_command(data_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    command = ["--data-dir", str(data_dir), "gate", "--device", "cpu", "--threads", "1"]
    status = main(command)
    passed = json.loads((data_dir / "models" / "neural" / "gate.json").read_text())["passed"]
    assert status == (0 if passed else 1)  # a failed gate is a result, not an error
    assert "# The gate" in capsys.readouterr().out
    assert main(command) == 2  # the test years judge each model once
    assert "once" in capsys.readouterr().err


def test_a_condition_that_counts_needs_a_bar() -> None:
    # Scores saved before the measure existed: the gate must not pass on two conditions.
    old = [_result("hawkes", nll_after_quiet_from_hour=None)]
    with pytest.raises(NoBarError, match="--rescore"):
        gate_conditions(old, "from one hour on")
    assert [c.measure for c in gate_conditions(old, "whole stretch")][-1] == "nll_after_quiet"
    with pytest.raises(NoBarError, match="calibration"):
        gate_conditions([_result("hawkes", calibration=None)])
    text = render([_result("hawkes", calibration=None)], {}, {})
    assert "No bar: the Hawkes model's test scores have no calibration error." in text


def test_the_gate_refuses_weights_the_log_has_seen(data_dir: Path) -> None:
    timeline = Timeline.load(data_dir / "dataset")
    model, models = data_dir / "models" / "neural", data_dir / "models"
    copy = Path(shutil.copytree(model, data_dir / "models" / "copy"))
    run_gate(timeline, model, models, device=CPU, log=lambda _: None)
    with pytest.raises(GateError, match="these weights were scored"):
        run_gate(timeline, copy, models, device=CPU, again="a copy")  # even with a reason
    assert not (copy / "gate.json").exists()


def test_another_model_needs_a_reason_which_the_log_keeps(data_dir: Path) -> None:
    timeline = Timeline.load(data_dir / "dataset")
    first, models = data_dir / "models" / "neural", data_dir / "models"
    second = Path(shutil.copytree(first, data_dir / "models" / "second"))
    with np.load(second / "weights.npz") as saved:
        weights = {name: saved[name] for name in saved.files}
    name = next(iter(weights))
    weights[name] = weights[name] + 0.01  # other weights: another model
    np.savez(second / "weights.npz", **weights)
    run_gate(timeline, first, models, device=CPU, log=lambda _: None)

    with pytest.raises(GateError, match="--again"):
        run_gate(timeline, second, models, device=CPU)
    verdict = run_gate(
        timeline, second, models, device=CPU, again="first was on a stale dataset", log=print
    )
    assert verdict.summary["models_scored_before"] == 1
    lines = [json.loads(x) for x in (models / "gate-log.jsonl").read_text().splitlines()]
    assert [x["again"] for x in lines] == [None, "first was on a stale dataset"]
    assert "This is model 2 scored there" in (second / "gate.md").read_text()


def test_training_refuses_a_folder_the_gate_has_scored(
    data_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    model = data_dir / "models" / "neural"
    assert main(["--data-dir", str(data_dir), "gate", "--device", "cpu"]) in (0, 1)
    weights = (model / "weights.npz").read_bytes()
    assert main(["--data-dir", str(data_dir), "train", *TINY]) == 2
    assert "train into another folder" in capsys.readouterr().err
    assert (model / "weights.npz").read_bytes() == weights


def test_the_validation_sample_does_not_depend_on_the_training_sample(
    data_dir: Path, tmp_path: Path
) -> None:
    timeline = Timeline.load(data_dir / "dataset")
    settings: dict[str, object] = {"epochs": 1, "width": 16, "layers": 1, "heads": 2}
    settings |= {"context": 32}
    hashes = []
    for sample in (10, 20):
        _, summary = run_training(
            timeline,
            tmp_path / f"sample-{sample}",
            sample=sample,
            validation_sample=5,
            device=CPU,
            settings=settings,
            steps_per_epoch=1,
            log=lambda _: None,
        )
        hashes.append(summary["validation_companies_sha256"])
    assert hashes[0] == hashes[1]
