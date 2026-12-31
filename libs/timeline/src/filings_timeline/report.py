"""The reports: the baselines' scores (baselines.md), the neural model's on validation
(neural.md), and the gate's bar and verdict (gate.md)."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from filings_timeline.evaluate import Result

GATE_NATS = 0.05  # ADR-0024: the neural model must be this much better than Hawkes on test
CALIBRATION_SLACK = 0.01  # ... with a calibration error at most this much worse
# The third condition's measure: a quiet stretch scored from one hour on, decided by the owner
# on 2026-12-17, before any neural model was scored on the test years (ADR-0024, "Phase 2: the
# third condition"). The whole stretch, the condition as first written, is shown, not counted.
ThirdCondition = Literal["whole stretch", "from one hour on"]
THIRD_CONDITION: ThirdCondition = "from one hour on"
TYPES_SHOWN = 25


@dataclass(frozen=True)
class Condition:
    """One of the gate's conditions: a measure (a `Result` field) at most `bar`."""

    name: str
    measure: str
    bar: float
    source: str  # where the bar comes from
    counts: bool = True  # False: shown only (the third condition's other form)

    def value(self, result: Result) -> float | None:
        value = getattr(result, self.measure)
        return None if value is None else float(value)

    def passed(self, result: Result) -> bool:
        value = self.value(result)
        return value is not None and value <= self.bar


class NoBarError(ValueError):
    """A condition that counts has no bar in the classical models' scores."""


def gate_conditions(
    classical: Sequence[Result], third: ThirdCondition = THIRD_CONDITION
) -> list[Condition]:
    """The gate's bar from the classical models' test scores: the three conditions that count,
    then the other form of the third, shown beside it. Empty without Hawkes on test; `NoBarError`
    if a condition that counts can't be set (scores saved before its measure existed)."""
    test = [r for r in classical if r.window == "test"]
    hawkes = next((r for r in test if r.model == "hawkes"), None)
    if hawkes is None:
        return []
    if hawkes.calibration is None:
        raise NoBarError("the Hawkes model's test scores have no calibration error")
    conditions = [
        Condition(
            "NLL per non-routine event",
            "nll_nonroutine",
            hawkes.nll_nonroutine - GATE_NATS,
            f"Hawkes {hawkes.nll_nonroutine:.4f} minus {GATE_NATS}",
        ),
        Condition(
            "Calibration error",
            "calibration",
            hawkes.calibration + CALIBRATION_SLACK,
            f"Hawkes {number(hawkes.calibration)} plus {CALIBRATION_SLACK}",
        ),
    ]
    forms: list[tuple[ThirdCondition, str, str]] = [
        ("whole stretch", "nll_after_quiet", "NLL after a quiet hour"),
        (
            "from one hour on",
            "nll_after_quiet_from_hour",
            "NLL after a quiet hour, from one hour on",
        ),
    ]
    for form, measure, name in sorted(forms, key=lambda f: f[0] != third):
        scored = [r for r in test if getattr(r, measure) is not None]
        if not scored and form == third:
            raise NoBarError(
                f"no classical model's test scores have {measure} (the third condition, "
                f"{third}): run `filings-timeline baselines --rescore`"
            )
        if not scored:
            continue
        best = min(scored, key=lambda r: getattr(r, measure))
        conditions.append(
            Condition(
                name,
                measure,
                getattr(best, measure),
                f"the best classical model there: {best.model}",
                counts=form == third,
            )
        )
    return conditions


