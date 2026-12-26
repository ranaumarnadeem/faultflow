"""The summary of a run for both fault models (faultflow.scan.combined), beside the two
coverage reports: how many patterns of each kind there are, what each model needs of
them and covers, and what the one-clock ones are there for."""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple

from faultflow.config import FaultflowConfig


class Made(NamedTuple):
    """The patterns ATPG made, before the two campaigns' were compacted together."""

    for_transitions: int  # what the transition campaign kept
    stuck_ats_on_those: int  # how many stuck-at faults those detect
    # What the stuck-at campaign added for the rest.
    two_clock: int
    one_clock: int


def _kinds(patterns: Collection[tuple[str, str]]) -> dict[str, int]:
    two_clock = sum(bool(launch) for launch, _ in patterns)
    return {"two_clock": two_clock, "one_clock": len(patterns) - two_clock}


def write_summary(
    cfg: FaultflowConfig,
    kept: Mapping[str, Collection[tuple[str, str]]],
    reports: Mapping[str, tuple[Path, Mapping[str, Any]]],
    made: Made,
    only_on_one_clock: int,
) -> Path:
    """Write coverage_summary.rpt beside the text reports and coverage_summary.json
    beside the JSON ones; the first's path. ``kept``: the (launch, capture) patterns
    each model's campaign keeps. ``reports``: each one's text report and its
    ``summary``. ``only_on_one_clock``: the detected stuck-at faults no two-clock
    pattern shows."""
    all_kept = _kinds({pattern for own in kept.values() for pattern in own})
    data: dict[str, Any] = {
        "top": cfg.top,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "launch": cfg.fault_model.launch,
        "compaction": cfg.atpg.compaction,
        "patterns": {"total": sum(all_kept.values()), **all_kept},
        "models": {
            model: {
                **{
                    key: summary[key]
                    for key in ("coverage_percent", "detected", "denominator")
                },
                "patterns": _kinds(kept[model]),
                "report": str(path),
            }
            for model, (path, summary) in reports.items()
        },
        "atpg": made._asdict(),
    }
    data["models"]["stuck_at"]["only_on_one_clock"] = only_on_one_clock
    lines = [
        "one pattern set for stuck-at and transition faults",
        f"top: {cfg.top}",
        f"launch: {cfg.fault_model.launch}",
        f"compaction: {cfg.atpg.compaction}",
        "",
        f"patterns: {data['patterns']['total']}",
        f"  two_clock: {all_kept['two_clock']} (load, launch, capture, unload)",
        f"  one_clock: {all_kept['one_clock']} (load, capture, unload)",
        "",
    ]
    for model, said in data["models"].items():
        lines += [
            model,
            f"  coverage: {said['coverage_percent']:.3f}% "
            f"({said['detected']} of {said['denominator']} faults)",
            f"  patterns it needs: {said['patterns']['two_clock']} two_clock, "
            f"{said['patterns']['one_clock']} one_clock",
            f"  report: {said['report']}",
            "",
        ]
    lines += (
        [
            "Stuck-at coverage needs both kinds of pattern: "
            f"{only_on_one_clock} of its detected faults show on no two_clock pattern.",
            "Transition coverage needs the two_clock patterns alone.",
        ]
        if only_on_one_clock
        else ["The two_clock patterns show every detected fault of both models."]
    )
    lines += [
        "",
        f"ATPG made {made.for_transitions} two_clock patterns for the transition "
        f"faults, which also show {made.stuck_ats_on_those} stuck-at faults,",
        f"then {made.two_clock} two_clock and {made.one_clock} one_clock patterns for "
        "the other stuck-at faults.",
    ]
    cfg.coverage_json_path.with_name("coverage_summary.json").write_text(
        json.dumps(data, indent=2) + "\n", encoding="utf-8"
    )
    path = cfg.coverage_report_path.with_name("coverage_summary.rpt")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path
