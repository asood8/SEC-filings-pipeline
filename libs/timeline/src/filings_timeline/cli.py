"""`filings-timeline`: build the dataset of companies' filing timelines (ADR-0024).

    filings-timeline download [--refresh]   # SEC's bulk files, through the EDGAR client
    filings-timeline build                  # the dataset, from the downloads (no network)
    filings-timeline stats                  # a report on the dataset (report.md)
    filings-timeline baselines [--sample N] # fit and score the classical models (phase 1)
    filings-timeline baselines --rescore    # score the saved models again
    filings-timeline train [--sample N]     # fit the neural model, score validation (phase 2)
    filings-timeline package --owner USER   # the training run's files for Kaggle (phase 2)
    filings-timeline gate                   # the chosen model on the test years, once
    filings-timeline forecast-check         # its forecasts on the validation years (phase 5)
    filings-timeline forecast-check --window test  # ... and on the test years, once
    filings-timeline follows                # what tends to follow each kind of filing

Everything lives under `--data-dir` (default ~/.cache/filings/timeline): `raw/` for the
downloads (a few GB), `dataset/` for the dataset, `models/` for fitted models and scores
(`models/neural/` for the neural model; training needs the `ml` dependency group), and
`package` writes its upload folders to `kaggle/`.
Downloading needs the SEC settings (SEC_CONTACT_EMAIL) and Valkey for the shared rate limit,
like discovery.
"""

import argparse
import logging
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import torch

    from filings_timeline.sources import RawFiles

# The models multiply small matrices thousands of times; one thread each is faster than
# numpy's default of one per core. Set before numpy is imported.
for _variable in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_variable, "1")

