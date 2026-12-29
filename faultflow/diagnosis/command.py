"""``diagnose`` and ``write-fail-log``, in ff.py and the shell."""

from __future__ import annotations

import argparse
import json
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from faultflow.config import FaultflowConfig
from faultflow.db import connect
from faultflow.diagnosis.fail_log import (
    CAPTURE,
    Bit,
    Compares,
    FailLog,
    FailLogError,
    read,
    write,
)
from faultflow.diagnosis.match import Group, explain
from faultflow.netlist.show import Looker, fault_kind
from faultflow.patterns.grade import ProtocolGrader
from faultflow.scan.chain_test import CHAIN_TEST, NoChainTest
from faultflow.scan.errors import ScanError
from faultflow.scan.reports import load_manifest
from faultflow.scan.tester_program import pattern_numbers
from faultflow.wave.command import ScanBench, export_of, over_patterns, target_of
from faultflow.wave.trace import STUCK_AT, TRANSITION, Fault

MEMBERS = 4  # faults of a group that are shown


class DiagnosisError(RuntimeError):
    """A diagnosis that can't be made; the message says why."""


class _Bench(ScanBench):
    refuses = "diagnosis doesn't take"


def _bench(cfg: FaultflowConfig, args: argparse.Namespace) -> _Bench:
    from faultflow.runner.runner import Runner, _load_core

    core = _load_core()
    if core is None:
        raise DiagnosisError("C++ extension _faultflow_core is required")
    if not cfg.scan_manifest_path.exists() or not cfg.db_path.exists():
        raise DiagnosisError("no scan campaign yet: run scan, then sim --scan")
    path = export_of(cfg, args.patterns)
    if path is None:
        raise DiagnosisError(
            "the scan campaign exported no patterns: run it with --export-patterns, "
            "or name a file with -patterns"
        )
    manifest = load_manifest(cfg.scan_manifest_path)
    bench = _Bench(cfg, core, Runner(cfg).netlist_graph(), manifest, path)
    if not bench.patterns:
        raise DiagnosisError(f"{bench.source} has no patterns")
    return bench


def _compares(bench: ScanBench, args: argparse.Namespace) -> Compares:
    applied = None
    if args.pattern is not None:
        applied = pattern_numbers(args.pattern, len(bench.patterns))
    return Compares(bench.chip, bench.patterns, bench.graph.chains, applied)


# --- write-fail-log -------------------------------------------------------------------


def _bits(number: int, shown: tuple[list[str], list[tuple[str, int]]]) -> set[Bit]:
    outputs, shifts = shown
    return {Bit(number, out) for out in outputs} | {
        Bit(number, out, shift) for out, shift in shifts
    }


