"""The baselines' report (baselines.md): the scores the neural model has to beat."""

from collections.abc import Sequence

from filings_timeline.evaluate import Result

GATE_NATS = 0.05  # ADR-0024: the neural model must be this much better than Hawkes on test
CALIBRATION_SLACK = 0.01  # ... with a calibration error at most this much worse
TYPES_SHOWN = 25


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
        _table(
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
                    _num(r.calibration),
                    _num(r.counts_off),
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
        "directors' awards filed minutes apart).",
        "",
        _table(
            [
                "Model",
                "Window",
                "Events after a quiet hour",
                "NLL after a quiet hour",
                "Events in a burst",
                "NLL in a burst",
            ],
            [
                [
                    r.model,
                    r.window,
                    f"{r.events_after_quiet:,}",
                    _num(r.nll_after_quiet),
                    f"{r.nonroutine_events - r.events_after_quiet:,}",
                    _num(r.nll_in_burst),
                ]
                for r in results
            ],
        ),
        "",
    ]
    hawkes = by.get(("hawkes", "test"))
    if hawkes:
        quiet = [r for r in results if r.window == "test" and r.nll_after_quiet is not None]
        best_quiet = min(quiet, key=lambda r: r.nll_after_quiet or 0.0, default=None)
        parts += [
            "## The gate",
            "",
            "The neural model passes if, on the test years:",
            "",
            "- its NLL per non-routine event is at most "
            f"**{hawkes.nll_nonroutine - GATE_NATS:.4f}** "
            f"(Hawkes {hawkes.nll_nonroutine:.4f} minus {GATE_NATS}),",
            "- its calibration error is at most "
            f"**{_num((hawkes.calibration or 0) + CALIBRATION_SLACK)}** "
            f"(Hawkes {_num(hawkes.calibration)} plus {CALIBRATION_SLACK}),",
        ]
        if best_quiet:
            parts.append(
                "- and its NLL per non-routine event after a quiet hour is at most "
                f"**{_num(best_quiet.nll_after_quiet)}** (the best classical model there: "
                f"{best_quiet.model}), so the gain is not only in bursts."
            )
        parts.append("")
    if any(v is not None for v in marks.values()):
        parts += [
            "Form 3/4/5 details, predicted from how often each value comes with each type: "
            + ", ".join(f"{_num(v)} nats per insider event on {w}" for w, v in marks.items())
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
                row.append(_num(other.nll))
            row += [_num(t.observed_over_expected, 2), _num(t.calibration)]
            rows.append(row)
        parts += [
            f"## Non-routine types on {window} (most frequent {TYPES_SHOWN})",
            "",
            _table(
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


def _num(value: float | None, digits: int = 4) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def _table(header: list[str], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join(lines)
