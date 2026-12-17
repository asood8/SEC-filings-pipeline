"""Package the neural model's training run for Kaggle (ADR-0024, phase 2).

`filings-timeline package` writes two folders:

- `dataset/`, a Kaggle dataset: what the notebook reads, in one flat folder (Kaggle's uploader
  skips folders): the dataset's `events.npz` and `meta.json`, the Hawkes model and its scores
  (`hawkes.npz`, `evaluation.json`, for the comparison), this package as a wheel, and
  `manifest.json` with each file's SHA-256 and the git commit it was made from.
- `notebook/`, a Kaggle notebook: `libs/timeline/kaggle/train.py` as a notebook, with its
  `kernel-metadata.json` (private, GPU T4, no internet: it installs nothing from the network).

Upload them with the Kaggle CLI, `kaggle datasets create -p dataset` then
`kaggle kernels push -p notebook`, or by hand on Kaggle's website.
"""

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path

DATASET_SLUG = "filingwire-timeline"
NOTEBOOK_TITLE = "Filingwire timeline training"
NOTEBOOK_SLUG = "filingwire-timeline-training"
# Kaggle's PyTorch is built for CUDA 13, which doesn't run on the P100.
MACHINE_SHAPE = "NvidiaTeslaT4"
PLACEHOLDER_OWNER = "your-kaggle-username"
LIBRARY = Path(__file__).resolve().parents[2]  # libs/timeline
REPOSITORY = LIBRARY.parents[1]
# The notebook's source: Python with `# %%` lines between cells (the "percent" format).
NOTEBOOK_SOURCE = LIBRARY / "kaggle" / "train.py"
INPUTS = {
    "dataset": ("events.npz", "meta.json"),
    "models": ("hawkes.npz", "evaluation.json"),
}
# Packaged when there is one: the gate's log, so the notebook's gate knows every model the
# test years have judged, wherever it was scored.
GATE_LOG = "gate-log.jsonl"


def package(
    data_dir: Path, out: Path, *, owner: str = PLACEHOLDER_OWNER, wheel: Path | None = None
) -> dict[str, object]:
    """Write `out/dataset` and `out/notebook`; returns the manifest."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", owner):
        raise ValueError(f"not a Kaggle username: {owner!r}")
    missing = [
        f"{folder}/{name}"
        for folder, names in INPUTS.items()
        for name in names
        if not (data_dir / folder / name).exists()
    ]
    if missing:
        raise FileNotFoundError(
            f"missing in {data_dir}: {', '.join(missing)} "
            "(run `filings-timeline build`, then `filings-timeline baselines`)"
        )
    dataset, notebook = out / "dataset", out / "notebook"
    for folder in (dataset, notebook):
        if folder.exists():
            raise FileExistsError(f"{folder} exists: remove it or choose another --out")
    dataset.mkdir(parents=True)
    notebook.mkdir(parents=True)

    for kind, names in INPUTS.items():
        for name in names:
            shutil.copy2(data_dir / kind / name, dataset / name)
    if (data_dir / "models" / GATE_LOG).exists():
        shutil.copy2(data_dir / "models" / GATE_LOG, dataset / GATE_LOG)
    with tempfile.TemporaryDirectory() as scratch:
        built = wheel or _build_wheel(Path(scratch))
        shutil.copy2(built, dataset / built.name)
    commit, changed = _git_state()
    manifest: dict[str, object] = {
        "made": datetime.now(UTC).isoformat(timespec="seconds"),
        "commit": commit,
        "uncommitted_changes": changed,
        "wheel": built.name,
        "files": {
            path.name: {"sha256": sha256(path), "bytes": path.stat().st_size}
            for path in sorted(dataset.iterdir())
        },
    }
    (dataset / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    (dataset / "dataset-metadata.json").write_text(
        json.dumps(
            {
                "title": "Filingwire timeline training data",
                "id": f"{owner}/{DATASET_SLUG}",
                "licenses": [{"name": "other"}],
                "description": (
                    "Companies' filing timelines since 2006, built from SEC EDGAR's bulk data "
                    "(public U.S. government data) by the Filingwire repository's "
                    "`filings-timeline build`, with the Hawkes baseline and the code that "
                    "trains the neural model (ADR-0024). Made from commit "
                    f"{commit or 'unknown'}."
                ),
            },
            indent=2,
        )
        + "\n"
    )

    code_file = f"{NOTEBOOK_SLUG}.ipynb"
    (notebook / code_file).write_text(
        json.dumps(to_notebook(NOTEBOOK_SOURCE.read_text()), indent=1)
    )
    (notebook / "kernel-metadata.json").write_text(
        json.dumps(
            {
                "id": f"{owner}/{NOTEBOOK_SLUG}",
                "title": NOTEBOOK_TITLE,
                "code_file": code_file,
                "language": "python",
                "kernel_type": "notebook",
                "is_private": "true",
                "enable_gpu": "true",
                "enable_internet": "false",
                "machine_shape": MACHINE_SHAPE,
                "dataset_sources": [f"{owner}/{DATASET_SLUG}"],
                "competition_sources": [],
                "kernel_sources": [],
            },
            indent=2,
        )
        + "\n"
    )
    return manifest


def to_notebook(source: str) -> dict[str, object]:
    """A notebook (nbformat 4.5) from Python in the percent format: a `# %%` line starts a
    code cell, `# %% [markdown]` a text cell whose lines are comments."""
    cells: list[dict[str, object]] = []
    kind, lines = "code", list[str]()

    def flush() -> None:
        while lines and not lines[-1].strip():
            lines.pop()
        while lines and not lines[0].strip():
            lines.pop(0)
        if not lines:
            return
        text = [_uncomment(line) for line in lines] if kind == "markdown" else lines
        cell: dict[str, object] = {
            "cell_type": kind,
            "id": f"cell-{len(cells)}",
            "metadata": {},
            "source": [line + "\n" for line in text[:-1]] + [text[-1]],
        }
        if kind == "code":
            cell |= {"execution_count": None, "outputs": []}
        cells.append(cell)

    for line in source.splitlines():
        if line.startswith("# %%"):
            flush()
            kind, lines = ("markdown" if "[markdown]" in line else "code"), []
        else:
            lines.append(line)
    flush()
    return {
        "cells": cells,
        "metadata": {
            "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
            "language_info": {"name": "python"},
        },
        "nbformat": 4,
        "nbformat_minor": 5,
    }


def _uncomment(line: str) -> str:
    return "" if line == "#" else line.removeprefix("# ")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _build_wheel(directory: Path) -> Path:
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError("building the wheel needs uv on PATH (or pass --wheel)")
    subprocess.run(
        [uv, "build", "--package", "filings-timeline", "--wheel", "--out-dir", str(directory)],
        check=True,
        cwd=REPOSITORY,
        capture_output=True,
    )
    (built,) = directory.glob("filings_timeline-*.whl")
    return built


def _git_state() -> tuple[str | None, bool]:
    """The commit checked out, and whether the timeline package differs from it."""
    root = REPOSITORY
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True
        ).stdout.strip()
        status = subprocess.run(
            ["git", "status", "--porcelain", "--", "libs/timeline"],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return None, True
    return commit, bool(status.strip())
