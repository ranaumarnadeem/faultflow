"""``new-pattern``, ``list-new-patterns``, ``drop-new-pattern`` and ``commit-patterns``,
in ff.py and the shell."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from typing import Any

from faultflow.config import FaultflowConfig
from faultflow.netlist.show import Looker, table
from faultflow.patterns.campaign import Campaign, PatternError
from faultflow.patterns.commit import choose, commit, dump, said
from faultflow.patterns.grade import ProtocolGrader
from faultflow.scan.errors import ScanError
from faultflow.wave.command import target_of
from faultflow.wave.fresh import fresh_pattern


def new_pattern(cfg: FaultflowConfig, args: argparse.Namespace) -> str:
    campaign = Campaign(cfg)
    named = args.fault is not None or args.node is not None
    if named == (args.patterns is not None):
        raise PatternError("give a fault to make a pattern for, or a file of patterns")
    made: list[tuple[str, dict[str, Any]]] = []
    if args.patterns is not None:
        if not args.patterns.exists():
            raise PatternError(f"no such file: {args.patterns}")
        try:
            given = json.loads(args.patterns.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise PatternError(f"{args.patterns} isn't JSON: {exc}") from exc
        if not isinstance(given, list) or not given:
            raise PatternError(f"{args.patterns} holds no list of patterns")
        for number, pattern in enumerate(given):
            campaign.check(pattern, f"{args.patterns} pattern {number}")
            made.append((f"from {args.patterns.name}, pattern {number}", dict(pattern)))
    else:
        bench = campaign.bench
        target, _ = target_of(Looker(bench.graph, cfg.db_path), args)
        target = bench.on_a_site(target)
        fault = bench.fault(target)
        if fault is None:
            raise PatternError("a node needs a fault: -sa0, -sa1, -str or -stf")
        pattern = fresh_pattern(bench, target, fault, campaign.manifest)
        made.append((f"for {target.text}", pattern))
    with campaign.db() as conn:
        numbers = campaign.add(conn, made)
        waiting = len(campaign.waiting(conn))
    lines = [f"new pattern {n}: {what}" for n, (what, _) in zip(numbers, made)]
    lines.append(f"  {waiting} waiting; commit_patterns puts them into the campaign")
    if args.json:
        return dump({"numbers": numbers, "waiting": waiting})
    return "\n".join(lines)


def list_new_patterns(cfg: FaultflowConfig, args: argparse.Namespace) -> str:
    campaign = Campaign(cfg)
    grader = ProtocolGrader(campaign.bench, campaign.manifest)
    with campaign.db() as conn:
        waiting = campaign.waiting(conn)
        missed = [g for g in campaign.faults(conn) if not g.detected]
    rows: list[dict[str, Any]] = [
        {
            "number": w.number,
            "made_for": w.made_for,
            "detects_undetected": sorted(
                missed[i].id
                for i in grader.detects(
                    w.pattern, [g.fault for g in missed], strict=True
                )
            ),
        }
        for w in waiting
    ]
    if args.json:
        return dump({"waiting": rows})
    if not rows:
        return "no new patterns are waiting"
    return "\n".join(
        [
            f"{len(rows)} new patterns waiting",
            *table(
                [
                    (
                        str(r["number"]),
                        str(r["made_for"]),
                        f"detects {len(r['detects_undetected'])} undetected faults",
                    )
                    for r in rows
                ],
                indent="  ",
            ),
        ]
    )


def drop_new_pattern(cfg: FaultflowConfig, args: argparse.Namespace) -> str:
    if (args.number is None) == (not args.all):
        raise PatternError("give a new pattern's number, or -all")
    campaign = Campaign(cfg)
    with campaign.db() as conn:
        there = [w.number for w in campaign.waiting(conn)]
        gone = there if args.all else [args.number]
        if not set(gone) <= set(there):
            raise PatternError(f"no new pattern {args.number} is waiting")
        with conn:
            conn.executemany(
                "DELETE FROM waiting_patterns WHERE campaign_id = ? AND number = ?",
                [(campaign.id, number) for number in gone],
            )
    return f"dropped {len(gone)} new pattern{'' if len(gone) == 1 else 's'}"


def commit_patterns(cfg: FaultflowConfig, args: argparse.Namespace) -> str:
    campaign = Campaign(cfg)
    with campaign.db() as conn:
        waiting = campaign.waiting(conn)
    if not waiting:
        raise PatternError("no new patterns are waiting: make some with new_pattern")
    result = choose(campaign, waiting, keep_all=args.keep_all)
    data, text = said(result, waiting, args.dry_run)
    if args.dry_run:
        return dump(data) if args.json else f"{text}\n  nothing was changed (dry run)"
    backup = commit(campaign, result, waiting)
    data["backup"] = str(backup)
    if args.json:
        return dump(data)
    return (
        f"{text}\n  patterns: {campaign.export}, the ones before: {backup}\n"
        "  STIL and testbench files written before this are out of date: run "
        "write_patterns and write_testbench again"
    )


COMMANDS: dict[str, Callable[[FaultflowConfig, argparse.Namespace], str]] = {
    "new-pattern": new_pattern,
    "list-new-patterns": list_new_patterns,
    "drop-new-pattern": drop_new_pattern,
    "commit-patterns": commit_patterns,
}


def run(cfg: FaultflowConfig, command: str, args: argparse.Namespace) -> str:
    try:
        return COMMANDS[command](cfg, args)
    except ScanError as exc:
        raise PatternError(str(exc)) from exc
