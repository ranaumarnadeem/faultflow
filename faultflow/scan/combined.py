"""Stuck-at faults on launch-on-capture patterns, for one test set that covers both
stuck-at and transition faults.

The scan stuck-at ATPG takes the launch-on-capture patterns transition ATPG made
(run_progressive_scan_atpg's ``launches``) in place of its random fill, and solves
what they leave. Each test it finds is applied as launch on capture if that still
detects its target, else as the single capture it was solved for (LaunchFirst).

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

import sqlite3
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from faultflow.config import FaultflowConfig, resolve_sim_threads
from faultflow.db.candidates import (
    CandidateCommit,
    append_vector_row,
    commit_candidate,
    insert_pending_candidate,
)
from faultflow.runner.progressive_atpg import pattern_key
from faultflow.runner.runner import RunnerError
from faultflow.scan.detection_pipeline import (
    ScanPipelineContext,
    _applied_vector,
    _derive_loc_capture,
    _FaultRow,
    _launch_scan_pattern,
    _observed_outputs,
    _protocol_fault_sim_kwargs,
    _vector_outputs,
)
from faultflow.scan.protocol import ScanPattern
from faultflow.scan.site_resolution import fault_type_to_sa_code
from faultflow.scan.verify import reduced_protocol_matches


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


def refuse_top_up(cfg: FaultflowConfig, scan_ctx: ScanPipelineContext) -> None:
    """Refuse a stuck-at run on top of launch-on-capture patterns this doesn't do."""
    _refuse_unmodelled(scan_ctx)
    if cfg.atpg.random_only:
        raise RunnerError(
            "[atpg] random_only solves nothing, so it can't top up "
            "launch-on-capture patterns"
        )


@dataclass(frozen=True)
class LaunchFirst:
    """The launch-on-capture candidates of one scan stuck-at run."""

    core: Any
    scan_ctx: ScanPipelineContext
    reduced_json_path: str
    reduced_cell_map: str
    generic_cell_map: str
    input_order: list[str]
    generic_site_index: Mapping[str, int]
    unsupported: str
    campaign_id: int
    run_id: int

    def _detected(self, vector: dict[str, bool], rows: Sequence[_FaultRow]) -> set[int]:
        return stuck_at_on_launch(
            self.core,
            scan_ctx=self.scan_ctx,
            reduced_json_path=self.reduced_json_path,
            reduced_cell_map=self.reduced_cell_map,
            generic_cell_map=self.generic_cell_map,
            vector=vector,
            input_order=self.input_order,
            rows=rows,
            generic_site_index=self.generic_site_index,
            unsupported=self.unsupported,
        )

    def _outputs(self, frame: dict[str, bool]) -> dict[str, bool]:
        values, _ = _vector_outputs(
            self.core,
            self.scan_ctx,
            self.reduced_json_path,
            self.reduced_cell_map,
            frame,
            self.input_order,
            self.unsupported,
        )
        return values

    def _pattern(
        self, vector: dict[str, bool], captured: dict[str, bool]
    ) -> ScanPattern:
        """The scan pattern loaded with ``vector``, the outputs' values at its capture
        among its expected ones, checked on the scanned netlist (the golden gate)."""
        ctx = self.scan_ctx
        pattern, _ = _launch_scan_pattern(
            self.core,
            ctx,
            self.reduced_json_path,
            self.reduced_cell_map,
            vector,
            self.input_order,
            self.unsupported,
            "loc",
            {},
        )
        observed = _observed_outputs(ctx)
        pattern = replace(
            pattern,
            capture_pi_values={
                **pattern.capture_pi_values,
                **{name: captured[name] for name in observed},
            },
        )
        try:
            reduced_protocol_matches(
                ctx.cfg,
                ctx.manifest,
                ctx.generic_json,
                pattern,
                reduced_vector=captured,
                functional_output_order=observed,
                loc_two_capture=True,
            )
        except Exception as exc:
            raise RunnerError(f"golden_sequence_failed: {exc}") from exc
        return pattern

    def accept(
        self,
        conn: sqlite3.Connection,
        vector: dict[str, bool],
        rows: Sequence[_FaultRow],
        *,
        candidate_id: int,
        vector_index: int,
        target: int | None = None,
    ) -> tuple[ScanPattern, set[int]] | None:
        """Keep ``vector`` as a launch-on-capture pattern and credit the faults
        ``rows`` it detects: the pattern and their ids. None, and nothing stored, if
        it doesn't detect ``target``, the fault SAT solved it for (one of ``rows``),
        or none of them."""
        vector = _applied_vector(self.scan_ctx, vector, self.input_order)
        if target is not None:
            aimed = [row for row in rows if row.fault_id == target]
            if not self._detected(vector, aimed):
                return None
        found = self._detected(vector, rows)
        if not found:
            return None
        capture = _derive_loc_capture(
            self._outputs(vector), vector, self.scan_ctx.pseudo_port_map
        )
        pattern = self._pattern(vector, self._outputs(capture))
        key = pattern_key(vector, self.input_order)
        insert_pending_candidate(
            conn,
            campaign_id=self.campaign_id,
            run_id=self.run_id,
            candidate_id=candidate_id,
            pattern=key,
            source="transition" if target is None else "sat",
            sat_target_fault_id=target,
        )
        vector_id = append_vector_row(
            conn,
            campaign_id=self.campaign_id,
            run_id=self.run_id,
            source="scan_native_sat_atpg",
            vector_index=vector_index,
            pattern=pattern_key(capture, self.input_order),
            launch_pattern=key,
        )
        commit_candidate(
            conn,
            campaign_id=self.campaign_id,
            run_id=self.run_id,
            candidate_id=candidate_id,
            commit=CandidateCommit(
                status="accepted",
                vector_index=vector_index,
                accepted_vector_id=vector_id,
                detections=sorted(found),
            ),
        )
        conn.execute(
            "UPDATE runs SET vector_count = ? WHERE id = ?",
            (vector_index, self.run_id),
        )
        conn.commit()
        return pattern, found

    def accept_given(
        self,
        conn: sqlite3.Connection,
        launches: Sequence[dict[str, bool]],
        rows: Sequence[_FaultRow],
        tick: Callable[[int], None],
    ) -> list[tuple[dict[str, bool], ScanPattern]]:
        """Grade the given launch vectors, in order, each on the faults ``rows`` the
        ones before it left. Returns those that detect any, with their patterns."""
        kept: list[tuple[dict[str, bool], ScanPattern]] = []
        for number, vector in enumerate(launches, 1):
            accepted = self.accept(
                conn, vector, rows, candidate_id=number, vector_index=len(kept) + 1
            )
            if accepted is not None:
                pattern, found = accepted
                kept.append((vector, pattern))
                rows = [row for row in rows if row.fault_id not in found]
            tick(number)
        return kept
