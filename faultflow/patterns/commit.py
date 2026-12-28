"""``commit-patterns``: put the waiting patterns into the campaign.

Fault simulation runs again on the old patterns and the new ones together, every fault
by the full scan protocol. By default the smallest set found is kept: the new patterns
go first, then the old ones from the last back, and one that detects nothing the set
doesn't is dropped; a second pass drops what that leaves spare. With ``keep_all`` the
old ones stay, with their numbers, and the new ones follow.

No fault may be lost: if the patterns don't show one the campaign credits, nothing is
changed. The database, the exported file and the reports change together: the file is
replaced inside the database's transaction, and the old one is kept beside it."""

from __future__ import annotations

import json
import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from faultflow.patterns.campaign import Campaign, Graded, PatternError, Waiting
from faultflow.patterns.grade import ProtocolGrader
from faultflow.runner.compaction import _drop_spares, _insert_compacted_run
from faultflow.wave.fresh import view_of

# Not an ATPG run of the campaign's: its patterns are other runs' (_pattern_runs).
SOURCE = "compacted_commit_patterns"


@dataclass(frozen=True)
class Result:
    before: int
    patterns: list[dict[str, Any]]
    dropped: int  # old patterns no longer needed
    unneeded: list[int]  # new ones not taken, by their number
    gained: dict[int, int]  # fault id -> the place, from 0, of a pattern detecting it


def choose(campaign: Campaign, waiting: list[Waiting], *, keep_all: bool) -> Result:
    old = campaign.patterns
    patterns = [*old, *(w.pattern for w in waiting)]
    grader = ProtocolGrader(campaign.bench, campaign.manifest)
    with campaign.db() as conn:
        faults = campaign.faults(conn)

    def detects(index: int, open_: list[Graded]) -> set[int]:
        """The ids of these faults that the pattern detects. One the campaign doesn't
        credit yet must stand the strict grade."""
        found = grader.detects(patterns[index], [g.fault for g in open_])
        fresh = [i for i in found if not open_[i].detected]
        kept = grader.detects(
            patterns[index], [open_[i].fault for i in fresh], strict=True
        )
        rejected = {fresh[i] for i in range(len(fresh))} - {fresh[i] for i in kept}
        return {open_[i].id for i in found - rejected}

    def select(order: list[int]) -> tuple[list[int], dict[int, set[int]]]:
        left = {g.id: g for g in faults}
        chosen: list[int] = []
        reasons: dict[int, set[int]] = {}
        for index in order:
            if not left:
                break
            found = detects(index, list(left.values()))
            if found:
                chosen.append(index)
                reasons[index] = found
                for fault_id in found:
                    del left[fault_id]
        return sorted(chosen), reasons

    if keep_all:
        kept = list(range(len(patterns)))
        opened = [g for g in faults if not g.detected]
        reasons = {}
        for index in range(len(old), len(patterns)):
            reasons[index] = detects(index, opened)
            opened = [g for g in opened if g.id not in reasons[index]]
    else:
        new = list(range(len(old), len(patterns)))
        kept, reasons = select([*new, *reversed(range(len(old)))])
        kept, reasons = _drop_spares(select, kept)
        shown = set().union(*reasons.values()) if reasons else set()
        lost = [g for g in faults if g.detected and g.id not in shown]
        if lost:
            raise PatternError(
                f"{len(lost)} faults the campaign detects aren't shown by its own "
                f"patterns and the new ones (fault {lost[0].id} for one): nothing was "
                "changed"
            )
    place = {index: at for at, index in enumerate(kept)}
    known = {g.id for g in faults if g.detected}
    return Result(
        before=len(old),
        patterns=[patterns[index] for index in kept],
        dropped=len(old) - sum(index < len(old) for index in kept),
        unneeded=[w.number for i, w in enumerate(waiting, len(old)) if i not in place],
        gained={
            fault_id: place[index]
            for index, found in reasons.items()
            for fault_id in sorted(found - known)
        },
    )


def _vector_rows(campaign: Campaign, patterns: list[dict[str, Any]]) -> list[Any]:
    """The patterns as the ``vectors`` table has a scan campaign's: the ATPG view's
    inputs as bits, a transition pattern's launch and capture frames."""
    bench = campaign.bench
    _, ports, inputs = view_of(bench)
    lengths, longest = bench.chip.chain_lengths, bench.chip.max_chain_length
    flops = {
        str(entry["ppi_port"]): (
            str(entry["chain_id"]),
            int(entry["position_in_chain"]),
        )
        for entry in ports.values()
    }
    q_nets = {
        str(entry["ppi_port"]): bench.nets[
            int(str(entry["boundary"]["q_stem_site_key"]).split(":")[1])
        ]
        for entry in ports.values()
    }
    rows = []
    for number, pattern in enumerate(patterns):
        loaded = {
            # The first bit in goes farthest; a short chain's is behind padding.
            port: bool(pattern["load_seqs"][chain][longest - 1 - position])
            for port, (chain, position) in flops.items()
        }
        assert all(p < lengths[int(c)] for c, p in flops.values())
        pins = pattern["capture_pi_values"]

        def bits(state: dict[str, bool]) -> str:
            return "".join(
                "1" if state.get(name, pins.get(name, False)) else "0"
                for name in inputs
            )

        if not pattern.get("launch"):
            rows.append((number + 1, bits(loaded), ""))
            continue
        # What the launch leaves in the flops, as the capture finds it.
        bench.patterns.append(pattern)
        try:
            at = len(bench.patterns) - 1
            program, steps, values, place, _ = bench.play(
                [at], list(q_nets.values()), None, until="capture", strobes=True
            )
        finally:
            bench.patterns.pop()
        row = values[steps.first[len(program) - 1]]
        captured = {port: bool(row[place[net]] & 1) for port, net in q_nets.items()}
        rows.append((number + 1, bits(captured), bits(loaded)))
    return rows