def write_fail_log(cfg: FaultflowConfig, args: argparse.Namespace) -> str:
    bench = _bench(cfg, args)
    target, _ = target_of(Looker(bench.graph, cfg.db_path), args)
    target = bench.on_a_site(target)
    fault = bench.fault(target)
    if fault is None:
        raise DiagnosisError("a fail log is a fault's: give -fault, or a node and type")
    output = Path(args.output or cfg.output_dir / "fails.csv")
    if output.is_dir():
        raise DiagnosisError(f"{output} is a folder: name a file")
    if output.exists() and not args.overwrite:
        raise DiagnosisError(
            f"{output} exists: choose a new filename, or set -overwrite TRUE"
        )
    compares = _compares(bench, args)
    grader = ProtocolGrader(bench, load_manifest(cfg.scan_manifest_path))
    bits: set[Bit] = set()
    for number in _applied(compares):
        shown = grader.shows(bench.patterns[number], [fault])
        if shown:
            bits |= _bits(number, shown[0])
    broken = _chain_test_fails(bench, fault)
    if not bits and not broken:
        raise DiagnosisError(f"no pattern shows {target.text}: it fails nothing")
    text, count = write(
        compares,
        bits,
        broken,
        max_fails=args.max_fails,
        note=f"{cfg.top}: {target.text}",
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(text, encoding="utf-8", newline="\n")
    said = f"fail log written: {output} ({_count(count, 'failing bit')})"
    if count < len(bits) + len(broken):
        said += f", the first of {len(bits) + len(broken)}"
    said += f"\n  {target.text}"
    if broken:
        said += "\n  the chain test fails too: this fault breaks a scan chain"
    return said


def _applied(compares: Compares) -> list[int]:
    numbers = compares.applied
    chosen = range(len(compares.patterns)) if numbers is None else numbers
    return sorted(chosen, key=lambda n: compares.when(Bit(n, "")))


def _chain_test_fails(bench: ScanBench, fault: Fault) -> list[tuple[str, int, int]]:
    """The scan output, shift and value seen of each bit the chain test fails at."""
    try:
        bench.add_chain_test()
    except NoChainTest:
        return []
    program, _, _, _, failed = bench.play([], (), fault, 4, strobes=True)
    first = next(i for i, c in enumerate(program) if c.phase == CHAIN_TEST)
    return [
        (s.output, s.cycle - first, 1 - int(program[s.cycle].expect[s.output] or 0))
        for s in failed
    ]


# --- diagnose -------------------------------------------------------------------------


class _Candidates:
    """The faults a diagnosis tries: stuck-at at every site the campaign grades, and
    with launch-on-capture patterns transition faults there too."""

    def __init__(self, bench: ScanBench, looker: Looker) -> None:
        self.faults: list[Fault] = []
        self.keys: list[str] = []
        self.numbers: list[int | None] = []  # the campaign's, of its own model
        self._looker = looker
        launches = any(bench.launches(n) for n in range(len(bench.patterns)))
        models = ("stuck_at", "transition") if launches else ("stuck_at",)
        with connect(bench.cfg.db_path) as conn:
            rows = conn.execute(
                "SELECT f.id, f.fault_site_key, f.fault_type, c.fault_model "
                "FROM faults f JOIN campaigns c ON c.id = f.campaign_id "
                "WHERE f.exclusion = 'none' AND c.id IN (SELECT MAX(id) "
                "FROM campaigns WHERE campaign_type = 'scan' GROUP BY fault_model) "
                "ORDER BY f.id"
            ).fetchall()
        if not rows:
            raise DiagnosisError("no scan campaign yet: run sim --scan")
        known: dict[tuple[str, str], int] = {}
        for row in rows:
            kind = fault_kind(str(row["fault_type"]), str(row["fault_model"]))
            known.setdefault((str(row["fault_site_key"]), kind), int(row["id"]))
        # Each site and value once, whichever model's campaign has it.
        places = dict.fromkeys(
            (key, {**STUCK_AT, **TRANSITION}[kind]) for key, kind in known
        )
        for model in models:
            for key, value in places:
                if key not in bench.sites:
                    continue
                kind = fault_kind(f"sa{value}", model)
                reader = key.split(":", 2)[2].removeprefix("branch:").rpartition(":")[0]
                self.faults.append(Fault(bench.sites[key], kind, reader in bench.flops))
                self.keys.append(key)
                self.numbers.append(known.get((key, kind)))

    def name(self, index: int) -> dict[str, Any]:
        return {
            "type": self.faults[index].kind,
            "at": self._looker.site_name(self.keys[index])[0],
            "site": self.keys[index],
            "fault": self.numbers[index],
        }


def _count(number: int, what: str) -> str:
    return f"{number} {what}{'' if number == 1 else 's'}"


def _patterns_of(bits: Collection[Bit]) -> str:
    numbers = sorted({bit.pattern for bit in bits})
    shown = ", ".join(str(n) for n in numbers[:8])
    more = f" and {len(numbers) - 8} more" if len(numbers) > 8 else ""
    return f"pattern{'' if len(numbers) == 1 else 's'} {shown}{more}"


def diagnose(cfg: FaultflowConfig, args: argparse.Namespace) -> str:
    if args.limit < 1:
        raise DiagnosisError("the limit is 1 or more")
    if not args.fail_log.is_file():
        raise DiagnosisError(f"no fail log {args.fail_log}")
    bench = _bench(cfg, args)
    compares = _compares(bench, args)
    text = args.fail_log.read_text(encoding="utf-8-sig", errors="replace")
    try:
        log = read(text, compares, args.max_fails)
    except FailLogError as exc:
        raise DiagnosisError(f"{args.fail_log}: {exc}") from exc
    if log.chain_test:
        return _broken_chain(bench, log, args.json)
    candidates = _Candidates(bench, Looker(bench.graph, cfg.db_path))
    grader = ProtocolGrader(bench, load_manifest(cfg.scan_manifest_path))

    def predict(number: int, indices: Sequence[int]) -> list[set[Bit]]:
        shown = grader.shows(
            bench.patterns[number], [candidates.faults[i] for i in indices]
        )
        return [
            _bits(number, shown[at]) if at in shown else set()
            for at in range(len(indices))
        ]

    groups = explain(
        log,
        _applied(compares),
        len(candidates.faults),
        predict,
        compares.when,
        over_patterns,
    )
    data = {
        "failing_bits": len(log.bits),
        "patterns": sorted({bit.pattern for bit in log.bits}),
        "cut": log.cut,
        "chain_test": "not failed",
        "explained": bool(groups) and groups[0].explained == log.bits,
        "candidates": [
            {
                "explains": len(group.explained),
                "extra": group.extra,
                "faults": [candidates.name(i) for i in group.members],
            }
            for group in groups[: args.limit]
        ],
        "more": max(0, len(groups) - args.limit),
    }
    return json.dumps(data, indent=2) if args.json else _said(log, groups, data)


def _said(log: FailLog, groups: Sequence[Group], data: Mapping[str, Any]) -> str:
    lines = [
        f"{_count(len(log.bits), 'failing bit')} in {_patterns_of(log.bits)}"
        + ("; the log stops there, later bits may have failed too" if log.cut else "")
    ]
    if not groups:
        lines.append(
            "nothing explains any of them: no single stuck-at or transition fault of "
            "the logic reaches these bits in these patterns"
        )
    elif not data["explained"]:
        lines.append(
            "no single fault explains them all: there may be more than one defect, or "
            "one of another kind. The closest:"
        )
    for number, shown in enumerate(data["candidates"], 1):
        members = [f"{f['type']} at {f['at']}" for f in shown["faults"]]
        ids = [f["fault"] for f in shown["faults"]]
        extra = (
            f"predicts {shown['extra']} that passed"
            if shown["extra"]
            else "predicts none that passed"
        )
        first = members[0] + (f" (fault {ids[0]})" if ids[0] is not None else "")
        lines.append(
            f"{number}. {first}: explains {shown['explains']} of {len(log.bits)}, "
            f"{extra}"
        )
        same = members[1 : MEMBERS + 1]
        if same:
            left = len(members) - 1 - len(same)
            lines.append(
                f"   the same on these patterns: {', '.join(same)}"
                + (f" and {left} more" if left else "")
            )
    if data["more"]:
        lines.append(f"{data['more']} more: -limit N shows them")
    return "\n".join(lines)


def _broken_chain(bench: ScanBench, log: FailLog, as_json: bool) -> str:
    names = list(bench.graph.chains)
    broken = {names[bench.chip.scan_outs.index(out)]: out for out, _ in log.chain_test}
    if as_json:
        return json.dumps(
            {
                "failing_bits": len(log.bits),
                "chain_test": "failed",
                "broken_chains": list(broken),
                "candidates": [],
            },
            indent=2,
        )
    shown = ", ".join(f"{name} ({out})" for name, out in broken.items())
    return (
        f"the chain test fails at {shown}: the scan path itself is broken, so what the "
        "patterns loaded and unloaded can't be trusted and no logic fault is looked for"
    )


COMMANDS = {"diagnose": diagnose, "write-fail-log": write_fail_log}


def run(cfg: FaultflowConfig, command: str, args: argparse.Namespace) -> str:
    try:
        return COMMANDS[command](cfg, args)
    except ScanError as exc:
        raise DiagnosisError(str(exc)) from exc


__all__ = ["CAPTURE", "DiagnosisError", "run"]
