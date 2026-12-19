"""Smoke test of a built service image, run inside it as the image's own user.

The Images workflow runs it on each build before anything tags or deploys the image:

    docker run --rm -i --entrypoint python IMAGE - filings-SERVICE < docker/smoke.py

It checks that the user isn't root, that every command the image can run imports (the package's
console scripts, and the API's app factory, which uvicorn starts), and that the parser loads
its timeline model the way the parser does at start, and that the nightly forecast job's
calibration (filings_common/timeline_forecast.json) was fitted for that model. On 2026-12-17 the
parser crash-looped because the app's user couldn't open that model's directory; every other
check had passed.
"""

import importlib
import os
import sys
from importlib.metadata import distribution
from pathlib import Path

# Where the parser image keeps the model, as deploy/k8s/base/parser.yaml's TIMELINE_MODEL_DIR
# (tests/test_timeline_model_image.py checks). The environment can point elsewhere.
MODEL_DIR = "/opt/timeline-model"
# The image's command when it isn't a console script.
FACTORIES = {"filings-api": ["filings_api.app:create_app"]}


def load(target: str) -> object:
    module, _, attribute = target.partition(":")
    return getattr(importlib.import_module(module), attribute)


def main(package: str) -> None:
    if os.getuid() == 0:
        raise SystemExit("the image runs as root")
    targets = [
        entry_point.value
        for entry_point in distribution(package).entry_points
        if entry_point.group == "console_scripts"
    ] + FACTORIES.get(package, [])
    if not targets:
        raise SystemExit(f"{package} has no command")
    for target in targets:
        load(target)
        print(f"{package}: {target} imports")
    if package == "filings-parser":
        from filings_parser.scoring import TimelineScoring

        model_dir = Path(os.environ.get("TIMELINE_MODEL_DIR", MODEL_DIR))
        TimelineScoring(model_dir)
        print(f"{package}: the timeline model in {model_dir} loads")
        from filings_timeline.nightly import Calibration, Nightly

        Nightly(model_dir, Calibration.load())  # refuses a calibration for another model
        print(f"{package}: the forecast calibration fits that model")
    print(f"{package}: ok as uid {os.getuid()}")


if __name__ == "__main__":
    main(sys.argv[1])
