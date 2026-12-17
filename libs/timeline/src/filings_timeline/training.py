"""`filings-timeline train`: fit the neural model and score it on the validation years with
the code that scored the baselines (ADR-0024, phase 2). The test years are left for the gate.

Imports PyTorch (dependency group `ml`).
"""

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import torch

from filings_timeline import baselines, neural
from filings_timeline.evaluate import Result, evaluate, marks_reference
from filings_timeline.hazard import HazardModel
from filings_timeline.report import render_neural
from filings_timeline.timeline import Timeline

BATCH_COMPANIES = 200  # companies whose intensities are held at once while walking
VALIDATION_SEED = 1  # the validation sample's generator (the training sample's is 0)


def run_training(
    timeline: Timeline,
    out: Path,
    *,
    baselines_dir: Path | None = None,
    sample: int | None = None,
    validation_sample: int | None = None,
    device: torch.device,
    settings: dict[str, object] | None = None,
    steps_per_epoch: int | None = None,
    log: Callable[[str], None] = print,
) -> tuple[Result, dict[str, object]]:
    """Train on the training years, keep the epoch best on validation, save the model in `out`
    and write `training.json` and `neural.md` there. With a validation sample, the Hawkes
    baseline (from `baselines_dir`) is scored again on the same companies, to compare.

    Refuses an `out` the gate has scored (`gate.json`): new weights there would sit beside
    another model's verdict."""
    if (out / "gate.json").exists():
        raise FileExistsError(
            f"{out} holds a model scored on the test years ({out / 'gate.json'}); "
            "train into another folder (--out)"
        )
    started = time.monotonic()
    windows = timeline.windows()
    train_companies = np.unique(timeline.company_of()[timeline.days < timeline.validation_start])
    if sample and sample < len(train_companies):
        train_companies = np.sort(
            np.random.default_rng(0).choice(train_companies, sample, replace=False)
        )
    # A generator of its own, so the validation companies depend only on `validation_sample`:
    # runs with different training samples are compared on the same companies.
    validation_companies = timeline.active(windows["validation"])
    if validation_sample and validation_sample < len(validation_companies):
        validation_companies = np.sort(
            np.random.default_rng(VALIDATION_SEED).choice(
                validation_companies, validation_sample, replace=False
            )
        )
    config = neural.default_config(timeline, **(settings or {}))
    data = neural.Data(timeline, config.marks)
    prior = baselines.prior_rates(timeline, timeline.validation_start)
    log(
        f"training on {len(train_companies):,} companies, "
        f"validating on {len(validation_companies):,}"
    )
    model, record = neural.train(
        data,
        config,
        train_companies,
        validation_companies,
        device=device,
        prior_rate=prior,
        log=log,
        steps_per_epoch=steps_per_epoch,
    )
    neural.save(model, out)
    train_minutes = round((time.monotonic() - started) / 60, 1)

    walker = HazardModel(
        "neural", timeline, neural.hazards(model, data, device), batch_companies=BATCH_COMPANIES
    )
    result = evaluate(walker, timeline, windows["validation"], companies=validation_companies)
    details = neural.score(model, data, validation_companies, windows["validation"], device)
    compared = _baseline(
        baselines_dir, timeline, validation_companies, sampled=bool(validation_sample)
    )
    reference = marks_reference(timeline, windows["validation"], companies=validation_companies)
    summary: dict[str, object] = {
        "trained_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "train_minutes": train_minutes,
        "device": str(device),
        "training": _jsonable(asdict(record)),
        "validation": result.to_json(),
        "validation_marks_nll": details.marks_nll(),
        "marks_reference": reference,
        "hawkes_validation": compared.to_json() if compared else None,
        "validation_sampled": bool(validation_sample),
        # Which companies: runs are compared on validation only if these match.
        "validation_companies": len(validation_companies),
        "validation_companies_sha256": companies_sha256(validation_companies),
    }
    (out / "training.json").write_text(json.dumps(summary, indent=1))
    (out / "neural.md").write_text(
        render_neural(result, compared, record, details.marks_nll(), reference)
    )
    log(
        f"neural on validation: {result.nll_nonroutine:.4f} nats per non-routine event "
        f"({result.nll_after_quiet} after a quiet hour, {result.nll_after_quiet_from_hour} from "
        f"one hour on), calibration {result.calibration}"
    )
    return result, summary


def companies_sha256(companies: np.ndarray) -> str:
    return hashlib.sha256(np.asarray(companies, dtype="<i8").tobytes()).hexdigest()


def _baseline(
    directory: Path | None, timeline: Timeline, companies: np.ndarray, *, sampled: bool
) -> Result | None:
    """The Hawkes baseline on the same validation companies."""
    if directory is None or not (directory / "hawkes.npz").exists():
        return None
    window = timeline.windows()["validation"]
    if not sampled and (directory / "evaluation.json").exists():
        saved = json.loads((directory / "evaluation.json").read_text())["results"]
        for r in saved:
            if r["model"] == "hawkes" and r["window"] == "validation":
                return Result.from_json(r)
    model = baselines.load(directory / "hawkes.npz", timeline.tokens)
    return evaluate(model, timeline, window, companies=companies)


def _jsonable(value: object) -> object:
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value
