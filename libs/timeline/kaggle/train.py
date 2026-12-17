# %% [markdown]
# # Filingwire: training the timeline model
#
# This trains the neural timeline model (ADR-0024, phase 2) on a GPU, then scores it on the
# validation years (2022-2023) next to the Hawkes baseline. The test years (2024 on) are left
# for the gate.
#
# - **Input:** the dataset `filingwire-timeline`, made by `filings-timeline package`.
# - **Settings:** Accelerator **GPU T4 x2**. Kaggle's PyTorch is built for CUDA 13, which
#   doesn't run on the P100. Internet can stay off.
# - **Output** (`/kaggle/working/neural`): the weights (`weights.npz`, `config.json`), the
#   scores (`training.json`, `neural.md`), and `run.json` (versions, timings, SHA-256s).
#
# Its source is `libs/timeline/kaggle/train.py` in the repository. It runs outside Kaggle
# too: the `FILINGS_KAGGLE_*` variables change its folders and settings.

# %%
import hashlib
import importlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# `filings-timeline train`'s options. Empty: the defaults (neural.Config).
ARGUMENTS: list[str] = []

ARGUMENTS = json.loads(os.environ.get("FILINGS_KAGGLE_ARGUMENTS", json.dumps(ARGUMENTS)))
INPUT = Path(os.environ.get("FILINGS_KAGGLE_INPUT", "/kaggle/input"))
WORKING = Path(os.environ.get("FILINGS_KAGGLE_WORKING", "/kaggle/working"))
ALLOW_CPU = os.environ.get("FILINGS_KAGGLE_ALLOW_CPU") == "1"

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

# %% [markdown]
# ## Training
#
# The data folder `filings-timeline` expects, from links to the inputs (outside
# `/kaggle/working`, so they aren't saved with the output).

# %%
data = Path(tempfile.mkdtemp(prefix="filingwire-"))
for folder, names in {
    "dataset": ("events.npz", "meta.json"),
    "models": ("hawkes.npz", "evaluation.json"),
}.items():
    (data / folder).mkdir()
    for name in names:
        (data / folder / name).symlink_to(SOURCE / name)

OUT = WORKING / "neural"
started = time.monotonic()
status = main(["--data-dir", str(data), "train", "--out", str(OUT), "--device", DEVICE, *ARGUMENTS])
minutes = (time.monotonic() - started) / 60
if status != 0:
    raise RuntimeError(f"training stopped with status {status}")
print(f"{minutes:.1f} minutes")

# %% [markdown]
# ## The record

# %%
run = {
    "package": {key: manifest[key] for key in ("made", "commit", "uncommitted_changes", "wheel")},
    "arguments": ARGUMENTS,
    "device": DEVICE,
    "gpu": GPU,
    "python": sys.version.split()[0],
    "torch": torch.__version__,
    "numpy": numpy.__version__,
    "minutes": round(minutes, 1),
    "outputs": {p.name: sha256(p) for p in sorted(OUT.iterdir()) if p.name != "run.json"},
}
(OUT / "run.json").write_text(json.dumps(run, indent=2) + "\n")
print(json.dumps(run, indent=2))