DEFAULT_DATA_DIR = Path.home() / ".cache" / "filings" / "timeline"
# The neural model's settings `train` can change (neural.Config), with their types.
TRAIN_SETTINGS: dict[str, type] = {
    "epochs": int,
    "context": int,
    "width": int,
    "layers": int,
    "heads": int,
    "dropout": float,
    "batch": int,
    "learning_rate": float,
    "weight_decay": float,
    "warmup": int,
    "patience": int,
    "seed": int,
    "max_log_rate": float,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="filings-timeline", description=__doc__.split("\n")[0])
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    commands = parser.add_subparsers(dest="command", required=True)
    download = commands.add_parser("download", help="fetch SEC's bulk files")
    download.add_argument(
        "--refresh",
        action="store_true",
        help="fetch the submissions archive and the newest quarter again",
    )
    build_command = commands.add_parser("build", help="build the dataset from the downloads")
    build_command.add_argument(
        "--min-periodic",
        type=int,
        default=None,
        help="annual or quarterly reports since 2006 a company needs to be included (default 4)",
    )
    commands.add_parser("stats", help="write a report on the dataset")
    commands.add_parser(
        "seed",
        help="write the watchlist companies' history into company_events (DATABASE_URL)",
    )
    baselines_command = commands.add_parser(
        "baselines", help="fit the rate, calendar and Hawkes models and score them"
    )
    baselines_command.add_argument(
        "--sample",
        type=int,
        default=None,
        help="fit the calendar and Hawkes models on this many companies (default: all)",
    )
    baselines_command.add_argument(
        "--iterations", type=int, default=30, help="most EM iterations for the Hawkes model"
    )
    baselines_command.add_argument(
        "--rescore", action="store_true", help="score the saved models again, without fitting"
    )
    train_command = commands.add_parser(
        "train", help="fit the neural model and score it on the validation years"
    )
    train_command.add_argument("--sample", type=int, help="train on this many companies")
    train_command.add_argument(
        "--validation-sample", type=int, help="validate on this many companies (default: all)"
    )
    train_command.add_argument("--device", default="auto", help="auto, cpu or cuda")
    train_command.add_argument("--threads", type=int, help="CPU threads (default: half the cores)")
    train_command.add_argument("--steps-per-epoch", type=int, help="cap each epoch's steps")
    train_command.add_argument("--out", type=Path, help="default: <data-dir>/models/neural")
    for name, kind in TRAIN_SETTINGS.items():
        train_command.add_argument(f"--{name.replace('_', '-')}", type=kind, dest=name)
    gate_command = commands.add_parser(
        "gate", help="score the chosen neural model on the test years against the bar, once"
    )
    gate_command.add_argument("--model", type=Path, help="default: <data-dir>/models/neural")
    gate_command.add_argument("--device", default="auto", help="auto, cpu or cuda")
    gate_command.add_argument("--threads", type=int, help="CPU threads (default: half the cores)")
    gate_command.add_argument("--log", type=Path, help="default: <data-dir>/models/gate-log.jsonl")
    gate_command.add_argument(
        "--again",
        metavar="REASON",
        help="score a model although the log has others: a second look at the test years, "
        "recorded with this reason",
    )
    forecast_command = commands.add_parser(
        "forecast-check",
        help="judge the model's 90-day forecasts against what happened (validation, or the "
        "test years once)",
    )
    forecast_command.add_argument("--window", choices=("validation", "test"), default="validation")
    forecast_command.add_argument("--model", type=Path, help="default: <data-dir>/models/neural")
    forecast_command.add_argument(
        "--companies", type=int, help="a random sample of this many companies (default: all)"
    )
    forecast_command.add_argument("--samples", type=int, default=32, help="futures per forecast")
    forecast_command.add_argument("--workers", type=int, help="processes (default: half the cores)")
    forecast_command.add_argument(
        "--log", type=Path, help="default: <data-dir>/models/forecast-log.jsonl"
    )
    forecast_command.add_argument(
        "--again",
        metavar="REASON",
        help="check on the test years although the log has another method: recorded with it",
    )
    commands.add_parser(
        "follows",
        help="count what tends to follow each kind of filing at large companies (a table for "
        "filings_common)",
    )
    package_command = commands.add_parser(
        "package", help="write the dataset and notebook folders to upload to Kaggle"
    )
    package_command.add_argument(
        "--owner", help="your Kaggle username, for the dataset's and notebook's ids"
    )
    package_command.add_argument("--out", type=Path, help="default: <data-dir>/kaggle")
    package_command.add_argument("--wheel", type=Path, help="this package's wheel, if built")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    # Training and packaging import neither filings_common nor the SEC client: on Kaggle the
    # package is installed without its dependencies.
    dataset = args.data_dir / "dataset"
    if args.command in ("download", "build"):
        from filings_timeline.sources import RawFiles

        raw = RawFiles(args.data_dir / "raw")
        if args.command == "download":
            return _download(raw, refresh=args.refresh)
        from filings_timeline.build import MIN_PERIODIC, build

        build(raw, dataset, min_periodic=args.min_periodic or MIN_PERIODIC)
        return 0
    if args.command == "baselines":
        from filings_timeline.run import rescore, run_baselines
        from filings_timeline.timeline import Timeline

        out = args.data_dir / "models"
        timeline = Timeline.load(dataset)
        if args.rescore:
            rescore(timeline, out)
        else:
            run_baselines(timeline, out, sample=args.sample, iterations=args.iterations)
        print((out / "baselines.md").read_text())
        return 0
    if args.command == "train":
        return _train(args, dataset)
    if args.command == "package":
        return _package(args)
    if args.command == "gate":
        return _gate(args, dataset)
    if args.command == "seed":
        return _seed(args, dataset)
    if args.command == "forecast-check":
        return _forecast_check(args, dataset)
    if args.command == "follows":
        return _follows(args, dataset)
    from filings_timeline.stats import write_report

    report = write_report(dataset)
    print(report.read_text())
    print(f"(written to {report})", file=sys.stderr)
    return 0


