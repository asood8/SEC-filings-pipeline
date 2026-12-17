# %% [markdown]
# # Filingwire: training the timeline model
#
# This trains the neural timeline model (ADR-0024, phase 2) on a GPU, once for each set of
# settings in `RUNS`, scores each on the validation years (2022-2023) next to the Hawkes
# baseline, and keeps the best. With `GATE` on, the kept model alone is then scored on the test
# years (2024 on) against the gate's bar.
#
# - **Input:** the dataset `filingwire-timeline`, made by `filings-timeline package`.
# - **Settings:** Accelerator **GPU T4 x2**. Kaggle's PyTorch is built for CUDA 13, which
#   doesn't run on the P100. Internet can stay off.
# - **Output** (`/kaggle/working`): every run in `runs/`, and the kept one in `neural/`: the
#   weights (`weights.npz`, `config.json`), the scores (`training.json`, `neural.md`, and
#   `gate.json`, `gate.md` if gated), and `run.json` (the runs, versions, timings, SHA-256s).
#
# Its source is `libs/timeline/kaggle/train.py` in the repository. It runs outside Kaggle
# too: the `FILINGS_KAGGLE_*` variables change its folders and settings.

# %%
import hashlib
import importlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

STARTED = time.monotonic()

# One `filings-timeline train` per entry, with these options (empty: the defaults in
# neural.Config), e.g. [[], ["--width", "192"], ["--dropout", "0.2"]]. The run with the lowest
# NLL per non-routine event on the validation years is kept.
RUNS: list[list[str]] = [[]]
# Score the kept model on the test years (`filings-timeline gate`). Turn it on only for the
# final settings, once the gate's third condition is decided (ADR-0024): the test years judge
# one model, once.
GATE = False
# The reason to gate a model although the gate's log (packaged with the dataset) lists others:
# a second look at the test years, which the log records. None: refuse.
AGAIN: str | None = None
# Start no further run if the longest so far (and the gate) might not finish within this many
# hours of the start: Kaggle stops a session at its time limit, and the output is lost.
HOURS = 8.0

RUNS = json.loads(os.environ.get("FILINGS_KAGGLE_RUNS", json.dumps(RUNS)))
GATE = os.environ.get("FILINGS_KAGGLE_GATE", "1" if GATE else "0") == "1"
AGAIN = os.environ.get("FILINGS_KAGGLE_AGAIN", AGAIN or "") or None
HOURS = float(os.environ.get("FILINGS_KAGGLE_HOURS", str(HOURS)))
INPUT = Path(os.environ.get("FILINGS_KAGGLE_INPUT", "/kaggle/input"))
WORKING = Path(os.environ.get("FILINGS_KAGGLE_WORKING", "/kaggle/working"))
ALLOW_CPU = os.environ.get("FILINGS_KAGGLE_ALLOW_CPU") == "1"

if not RUNS or not all(isinstance(r, list) and all(isinstance(a, str) for a in r) for r in RUNS):
    raise RuntimeError("RUNS must be a list of option lists, e.g. [[], ['--width', '192']]")
for options in RUNS:
    if {"--out", "--device", "--data-dir"} & {o.split("=")[0] for o in options}:
        raise RuntimeError("the notebook sets --out, --device and --data-dir itself")


def option(options: list[str], name: str) -> str | None:
    """An option's value in a run's options (`--name value` or `--name=value`)."""
    for i, argument in enumerate(options):
        if argument == name and i + 1 < len(options):
            return options[i + 1]
        if argument.startswith(name + "="):
            return argument.split("=", 1)[1]
    return None


# Checked now, not after hours of training: runs are compared on the validation years, so they
# must score the same companies.
if len({option(r, "--validation-sample") for r in RUNS}) > 1:
    raise RuntimeError("every run must have the same --validation-sample, to be compared")

# %% [markdown]
# ## The dataset
#
# Find it under the inputs and check every file against its manifest.

