"""One scan test set for both fault models ([fault_model] model = stuck_at,transition),
and the stuck-at faults on launch-on-capture patterns it needs.

run_both_models runs two campaigns, each with its own fault list and report. The
transition one comes first, as a plain run's, compaction included. The stuck-at one
adds to its patterns what they leave, and an added pattern that launches on capture is
graded for the transition faults still open. The patterns of both are then compacted
together (faultflow.scan.joint_compaction), exported to one file, each tagged with
the models whose campaign keeps it, and summed up beside the two reports
(faultflow.reporter.both_models).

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

import logging
import sqlite3
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from faultflow.config import BOTH_MODELS, FaultflowConfig, resolve_sim_threads
from faultflow.db import (
    CAMPAIGN_TYPE_SCAN,
    CAMPAIGN_TYPE_SCAN_TRANSITION,
    connect,
    init_schema,
    latest_campaign_id,
)
from faultflow.db.candidates import (
    CandidateCommit,
    append_vector_row,
    commit_candidate,
    insert_pending_candidate,
)
from faultflow.runner.progressive_atpg import pattern_key
from faultflow.reporter import write_reports
from faultflow.reporter.both_models import Made, write_summary
from faultflow.runner.runner import (
    Runner,
    RunnerError,
    ScanRun,
    _load_core,
    _replace_json,
)
from faultflow.scan.cell_map import resolve_scan_cell_map
from faultflow.scan.detection_pipeline import (
    ScanPipelineContext,
    _applied_vector,
    _derive_loc_capture,
    _FaultRow,
    _launch_scan_pattern,
    _observed_outputs,
    _process_scan_candidate,
    _protocol_fault_sim_kwargs,
    _vector_outputs,
    _vector_scan_pattern,
)
from faultflow.scan.pattern_export import scan_pattern_to_dict
from faultflow.scan.protocol import ScanPattern
from faultflow.scan.site_resolution import build_site_key_index, fault_type_to_sa_code
from faultflow.scan.verify import reduced_protocol_matches

log = logging.getLogger(__name__)


def _refuse_unmodelled(scan_ctx: ScanPipelineContext) -> None:
    """Refuse the runs this doesn't grade yet."""
    unmodelled = {
        "the X engine": scan_ctx.cfg.simulation.engine == "x",
        "scan compression": scan_ctx.decompressor is not None,
        "response compaction": scan_ctx.compaction_map is not None,
        # A held input alone makes a non-scan setup too.
        "non-scan cells or held inputs": scan_ctx.nonscan is not None,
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
        """The scan pattern loaded with ``vector``, checked on the scanned netlist
        (the golden gate)."""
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
        try:
            reduced_protocol_matches(
                ctx.cfg,
                ctx.manifest,
                ctx.generic_json,
                pattern,
                reduced_vector=captured,
                functional_output_order=_observed_outputs(ctx),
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


@dataclass(frozen=True)
class Half:
    """One model's campaign of a run for both, as Runner.sim_scan runs it."""

    campaign_type: str
    # The config's, both models in it, so that no plain run resumes the campaign.
    config_hash: str
    report_suffix: str = ""
    # The stuck-at half: the launch vectors its tests are added to.
    launches: Sequence[dict[str, bool]] | None = None


def refuse_run(cfg: FaultflowConfig, *, scan: bool) -> None:
    """Refuse a run for both fault models this doesn't do yet, as far as its config
    says (refuse_top_up: what the ATPG view says)."""
    unmodelled = {
        "a run without --scan": not scan,
        "launch = los": cfg.fault_model.launch != "loc",
        "the X engine": cfg.simulation.engine == "x",
        f"{str(cfg.test_mode).upper()}": cfg.test_mode != "functional",
        "the compression bypass": cfg.scan_bypass,
        "scan compression": cfg.compression.enabled,
        "response compaction": cfg.compaction.enabled,
        "blackboxes": bool(cfg.blackbox_instances),
        "non-scan cells or held inputs": bool(cfg.scan.nonscan_cells or cfg.scan.hold),
        "[atpg] random_only": cfg.atpg.random_only,
    }
    for what, present in unmodelled.items():
        if present:
            raise RunnerError(
                f"[fault_model] model = {BOTH_MODELS} doesn't support {what} yet"
            )


def _refuse_second_run(cfg: FaultflowConfig) -> None:
    if not cfg.db_path.exists():
        return
    with connect(cfg.db_path) as conn:
        init_schema(conn)
        found = [
            campaign_type
            for campaign_type in (CAMPAIGN_TYPE_SCAN, CAMPAIGN_TYPE_SCAN_TRANSITION)
            if latest_campaign_id(conn, campaign_type) is not None
        ]
    if found:
        raise RunnerError(
            f"{cfg.db_path} already holds a scan campaign, finished or interrupted, "
            "and a run for both fault models doesn't resume one yet; re-run with "
            "--clean"
        )


def kept_patterns(db_path: Path, run: ScanRun) -> list[tuple[str, str]]:
    """The patterns a campaign keeps, as (launch frame, capture frame) keys, the
    launch frame empty for a single capture."""
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT launch_pattern, pattern FROM vectors "
            "WHERE campaign_id = ? AND run_id = ? ORDER BY vector_index",
            (run.campaign_id, run.run_id),
        ).fetchall()
    return [(str(row["launch_pattern"]), str(row["pattern"])) for row in rows]


def fault_rows(
    conn: sqlite3.Connection, campaign_id: int, status: str
) -> list[_FaultRow]:
    """A campaign's gradable faults with this status, the undetected ones SAT's tests
    failed on the scan protocol among them (_active_fault_rows drops them)."""
    rows = conn.execute(
        "SELECT id, fault_site_key, fault_type, net_id, "
        "COALESCE(atpg_compiled_net_index, compiled_net_index) AS net_index "
        "FROM faults WHERE campaign_id = ? AND status = ? "
        "AND exclusion = 'none' AND collapsed_into IS NULL ORDER BY id",
        (campaign_id, status),
    ).fetchall()
    return [
        _FaultRow(
            fault_id=int(row["id"]),
            fault_site_key=str(row["fault_site_key"]),
            fault_type=str(row["fault_type"]),
            net_index=int(row["net_index"]),
            net_id=int(row["net_id"]),
        )
        for row in rows
    ]


def credit_transitions(run: ScanRun, loads: Sequence[dict[str, bool]]) -> int:
    """Grade the launch-on-capture patterns loaded with ``loads`` on the transition
    faults the finished transition campaign ``run`` left undetected. One that detects
    any joins the patterns it keeps. Returns how many faults were detected."""
    cfg = run.ctx.cfg
    core = _load_core()
    cell_map = str(resolve_scan_cell_map(cfg))
    unsupported = cfg.simulation.graph_policy
    credited = 0
    with connect(cfg.db_path) as conn:
        rows = fault_rows(conn, run.campaign_id, "undetected")
        if not rows or not loads:
            return 0
        sites = build_site_key_index(
            core, run.ctx.generic_json, cell_map, unsupported, ()
        )
        kept, tried = (
            int(conn.execute(sql, (run.campaign_id, run.run_id)).fetchone()[0])
            for sql in (
                "SELECT COALESCE(MAX(vector_index), 0) FROM vectors "
                "WHERE campaign_id = ? AND run_id = ?",
                "SELECT COALESCE(MAX(candidate_id), 0) FROM atpg_candidates "
                "WHERE campaign_id = ? AND run_id = ?",
            )
        )
        for number, load in enumerate(loads, tried + 1):
            found: list[int] = []
            accepted, _, _ = _process_scan_candidate(
                core,
                conn,
                scan_ctx=run.ctx,
                reduced_json_path=str(run.view),
                reduced_cell_map=cell_map,
                generic_cell_map=cell_map,
                db_path=str(cfg.db_path),
                campaign_id=run.campaign_id,
                run_id=run.run_id,
                candidate_id=number,
                vector_index=kept + 1,
                vector=load,
                input_order=run.input_order,
                source="stuck_at",
                sat_target_fault_id=None,
                active_rows=rows,
                generic_site_index=sites,
                unsupported=unsupported,
                transition=True,
                detections=found,
            )
            kept += accepted
            credited += len(found)
            rows = [row for row in rows if row.fault_id not in found]
            if not rows:
                break
    return credited


def _shown_by_transitions(run: ScanRun) -> int:
    """How many stuck-ats the transition campaign's patterns detected in the stuck-at
    campaign, before its ATPG added any (LaunchFirst.accept_given)."""
    with connect(run.ctx.cfg.db_path) as conn:
        (count,) = conn.execute(
            "SELECT COUNT(*) FROM fault_detections d "
            "JOIN vectors v ON v.campaign_id = d.campaign_id AND v.run_id = d.run_id "
            "AND v.vector_index = d.vector_index "
            "JOIN atpg_candidates c ON c.accepted_vector_id = v.id "
            "WHERE d.campaign_id = ? AND d.run_id = ? AND c.source = 'transition'",
            (run.campaign_id, run.run_id),
        ).fetchone()
    return int(count)


def _export(path: Path, transition: ScanRun, stuck_at: ScanRun) -> None:
    """Write the patterns the two campaigns keep as one file: the two-clock ones, then
    the one-clock ones, each with the ``models`` whose campaign keeps it."""
    core = _load_core()
    cfg = stuck_at.ctx.cfg
    cell_map = str(resolve_scan_cell_map(cfg))
    models: dict[tuple[str, str], list[str]] = {}
    for model, run in (("stuck_at", stuck_at), ("transition", transition)):
        for key in kept_patterns(cfg.db_path, run):
            models.setdefault(key, []).append(model)
    exported = []
    for launch, capture in sorted(models, key=lambda key: not key[0]):
        load = dict(
            zip(stuck_at.input_order, (bit == "1" for bit in launch or capture))
        )
        args = (core, stuck_at.ctx, str(stuck_at.view), cell_map, load)
        policy = cfg.simulation.graph_policy
        if launch:
            pattern, _ = _launch_scan_pattern(
                *args, stuck_at.input_order, policy, "loc", {}
            )
        else:
            pattern, _ = _vector_scan_pattern(*args, stuck_at.input_order, policy)
        exported.append(
            {**scan_pattern_to_dict(pattern), "models": models[launch, capture]}
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    _replace_json(path, exported)


def run_both_models(
    cfg: FaultflowConfig,
    *,
    purge: bool,
    clean: bool,
    max_rounds: int | None,
    target_coverage: float | None,
    export_patterns: Path | None = None,
) -> str:
    """The transition campaign, then the stuck-at campaign on top of its patterns.
    Returns the run's summary."""
    if not clean:
        _refuse_second_run(cfg)
    if export_patterns is not None:
        # Never a file an earlier run left, should this one stop.
        export_patterns.unlink(missing_ok=True)
    config_hash = Runner(cfg).config_hash()

    def run(
        model: str, half: Half, purge: bool = False, clean: bool = False
    ) -> ScanRun:
        # Stuck-at equivalence doesn't hold for transition faults.
        collapsing = cfg.fault_model.collapsing and model == "stuck_at"
        fault_model = replace(cfg.fault_model, model=model, collapsing=collapsing)
        return Runner(replace(cfg, fault_model=fault_model)).sim_scan(
            purge=purge,
            clean=clean,
            max_rounds=max_rounds,
            target_coverage=target_coverage,
            half=half,
        )

    def load(key: str, order: Sequence[str]) -> dict[str, bool]:
        return dict(zip(order, (bit == "1" for bit in key)))

    log.info("sim    both fault models: the transition faults first")
    transition = run(
        "transition",
        Half(CAMPAIGN_TYPE_SCAN_TRANSITION, config_hash, "_transition"),
        purge=purge,
        clean=clean,
    )
    given = kept_patterns(cfg.db_path, transition)
    log.info(
        "sim    both fault models: the stuck-at faults, on top of %d "
        "launch-on-capture patterns",
        len(given),
    )
    stuck_at = run(
        "stuck_at",
        Half(
            CAMPAIGN_TYPE_SCAN,
            config_hash,
            launches=[load(launch, transition.input_order) for launch, _ in given],
        ),
    )
    known = set(given)
    added = [p for p in kept_patterns(cfg.db_path, stuck_at) if p not in known]
    launched = [launch for launch, _ in added if launch]
    credited = credit_transitions(
        transition, [load(launch, stuck_at.input_order) for launch in launched]
    )
    log.info(
        "sim    both fault models: the stuck-at faults added %d launch-on-capture and "
        "%d single-capture patterns, which detect %d more transition faults",
        len(launched),
        len(added) - len(launched),
        credited,
    )
    from faultflow.scan.joint_compaction import compact_both, only_on_one_clock

    made = Made(
        for_transitions=len(given),
        stuck_ats_on_those=_shown_by_transitions(stuck_at),
        two_clock=len(launched),
        one_clock=len(added) - len(launched),
    )
    if cfg.atpg.compaction == "none":
        only = only_on_one_clock(_load_core(), transition, stuck_at)
    else:
        transition, stuck_at, only = compact_both(
            _load_core(),
            transition,
            stuck_at,
            merge=cfg.atpg.compaction == "dynamic",
            pack_orders=cfg.atpg.pack_orders,
        )
    if export_patterns is not None:
        _export(export_patterns, transition, stuck_at)
    own = {
        "stuck_at": kept_patterns(cfg.db_path, stuck_at),
        "transition": kept_patterns(cfg.db_path, transition),
    }
    kept = {*own["stuck_at"], *own["transition"]}
    one_clock = sum(not launch for launch, _ in kept)
    lines = [
        f"sim complete top={cfg.top} mode=scan patterns={len(kept)} "
        f"two_clock={len(kept) - one_clock} one_clock={one_clock}"
    ]
    reports: dict[str, tuple[Path, dict[str, Any]]] = {}
    for model, finished, suffix in (
        ("stuck_at", stuck_at, ""),
        ("transition", transition, "_transition"),
    ):
        # Written again: the credits and the patterns above are newer.
        with connect(cfg.db_path) as conn:
            json_path, txt_path, report = write_reports(
                conn,
                finished.ctx.cfg,
                scan_context=finished.scan_context,
                campaign_id=finished.campaign_id,
                suffix=suffix,
            )
        reports[model] = txt_path, report["summary"]
        lines.append(
            f"model={model} "
            f"coverage={report['summary']['coverage_percent']:.3f}% "
            f"report={txt_path} json={json_path}"
        )
    lines.append(f"summary={write_summary(cfg, own, reports, made, only)}")
    return "\n".join(lines)
