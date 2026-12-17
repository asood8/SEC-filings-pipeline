"""`filings-timeline gate`: score the chosen neural model on the test years and check it
against the bar (ADR-0024, phase 2).

The test years judge one model, chosen on the validation years. Every run is appended to a log
(`models/gate-log.jsonl` by default), and the gate refuses weights the log has scored already,
a folder with a `gate.json`, and any further model unless `again` gives the reason for a second
look, which the log records: it shows how many models have seen the test years, and why.

Imports PyTorch (dependency group `ml`).
"""

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import torch

from filings_timeline import neural
from filings_timeline.evaluate import Result, evaluate, marks_reference
from filings_timeline.hazard import HazardModel
from filings_timeline.report import THIRD_CONDITION, NoBarError, gate_conditions, render_gate
from filings_timeline.timeline import Timeline
from filings_timeline.training import BATCH_COMPANIES

MODEL_FILES = ("config.json", "weights.npz")


class GateError(RuntimeError):
    """The gate can't judge this model: nothing was scored."""


@dataclass(frozen=True)
class Verdict:
    passed: bool
    result: Result
    summary: dict[str, object]


def model_sha256(model_dir: Path) -> str:
    """One hash of the model's files (weights and settings), naming the model in the log."""
    digest = hashlib.sha256()
    for name in MODEL_FILES:
        digest.update(name.encode() + b"\0" + (model_dir / name).read_bytes())
    return digest.hexdigest()


def read_log(path: Path) -> list[dict[str, object]]:
    """The gate's log: one JSON object a line, oldest first ([] if there is none)."""
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def check_log(entries: list[dict[str, object]], sha: str | None, again: str | None) -> None:
    """Raise `GateError` if the log forbids scoring a model (`sha`, if known) on the test
    years: those weights were scored already, or another model was and `again` is not set."""
    for entry in entries:
        if sha is not None and entry.get("model_sha256") == sha:
            raise GateError(
                f"these weights were scored on the test years on {entry.get('scored_at')} "
                "(gate-log.jsonl): the test years judge each model once"
            )
    if entries and not again:
        raise GateError(
            f"the gate log lists {len(entries)} model(s) scored on the test years already; "
            "they judge one model. To score another, give the reason (--again), which the log "
            "records"
        )


def run_gate(
    timeline: Timeline,
    model_dir: Path,
    models_dir: Path,
    *,
    device: torch.device,
    log_path: Path | None = None,
    again: str | None = None,
    batch_companies: int = BATCH_COMPANIES,
    log: Callable[[str], None] = print,
) -> Verdict:
    """Score the model in `model_dir` on the test years and compare it with the classical
    models' test scores in `models_dir/evaluation.json`. Writes `gate.json` and `gate.md` to
    `model_dir` and appends a line to `log_path` (default `models_dir/gate-log.jsonl`).
    `again`: the reason to score a model although the log lists others."""
    for name in (*MODEL_FILES, "training.json"):
        if not (model_dir / name).exists():
            raise GateError(
                f"{model_dir / name} is missing: the gate scores a model `train` made and "
                "scored on the validation years"
            )
    if (model_dir / "gate.json").exists():
        raise GateError(
            f"{model_dir} has been scored on the test years already ({model_dir / 'gate.json'}); "
            "the test years judge each model once"
        )
    log_path = log_path or models_dir / "gate-log.jsonl"
    earlier = read_log(log_path)
    sha = model_sha256(model_dir)
    check_log(earlier, sha, again)
    evaluation = models_dir / "evaluation.json"
    if not evaluation.exists():
        raise GateError(f"{evaluation} is missing: run `filings-timeline baselines` first")
    classical = [Result.from_json(r) for r in json.loads(evaluation.read_text())["results"]]
    try:
        conditions = gate_conditions(classical)
    except NoBarError as exc:
        raise GateError(str(exc)) from exc
    if not conditions:
        raise GateError(f"{evaluation} has no Hawkes score on the test years")
    model = neural.load(model_dir, device)
    if model.config.tokens != timeline.tokens:
        raise GateError("the model was trained on a dataset with other filing types")

    started = time.monotonic()
    window = timeline.windows()["test"]
    data = neural.Data(timeline, model.config.marks)
    walker = HazardModel(
        "neural", timeline, neural.hazards(model, data, device), batch_companies=batch_companies
    )
    log(f"scoring model {sha[:12]} on the test years ({len(timeline.active(window)):,} companies)")
    result = evaluate(walker, timeline, window)
    details = neural.score(model, data, timeline.active(window), window, device).marks_nll()
    reference = marks_reference(timeline, window)
    counted = [c for c in conditions if c.counts]
    passed = all(c.passed(result) for c in counted)
    summary: dict[str, object] = {
        "scored_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "minutes": round((time.monotonic() - started) / 60, 1),
        "device": str(device),
        "model_sha256": sha,
        "passed": passed,
        "third_condition": THIRD_CONDITION,
        "models_scored_before": len(earlier),  # on the test years, by the log
        "again": again,
        "conditions": [
            {
                "name": c.name,
                "measure": c.measure,
                "value": c.value(result),
                "bar": c.bar,
                "source": c.source,
                "counts": c.counts,
                "passed": c.passed(result),
            }
            for c in conditions
        ],
        "test": result.to_json(),
        "test_marks_nll": details,
        "marks_reference": reference,
    }
    (model_dir / "gate.json").write_text(json.dumps(summary, indent=1))
    (model_dir / "gate.md").write_text(
        render_gate(
            result,
            conditions,
            third=THIRD_CONDITION,
            marks_nll=details,
            marks_reference=reference,
            model=sha[:12],
            models_before=len(earlier),
            again=again,
        )
    )
    keys = ("scored_at", "model_sha256", "passed", "third_condition", "again")
    line = {key: summary[key] for key in keys}
    line |= {"model_dir": str(model_dir), "nll_nonroutine": result.nll_nonroutine}
    with log_path.open("a") as f:
        f.write(json.dumps(line) + "\n")
    for c in conditions:
        value = c.value(result)
        mark = ("passed" if c.passed(result) else "FAILED") if c.counts else "(not counted)"
        shown = "-" if value is None else f"{value:.4f}"
        log(f"{c.name}: {shown} against {c.bar:.4f} {mark}")
    log(f"the gate: {'passed' if passed else 'failed'}")
    return Verdict(passed, result, summary)