# %%
manifests = [p for p in INPUT.rglob("manifest.json") if (p.parent / "events.npz").exists()]
if len(manifests) != 1:
    raise RuntimeError(
        f"expected one filingwire-timeline dataset under {INPUT}, found {len(manifests)}: "
        "add it with 'Add Input'"
    )
SOURCE = manifests[0].parent
manifest = json.loads(manifests[0].read_text())


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


for name, expected in manifest["files"].items():
    if sha256(SOURCE / name) != expected["sha256"]:
        raise RuntimeError(f"{name} doesn't match the manifest: upload the dataset again")
print(f"{len(manifest['files'])} files checked in {SOURCE}")
print(f"packaged {manifest['made']} from commit {manifest['commit']}")
if manifest["uncommitted_changes"]:
    print("note: the package had changes not yet committed")

# %% [markdown]
# ## The machine

# %%
import numpy  # noqa: E402
import torch  # noqa: E402

if sys.version_info < (3, 12):  # noqa: UP036 (Kaggle's Python, not ours)
    raise RuntimeError(f"the timeline package needs Python 3.12 or later, not {sys.version}")
print(f"Python {sys.version.split()[0]}, PyTorch {torch.__version__}, numpy {numpy.__version__}")
GPU: str | None = None
if torch.cuda.is_available():
    GPU = torch.cuda.get_device_name(0)
    major, minor = torch.cuda.get_device_capability(0)
    if f"sm_{major}{minor}" not in torch.cuda.get_arch_list():
        raise RuntimeError(
            f"this PyTorch has no code for the {GPU}: choose Accelerator GPU T4 x2 in the "
            "notebook's settings"
        )
    print(f"GPU: {GPU} (compute capability {major}.{minor})")
    DEVICE = "cuda"
elif ALLOW_CPU:
    print("no GPU: running on the CPU")
    DEVICE = "cpu"
else:
    raise RuntimeError("no GPU: choose Accelerator GPU T4 x2 in the notebook's settings")

# %% [markdown]
# ## The code
#
# The timeline package from the dataset's wheel. It needs only numpy and PyTorch here, which
# Kaggle has, so nothing is downloaded.

# %%
if importlib.util.find_spec("filings_timeline") is None:
    wheel = str(SOURCE / manifest["wheel"])
    pip = [sys.executable, "-m", "pip", "install", "--quiet", "--no-deps", "--no-index"]
    subprocess.run([*pip, wheel], check=True)
    importlib.invalidate_caches()
from filings_timeline.cli import main  # noqa: E402

if GATE:  # what would stop the gate, checked before any training
    from filings_timeline.evaluate import Result
    from filings_timeline.gate import check_log, read_log
    from filings_timeline.report import gate_conditions

    check_log(read_log(SOURCE / "gate-log.jsonl"), None, AGAIN)
    scores = json.loads((SOURCE / "evaluation.json").read_text())["results"]
    if not gate_conditions([Result.from_json(r) for r in scores]):
        raise RuntimeError("evaluation.json has no Hawkes score on the test years")

# %% [markdown]
# ## Training
#
# The data folder `filings-timeline` expects, from links to the inputs (outside
# `/kaggle/working`, so they aren't saved with the output). Then one run per entry of `RUNS`.

# %%
data = Path(tempfile.mkdtemp(prefix="filingwire-"))
for folder, names in {
    "dataset": ("events.npz", "meta.json"),
    "models": ("hawkes.npz", "evaluation.json"),
}.items():
    (data / folder).mkdir()
    for name in names:
        (data / folder / name).symlink_to(SOURCE / name)

