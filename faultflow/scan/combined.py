"""Stuck-at faults on launch-on-capture patterns, for one test set that covers both
stuck-at and transition faults.

A stuck-at acts in the launch cycle too, so the capture may start from a state the
good machine never launches. The full scan protocol simulates that exactly
(ScanProtocolFaultRequest::stuck_at) and is the reference. Most faults don't need
it: one that changes no output of the ATPG view in the launch frame leaves the
launched state as it was, and is then graded as on a single-capture pattern loaded
with that state.

A stuck flop output is the exception: every bit captured behind it in its chain
shifts out through it, so the view, which reads each captured bit where it is, can
show an effect the unload then loses."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from faultflow.config import resolve_sim_threads
from faultflow.runner.runner import RunnerError
from faultflow.scan.detection_pipeline import (
    ScanPipelineContext,
    _derive_loc_capture,
    _FaultRow,
    _launch_scan_pattern,
    _protocol_fault_sim_kwargs,
    _vector_outputs,
)
from faultflow.scan.site_resolution import fault_type_to_sa_code


def _refuse_unmodelled(scan_ctx: ScanPipelineContext) -> None:
    """Refuse the runs this doesn't grade yet."""
    unmodelled = {
        "the X engine": scan_ctx.cfg.simulation.engine == "x",
        "scan compression": scan_ctx.decompressor is not None,
        "response compaction": scan_ctx.compaction_map is not None,
        "non-scan cells": scan_ctx.nonscan is not None,
        "blackboxes": bool(scan_ctx.cfg.blackbox_instances),
        "unknown values": bool(scan_ctx.x_mask.nets),
    }
    for what, present in unmodelled.items():
        if present:
            raise RunnerError(
                "stuck-at faults on launch-on-capture patterns aren't graded with "
                f"{what} yet"
            )


def stuck_at_on_launch(
    core: Any,
    *,
    scan_ctx: ScanPipelineContext,
    reduced_json_path: str,
    reduced_cell_map: str,
    generic_cell_map: str,
    vector: dict[str, bool],
    input_order: list[str],
    rows: Sequence[_FaultRow],
    generic_site_index: Mapping[str, int],
    unsupported: str,
) -> set[int]:
    """The ids of the stuck-at faults ``rows`` the launch-on-capture pattern loaded
    with ``vector`` detects: what the full scan protocol says, fault by fault."""
    _refuse_unmodelled(scan_ctx)
    threads = resolve_sim_threads(scan_ctx.cfg.simulation.sim_threads)

    def outputs(frame: dict[str, bool]) -> dict[str, bool]:
        values, _ = _vector_outputs(
            core,
            scan_ctx,
            reduced_json_path,
            reduced_cell_map,
            frame,
            input_order,
            unsupported,
        )
        return values

    def shown(frame: dict[str, bool], faults: list[tuple[int, int, int]]) -> set[int]:
        """The faults that change an output of the view in one frame."""
        return set(
            core.simulate_tentative_preloaded(
                reduced_json_path,
                reduced_cell_map,
                faults,
                frame,
                input_order,
                unsupported,
                sim_threads=threads,
            )
        )

    faults = [
        (row.fault_id, row.net_index, fault_type_to_sa_code(row.fault_type))
        for row in rows
    ]
    # What shows in the launch frame may launch another state: the protocol's.
    simulate = shown(vector, faults)
    capture = _derive_loc_capture(outputs(vector), vector, scan_ctx.pseudo_port_map)
    q_stems = [r for r in rows if r.fault_site_key in scan_ctx.q_stem_site_keys]
    decided_elsewhere = simulate | {row.fault_id for row in q_stems}
    detected = shown(capture, [f for f in faults if f[0] not in decided_elsewhere])
    # A stuck Q corrupts its own unload bit when the flop captured the other value.
    # Else the protocol decides.
    captured = outputs(capture)
    for row in q_stems:
        if row.fault_id in simulate:
            continue
        ppo = scan_ctx.q_stem_to_ppo.get(row.fault_site_key)
        stuck = bool(fault_type_to_sa_code(row.fault_type))
        if ppo is not None and captured[ppo] != stuck:
            detected.add(row.fault_id)
        else:
            simulate.add(row.fault_id)
    return detected | _on_protocol(
        core,
        scan_ctx,
        reduced_json_path,
        reduced_cell_map,
        generic_cell_map,
        vector,
        input_order,
        [row for row in rows if row.fault_id in simulate],
        generic_site_index,
        unsupported,
        threads,
    )


def _read_by(row: _FaultRow) -> str | None:
    """The cell a branch fault's pin is on ("net:<id>:branch:<cell>:<pin>"); None for
    a stem's."""
    _, _, site = row.fault_site_key.split(":", 2)
    if not site.startswith("branch:"):
        return None
    return site.removeprefix("branch:").rsplit(":", 1)[0]


def _on_protocol(
    core: Any,
    scan_ctx: ScanPipelineContext,
    reduced_json_path: str,
    reduced_cell_map: str,
    generic_cell_map: str,
    vector: dict[str, bool],
    input_order: list[str],
    rows: Collection[_FaultRow],
    generic_site_index: Mapping[str, int],
    unsupported: str,
    threads: int,
) -> set[int]:
    """stuck_at_on_launch by the full scan protocol alone."""
    if not rows:
        return set()
    pattern, _ = _launch_scan_pattern(
        core,
        scan_ctx,
        reduced_json_path,
        reduced_cell_map,
        vector,
        input_order,
        unsupported,
        "loc",
        {},
    )
    flops = {
        str(cell) for chain in scan_ctx.manifest["chains"] for cell in chain["cells"]
    }
    detected: set[int] = set()
    # A scan flop's data pin isn't read in the unload, and its site may be the scan-in
    # pin's too; its clear and preset are off then, as every scan grade has them.
    for at_flop in (False, True):
        group = [row for row in rows if (_read_by(row) in flops) == at_flop]
        if not group:
            continue
        result = core.simulate_scan_protocol_faults(
            str(scan_ctx.generic_json),
            generic_cell_map,
            faults=[
                (
                    generic_site_index[row.fault_site_key],
                    fault_type_to_sa_code(row.fault_type),
                )
                for row in group
            ],
            unsupported_policy=unsupported,
            loc_two_capture=True,
            stuck_at=True,
            fault_free_unload=at_flop,
            sim_threads=threads,
            **_protocol_fault_sim_kwargs(scan_ctx, pattern),
        )
        detected |= {
            group[int(lane["fault_index"])].fault_id
            for batch in result["batches"]
            for lane in batch["lanes"]
            if lane["outcome"] == "pass"
        }
    return detected
