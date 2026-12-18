"""The parser image carries the gated timeline model (ADR-0024, phase 3), pinned by SHA-256 to
its GitHub Release, where the parser's settings look for it."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[1]
RELEASE = "https://github.com/asood8/SEC-filings-pipeline/releases/download/timeline-model-1"
MODEL_DIR = "/opt/timeline-model"


def parser_stage() -> str:
    text = (ROOT / "docker" / "service.Dockerfile").read_text()
    match = re.search(r"^FROM runtime AS cmd-filings-parser\n(.*?)(?=^FROM )", text, re.M | re.S)
    assert match, "no parser stage"
    return match.group(1).replace("\\\n", " ")


def test_the_parser_image_adds_the_released_model_files_pinned() -> None:
    stage = parser_stage()
    assert f"ARG TIMELINE_MODEL={RELEASE}\n" in stage
    added = re.findall(
        r"^ADD --chmod=0644 --checksum=sha256:([0-9a-f]{64}) +\$\{TIMELINE_MODEL\}/(\S+) +(\S+)$",
        stage,
        re.M,
    )
    assert [(name, dest) for _, name, dest in added] == [
        ("config.json", f"{MODEL_DIR}/config.json"),
        ("weights.npz", f"{MODEL_DIR}/weights.npz"),
    ]


def test_the_app_user_can_enter_the_model_directory() -> None:
    """ADD creates a missing directory with the files' --chmod (0644), which the app's user can't
    enter: the parser crash-looped on it (2026-12-17). The directory is made 0755 first, as root,
    and the stage ends as the app's user again."""
    lines = [line.strip() for line in parser_stage().splitlines() if line.strip()]
    lines = [line for line in lines if not line.startswith("#")]
    made = lines.index(f"RUN install -d -m 0755 {MODEL_DIR}")
    first_add = next(i for i, line in enumerate(lines) if line.startswith("ADD "))
    assert lines[made - 1] == "USER root"
    assert made < first_add
    assert [line for line in lines if line.startswith("USER ")][-1] == "USER 10001:10001"


def test_the_parser_scores_with_the_model_in_its_image() -> None:
    manifest = yaml.safe_load((ROOT / "deploy" / "k8s" / "base" / "parser.yaml").read_text())
    (container,) = manifest["spec"]["template"]["spec"]["containers"]
    env = {e["name"]: e.get("value") for e in container["env"]}
    assert env["TIMELINE_MODEL_DIR"] == MODEL_DIR


def test_the_image_smoke_test_loads_the_model_from_the_same_directory() -> None:
    smoke = (ROOT / "docker" / "smoke.py").read_text()
    assert f'MODEL_DIR = "{MODEL_DIR}"' in smoke