RUNS_DIR = WORKING / "runs"
OUT = WORKING / "neural"
runs: list[dict[str, Any]] = []
for number, options in enumerate(RUNS, 1):
    hours = (time.monotonic() - STARTED) / 3600
    longest = max((r["minutes"] for r in runs), default=0.0) / 60
    scoring = max((r["scoring_minutes"] for r in runs), default=0.0) / 60
    needed = longest + (2 * scoring if GATE else 0.0)  # the test years: about twice validation
    if runs and hours + needed > HOURS:
        print(f"stopping after {len(runs)} of {len(RUNS)} runs: run {number} might not finish")
        print(f"within HOURS = {HOURS} ({hours:.1f} hours so far)")
        break
    print(f"run {number} of {len(RUNS)}: {' '.join(options) or 'the defaults'}")
    started = time.monotonic()
    out = RUNS_DIR / f"run-{number}"
    arguments = ["--data-dir", str(data), "train", "--out", str(out), "--device", DEVICE]
    status = main([*arguments, *options])
    if status != 0:
        raise RuntimeError(f"run {number} stopped with status {status}")
    minutes = (time.monotonic() - started) / 60
    training = json.loads((out / "training.json").read_text())
    validation = training["validation"]
    runs.append(
        {
            "run": number,
            "arguments": options,
            "folder": out.name,
            "minutes": round(minutes, 1),
            "scoring_minutes": round(minutes - training["train_minutes"], 1),
            "validation_companies_sha256": training["validation_companies_sha256"],
            **{
                key: validation[key]
                for key in (
                    "nll_nonroutine",
                    "nll_after_quiet",
                    "nll_after_quiet_from_hour",
                    "calibration",
                )
            },
        }
    )
    print(f"{minutes:.1f} minutes")

if len({r["validation_companies_sha256"] for r in runs}) > 1:
    raise RuntimeError(
        "the runs were scored on different validation companies (their --sample or "
        "--validation-sample differ), so they can't be compared"
    )
best = min(runs, key=lambda r: r["nll_nonroutine"])
shutil.copytree(RUNS_DIR / best["folder"], OUT)
print("validation years, NLL per non-routine event (after a quiet hour; from one hour on):")
for r in runs:
    chosen = "  <- kept" if r is best else ""
    line = f"{r['nll_nonroutine']:.4f} ({r['nll_after_quiet']}; {r['nll_after_quiet_from_hour']})"
    print(f"  run {r['run']}: {line}{chosen}")

# %% [markdown]
# ## The gate
#
# Only with `GATE` on: the kept model on the test years, against the bar from the classical
# models' test scores. A failed gate is a result, not an error.

# %%
gate: dict[str, Any] | None = None
if GATE:
    # The log goes with the output, starting from the packaged one: add it to the local
    # models/gate-log.jsonl when the results are fetched.
    gate_log = WORKING / "gate-log.jsonl"
    if (SOURCE / "gate-log.jsonl").exists():
        shutil.copy2(SOURCE / "gate-log.jsonl", gate_log)
    arguments = ["--data-dir", str(data), "gate", "--model", str(OUT), "--device", DEVICE]
    arguments += ["--log", str(gate_log), *(["--again", AGAIN] if AGAIN else [])]
    status = main(arguments)
    if status not in (0, 1):
        raise RuntimeError(f"the gate stopped with status {status}")
    gate = json.loads((OUT / "gate.json").read_text())
else:
    print("GATE is off: the test years were not scored")

# %% [markdown]
# ## The record

# %%
run = {
    "package": {key: manifest[key] for key in ("made", "commit", "uncommitted_changes", "wheel")},
    "runs": runs,
    "kept": best["run"],
    "gate": None if gate is None else {key: gate[key] for key in ("passed", "third_condition")},
    "hours_limit": HOURS,
    "device": DEVICE,
    "gpu": GPU,
    "python": sys.version.split()[0],
    "torch": torch.__version__,
    "numpy": numpy.__version__,
    "minutes": round((time.monotonic() - STARTED) / 60, 1),
    "outputs": {p.name: sha256(p) for p in sorted(OUT.iterdir()) if p.name != "run.json"},
}
(OUT / "run.json").write_text(json.dumps(run, indent=2) + "\n")
print(json.dumps(run, indent=2))