def commit(campaign: Campaign, result: Result, waiting: list[Waiting]) -> Path:
    """Write the result: the backup of the old patterns."""
    from faultflow.reporter.coverage import write_reports
    from faultflow.runner.runner import _hash_file, _replace_json

    rows = _vector_rows(campaign, result.patterns)
    export = campaign.export
    backup = export.with_name(f"{export.stem}.before_commit{export.suffix}")
    shutil.copy2(export, backup)
    _, ports, _ = view_of(campaign.bench)
    with campaign.db() as conn:
        try:
            with conn:
                _record(conn, campaign, result, rows, waiting)
                _replace_json(export, result.patterns)
                conn.execute(
                    "UPDATE scan_exports SET digest = ? WHERE campaign_id = ? "
                    "AND path = ?",
                    (_hash_file(export), campaign.id, str(export.resolve())),
                )
        except BaseException:
            shutil.copy2(backup, export)
            raise
        write_reports(
            conn,
            campaign.cfg,
            scan_context={
                "pseudo_port_map": ports,
                "manifest_hash": str(campaign.manifest.get("generic_json_hash", "")),
            },
            campaign_id=campaign.id,
            unknown_cells=campaign.cfg.unknown_cells,
        )
    return backup


def _record(
    conn: sqlite3.Connection,
    campaign: Campaign,
    result: Result,
    rows: list[Any],
    waiting: list[Waiting],
) -> None:
    from faultflow.db.sqlite import summary

    last = conn.execute(
        "SELECT MAX(id) FROM runs WHERE campaign_id = ?", (campaign.id,)
    ).fetchone()[0]
    run = _insert_compacted_run(conn, int(last), SOURCE, len(rows))
    conn.executemany(
        "INSERT INTO vectors(campaign_id, run_id, source, vector_index, pattern, "
        "launch_pattern) VALUES (?, ?, ?, ?, ?, ?)",
        [
            (campaign.id, run, SOURCE, number, bits, start)
            for number, bits, start in rows
        ],
    )
    for fault_id, place in result.gained.items():
        conn.execute(
            "UPDATE faults SET status = 'detected', protocol_unresolved = 0, "
            "compression_unresolved = 0, compaction_unresolved = 0, "
            "blackbox_unresolved = 0, hold_unresolved = 0 WHERE id = ?",
            (fault_id,),
        )
        conn.execute(
            "INSERT OR IGNORE INTO fault_detections(fault_id, campaign_id, run_id, "
            "vector_index, obs_net) VALUES (?, ?, ?, ?, NULL)",
            (fault_id, campaign.id, run, place + 1),
        )
    conn.execute(
        "UPDATE runs SET coverage = ? WHERE id = ?",
        (summary(conn, campaign_id=campaign.id)["coverage_percent"], run),
    )
    conn.executemany(
        "DELETE FROM waiting_patterns WHERE campaign_id = ? AND number = ?",
        [(campaign.id, w.number) for w in waiting],
    )


def said(
    result: Result, waiting: list[Waiting], dry_run: bool
) -> tuple[dict[str, Any], str]:
    after = len(result.patterns)
    taken = len(waiting) - len(result.unneeded)
    data = {
        "patterns_before": result.before,
        "patterns_after": after,
        "new_taken": taken,
        "new_unneeded": result.unneeded,
        "old_dropped": result.dropped,
        "faults_gained": sorted(result.gained),
        "dry_run": dry_run,
    }
    would = "would be " if dry_run else ""
    lines = [
        f"patterns {would}{'' if dry_run else 'changed: '}{result.before} -> {after}: "
        f"{taken} new, {result.dropped} old ones no longer needed"
    ]
    if result.unneeded:
        numbers = ", ".join(str(n) for n in result.unneeded)
        lines.append(f"  new patterns that add nothing, left out: {numbers}")
    count = len(result.gained)
    lines.append(f"  {count} more fault{'' if count == 1 else 's'} detected")
    return data, "\n".join(lines)


def dump(data: dict[str, Any]) -> str:
    return json.dumps(data, indent=2)