def render(
    results: Sequence[Result], marks: dict[str, float | None], settings: dict[str, object]
) -> str:
    by = {(r.model, r.window): r for r in results}
    models = list(dict.fromkeys(r.model for r in results))
    windows = list(dict.fromkeys(r.window for r in results))
    parts = [
        "# Timeline baselines",
        "",
        "Fitted on 2006-2021, settings chosen on 2022-2023 (validation), scored on validation "
        "and on 2024 onward (test). Lower is better for every number. Regenerate with "
        "`filings-timeline baselines`.",
        "",
        table(
            [
                "Model",
                "Window",
                "Companies",
                "Non-routine events",
                "NLL non-routine",
                "NLL all",
                "Calibration error",
                "Counts off",
            ],
            [
                [
                    r.model,
                    r.window,
                    f"{r.companies:,}",
                    f"{r.nonroutine_events:,}",
                    f"{r.nll_nonroutine:.4f}",
                    f"{r.nll:.4f}",
                    number(r.calibration),
                    number(r.counts_off),
                ]
                for r in results
            ],
        ),
        "",
        "- **NLL**: negative log-likelihood, nats per event (time in days), the gate's measure "
        "is the non-routine column.",
        "- **Calibration error**: distance of the rescaled gaps from uniform (0 is perfect).",
        "- **Counts off**: mean |log(observed / expected events)| per type.",
        "",
    ]
    parts += [
        "## After a quiet hour, and within a burst",
        "",
        "The non-routine NLL in two parts: events after an hour with nothing from the company "
        "(where a burst starts: what unusual-filing scores depend on), and events within an "
        "hour of the company's previous one (the rest of a burst: an 8-K's other items, "
        'directors\' awards filed minutes apart). "From one hour on" scores the same quiet '
        "stretches from an hour after the previous event: when the next event comes, given that "
        "none came within the hour. The difference is the first hour's expected events, which "
        "a model that predicts bursts well is charged for where no burst followed.",
        "",
        "Of the burst, the events at the same moment as the previous one are a filing's later "
        "items, which the dataset stores in the order of their type: a model can learn that "
        "order, an artifact of sorting rather than a forecast. They are shown apart, with the "
        "rest of the burst; neither is part of the gate.",
        "",
        table(
            [
                "Model",
                "Window",
                "Events after a quiet hour",
                "NLL after a quiet hour",
                "From one hour on",
                "Events in a burst",
                "NLL in a burst",
                "Of them at the same moment",
                "NLL at the same moment",
                "NLL, the rest of the burst",
            ],
            [
                [
                    r.model,
                    r.window,
                    f"{r.events_after_quiet:,}",
                    number(r.nll_after_quiet),
                    number(r.nll_after_quiet_from_hour),
                    f"{r.nonroutine_events - r.events_after_quiet:,}",
                    number(r.nll_in_burst),
                    "-" if r.events_same_time is None else f"{r.events_same_time:,}",
                    number(r.nll_same_time),
                    number(r.nll_rest_of_burst()),
                ]
                for r in results
            ],
        ),
        "",
    ]
    try:
        conditions = gate_conditions(results)
    except NoBarError as exc:
        parts += ["## The gate", "", f"No bar: {exc}.", ""]
        conditions = []
    if conditions:
        counted = [c for c in conditions if c.counts]
        parts += ["## The gate", "", "The neural model passes if, on the test years:", ""]
        parts += [
            f"- {c.name}: at most **{c.bar:.4f}** ({c.source})"
            + ("," if i < len(counted) - 1 else ".")
            for i, c in enumerate(counted)
        ]
        for c in conditions:
            if not c.counts:
                parts += [
                    "",
                    "Shown, not counted (the third condition's other form; ADR-0024, "
                    f'"Phase 2: the third condition"): {c.name}: at most **{c.bar:.4f}** '
                    f"({c.source}).",
                ]
        parts.append("")
    if any(v is not None for v in marks.values()):
        parts += [
            "Form 3/4/5 details, predicted from how often each value comes with each type: "
            + ", ".join(f"{number(v)} nats per insider event on {w}" for w, v in marks.items())
            + ". The neural model's details are compared with this.",
            "",
        ]
    for window in windows:
        reference = by.get((models[-1], window))
        if not reference:
            continue
        shown = sorted(
            (t for t in reference.types if not t.routine and t.events),
            key=lambda t: -t.events,
        )[:TYPES_SHOWN]
        rows = []
        for t in shown:
            row = [t.token, f"{t.events:,}"]
            for model in models:
                other = next(x for x in by[(model, window)].types if x.token == t.token)
                row.append(number(other.nll))
            row += [number(t.observed_over_expected, 2), number(t.calibration)]
            rows.append(row)
        parts += [
            f"## Non-routine types on {window} (most frequent {TYPES_SHOWN})",
            "",
            table(
                [
                    "Type",
                    "Events",
                    *(f"NLL {m}" for m in models),
                    f"Observed / expected ({models[-1]})",
                    f"Calibration ({models[-1]})",
                ],
                rows,
            ),
            "",
        ]
    parts += ["## Settings", ""] + [f"- {k}: {v}" for k, v in settings.items()]
    return "\n".join(parts) + "\n"