def _seed(args: argparse.Namespace, dataset: Path) -> int:
    from filings_common.config import DatabaseSettings
    from filings_common.db import create_engine, session_factory
    from filings_timeline.seed import seed
    from filings_timeline.sources import RawFiles

    engine = create_engine(DatabaseSettings().database_url.get_secret_value(), hide_parameters=True)
    seed(session_factory(engine), dataset, RawFiles(args.data_dir / "raw").submissions)
    return 0


def _follows(args: argparse.Namespace, dataset: Path) -> int:
    from filings_common.follows import FOLLOWS_FILE
    from filings_timeline import follows
    from filings_timeline.timeline import Timeline

    data = follows.build(Timeline.load(dataset))
    out = args.data_dir / "models" / "follows"
    out.mkdir(parents=True, exist_ok=True)
    (out / FOLLOWS_FILE).write_text(follows.write(data))
    report = follows.render(data)
    (out / "follows.md").write_text(report)
    print(report)
    print(f"Wrote {out / FOLLOWS_FILE}; the API reads filings_common's copy.")
    return 0


def _forecast_check(args: argparse.Namespace, dataset: Path) -> int:
    import json
    from datetime import UTC, datetime

    import numpy as np

    from filings_timeline import forecast_check as check
    from filings_timeline.inference import model_sha256
    from filings_timeline.timeline import Timeline

    model_dir = args.model or args.data_dir / "models" / "neural"
    out = args.data_dir / "models" / "forecasts"
    log_path = args.log or args.data_dir / "models" / "forecast-log.jsonl"
    calibration_path = out / "calibration.json"
    timeline = Timeline.load(dataset)
    industry = check.industry_of(json.loads((dataset / "companies.json").read_text()))
    window = timeline.windows()[args.window]
    workers = args.workers or max(1, (os.cpu_count() or 2) // 2)
    model = model_sha256(model_dir)
    if args.window == "test":
        if not calibration_path.exists():
            print(
                "no calibration: run forecast-check on the validation years first", file=sys.stderr
            )
            return 2
        calibration = json.loads(calibration_path.read_text())
        if calibration["model_sha256"] != model:
            print("the calibration was fitted for another model", file=sys.stderr)
            return 2
        seen = check.calibration_id(calibration)
        try:
            check.refuse_seen(check.check_log(log_path), model, seen, args.again)
        except check.CheckError as error:
            print(error, file=sys.stderr)
            return 2

    targets = check.targets_of(timeline.tokens)
    outcomes = check.run(
        timeline,
        model_dir,
        window,
        targets=targets,
        companies=args.companies,
        samples=args.samples,
        workers=workers,
        progress=True,
    )
    outcomes.save(out / f"{args.window}.npz")
    if args.window == "validation":
        shift, rows, rates = check.validation_check(timeline, outcomes, industry, window, targets)
        data = check.calibration_json(outcomes, shift, rows, rates, window, targets)
        data["display_base_rates"] = check.base_rates(timeline, industry, timeline.end).to_json(
            list(timeline.tokens), list(data["shift"])
        )
        calibration_path.write_text(json.dumps(data, indent=1) + "\n")
        report = check.render(
            rows,
            "Forecasts on the validation years",
            f"{len(outcomes.company):,} forecasts; calibration fitted on the first year's "
            "quarters and judged on the second's (the check's rules, for information: the "
            "check itself is on the test years).",
        )
        (out / "validation.md").write_text(report)
        print(report)
        return 0

    shift = np.array([calibration["shift"].get(token, 0.0) for token in timeline.tokens])
    rates = check.base_rates(timeline, industry, window.start)
    simple = check.simple_forecasts(timeline, outcomes, industry, rates)
    rows = check.judge(outcomes, shift, simple, targets)
    passed = [r["type"] for r in rows if r["passed"]]
    calibration["tested_on"] = check.window_json(window)
    calibration["test"] = rows
    calibration["passed"] = passed
    calibration_path.write_text(json.dumps(calibration, indent=1) + "\n")
    report = check.render(
        rows,
        "Forecasts on the test years",
        f"{len(outcomes.company):,} forecasts, with the calibration from the validation years. "
        f"Passed: {', '.join(passed) or 'none'}.",
    )
    (out / "test.md").write_text(report)
    with log_path.open("a") as log:
        entry = {
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "model_sha256": model,
            "calibration_id": seen,
            "method_version": check.METHOD_VERSION,
            "forecasts": len(outcomes.company),
            "passed": passed,
            "again": args.again,
        }
        log.write(json.dumps(entry) + "\n")
    print(report)
    return 0


def _device(args: argparse.Namespace) -> "torch.device":
    import torch

    # The cores this module kept from numpy, for PyTorch's larger matrices.
    torch.set_num_threads(args.threads or max(1, (os.cpu_count() or 2) // 2))
    if args.device == "auto":
        return torch.device("cuda" if torch.cuda.is_available() else "cpu")
    return torch.device(args.device)


def _gate(args: argparse.Namespace, dataset: Path) -> int:
    from filings_timeline.gate import GateError, run_gate
    from filings_timeline.timeline import Timeline

    model_dir = args.model or args.data_dir / "models" / "neural"
    try:
        verdict = run_gate(
            Timeline.load(dataset),
            model_dir,
            args.data_dir / "models",
            device=_device(args),
            log_path=args.log,
            again=args.again,
        )
    except GateError as exc:
        print(f"filings-timeline gate: {exc}", file=sys.stderr)
        return 2
    print((model_dir / "gate.md").read_text())
    return 0 if verdict.passed else 1


def _train(args: argparse.Namespace, dataset: Path) -> int:
    from filings_timeline.timeline import Timeline
    from filings_timeline.training import run_training

    device = _device(args)
    settings = {
        name: getattr(args, name) for name in TRAIN_SETTINGS if getattr(args, name) is not None
    }
    out = args.out or args.data_dir / "models" / "neural"
    try:
        run_training(
            Timeline.load(dataset),
            out,
            baselines_dir=args.data_dir / "models",
            sample=args.sample,
            validation_sample=args.validation_sample,
            device=device,
            settings=settings,
            steps_per_epoch=args.steps_per_epoch,
        )
    except FileExistsError as exc:
        print(f"filings-timeline train: {exc}", file=sys.stderr)
        return 2
    print((out / "neural.md").read_text())
    return 0


def _package(args: argparse.Namespace) -> int:
    from filings_timeline import kaggle

    out = args.out or args.data_dir / "kaggle"
    owner = args.owner or kaggle.PLACEHOLDER_OWNER
    manifest = kaggle.package(args.data_dir, out, owner=owner, wheel=args.wheel)
    files = manifest["files"]
    assert isinstance(files, dict)
    size = sum(f["bytes"] for f in files.values()) / 1e6
    print(f"{out / 'dataset'}: {len(files)} files, {size:.0f} MB, from commit {manifest['commit']}")
    if manifest["uncommitted_changes"]:
        print("  note: the timeline package has changes not yet committed")
    print(f"{out / 'notebook'}: the notebook and its kernel-metadata.json")
    if not args.owner:
        print(f"  note: the ids name {owner!r}; run again with --owner <your Kaggle username>")
    print(
        f"upload: kaggle datasets create -p {out / 'dataset'}, "
        f"then kaggle kernels push -p {out / 'notebook'}"
    )
    return 0


def _download(raw: "RawFiles", *, refresh: bool) -> int:
    # Imported here, so the rest of the command needs neither Redis nor the SEC settings.
    import redis

    from filings_common.config import EdgarSettings, RedisSettings
    from filings_common.edgar import EdgarClient
    from filings_timeline.sources import download

    client = EdgarClient.from_settings(
        EdgarSettings(), redis.Redis.from_url(RedisSettings().redis_url)
    )
    with client:
        result = download(client, raw, refresh=refresh)
    print(
        f"downloaded {len(result.fetched)} files ({result.bytes / 1e9:,.2f} GB); "
        f"{result.kept} already there"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
