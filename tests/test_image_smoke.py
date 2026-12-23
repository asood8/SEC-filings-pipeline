"""docker/smoke.py, the check each built image runs as its own user (the Images workflow): here
in the dev environment, where every service's package is installed."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

SMOKE = Path(__file__).parents[1] / "docker" / "smoke.py"


def smoke(package: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SMOKE), package],
        capture_output=True,
        text=True,
        env={**os.environ, **env},
        timeout=120,
    )


@pytest.mark.parametrize(
    "package", ["filings-api", "filings-discovery", "filings-notifier", "filings-summarizer"]
)
def test_every_command_of_the_package_imports(package: str) -> None:
    result = smoke(package)
    assert result.returncode == 0, result.stderr
    assert f"{package}: ok as uid" in result.stdout


def test_the_api_check_covers_the_app_uvicorn_starts() -> None:
    assert "filings_api.app:create_app imports" in smoke("filings-api").stdout


@pytest.mark.skipif(os.getuid() == 0, reason="root reads any file")
def test_the_parser_fails_on_a_model_its_user_cannot_read(tmp_path: Path) -> None:
    """The 2026-12-17 image: the model's directory 0644, so its files can't be opened."""
    model = tmp_path / "timeline-model"
    model.mkdir()
    (model / "config.json").write_text("{}")
    model.chmod(0o644)
    try:
        result = smoke("filings-parser", TIMELINE_MODEL_DIR=str(model))
    finally:
        model.chmod(0o755)
    assert result.returncode != 0
    assert "Permission denied" in result.stderr


def test_an_unknown_package_fails() -> None:
    assert smoke("filings-nothing").returncode != 0


def random_model(path: Path) -> Path:
    """A model over production's vocabulary with random weights: loads, but isn't the model the
    forecast calibration was fitted for."""
    import json

    import numpy as np

    from filings_timeline import features, inference
    from filings_timeline.events import MARK_COLUMNS
    from filings_timeline.timeline import Timeline
    from filings_timeline.vocab import TOKENS

    marks = {name: np.array([15]) for name in MARK_COLUMNS}
    sizes = features.feature_sizes(
        Timeline.from_arrays(
            company=np.zeros(1, dtype=np.intp),
            days=np.zeros(1),
            token=np.zeros(1, dtype=np.intp),
            tokens=TOKENS,
            end=1.0,
            validation_start=0.0,
            test_start=0.0,
            marks=marks,
        )
    )
    config = inference.Config(
        sizes=sizes, tokens=TOKENS, marks=MARK_COLUMNS, context=16, width=16, layers=1, heads=2
    )
    rng = np.random.default_rng(0)
    weights = {n: rng.normal(0, 0.4, s) for n, s in inference.weight_shapes(config).items()}
    path.mkdir()
    np.savez(path / "weights.npz", **weights)  # type: ignore[arg-type]
    (path / "config.json").write_text(json.dumps(config.to_json()))
    return path


def test_the_parser_fails_on_a_model_the_forecast_calibration_doesnt_fit(tmp_path: Path) -> None:
    result = smoke("filings-parser", TIMELINE_MODEL_DIR=str(random_model(tmp_path / "model")))
    assert result.returncode != 0
    assert "the calibration was fitted for the model 105f5dc3a700" in result.stderr


RELEASED_MODEL = Path.home() / ".cache" / "filings" / "timeline" / "models" / "neural"


@pytest.mark.skipif(
    not (RELEASED_MODEL / "weights.npz").exists(), reason="the released model isn't downloaded"
)
def test_the_parser_passes_with_the_released_model() -> None:
    result = smoke("filings-parser", TIMELINE_MODEL_DIR=str(RELEASED_MODEL))
    assert result.returncode == 0, result.stderr
    assert "the forecast calibration fits that model" in result.stdout
