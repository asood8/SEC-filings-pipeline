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