def render_neural(
    neural: Result,
    hawkes: Result | None,
    training: object,
    marks_nll: float | None,
    marks_reference: float | None,
) -> str:
    """`models/neural/neural.md`: the neural model on the validation years, next to the Hawkes
    baseline on the same companies, and how training went. The test years are the gate's."""
    rows = []
    shown = [r for r in (hawkes, neural) if r is not None]
    for r in shown:
        rows.append(
            [
                r.model,
                f"{r.companies:,}",
                f"{r.nonroutine_events:,}",
                number(r.nll_nonroutine),
                number(r.nll_after_quiet),
                number(r.nll_after_quiet_from_hour),
                number(r.nll_in_burst),
                number(r.calibration),
                number(r.counts_off),
            ]
        )
    epochs = getattr(training, "epochs", [])
    parts = [
        "# The neural timeline model on the validation years",
        "",
        "Trained on 2006-2021, scored on 2022-2023 by the code that scored the baselines. "
        "Lower is better for every number. The test years (2024 on) are left for the gate.",
        "",
        table(
            [
                "Model",
                "Companies",
                "Non-routine events",
                "NLL non-routine",
                "After a quiet hour",
                "From one hour on",
                "In a burst",
                "Calibration error",
                "Counts off",
            ],
            rows,
        ),
        "",
        "In a burst, at the same moment as the previous event (a filing's later items, "
        "stored in type order, which a model can learn) and the rest of the burst: "
        + "; ".join(
            f"{r.model} {number(r.nll_same_time)} and {number(r.nll_rest_of_burst())}"
            for r in shown
        )
        + ".",
        "",
        f"Form 3/4/5 details: {number(marks_nll)} nats per insider event (from the training "
        f"years' frequencies: {number(marks_reference)}).",
        "",
        "## Training",
        "",
        f"{getattr(training, 'parameters', 0):,} parameters; best epoch "
        f"{getattr(training, 'best_epoch', 0)}.",
        "",
        table(
            [
                "Epoch",
                "Train NLL",
                "Validation NLL",
                "Validation NLL non-routine",
                "Details",
                "Seconds",
            ],
            [
                [
                    str(e.epoch),
                    number(e.train_nll),
                    number(e.validation_nll),
                    number(e.validation_nll_nonroutine),
                    number(e.validation_marks_nll),
                    f"{e.seconds:.0f}",
                ]
                for e in epochs
            ],
        ),
        "",
    ]
    return "\n".join(parts)


def number(value: float | None, digits: int = 4) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    """A Markdown table."""
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join(lines)


def render_gate(
    result: Result,
    conditions: Sequence[Condition],
    *,
    third: ThirdCondition,
    marks_nll: float | None,
    marks_reference: float | None,
    model: str,
    models_before: int = 0,
    again: str | None = None,
) -> str:
    """`gate.md`: the neural model on the test years against the gate's bar."""
    counted = [c for c in conditions if c.counts]
    passed = all(c.passed(result) for c in counted)
    rows = [
        [
            c.name + ("" if c.counts else " (shown, not counted)"),
            number(c.value(result)),
            f"{c.bar:.4f}",
            c.source,
            ("passed" if c.passed(result) else "failed") if c.counts else "-",
        ]
        for c in conditions
    ]
    scored = "on the whole stretch" if third == "whole stretch" else "from one hour on"
    parts = [
        "# The gate: the neural model on the test years",
        "",
        f"**{'Passed' if passed else 'Failed'}.** Model `{model}`, scored on "
        f"{result.companies:,} companies and {result.nonroutine_events:,} non-routine events "
        f"from 2024 on. The third condition (after a quiet hour) is scored {scored}. Lower is "
        "better for every number.",
        "",
        table(["Condition", "Neural", "Bar", "From", "Result"], rows),
        "",
        f"In a burst: {number(result.nll_in_burst)} (at the same moment as the previous event: "
        f"{number(result.nll_same_time)}; the rest: {number(result.nll_rest_of_burst())}); "
        f"counts off: {number(result.counts_off)}; "
        f"Form 3/4/5 details: {number(marks_nll)} nats per insider event (training years' "
        f"frequencies: {number(marks_reference)}). These are not part of the gate.",
        "",
        "The test years judge one model (ADR-0024); `gate-log.jsonl` lists every model scored "
        "there."
        + (
            f" **This is model {models_before + 1} scored there**, a second look given the "
            f"reason: {again}"
            if models_before
            else ""
        ),
        "",
    ]
    return "\n".join(parts)
