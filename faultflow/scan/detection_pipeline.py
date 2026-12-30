from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import time
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field, replace
from multiprocessing import get_context
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Collection, Mapping, Sequence

from faultflow.atpg import VectorSet
from faultflow.config import (
    FaultflowConfig,
    SatTier,
    interleave_easy_hard,
    resolve_sim_threads,
    sat_tiers,
)
from faultflow.db import connect, init_schema, record_sat_outcomes, summary
from faultflow.db.candidates import (
    CandidateCommit,
    CandidateRejection,
    append_vector_row,
    commit_candidate,
    insert_pending_candidate,
    load_blocked_patterns,
    load_rejection_reasons,
)
from faultflow.runner.parallel_solve import install_constraints, solve_fault_worker
from faultflow.runner.pools import shuts_down_pools, tracked
from faultflow.runner.progressive_atpg import (
    ATPGRANDOM_SEED,
    AtpgStats,
    CeilingWatch,
    GradeHeartbeat,
    SAT_WAVE_FACTOR,
    SolveHeartbeat,
    _RoundTracker,
    _coverage_denominator,
    _escalation_headroom,
    _fault_counts,
    _live_detected,
    _possible_count,
    _random_stop_reached,
    _should_stall,
    pattern_key,
    schedule_key,
    tier_for,
)
from faultflow.runner.compaction import ProtocolRegrade, QStemCredit
from faultflow.runner.runner import RunnerError
from faultflow.scan.atpg_view import (
    PPI_PREFIX,
    PPO_PREFIX,
    UNOBSERVED_NETS_ATTR,
    make_blackbox_transparent,
    make_nonscan_free,
)
from faultflow.scan.capture_sets import selected_set
from faultflow.scan.cell_map import resolve_scan_cell_map
from faultflow.scan.manifest import (
    clock_path_nets,
    manifest_clock_net_ids,
    manifest_clock_off_states,
    manifest_clock_ports,
)
from faultflow.scan.stitch import _top_module
from faultflow.scan.protocol import ScanPattern, serialize_vector
from faultflow.scan.domain_reach import (
    compute_cross_domain_net_ids,
    tag_cross_domain_exclusions,
)
from faultflow.scan.site_resolution import (
    apply_scan_execution_map,
    build_scan_execution_map,
    build_site_key_index,
    fault_type_to_sa_code,
    mark_blackbox_unresolved,
)
from faultflow.scan.compaction import CompactionMap, build_compactor_fanout
from faultflow.scan.compression import (
    ContinuousDecompressor,
    build_continuous_decompressor,
)
from faultflow.scan.errors import ScanError
from faultflow.scan.nonscan import (
    NonscanSetup,
    jtag_sites,
    observed_pin_sites,
    settled_sites,
)
from faultflow.scan.setup import SetupCycle, setup_request
from faultflow.scan.sharing import shared_scan_inputs
from faultflow.scan.shift_controls import reset_holds
from faultflow.scan.ring_generator import SeedProgram, continuous_seed_program
from faultflow.scan.tester_program import shifted_in_known
from faultflow.scan.verify import reduced_protocol_matches
from faultflow.scan.x_mask import (
    XMask,
    apply_x_mask,
    compute_x_mask,
    instance_output_nets,
    launch_mode_key,
    recorded_x_mask,
    unmarked_unknown_ties,
    x_source_nets,
)
from faultflow.testpoint.preflight import PreflightData, run_preflight
from faultflow.wrap.sides import decoupled, tap_boundary_sites
from faultflow.wrap.wsp import wsp_sites

if TYPE_CHECKING:
    from faultflow.runner.compaction import _FaultTarget

log = logging.getLogger(__name__)

# A random candidate: V1, the launch-on-shift scan-in bits by chain, and the free
# bits the decompressor's channel words were drawn as (None without compression).
_Candidate = tuple[dict[str, bool], dict[int, bool], list[bool] | None]


@dataclass(frozen=True)
class ScanPipelineContext:
    cfg: FaultflowConfig
    manifest: dict[str, Any]
    generic_json: Path
    pseudo_port_map: dict[str, dict[str, Any]]
    functional_output_order: list[str]
    q_stem_site_keys: frozenset[str]
    # Fast lookup: Q-stem fault site key → PPO port name in the reduced view.
    # Used to determine Q-stem detection from the capture-frame D-input value,
    # bypassing the full scan protocol simulation for stuck-at faults.
    q_stem_to_ppo: dict[str, str] = field(default_factory=dict)
    # Async set/reset primary inputs held at their INACTIVE level for the whole
    # scan test (standard scan DFT). Maps PI name -> inactive value. Keeps the
    # reduced view (which ignores the FF's async control) consistent with the full
    # scan protocol (which applies it at capture). Empty unless the design has
    # scannable async-reset/set FFs whose control pin is a primary input.
    reset_pi_holds: dict[str, bool] = field(default_factory=dict)
    # Scan compression (faultflow.scan.compression): None unless
    # [compression] enabled = true. The decompressor is rebuilt from
    # [compression] + the manifest's chain count -- the same pure function
    # scan-compress called (build_continuous_decompressor) -- and checked against
    # the manifest's own entry, so no more than that is needed to rebuild it (see
    # build_scan_pipeline_context).
    decompressor: ContinuousDecompressor | None = None
    # A load as a program over its free bits, the channel word of every one of its
    # warm-up + max_chain_length shifts (ring_generator.SeedProgram), built ONCE
    # per campaign.
    seed_program: SeedProgram | None = None
    # Per PPI, the program variables whose XOR the decompressor loads into that
    # cell (chain c's position p loads the scan-in of shift warm-up +
    # max_chain_length-1-p); per chain head PPI, those of the bit a launch-on-shift
    # shift brings in. Every scan solve is constrained by them (_seed_kwargs), so SAT
    # only finds loads the decompressor can make.
    seeded_inputs: dict[str, list[int]] = field(default_factory=dict)
    seeded_heads: dict[str, list[int]] = field(default_factory=dict)
    # Scan compaction (faultflow.scan.compaction): None unless
    # [compaction] enabled = true. Reconstructed deterministically from
    # cfg.compaction.channels + the manifest's chain count -- the same
    # pure-function-of-inputs shape insert_compaction used, so no persisted
    # manifest section is needed to rebuild it. Simpler than the decompressor:
    # no algebra to precompute ahead of time, just the fanout map itself.
    # Relies on manifest["scan_outputs"]'s order matching the order
    # insert_compaction used to build the real compactor's fanout -- true
    # today by construction (a static artifact written once).
    compaction_map: CompactionMap | None = None
    # Precomputed ONCE per campaign (build_scan_pipeline_context), not
    # per-candidate: resolving a clock net id to its port name
    # (manifest_clock_ports) can do a full, uncached JSON parse of generic_json,
    # and this is otherwise static for the whole campaign. Previously
    # recomputed inside _protocol_fault_sim_kwargs, called once per
    # candidate -- a real cost at scale (the "Python per-candidate JSON
    # re-parse in _protocol_fault_sim_kwargs" lever from cva6_perf_roadmap.md).
    clock_ports: list[str] = field(default_factory=list)
    # Each clock's off level, in clock_ports' order: the level it idles at
    # between pulses ([clocks] off, recorded in the manifest by ff.py scan).
    clock_off_states: list[bool] = field(default_factory=list)
    # The observation points a blackbox output's unknown value reaches, for
    # this campaign's launch mode (faultflow.scan.x_mask): no detection credit,
    # no SAT target, don't-care in every pattern. Empty without blackboxes.
    x_mask: XMask = XMask()
    # [scan] nonscan_cells / [scan] hold (faultflow.scan.nonscan): the view ties
    # the non-scan flops and the held inputs, so the held inputs aren't view
    # ports; every pattern applies them in every cycle (_serialize). None and
    # empty without non-scan cells.
    nonscan: NonscanSetup | None = None
    input_holds: dict[str, bool] = field(default_factory=dict)
    # The IEEE 1500 wrapper ff.py wrap put on (the scan manifest's "wrapper") and
    # the mode this campaign tests it in, "intest": the faults the other mode owns
    # (faultflow.wrap.sides) are left to it, wbr_decoupled. None without one.
    wrapper: dict[str, Any] | None = None
    wrapper_scope: str | None = None
    # The test setup program ([scan] test_setup, faultflow.scan.setup): every
    # pattern starts with it (_serialize). Empty: none.
    setup: tuple[SetupCycle, ...] = ()
    # The X engine ([simulation] engine = x): the generic netlist's nets its scan
    # protocol holds unknown in every cycle -- the outputs of the blackboxes whose
    # value is unknown (cfg.blackbox_x_instances). Empty two-valued.
    x_unknown_nets: tuple[int, ...] = ()
    # The view's capture sets (faultflow.scan.capture_sets): with more than one,
    # each pattern pulses the one its select inputs pick (_serialize). Empty or
    # one: every clock.
    capture_sets: tuple[tuple[str, ...], ...] = ()


@dataclass
class _FaultRow:
    fault_id: int
    fault_site_key: str
    fault_type: str
    net_index: int = -1
    net_id: int = -1
    # 'undetected', or (the X engine) 'possible': still a target.
    status: str = "undetected"


def _x_engine(ctx: ScanPipelineContext) -> bool:
    """The campaign runs on the X engine ([simulation] engine = x): unknown values
    are simulated (x_mask.mark_unknown_ties), not masked."""
    return ctx.cfg.simulation.engine == "x"


def _scan_reset_pi_holds(
    generic_json: Path, top: str, cell_map: dict[str, Any]
) -> dict[str, bool]:
    """Primary inputs that reach a scannable async-reset/set FF's control pin
    through buffers and inverters, mapped to the value that keeps the pin INACTIVE,
    held during the whole scan test (scan.shift_controls.reset_holds).

    An input two pins need at opposite values isn't held, and a control driven by
    other logic can't be held through an input: scan-check refuses a scan flop whose
    control isn't held inactive during shift.
    """
    try:
        data = json.loads(Path(generic_json).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    module = data.get("modules", {}).get(top)
    if not isinstance(module, dict):
        return {}
    return {port: bool(value) for port, value in reset_holds(module, cell_map).items()}


def _configured_decompressor(
    cfg: FaultflowConfig, manifest: dict[str, Any]
) -> ContinuousDecompressor:
    """The decompressor [compression] describes for the manifest's chains: the same
    build_continuous_decompressor scan-compress called. A manifest that records one
    (scan-compress ran) must record this one -- a chip composed with another is not
    the chip these loads are for -- and a one-shot decompressor's entry says to run
    scan-compress again."""
    built = build_continuous_decompressor(
        [str(p) for p in manifest.get("scan_inputs", [])],
        cfg.compression.channels,
        ring_width=cfg.compression.ring_width,
        warmup=cfg.compression.warmup,
        channel_port=cfg.compression.channel_port,
    )
    recorded = manifest.get("compression")
    if isinstance(recorded, dict) and recorded.get("enabled"):
        stated = ContinuousDecompressor.from_manifest(recorded)
        if (
            stated.num_channels,
            stated.warmup,
            stated.polynomial,
            stated.phase_shifter_taps,
        ) != (
            built.num_channels,
            built.warmup,
            built.polynomial,
            built.phase_shifter_taps,
        ):
            raise ScanError(
                "the scan manifest's decompressor is not the one [compression] "
                "describes (channels, ring, warm-up or chains differ): run "
                "scan-compress again"
            )
    return built


def build_scan_pipeline_context(
    cfg: FaultflowConfig,
    manifest: dict[str, Any],
    generic_json: Path,
    pseudo_port_map: dict[str, dict[str, Any]],
    functional_output_order: list[str],
    x_mask: XMask | None = None,
    nonscan: NonscanSetup | None = None,
    wrapper: dict[str, Any] | None = None,
    wrapper_scope: str | None = None,
    setup: tuple[SetupCycle, ...] = (),
    capture_sets: Sequence[Sequence[str]] = (),
) -> ScanPipelineContext:
    q_stems = {
        str(entry["boundary"]["q_stem_site_key"])
        for entry in pseudo_port_map.values()
        if isinstance(entry.get("boundary"), dict)
    }
    q_stem_to_ppo = {
        str(entry["boundary"]["q_stem_site_key"]): str(entry["ppo_port"])
        for entry in pseudo_port_map.values()
        if isinstance(entry.get("boundary"), dict) and entry.get("ppo_port") is not None
    }
    try:
        cell_map = json.loads(cfg.cell_lib.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        cell_map = {}
    reset_pi_holds = _scan_reset_pi_holds(
        generic_json, str(manifest.get("top", cfg.top)), cell_map
    )
    clock_ports = manifest_clock_ports(
        {"top": cfg.top, **manifest}, generic_json, error_cls=RunnerError
    )
    decompressor: ContinuousDecompressor | None = None
    seed_program: SeedProgram | None = None
    seeded_inputs: dict[str, list[int]] = {}
    seeded_heads: dict[str, list[int]] = {}
    if cfg.compression.enabled:
        num_chains = len(manifest.get("scan_inputs", []))
        decompressor = _configured_decompressor(cfg, manifest)
        max_chain_length = int(manifest.get("max_chain_length", 0))
        load_shifts = decompressor.warmup + max_chain_length
        seed_program = continuous_seed_program(
            decompressor.polynomial, decompressor.num_channels, load_shifts
        )
        taps = decompressor.phase_shifter_taps
        for entry in pseudo_port_map.values():
            chain = int(entry["chain_id"])
            position = int(entry["position_in_chain"])
            if not 0 <= chain < num_chains or not 0 <= position < max_chain_length:
                raise ScanError(
                    f"scan cell {entry['ppi_port']} (chain {chain}, position "
                    f"{position}) is outside the {num_chains} compressed chains "
                    f"of at most {max_chain_length} cells"
                )
            ppi = str(entry["ppi_port"])
            seeded_inputs[ppi] = seed_program.scan_in(
                load_shifts - 1 - position, taps[chain]
            )
            if position == 0:
                seeded_heads[ppi] = seed_program.scan_in(load_shifts, taps[chain])
    compaction_map: CompactionMap | None = None
    if cfg.compaction.enabled:
        num_scan_out_chains = len(manifest.get("scan_outputs", []))
        compaction_map = CompactionMap(
            cfg.compaction.channels,
            build_compactor_fanout(cfg.compaction.channels, num_scan_out_chains),
        )
    x_unknown_nets: tuple[int, ...] = ()
    if cfg.simulation.engine == "x" and cfg.blackbox_x_instances:
        _, generic_module = _top_module(
            json.loads(Path(generic_json).read_text(encoding="utf-8")),
            str(manifest.get("top", cfg.top)),
        )
        x_unknown_nets = tuple(
            instance_output_nets(generic_module, cfg.blackbox_x_instances)
        )
    return ScanPipelineContext(
        cfg=cfg,
        manifest=manifest,
        generic_json=generic_json,
        pseudo_port_map=pseudo_port_map,
        functional_output_order=functional_output_order,
        q_stem_site_keys=frozenset(q_stems),
        q_stem_to_ppo=q_stem_to_ppo,
        reset_pi_holds=reset_pi_holds,
        decompressor=decompressor,
        seed_program=seed_program,
        seeded_inputs=seeded_inputs,
        seeded_heads=seeded_heads,
        compaction_map=compaction_map,
        clock_ports=clock_ports,
        clock_off_states=[bool(level) for level in manifest_clock_off_states(manifest)],
        x_mask=x_mask if x_mask is not None else XMask(),
        nonscan=nonscan,
        input_holds=(
            {port: bool(value) for port, value in nonscan.holds.items()}
            if nonscan is not None
            else {}
        ),
        wrapper=wrapper,
        wrapper_scope=wrapper_scope,
        setup=tuple(setup),
        x_unknown_nets=x_unknown_nets,
        capture_sets=tuple(tuple(members) for members in capture_sets),
    )


def _require_x_mask(
    scan_ctx: ScanPipelineContext, reduced_json_path: str, mode: str | None
) -> None:
    """The view SAT and every reduced simulator run on must mask exactly what
    scan_ctx.x_mask says, computed for this campaign's launch mode. A view
    with an unknown blackbox output and no mask would silently credit
    detections that depend on the memory's content -- or on a non-scan flop's
    unknown state."""
    x_instances = scan_ctx.cfg.blackbox_x_instances
    if not x_instances and not (
        scan_ctx.nonscan is not None and scan_ctx.nonscan.x_sources
    ):
        return
    top = str(scan_ctx.manifest["top"])
    view = json.loads(Path(reduced_json_path).read_text(encoding="utf-8"))
    _, module = _top_module(view, top)
    if not x_source_nets(module, x_instances):
        return
    recorded = recorded_x_mask(view, top)
    if _x_engine(scan_ctx):
        # The X engine reads every unknown value from the view's marked ties;
        # a cone mask would hide what it simulates.
        unmarked = unmarked_unknown_ties(module, x_instances)
        if unmarked or recorded or not scan_ctx.x_mask.x_engine:
            raise ScanError(
                "the scan ATPG view of an X-engine campaign must mark every tie of "
                "an unknown value (faultflow.scan.x_mask.mark_unknown_ties) and "
                "mask nothing"
                + (f"; unmarked: {', '.join(unmarked[:5])}" if unmarked else "")
            )
        return
    if scan_ctx.x_mask.x_engine:
        raise ScanError("an X-engine X mask in a two-valued campaign")
    if recorded is None:
        raise ScanError(
            "the scan ATPG view has blackbox outputs of unknown value but no X "
            "mask (faultflow.scan.x_mask.compute_x_mask)"
        )
    if recorded != scan_ctx.x_mask.nets or scan_ctx.x_mask.launch_mode != mode:
        raise ScanError(
            "the scan ATPG view's X mask does not match the scan context's, or "
            f"was computed for launch mode {scan_ctx.x_mask.launch_mode!r}, not "
            f"{mode!r}"
        )


def _active_fault_rows(conn: sqlite3.Connection, campaign_id: int) -> list[_FaultRow]:
    # A possibly detected fault (the X engine's) is still a target: a later
    # pattern may detect it definitely. A two-valued campaign has none.
    rows = conn.execute(
        """
        SELECT id, fault_site_key, fault_type, net_id, status,
               COALESCE(atpg_compiled_net_index, compiled_net_index) AS net_index
        FROM faults
        WHERE campaign_id = ?
          AND status IN ('undetected', 'possible')
          AND exclusion = 'none'
          AND collapsed_into IS NULL
          AND protocol_unresolved = 0
          AND compression_unresolved = 0
          AND compaction_unresolved = 0
          AND blackbox_unresolved = 0
          AND hold_unresolved = 0
        ORDER BY id
        """,
        (campaign_id,),
    ).fetchall()
    return [
        _FaultRow(
            fault_id=int(row["id"]),
            fault_site_key=str(row["fault_site_key"]),
            fault_type=str(row["fault_type"]),
            net_index=int(row["net_index"]),
            net_id=int(row["net_id"]),
            status=str(row["status"]),
        )
        for row in rows
    ]


def _fault_status(db_path: str, fault_id: int) -> str:
    """A fault's status column now."""
    with connect(db_path) as conn:
        row = conn.execute(
            "SELECT status FROM faults WHERE id = ?", (fault_id,)
        ).fetchone()
    return str(row["status"]) if row is not None else ""


def _cone_size_map(
    core: Any,
    json_path: str,
    cell_map: str,
    rows: list[_FaultRow],
    unsupported: str,
) -> dict[int, int]:
    """Structural cone size per fault id, for smallest-cone-first ordering.

    One batched C++ call over the shared cached graph (the same graph the solver
    uses, loaded with the default empty blackbox list). The size is purely
    structural, so it is computed once and reused across rounds.
    """
    sizes = core.compute_fault_cone_sizes(
        json_path,
        cell_map,
        [r.fault_id for r in rows],
        [r.net_index for r in rows],
        unsupported,
    )
    return {int(fault_id): int(size) for fault_id, size in sizes.items()}


def _detected_fault_rows(
    conn: sqlite3.Connection, campaign_id: int, status: str = "detected"
) -> list[_FaultRow]:
    rows = conn.execute(
        """
        SELECT id, fault_site_key, fault_type
        FROM faults
        WHERE campaign_id = ?
          AND status = ?
          AND exclusion = 'none'
          AND collapsed_into IS NULL
        ORDER BY id
        """,
        (campaign_id, status),
    ).fetchall()
    return [
        _FaultRow(
            fault_id=int(row["id"]),
            fault_site_key=str(row["fault_site_key"]),
            fault_type=str(row["fault_type"]),
        )
        for row in rows
    ]


def _active_q_stem_fault_ids(
    rows: list[_FaultRow], q_stem_site_keys: frozenset[str]
) -> list[int]:
    return [row.fault_id for row in rows if row.fault_site_key in q_stem_site_keys]


# Values per SQL statement, well under SQLite's variable limit (32766).
_SQL_CHUNK = 900


def _termination_sweep_q_stems(
    conn: sqlite3.Connection,
    campaign_id: int,
    q_stem_site_keys: frozenset[str],
) -> int:
    if not q_stem_site_keys:
        return 0
    keys = sorted(q_stem_site_keys)
    marked = 0
    # In chunks: SQLite refuses more than 32766 variables a statement, and a large
    # core has more scan flops than that.
    for start in range(0, len(keys), _SQL_CHUNK):
        chunk = keys[start : start + _SQL_CHUNK]
        placeholders = ",".join("?" for _ in chunk)
        cur = conn.execute(
            f"""
            UPDATE faults
            SET protocol_unresolved = 1
            WHERE campaign_id = ?
              AND status = 'undetected'
              AND exclusion = 'none'
              AND collapsed_into IS NULL
              AND fault_site_key IN ({placeholders})
            """,
            (campaign_id, *chunk),
        )
        marked += int(cur.rowcount)
    conn.commit()
    return marked


def _protocol_fault_sim_kwargs(
    ctx: ScanPipelineContext, pattern: Any
) -> dict[str, object]:
    # ctx.clock_ports is precomputed ONCE per campaign
    # (build_scan_pipeline_context) -- resolving a clock net id to its port
    # name does a full, uncached JSON parse of generic_json, and this
    # function is called once per candidate, so recomputing it here every
    # time was a real per-candidate cost at scale.
    scan_inputs = ctx.manifest.get("scan_inputs", [])
    scan_outputs = ctx.manifest.get("scan_outputs", [])
    if not isinstance(scan_inputs, list) or not isinstance(scan_outputs, list):
        raise RunnerError("manifest scan_inputs/scan_outputs must be lists")
    return {
        "clock_ports": ctx.clock_ports,
        "clock_off_states": list(ctx.clock_off_states),
        "scan_enable_port": str(ctx.manifest["scan_enable"]),
        "scan_input_ports": [str(name) for name in scan_inputs],
        "scan_output_ports": [str(name) for name in scan_outputs],
        "functional_scan_inputs": shared_scan_inputs(ctx.manifest),
        # No credit where a blackbox output's unknown value lands: its functional
        # outputs aren't compared, nor its unload bits (pattern.unload_mask).
        "functional_output_ports": _observed_outputs(ctx),
        "max_chain_length": int(ctx.manifest.get("max_chain_length", 0)),
        "load_seqs": pattern.load_seqs,
        "capture_pi_values": pattern.capture_pi_values,
        "blackbox_instances": list(ctx.cfg.blackbox_instances),
        "unload_mask": pattern.unload_mask or {},
        "preamble_cycles": pattern.preamble_cycles,
        "shift_pi_values": dict(pattern.shift_pi_values),
        "setup_cycles": setup_request(pattern.setup),
        # Its capture set's clocks alone pulse at its launch and capture (empty:
        # every clock).
        "active_clock_ports": list(pattern.capture_clocks or []),
    }


def _clock_group_nets(ctx: ScanPipelineContext) -> list[list[int]]:
    """[clocks] groups, each by its clocks' nets: every name must be a scan
    clock."""
    if not ctx.cfg.clock_groups:
        return []
    nets = {
        port: int(net)
        for port, net in zip(
            ctx.clock_ports, manifest_clock_net_ids(ctx.manifest, error_cls=RunnerError)
        )
    }
    groups: list[list[int]] = []
    for group in ctx.cfg.clock_groups:
        unknown = sorted(set(group) - set(nets))
        if unknown:
            raise RunnerError(
                f"[clocks] groups: {unknown[0]} is not a scan clock "
                f"({', '.join(sorted(nets)) or 'none'})"
            )
        groups.append([nets[port] for port in group])
    return groups


def _launch_known(ctx: ScanPipelineContext, row: _FaultRow) -> bool:
    """False for a Q-stem of a flop that captures a blackbox output's unknown
    value at the launch-on-capture launch edge: its state after launch is
    unknown, so whether its Q makes a transition is too, and no test may be
    credited with one."""
    return ctx.q_stem_to_ppo.get(row.fault_site_key) not in ctx.x_mask.launch_ppo_ports


def _boundary_pin_sites(
    cfg: FaultflowConfig,
    site_rows: Sequence[Any],
    module: Mapping[str, Any],
    cell_map: Path,
) -> set[str]:
    """A boundary register's observation of the clock and reset pins (see
    :func:`faultflow.scan.nonscan.observed_pin_sites`)."""
    if cfg.autombist_manifest is None:
        return set()
    from faultflow.integrations.autombist import (
        load_autombist_manifest,
        observed_clock_reset_pins,
    )

    access = load_autombist_manifest(cfg.autombist_manifest).test_access
    return observed_pin_sites(
        [dict(row) for row in site_rows],
        module,
        json.loads(cell_map.read_text(encoding="utf-8")),
        observed_clock_reset_pins(access),
    )


def _observed_outputs(
    ctx: ScanPipelineContext, unknown: Collection[str] = ()
) -> list[str]:
    """The functional outputs a test may compare: all but the ones a blackbox
    output's unknown value reaches -- by the cone mask, or (the X engine) the
    pattern's `unknown` outputs."""
    return [
        p
        for p in ctx.functional_output_order
        if p not in ctx.x_mask.outputs and p not in unknown
    ]


def _serialize(
    ctx: ScanPipelineContext,
    serialize_input: dict[str, bool],
    unknown: Collection[str] = (),
) -> ScanPattern:
    """serialize_vector, with the X-masked expected bits marked don't-care --
    on the X engine, the outputs and scan flops (`unknown`, PPO ports) the view
    computes X for this pattern -- the held inputs, which the view ties rather
    than lists, at their values, the test setup program, the preamble that
    settles the non-scan flops the scan clock settles, and, testing the reset,
    the reset holds while the chains shift."""
    unknown = frozenset(unknown)
    pattern = serialize_vector(
        {**serialize_input, **ctx.input_holds},
        ctx.pseudo_port_map,
        ctx.manifest,
        masked_ppo_ports=ctx.x_mask.ppo_ports | unknown,
        masked_outputs=ctx.x_mask.outputs | unknown,
        capture_sets=ctx.capture_sets,
    )
    preamble = ctx.nonscan.preamble if ctx.nonscan is not None else 0
    if ctx.decompressor is not None:
        # The decompressor clears its ring on scan enable's rising edge, seen
        # through a flop of the previous scan enable (compression.py): a clock
        # with it off before the load arms it. Back to back, a pattern's load
        # follows the last one's unload, scan enable on, and a chip powers up
        # with that flop unknown -- without the pulse the load starts from the
        # old ring.
        preamble = max(preamble, 1)
    # Testing the reset, a capture may set a reset input active (_process_scan_
    # candidate leaves it free); it stays inactive while the chains shift, where
    # a real scan flop's reset would wipe the load (scan.shift_controls).
    shift = dict(ctx.reset_pi_holds) if ctx.cfg.fault_model.include_reset_faults else {}
    access = ""
    serial = ctx.manifest.get("serial")
    if isinstance(serial, dict):
        # WS_EXTEST (faultflow.wrap.serial): CaptureWR at 1 for the capture alone,
        # at 0 while the boundary register shifts.
        shift.update({str(p): bool(v) for p, v in serial["shift_values"].items()})
        access = str(serial["instruction"])
    return replace(
        pattern,
        preamble_cycles=preamble,
        shift_pi_values=shift,
        setup=ctx.setup,
        access=access,
    )


def _seed_kwargs(
    scan_ctx: ScanPipelineContext, *, los: bool = False
) -> dict[str, object]:
    """A scan solve's decompressor constraints: the load as a program over its free
    bits (the solvers' seed_width and seed_defs), each scan cell's scan-in as a short
    XOR of its variables (seeded_inputs), and launching on shift the bit one more
    shift brings in (seeded_heads). None without compression."""
    program = scan_ctx.seed_program
    if program is None:
        return {}
    kwargs: dict[str, object] = {
        "seed_width": program.seed_width,
        "seed_defs": program.defs,
        "seeded_inputs": scan_ctx.seeded_inputs,
    }
    if los:
        kwargs["seeded_heads"] = scan_ctx.seeded_heads
    return kwargs


def _held_inputs(
    scan_ctx: ScanPipelineContext, input_order: Sequence[str]
) -> dict[str, bool]:
    """The view's inputs every scan test keeps at one value: the resets, inactive
    (ScanPipelineContext.reset_pi_holds). None when the campaign grades reset faults,
    whose tests may set a reset active in the capture."""
    if scan_ctx.cfg.fault_model.include_reset_faults:
        return {}
    ports = set(input_order)
    return {k: v for k, v in scan_ctx.reset_pi_holds.items() if k in ports}


def _hold_kwargs(held: Mapping[str, bool]) -> dict[str, object]:
    """A scan solve's held inputs (_held_inputs): told of them, SAT finds a test that
    works with the resets inactive, as _applied_vector applies it."""
    return {"held_inputs": dict(held)} if held else {}


def _variable_values(program: SeedProgram, free: Sequence[bool]) -> list[int]:
    """Every variable of `program` (the free bits, then its definitions in order) for
    these free bits."""
    values = [int(bool(bit)) for bit in free]
    for operands in program.defs:
        value = 0
        for operand in operands:
            value ^= values[operand]
        values.append(value)
    return values


def _xor_value(values: Sequence[int], variables: Sequence[int]) -> bool:
    bit = 0
    for variable in variables:
        bit ^= values[variable]
    return bool(bit)


def _solve_free_bits(
    program: SeedProgram, required: Sequence[tuple[list[int], bool]]
) -> list[bool] | None:
    """Free bits of `program` that make every (variables, value) of `required` -- the
    XOR of those variables the value -- or None when none do: Gaussian elimination
    over GF(2) with the equations as bitmasks of the free bits, the bits no equation
    names 0. For a vector that has no free bits already (one replayed from the
    database); the solves and random fill hand theirs on."""
    masks = [1 << i for i in range(program.seed_width)]
    for operands in program.defs:
        mask = 0
        for operand in operands:
            mask ^= masks[operand]
        masks.append(mask)
    pivots: dict[int, tuple[int, int]] = {}
    for variables, value in required:
        mask = 0
        for variable in variables:
            mask ^= masks[variable]
        rhs = int(value)
        while mask:
            low = mask & -mask
            pivot = pivots.get(low)
            if pivot is None:
                pivots[low] = (mask, rhs)
                break
            mask ^= pivot[0]
            rhs ^= pivot[1]
        else:
            if rhs:
                return None
    # Each pivot row's lowest bit is its key and every other bit is higher: from the
    # highest key down, a row's other bits are already decided.
    solution = 0
    for low in sorted(pivots, reverse=True):
        mask, rhs = pivots[low]
        parity = ((mask ^ low) & solution).bit_count() & 1
        if rhs ^ parity:
            solution |= low
    return [bool((solution >> i) & 1) for i in range(program.seed_width)]


def _decompressed(
    scan_ctx: ScanPipelineContext,
    vector: dict[str, bool],
    pattern: ScanPattern,
    head_bits: dict[int, bool],
    seed: Sequence[bool] | None = None,
) -> ScanPattern:
    """`pattern` as the decompressor shifts it in. The channel words are those that
    load each scan cell with its value in `vector` -- and, launching on shift, bring
    in `head_bits` (by chain) at the launch shift. `seed` is the free bits the SAT
    solve or random fill chose for this vector; they are used when they make exactly
    this load, otherwise (a vector replayed from the database, or changed since)
    the words are solved for from the vector. Every chain's scan-in at every load
    cycle is the words', the cycles whose bits pass through a shorter chain included,
    and every position is care (load_care): a tester applies only the words, so this
    is exactly what the chip loads. Nor does a tester compare what the unload shifts
    into a shorter chain past what it knows of it (shifted_in_known): unload_mask
    leaves those bits don't-care. Raises ScanError when no words give these values:
    every compressed candidate comes from words (the seeded SAT solve,
    _seeded_random_vectors), so that would be a bug."""
    decompressor = scan_ctx.decompressor
    program = scan_ctx.seed_program
    assert decompressor is not None and program is not None
    max_chain_length = int(scan_ctx.manifest["max_chain_length"])
    warmup = decompressor.warmup
    load_shifts = warmup + max_chain_length
    taps = decompressor.phase_shifter_taps
    required: list[tuple[list[int], bool]] = [
        (scan_ctx.seeded_inputs[name], bool(vector[name]))
        for name in sorted(scan_ctx.seeded_inputs)
    ]
    required += [
        (program.scan_in(load_shifts, taps[chain]), bool(bit))
        for chain, bit in sorted(head_bits.items())
    ]
    free: list[bool] | None = None
    if seed is not None and len(seed) == program.seed_width:
        values = _variable_values(program, seed)
        if all(_xor_value(values, variables) == bit for variables, bit in required):
            free = [bool(bit) for bit in seed]
    if free is None:
        free = _solve_free_bits(program, required)
    if free is None:
        raise ScanError(
            "a compressed scan pattern loads values no decompressor channel words give"
        )
    values = _variable_values(program, free)
    load_seqs = {
        chain: [
            _xor_value(values, program.scan_in(warmup + cycle, taps[chain]))
            for cycle in range(max_chain_length)
        ]
        for chain in pattern.load_seqs
    }
    for entry in scan_ctx.pseudo_port_map.values():
        chain = int(entry["chain_id"])
        cycle = max_chain_length - 1 - int(entry["position_in_chain"])
        if load_seqs[chain][cycle] != pattern.load_seqs[chain][cycle]:
            raise ScanError(
                f"scan cell {entry['ppi_port']} is not loaded at the shift cycle "
                "its decompressor row is for"
            )
    channels = decompressor.num_channels
    lengths = {int(c["index"]): int(c["length"]) for c in scan_ctx.manifest["chains"]}
    clocks = pattern.capture_clocks
    reseeds = clocks is None or decompressor.clock_port in clocks
    unload_mask = dict(pattern.unload_mask or {})
    for chain, bits in pattern.expected_unload.items():
        unknown = [
            t
            for t in range(len(bits))
            if not shifted_in_known(t, lengths[chain], reseeds)
        ]
        if unknown:
            own = unload_mask.get(chain, [True] * len(bits))
            unload_mask[chain] = [bit and t not in unknown for t, bit in enumerate(own)]
    return replace(
        pattern,
        unload_mask=unload_mask or None,
        load_seqs=load_seqs,
        load_care=tuple(
            (chain, cycle)
            for chain in sorted(load_seqs)
            for cycle in range(max_chain_length)
        ),
        channel_seqs={
            k: [free[shift * channels + k] for shift in range(load_shifts)]
            for k in range(channels)
        },
    )


def _seeded_random_vectors(
    core: Any,
    input_order: list[str],
    scan_ctx: ScanPipelineContext,
    count: int,
    *,
    los: bool = False,
) -> list[_Candidate]:
    """Random patterns for a compressed design: random real inputs and random channel
    words (the free bits, returned with the vector), each scan cell -- and, launching
    on shift, each chain's launch scan-in bit (by chain) -- what the decompressor
    makes of them. Random loads would almost never be a load it can make: the
    channels x shifts free bits of a pattern load every cell."""
    decompressor = scan_ctx.decompressor
    program = scan_ctx.seed_program
    assert decompressor is not None and program is not None
    load_shifts = decompressor.warmup + int(scan_ctx.manifest["max_chain_length"])
    head_variables = {
        chain: program.scan_in(load_shifts, taps)
        for chain, taps in enumerate(decompressor.phase_shifter_taps)
    }
    seed_names = [f"__seed[{k}]" for k in range(program.seed_width)]
    free = [name for name in input_order if name not in scan_ctx.seeded_inputs]
    drawn: list[_Candidate] = []
    for raw in core.atpg_random_vectors(free + seed_names, count, ATPGRANDOM_SEED):
        bits = [bool(raw[name]) for name in seed_names]
        values = _variable_values(program, bits)
        loaded = {name: bool(raw[name]) for name in free}
        for ppi, variables in scan_ctx.seeded_inputs.items():
            loaded[ppi] = _xor_value(values, variables)
        heads = (
            {
                chain: _xor_value(values, variables)
                for chain, variables in head_variables.items()
            }
            if los
            else {}
        )
        drawn.append(({name: loaded[name] for name in input_order}, heads, bits))
    return drawn


def _reject_compaction_indistinguishable(
    fault_ids: list[int],
    track_key: str,
    protocol_sim_rejections: list[CandidateRejection],
    blocked: list[tuple[int, str]],
) -> None:
    for fault_id in fault_ids:
        protocol_sim_rejections.append(
            CandidateRejection(fault_id, "compaction_indistinguishable")
        )
        blocked.append((fault_id, track_key))


def _is_compaction_only_rejected(reasons: set[str] | None) -> bool:
    """True iff this fault has been rejected at least once, and EVERY
    rejection reason recorded against it (this campaign, all rounds so far)
    is "compaction_indistinguishable" -- i.e. every witness detected it
    through the real, uncompacted scan-out ports, but its diff aliased to
    zero at every compacted output bit, every cycle. A MIXED history (some
    compaction, some other reason) deliberately falls through to the
    existing mark_fault_redundant behavior unchanged: a mix cannot prove the
    UNSAT is solely attributable to compaction.
    """
    return bool(reasons) and reasons == {"compaction_indistinguishable"}


@dataclass(frozen=True)
class _Twin:
    """A twin of the scan ATPG view that frees what the view ties -- the hold
    twin (atpg_view.make_nonscan_free) or the blackbox-transparent one
    (make_blackbox_transparent) -- and each fault site's compiled net index in
    it. Or the view itself, solved with its resets free (_held_inputs)."""

    json_path: str
    net_index_by_site: dict[str, int]


def _clock_tree_nets(scan_ctx: ScanPipelineContext) -> set[int]:
    """The nets on the scan flops' clock paths, clock faults unless [fault_model]
    include_clock_faults grades them."""
    if scan_ctx.cfg.fault_model.include_clock_faults:
        return set()
    return clock_path_nets(scan_ctx.manifest)


def _mapped_twin(
    core: Any,
    scan_ctx: ScanPipelineContext,
    view: dict[str, Any],
    twin_path: Path,
    generic_cell_map: str,
    reduced_cell_map: str,
    unsupported: str,
    blackbox_instances: list[str],
    execution_map: dict[str, int],
    what: str,
) -> _Twin:
    """Write the twin `view` beside the view and map it by the same
    build_scan_execution_map. Only ties, ports and the mask differ between the
    two, so both must map exactly the same fault sites -- anything else is a
    bug in the twin, raised here rather than mid-round."""
    twin_path.write_text(json.dumps(view) + "\n", encoding="utf-8")
    twin_map, _ = build_scan_execution_map(
        core,
        scan_ctx.generic_json,
        twin_path,
        generic_cell_map,
        reduced_cell_map,
        unsupported,
        scan_ctx.pseudo_port_map,
        scan_ctx.manifest,
        blackbox_instances=blackbox_instances,
        clock_nets=_clock_tree_nets(scan_ctx),
    )
    if twin_map.keys() != execution_map.keys():
        raise ScanError(f"{what} maps different fault sites than the scan ATPG view")
    return _Twin(str(twin_path), twin_map)


def _build_hold_twin(
    core: Any,
    scan_ctx: ScanPipelineContext,
    reduced_json_path: str,
    generic_cell_map: str,
    reduced_cell_map: str,
    unsupported: str,
    blackbox_instances: list[str],
    execution_map: dict[str, int],
) -> _Twin | None:
    """None unless the view models non-scan cells or reads a clock cell. Blackboxes
    stay opaque in the hold twin, so what their unknown outputs reach stays
    unobserved: the mask is recomputed for them alone, the non-scan flops no longer
    being unknown."""
    reduced = Path(reduced_json_path)
    view = json.loads(reduced.read_text(encoding="utf-8"))
    top = str(scan_ctx.manifest["top"])
    if not make_nonscan_free(view, top):
        return None
    twin_path = reduced.with_name(f"{reduced.stem}_holdfree.json")
    _, module = _top_module(view, top)
    module.get("attributes", {}).pop(UNOBSERVED_NETS_ATTR, None)
    x_instances = scan_ctx.cfg.blackbox_x_instances
    # On the X engine the blackbox ties stay marked unknown; nothing to mask.
    if x_instances and not _x_engine(scan_ctx):
        twin_path.write_text(json.dumps(view) + "\n", encoding="utf-8")
        mask = compute_x_mask(
            core,
            twin_path,
            top=top,
            cell_map=reduced_cell_map,
            unsupported=unsupported,
            x_instances=x_instances,
            launch_mode=scan_ctx.x_mask.launch_mode,
            functional_output_order=(),
        )
        apply_x_mask(view, top, mask)
    return _mapped_twin(
        core,
        scan_ctx,
        view,
        twin_path,
        generic_cell_map,
        reduced_cell_map,
        unsupported,
        blackbox_instances,
        execution_map,
        "hold twin",
    )


def _build_blackbox_twin(
    core: Any,
    scan_ctx: ScanPipelineContext,
    reduced_json_path: str,
    generic_cell_map: str,
    reduced_cell_map: str,
    unsupported: str,
    blackbox_instances: list[str],
    execution_map: dict[str, int],
) -> _Twin | None:
    """None unless the view models a blackbox. Non-scan cells are set free in it
    too (make_nonscan_free): tried after the hold twin, it catches a fault only a
    blackbox and the holds together block. `blackbox_instances` are the generic
    netlist's (its loads); the view models the unknown cells opaque too."""
    if not scan_ctx.cfg.scan_boundary_instances:
        return None
    reduced = Path(reduced_json_path)
    view = json.loads(reduced.read_text(encoding="utf-8"))
    top = str(scan_ctx.manifest["top"])
    make_nonscan_free(view, top)
    if not make_blackbox_transparent(view, top):
        return None
    return _mapped_twin(
        core,
        scan_ctx,
        view,
        reduced.with_name(f"{reduced.stem}_bbtransparent.json"),
        generic_cell_map,
        reduced_cell_map,
        unsupported,
        blackbox_instances,
        execution_map,
        "blackbox-transparent view",
    )


def _twin_result(
    core: Any,
    twin: _Twin,
    *,
    db_path: str,
    fault_id: int,
    site_key: str,
    cell_map: str,
    conflict_limit: int,
    timeout: int,
    unsupported: str,
    cone_restrict: bool,
    transition: bool,
    los: bool,
    los_couple_ports: list[tuple[str, str]],
    los_head_ports: list[str],
    los_selects: dict[str, int] | None = None,
    blocked: Sequence[str] = (),
) -> str:
    """Re-solve a fault that is UNSAT in the scan ATPG view on a twin of it,
    where what the view ties is free and what it leaves unread observed, no input
    held, and return the solve's result (`blocked`: patterns it may not return).
    Anything but UNSAT means only what the twin frees could test it: the holds
    (Tessent's AU.PC), or a blackbox (AU.BB) -- TIMEOUT and UNKNOWN too: whether
    such a fault is redundant is unknown, a redundant verdict needs a proof, and
    the fault is untestable in the scan view either way. POSSIBLE (the X engine):
    with what the twin frees, still only for some value of an unknown it doesn't
    free."""
    index = twin.net_index_by_site[site_key]
    if los:
        solved = core.solve_scan_los_transition_fault_atpg(
            twin.json_path,
            cell_map,
            db_path,
            fault_id,
            los_couple_ports,
            los_head_ports,
            list(blocked),
            conflict_limit,
            timeout,
            unsupported,
            cone_restrict=cone_restrict,
            net_index_override=index,
            select_nets=los_selects or {},
        )
    elif transition:
        solved = core.solve_scan_transition_fault_atpg(
            twin.json_path,
            cell_map,
            db_path,
            fault_id,
            list(blocked),
            conflict_limit,
            timeout,
            unsupported,
            cone_restrict=cone_restrict,
            net_index_override=index,
        )
    else:
        solved = core.solve_fault_atpg(
            twin.json_path,
            cell_map,
            db_path,
            fault_id,
            list(blocked),
            conflict_limit,
            timeout,
            unsupported,
            net_index_override=index,
        )
    return str(solved["result"])


def _compaction_diff_observable(
    diff_unload_seqs: dict[int, list[bool]],
    fanout: list[list[int]],
    max_chain_length: int,
    unload_mask: dict[int, list[bool]] | None = None,
) -> bool:
    """Pure GF(2) evaluation, no simulation, no C++ call, no solve (there is
    nothing to search for -- the diff is already known). True iff at least
    one compacted output bit (fanout[o] = chain indices XORed into output o)
    differs from golden at at least one cycle. A compacted bit that folds in
    a chain bit `unload_mask` leaves don't-care is itself unknown -- the XOR
    of an unknown value -- so it can't show a difference."""
    mask = unload_mask or {}

    def known(chain_id: int, cycle: int) -> bool:
        bits = mask.get(chain_id)
        return bits is None or cycle >= len(bits) or bits[cycle]

    for cycle in range(max_chain_length):
        for row in fanout:
            if not all(known(chain_id, cycle) for chain_id in row):
                continue
            bit = False
            for chain_id in row:
                bits = diff_unload_seqs.get(chain_id)
                if bits and cycle < len(bits) and bits[cycle]:
                    bit = not bit
            if bit:
                return True
    return False


def _check_compaction_distinguishable(
    core: Any,
    scan_ctx: ScanPipelineContext,
    scan_pattern: ScanPattern,
    generic_cell_map: str,
    unsupported: str,
    is_loc: bool,
    is_los: bool,
    head_bits: dict[int, bool],
    active_rows: list[_FaultRow],
    generic_site_index: dict[str, int],
    passed_fault_ids: list[int],
) -> set[int]:
    """Return the subset of ``passed_fault_ids`` that remain observable
    through ``scan_ctx.compaction_map``'s static XOR-tree compactor -- i.e.
    NOT compaction-indistinguishable.

    Compaction distinguishability is a per-fault property: the compactor only
    affects what a tester can observe at read-out, never what gets
    loaded/captured, so the candidate vector stays perfectly valid regardless
    -- only the specific faults whose diff happens to alias to zero lose
    credit from this witness. The check is NOT scoped to ``source == "sat"``
    -- a random-fill candidate's incidental detections are exactly as subject
    to real compacted-output aliasing as a SAT-targeted candidate's, so
    skipping random-fill here would silently over-credit coverage a real
    compacted tester could never see.

    One batched ``simulate_scan_protocol_faults(..., capture_diffs=True)``
    call over ALL of ``passed_fault_ids`` -- required even for
    reduced-trusted-graded faults, which never call the protocol simulator on
    their own path, so their diff data doesn't exist yet from any earlier
    call in this candidate's processing. A ``fault_site_key`` missing from
    ``generic_site_index`` passes through as observable (under-flag, never
    false-exclude).
    """
    assert scan_ctx.compaction_map is not None
    row_by_id = {row.fault_id: row for row in active_rows}
    max_chain_length = int(scan_ctx.manifest.get("max_chain_length", 0))
    base_kwargs = _protocol_fault_sim_kwargs(scan_ctx, scan_pattern)

    ids: list[int] = []
    specs: list[tuple[int, int]] = []
    for fault_id in passed_fault_ids:
        row = row_by_id.get(fault_id)
        if row is None:
            continue
        cidx = generic_site_index.get(row.fault_site_key)
        if cidx is None:
            continue
        ids.append(fault_id)
        specs.append((cidx, fault_type_to_sa_code(row.fault_type)))

    result = dict(
        core.simulate_scan_protocol_faults(
            str(scan_ctx.generic_json),
            generic_cell_map,
            faults=specs,
            unsupported_policy=unsupported,
            loc_two_capture=is_loc,
            los_two_capture=is_los,
            los_launch_scan_in=head_bits,
            capture_diffs=True,
            **base_kwargs,
        )
    )

    covered: set[int] = set()
    observable: set[int] = set()
    fanout = scan_ctx.compaction_map.fanout
    for batch in result.get("batches", []):
        for lane in batch.get("lanes", []):
            lane_dict = dict(lane)
            idx = lane_dict.get("fault_index")
            if idx is None or not (0 <= int(idx) < len(ids)):
                continue
            fault_id = ids[int(idx)]
            covered.add(fault_id)
            diff_unload_seqs = {
                int(chain_id): list(bits)
                for chain_id, bits in dict(
                    lane_dict.get("diff_unload_seqs", {})
                ).items()
            }
            if str(lane_dict.get("outcome")) != "pass":
                continue
            # The compactor hides nothing a functional output shows.
            if lane_dict["po_differs"] or _compaction_diff_observable(
                diff_unload_seqs,
                fanout,
                max_chain_length,
                scan_pattern.unload_mask,
            ):
                observable.add(fault_id)

    # A fault_site_key with no generic_site_index entry never entered `ids`,
    # so it never appears in `covered` either -- pass it through as
    # observable (under-flag, never false-exclude).
    return observable | (set(passed_fault_ids) - covered)


def _materialize_reduced_outputs(
    core: Any,
    reduced_json_path: str,
    reduced_cell_map: str,
    vector: dict[str, bool],
    input_order: list[str],
    functional_output_order: list[str],
    pseudo_port_map: dict[str, dict[str, Any]],
    unsupported: str,
) -> dict[str, bool]:
    ppo_order = [
        str(entry["ppo_port"])
        for _, entry in sorted(pseudo_port_map.items())
        if entry.get("ppo_port") is not None
    ]
    output_order = [*functional_output_order, *ppo_order]
    # X->0 don't-care fill: scan ATPG leaves PIs that are don't-cares for this
    # candidate unassigned (e.g. a core's wide irq bus that no scan-tested fault
    # observes), but the golden gate -- and every downstream consumer (compaction,
    # iverilog verify, the applied test) -- requires every PI driven every cycle.
    # Pin unassigned reduced-view PIs to 0 here so the golden outputs are computed
    # under the same assignment the applied vector uses, and so the materialized
    # vector carried downstream is fully specified.
    filled = dict(vector)
    for name in input_order:
        filled.setdefault(name, False)
    samples = list(
        core.fault_free_outputs(
            reduced_json_path,
            reduced_cell_map,
            [filled],
            input_order,
            output_order,
            unsupported,
        )
    )
    if len(samples) != 1:
        raise RunnerError(
            "simulator_error: reduced fault-free simulation returned "
            f"{len(samples)} samples for one candidate"
        )
    materialized = dict(filled)
    materialized.update(
        {str(name): bool(value) for name, value in dict(samples[0]).items()}
    )
    return materialized


def _materialize_reduced_outputs_x(
    core: Any,
    reduced_json_path: str,
    reduced_cell_map: str,
    vector: dict[str, bool],
    input_order: list[str],
    functional_output_order: list[str],
    pseudo_port_map: dict[str, dict[str, Any]],
    unsupported: str,
    unknown_inputs: Collection[str] = (),
    launch_vector: dict[str, bool] | None = None,
) -> tuple[dict[str, bool], frozenset[str]]:
    """_materialize_reduced_outputs on the X engine: also the outputs (functional
    and PPO ports) the view's unknown values make X for this vector, False in the
    returned values. Those are don't-care in the pattern, no observation.
    `unknown_inputs`: inputs unknown whatever their value in `vector` (a LOC
    capture's pseudo-inputs whose launch-frame next state is X).
    `launch_vector`: `vector` is a transition's capture frame and this its launch:
    the outputs are the capture sample of the pair, as the two-frame grade
    (compaction_pair_detections_preloaded_x) sees them -- a latch the capture
    closes keeps its launch-frame value, not the X it powers up to."""
    ppo_order = [
        str(entry["ppo_port"])
        for _, entry in sorted(pseudo_port_map.items())
        if entry.get("ppo_port") is not None
    ]
    output_order = [*functional_output_order, *ppo_order]
    filled = dict(vector)
    for name in input_order:
        filled.setdefault(name, False)
    if launch_vector is not None:
        launch = dict(launch_vector)
        for name in input_order:
            launch.setdefault(name, False)
        samples = [
            core.fault_free_pair_outputs_x(
                reduced_json_path,
                reduced_cell_map,
                launch,
                filled,
                input_order,
                output_order,
                unsupported,
                capture_unknown=sorted(unknown_inputs),
            )
        ]
    else:
        samples = list(
            core.fault_free_outputs_x(
                reduced_json_path,
                reduced_cell_map,
                [filled],
                input_order,
                output_order,
                unsupported,
                unknown_inputs=sorted(unknown_inputs),
            )
        )
    if len(samples) != 1:
        raise RunnerError(
            "simulator_error: reduced fault-free simulation returned "
            f"{len(samples)} samples for one candidate"
        )
    materialized = dict(filled)
    unknown: set[str] = set()
    for name, value in dict(samples[0]).items():
        if value is None:
            unknown.add(str(name))
        materialized[str(name)] = bool(value)
    return materialized, frozenset(unknown)


def _protocol_faults_x(
    core: Any,
    scan_ctx: ScanPipelineContext,
    scan_pattern: ScanPattern,
    generic_cell_map: str,
    unsupported: str,
    specs: list[tuple[int, int]],
    unknown_outputs: Collection[str],
    *,
    capture_diffs: bool = False,
    launch: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """The X engine's scan protocol grade of `specs` ((generic compiled index,
    0/1) stuck-ats, or transitions under a `launch`) under `scan_pattern`, one
    lane dict per spec in order: "outcome" definite / possible / none, and with
    `capture_diffs` the per-lane "po_outcome", "diff_unload_seqs" and
    "faulty_unknown_seqs". Every flop powers up unknown, the unknown blackboxes'
    outputs stay unknown, and what the pattern leaves don't-care (the view's X
    outputs, its unload_mask) is not compared. `launch`: _launch_kwargs, for a
    transition pattern (a lane credited only with its launch known)."""
    kwargs = _protocol_fault_sim_kwargs(scan_ctx, scan_pattern)
    kwargs["functional_output_ports"] = _observed_outputs(scan_ctx, unknown_outputs)
    kwargs.update(launch or {})
    result = dict(
        core.simulate_scan_protocol_faults_x(
            str(scan_ctx.generic_json),
            generic_cell_map,
            faults=specs,
            unsupported_policy=unsupported,
            sim_threads=resolve_sim_threads(scan_ctx.cfg.simulation.sim_threads),
            capture_diffs=capture_diffs,
            unknown_nets=list(scan_ctx.x_unknown_nets),
            **kwargs,
        )
    )
    lanes = [dict(lane) for lane in result.get("lanes", [])]
    if len(lanes) != len(specs):
        raise RunnerError("X scan protocol grade returned a lane count mismatch")
    return lanes


def _load_active_ids(
    core: Any,
    scan_ctx: ScanPipelineContext,
    generic_cell_map: str,
    unsupported: str,
    active_rows: list[_FaultRow],
    generic_site_index: dict[str, int],
    fault_ids: Collection[int],
) -> list[int]:
    """Of `fault_ids` (stuck-ats), sorted, the ones the X scan protocol runs in
    the load (core.scan_load_active_x): off the scan path, in a graph holding a
    latch or a loop. None in any other graph. A fault with no generic site index
    isn't one."""
    row_by_id = {row.fault_id: row for row in active_rows}
    ids: list[int] = []
    nets: list[int] = []
    for fault_id in sorted(fault_ids):
        row = row_by_id.get(fault_id)
        index = generic_site_index.get(row.fault_site_key) if row else None
        if index is not None:
            ids.append(fault_id)
            nets.append(index)
    if not nets:
        return []
    flags = core.scan_load_active_x(
        str(scan_ctx.generic_json),
        generic_cell_map,
        nets=nets,
        unsupported_policy=unsupported,
        blackbox_instances=list(scan_ctx.cfg.blackbox_instances),
    )
    return [fault_id for fault_id, on in zip(ids, flags) if on]


def _compaction_fold_x(
    lane: dict[str, Any],
    golden_unknown: dict[int, list[bool]],
    fanout: list[list[int]],
    max_chain_length: int,
    unload_mask: dict[int, list[bool]] | None,
) -> str:
    """_compaction_diff_observable on the X engine, for one lane: "definite" if a
    compacted output bit has a known good and a known, different faulty value
    (or a functional output does), "possible" if none does but one has a known
    good and an X faulty value, else "none". A compacted bit is known when every
    chain bit it folds in is known and compared."""
    if str(lane.get("outcome", "none")) == "none":
        # Nothing compared shows the fault. (A compacted bit can't show what no
        # chain bit does; and a transition lane whose launch the good machine
        # doesn't hold known keeps its unload differences, credited nowhere.)
        return "none"
    po = str(lane.get("po_outcome", "none"))
    if po == "definite":
        return "definite"
    diff = {int(k): list(v) for k, v in dict(lane.get("diff_unload_seqs", {})).items()}
    faulty_x = {
        int(k): list(v) for k, v in dict(lane.get("faulty_unknown_seqs", {})).items()
    }
    mask = unload_mask or {}

    def bit(table: dict[int, list[bool]], chain_id: int, cycle: int) -> bool:
        bits = table.get(chain_id)
        return bool(bits and cycle < len(bits) and bits[cycle])

    def compared(chain_id: int, cycle: int) -> bool:
        bits = mask.get(chain_id)
        return bits is None or cycle >= len(bits) or bits[cycle]

    best = "possible" if po == "possible" else "none"
    for cycle in range(max_chain_length):
        for row in fanout:
            if not all(
                compared(c, cycle) and not bit(golden_unknown, c, cycle) for c in row
            ):
                continue  # the good compacted bit is unknown or don't-care
            if any(bit(faulty_x, c, cycle) for c in row):
                best = "possible"
                continue
            if sum(bit(diff, c, cycle) for c in row) % 2 == 1:
                return "definite"
    return best


def _check_compaction_distinguishable_x(
    core: Any,
    scan_ctx: ScanPipelineContext,
    scan_pattern: ScanPattern,
    generic_cell_map: str,
    unsupported: str,
    active_rows: list[_FaultRow],
    generic_site_index: dict[str, int],
    fault_ids: list[int],
    unknown_outputs: Collection[str],
    launch: dict[str, Any] | None = None,
) -> dict[int, str]:
    """_check_compaction_distinguishable on the X engine: per fault of
    `fault_ids`, what a tester sees through the compactor -- "definite",
    "possible" or "none" (_compaction_fold_x). A fault with no generic site
    index passes as "definite" (under-flag, as the two-valued check does).
    `launch`: _launch_kwargs, for a transition pattern."""
    assert scan_ctx.compaction_map is not None
    row_by_id = {row.fault_id: row for row in active_rows}
    ids: list[int] = []
    specs: list[tuple[int, int]] = []
    for fault_id in fault_ids:
        row = row_by_id.get(fault_id)
        cidx = generic_site_index.get(row.fault_site_key) if row else None
        if row is None or cidx is None:
            continue
        ids.append(fault_id)
        specs.append((cidx, fault_type_to_sa_code(row.fault_type)))
    verdict = {fault_id: "definite" for fault_id in fault_ids}
    if not specs:
        return verdict
    kwargs = _protocol_fault_sim_kwargs(scan_ctx, scan_pattern)
    kwargs["functional_output_ports"] = _observed_outputs(scan_ctx, unknown_outputs)
    kwargs.update(launch or {})
    result = dict(
        core.simulate_scan_protocol_faults_x(
            str(scan_ctx.generic_json),
            generic_cell_map,
            faults=specs,
            unsupported_policy=unsupported,
            sim_threads=resolve_sim_threads(scan_ctx.cfg.simulation.sim_threads),
            capture_diffs=True,
            unknown_nets=list(scan_ctx.x_unknown_nets),
            **kwargs,
        )
    )
    golden_unknown = {
        int(chain): [bit is None for bit in bits]
        for chain, bits in dict(result.get("golden_unload_seqs", {})).items()
    }
    max_chain_length = int(scan_ctx.manifest.get("max_chain_length", 0))
    for fault_id, lane in zip(ids, result.get("lanes", [])):
        verdict[fault_id] = _compaction_fold_x(
            dict(lane),
            golden_unknown,
            scan_ctx.compaction_map.fanout,
            max_chain_length,
            scan_pattern.unload_mask,
        )
    return verdict


def _seen_through_compactor(
    core: Any,
    scan_ctx: ScanPipelineContext,
    scan_pattern: ScanPattern,
    generic_cell_map: str,
    unsupported: str,
    rows: list[_FaultRow],
    site_index: dict[str, int],
    passed: Sequence[int],
    possible: Collection[int] = (),
    *,
    is_loc: bool = False,
    is_los: bool = False,
    head_bits: dict[int, bool] | None = None,
    unknown_outputs: Collection[str] = (),
) -> tuple[list[int], set[int], list[int]]:
    """What a tester sees of a pattern's detections through ``scan_ctx``'s XOR
    compactor: (the ``passed`` faults it still detects, in their order; the
    possibly detected ones -- on the X engine a ``passed`` one an unknown folds into,
    and a ``possible`` one still possibly or better seen; the ``passed`` ones it
    loses altogether). Without a compactor, or with nothing to check, as they are.
    The forward pass and every compaction regrade credit through it."""
    head_bits = head_bits or {}
    if scan_ctx.compaction_map is None:
        return list(passed), set(possible), []
    if _x_engine(scan_ctx):
        if not passed and not possible:
            return [], set(), []
        # No better than the protocol saw, and no better than the compacted bits
        # show -- an X folded into a bit makes it unknown.
        seen = _check_compaction_distinguishable_x(
            core,
            scan_ctx,
            scan_pattern,
            generic_cell_map,
            unsupported,
            rows,
            site_index,
            [*passed, *sorted(possible)],
            unknown_outputs,
            _launch_kwargs(is_loc, is_los, head_bits) if is_loc or is_los else None,
        )
        verdict = {fid: seen.get(fid, "definite") for fid in [*passed, *possible]}
        return (
            [fid for fid in passed if verdict[fid] == "definite"],
            {
                fid
                for fid in {*possible, *passed}
                if verdict[fid] == "possible"
                or (fid in possible and verdict[fid] == "definite")
            },
            [fid for fid in passed if verdict[fid] == "none"],
        )
    if not passed:
        return [], set(possible), []
    observable = _check_compaction_distinguishable(
        core,
        scan_ctx,
        scan_pattern,
        generic_cell_map,
        unsupported,
        is_loc,
        is_los,
        head_bits,
        rows,
        site_index,
        list(passed),
    )
    return (
        [fid for fid in passed if fid in observable],
        set(possible),
        [fid for fid in passed if fid not in observable],
    )


def _vector_scan_pattern(
    core: Any,
    scan_ctx: ScanPipelineContext,
    reduced_json_path: str,
    reduced_cell_map: str,
    vector: dict[str, bool],
    input_order: list[str],
    unsupported: str,
) -> tuple[ScanPattern, frozenset[str]]:
    """A reduced stuck-at vector's scan pattern, as the forward pass builds it
    (decompressed with a decompressor), and the functional outputs it leaves
    unknown (the X engine's; none on the two-valued one)."""
    materialized, unknown_outputs = _vector_outputs(
        core,
        scan_ctx,
        reduced_json_path,
        reduced_cell_map,
        vector,
        input_order,
        unsupported,
    )
    return (
        _vector_pattern(scan_ctx, vector, materialized, unknown_outputs),
        unknown_outputs,
    )


def _vector_outputs(
    core: Any,
    scan_ctx: ScanPipelineContext,
    reduced_json_path: str,
    reduced_cell_map: str,
    vector: dict[str, bool],
    input_order: list[str],
    unsupported: str,
) -> tuple[dict[str, bool], frozenset[str]]:
    """A reduced stuck-at vector's fault-free outputs on the view, each flop's
    captured value among them, as the forward pass materializes them, and the
    ones it leaves unknown (the X engine's; none on the two-valued one)."""
    if _x_engine(scan_ctx):
        return _materialize_reduced_outputs_x(
            core,
            reduced_json_path,
            reduced_cell_map,
            vector,
            input_order,
            scan_ctx.functional_output_order,
            scan_ctx.pseudo_port_map,
            unsupported,
        )
    materialized = _materialize_reduced_outputs(
        core,
        reduced_json_path,
        reduced_cell_map,
        vector,
        input_order,
        scan_ctx.functional_output_order,
        scan_ctx.pseudo_port_map,
        unsupported,
    )
    return materialized, frozenset()


def _vector_pattern(
    scan_ctx: ScanPipelineContext,
    vector: dict[str, bool],
    materialized: dict[str, bool],
    unknown_outputs: frozenset[str],
) -> ScanPattern:
    """The scan pattern of a reduced stuck-at vector with these outputs
    (_vector_outputs), as the forward pass builds it."""
    pattern = _serialize(scan_ctx, materialized, unknown_outputs)
    if scan_ctx.decompressor is not None:
        pattern = _decompressed(scan_ctx, vector, pattern, {})
    return pattern


def compactor_visibility(
    core: Any,
    *,
    scan_ctx: ScanPipelineContext,
    reduced_json_path: str,
    reduced_cell_map: str,
    generic_cell_map: str,
    unsupported: str,
    input_order: list[str],
    targets: Sequence[_FaultRow],
) -> Callable[[dict[str, bool], set[int]], set[int]] | None:
    """Scan stuck-at compaction's view of a compactor (runner.compaction.compact_run's
    ``visible``): of the ``targets`` a reduced vector keeps, those a tester sees
    through ``scan_ctx``'s XOR compactor -- a detected one definitely, a possibly
    detected one (the X engine's) at least possibly -- built and graded as the
    forward pass builds and grades the vector's pattern. None without a compactor:
    the view's regrade is then the whole story."""
    if scan_ctx.compaction_map is None:
        return None
    rows = list(targets)
    possible_ids = {row.fault_id for row in rows if row.status == "possible"}
    site_index = build_site_key_index(
        core,
        scan_ctx.generic_json,
        generic_cell_map,
        unsupported,
        scan_ctx.cfg.blackbox_instances,
    )

    def visible(vector: dict[str, bool], kept: set[int]) -> set[int]:
        if not kept:
            return set()
        pattern, unknown_outputs = _vector_scan_pattern(
            core,
            scan_ctx,
            reduced_json_path,
            reduced_cell_map,
            vector,
            input_order,
            unsupported,
        )
        passed, possible, _ = _seen_through_compactor(
            core,
            scan_ctx,
            pattern,
            generic_cell_map,
            unsupported,
            rows,
            site_index,
            sorted(kept - possible_ids),
            sorted(kept & possible_ids),
            unknown_outputs=unknown_outputs,
        )
        # A detected target needs a definite detection; a possible one either.
        return set(passed) | (possible & possible_ids)

    return visible


def campaign_compactor_visibility(
    core: Any,
    *,
    scan_ctx: ScanPipelineContext,
    reduced_json_path: str,
    reduced_cell_map: str,
    generic_cell_map: str,
    unsupported: str,
    input_order: list[str],
    db_path: str,
    campaign_id: int,
) -> Callable[[dict[str, bool], set[int]], set[int]] | None:
    """compactor_visibility over the campaign's credited faults: its detected and
    (the X engine's) possibly detected ones. None without a compactor."""
    if scan_ctx.compaction_map is None:
        return None
    with connect(db_path) as conn:
        init_schema(conn)
        targets = [
            replace(row, status=status)
            for status in ("detected", "possible")
            for row in _detected_fault_rows(conn, campaign_id, status=status)
        ]
    return compactor_visibility(
        core,
        scan_ctx=scan_ctx,
        reduced_json_path=reduced_json_path,
        reduced_cell_map=reduced_cell_map,
        generic_cell_map=generic_cell_map,
        unsupported=unsupported,
        input_order=input_order,
        targets=targets,
    )


def load_regrade(
    core: Any,
    *,
    scan_ctx: ScanPipelineContext,
    reduced_json_path: str,
    reduced_cell_map: str,
    generic_cell_map: str,
    unsupported: str,
    input_order: list[str],
    targets: Sequence[_FaultRow],
) -> ProtocolRegrade | None:
    """Scan stuck-at compaction's protocol regrade (runner.compaction.compact_run's
    ``protocol``), on the X engine: of the ``targets``, those the X scan protocol
    runs in the load (_load_active_ids), and their outcome there under a vector.
    The forward pass sends a possible detection of one on the reduced view to the
    protocol, which finds it definite, possible or none (the view powers each
    latch and loop up unknown at the capture; the load leaves a value there), so
    compaction decides it the same way. The vector's pattern is built as the
    forward pass builds it; with a decompressor its channel words are solved
    from the vector, as compactor_visibility's are. None on the two-valued
    engine, or with no such target (no latch or loop)."""
    if not _x_engine(scan_ctx) or not targets:
        return None
    rows = list(targets)
    site_index = build_site_key_index(
        core,
        scan_ctx.generic_json,
        generic_cell_map,
        unsupported,
        scan_ctx.cfg.blackbox_instances,
    )
    decided = frozenset(
        _load_active_ids(
            core,
            scan_ctx,
            generic_cell_map,
            unsupported,
            rows,
            site_index,
            [row.fault_id for row in rows],
        )
    )
    if not decided:
        return None
    row_by_id = {row.fault_id: row for row in rows}

    def grade(
        vector: dict[str, bool], fault_ids: set[int]
    ) -> tuple[set[int], set[int]]:
        ids = sorted(fault_ids & decided)
        if not ids:
            return set(), set()
        pattern, unknown_outputs = _vector_scan_pattern(
            core,
            scan_ctx,
            reduced_json_path,
            reduced_cell_map,
            vector,
            input_order,
            unsupported,
        )
        specs = [
            (
                site_index[row_by_id[fault_id].fault_site_key],
                fault_type_to_sa_code(row_by_id[fault_id].fault_type),
            )
            for fault_id in ids
        ]
        lanes = _protocol_faults_x(
            core,
            scan_ctx,
            pattern,
            generic_cell_map,
            unsupported,
            specs,
            unknown_outputs,
        )
        outcomes = {
            fault_id: str(lane["outcome"]) for fault_id, lane in zip(ids, lanes)
        }
        return (
            {fault_id for fault_id, o in outcomes.items() if o == "definite"},
            {fault_id for fault_id, o in outcomes.items() if o == "possible"},
        )

    return ProtocolRegrade(decided, grade)


def campaign_load_regrade(
    core: Any,
    *,
    scan_ctx: ScanPipelineContext,
    reduced_json_path: str,
    reduced_cell_map: str,
    generic_cell_map: str,
    unsupported: str,
    input_order: list[str],
    db_path: str,
    campaign_id: int,
) -> ProtocolRegrade | None:
    """load_regrade over the campaign's credited faults: its detected and possibly
    detected ones. None on the two-valued engine."""
    if not _x_engine(scan_ctx):
        return None
    with connect(db_path) as conn:
        init_schema(conn)
        targets = [
            replace(row, status=status)
            for status in ("detected", "possible")
            for row in _detected_fault_rows(conn, campaign_id, status=status)
        ]
    return load_regrade(
        core,
        scan_ctx=scan_ctx,
        reduced_json_path=reduced_json_path,
        reduced_cell_map=reduced_cell_map,
        generic_cell_map=generic_cell_map,
        unsupported=unsupported,
        input_order=input_order,
        targets=targets,
    )


def q_stem_credit(
    core: Any,
    *,
    scan_ctx: ScanPipelineContext,
    reduced_json_path: str,
    reduced_cell_map: str,
    generic_cell_map: str,
    unsupported: str,
    input_order: list[str],
    targets: Sequence[_FaultRow],
) -> QStemCredit | None:
    """Scan stuck-at compaction's Q-stem credit (runner.compaction.compact_run's
    ``q_stems``): of the ``targets``, the scan flops' Q-stems, credited for a
    vector as the forward pass credits them (_process_scan_candidate). A stuck Q
    corrupts its own unload bit: stuck at 0 is detected when the flop captures 1,
    stuck at 1 when it captures 0; where that value is unknown (a blackbox
    output's, or the X engine's), the full protocol decides. One the reduced view
    shows and that bit doesn't, the full protocol decides too: the unload may hide
    it. And the full protocol alone, as the forward pass graded its SAT target.
    The vector's pattern is built as compactor_visibility's is. None without a
    Q-stem target."""
    rows = {
        row.fault_id: row
        for row in targets
        if row.fault_site_key in scan_ctx.q_stem_site_keys
    }
    if not rows:
        return None
    x_engine = _x_engine(scan_ctx)
    site_index: dict[str, int] = {}

    def outputs(vector: dict[str, bool]) -> tuple[dict[str, bool], frozenset[str]]:
        return _vector_outputs(
            core,
            scan_ctx,
            reduced_json_path,
            reduced_cell_map,
            vector,
            input_order,
            unsupported,
        )

    def on_protocol(
        vector: dict[str, bool],
        materialized: dict[str, bool],
        unknown_outputs: frozenset[str],
        ids: list[int],
    ) -> tuple[set[int], set[int]]:
        pattern = _vector_pattern(scan_ctx, vector, materialized, unknown_outputs)
        if not site_index:
            site_index.update(
                build_site_key_index(
                    core,
                    scan_ctx.generic_json,
                    generic_cell_map,
                    unsupported,
                    scan_ctx.cfg.blackbox_instances,
                )
            )
        specs = [
            (
                site_index[rows[fault_id].fault_site_key],
                fault_type_to_sa_code(rows[fault_id].fault_type),
            )
            for fault_id in ids
        ]
        if x_engine:
            lanes = _protocol_faults_x(
                core,
                scan_ctx,
                pattern,
                generic_cell_map,
                unsupported,
                specs,
                unknown_outputs,
            )
            outcomes = [str(lane["outcome"]) for lane in lanes]
            return (
                {f for f, o in zip(ids, outcomes) if o == "definite"},
                {f for f, o in zip(ids, outcomes) if o == "possible"},
            )
        result = dict(
            core.simulate_scan_protocol_faults(
                str(scan_ctx.generic_json),
                generic_cell_map,
                faults=specs,
                unsupported_policy=unsupported,
                loc_two_capture=False,
                los_two_capture=False,
                los_launch_scan_in={},
                **_protocol_fault_sim_kwargs(scan_ctx, pattern),
            )
        )
        passed = {
            int(dict(lane)["fault_index"])
            for batch in result.get("batches", [])
            for lane in batch.get("lanes", [])
            if str(dict(lane).get("outcome")) == "pass"
        }
        return {f for i, f in enumerate(ids) if i in passed}, set()

    def capture(
        vector: dict[str, bool], fault_ids: set[int], shown: bool = False
    ) -> tuple[set[int], set[int]]:
        ids = sorted(fault_ids & rows.keys())
        if not ids:
            return set(), set()
        materialized, unknown_outputs = outputs(vector)
        definite: set[int] = set()
        undecided: list[int] = []
        for fault_id in ids:
            row = rows[fault_id]
            ppo_port = scan_ctx.q_stem_to_ppo.get(row.fault_site_key)
            if ppo_port is None:
                continue
            if ppo_port in scan_ctx.x_mask.ppo_ports or ppo_port in unknown_outputs:
                undecided.append(fault_id)
            elif bool(materialized.get(ppo_port, False)) == (
                fault_type_to_sa_code(row.fault_type) == 0
            ):
                definite.add(fault_id)
            elif shown:
                undecided.append(fault_id)
        if not undecided:
            return definite, set()
        seen, maybe = on_protocol(vector, materialized, unknown_outputs, undecided)
        return definite | seen, maybe

    def viewed(
        vector: dict[str, bool], fault_ids: set[int]
    ) -> tuple[set[int], set[int]]:
        return capture(vector, fault_ids, shown=True)

    def protocol(
        vector: dict[str, bool], fault_ids: set[int]
    ) -> tuple[set[int], set[int]]:
        ids = sorted(fault_ids & rows.keys())
        if not ids:
            return set(), set()
        materialized, unknown_outputs = outputs(vector)
        return on_protocol(vector, materialized, unknown_outputs, ids)

    return QStemCredit(frozenset(rows), viewed, capture, protocol)


def campaign_q_stem_credit(
    core: Any,
    *,
    scan_ctx: ScanPipelineContext,
    reduced_json_path: str,
    reduced_cell_map: str,
    generic_cell_map: str,
    unsupported: str,
    input_order: list[str],
    db_path: str,
    campaign_id: int,
) -> QStemCredit | None:
    """q_stem_credit over the campaign's credited faults: its detected and (the X
    engine's) possibly detected ones."""
    with connect(db_path) as conn:
        init_schema(conn)
        targets = [
            replace(row, status=status)
            for status in ("detected", "possible")
            for row in _detected_fault_rows(conn, campaign_id, status=status)
        ]
    return q_stem_credit(
        core,
        scan_ctx=scan_ctx,
        reduced_json_path=reduced_json_path,
        reduced_cell_map=reduced_cell_map,
        generic_cell_map=generic_cell_map,
        unsupported=unsupported,
        input_order=input_order,
        targets=targets,
    )


def _derive_loc_capture(
    materialized_launch: dict[str, bool],
    launch_vector: dict[str, bool],
    pseudo_port_map: dict[str, dict[str, Any]],
) -> dict[str, bool]:
    """LOC capture vector V2 over reduced PIs.

    Active-domain FFs: capture PPI = launch PPO (next-state).
    Inactive-domain FFs (ppo_port is None): capture PPI = launch PPI (hold).
    Real PIs are held from V1.
    """
    capture = {
        name: bool(value)
        for name, value in launch_vector.items()
        if not str(name).startswith(PPI_PREFIX) and not str(name).startswith(PPO_PREFIX)
    }
    for entry in pseudo_port_map.values():
        ppo = entry.get("ppo_port")
        if ppo is not None:
            capture[str(entry["ppi_port"])] = bool(
                materialized_launch.get(str(ppo), False)
            )
        else:
            # Inactive domain: FF holds its loaded (launch frame) state.
            capture[str(entry["ppi_port"])] = bool(
                launch_vector.get(str(entry["ppi_port"]), False)
            )
    return capture


def _loc_capture_unknown(
    launch_unknown: Collection[str], pseudo_port_map: dict[str, dict[str, Any]]
) -> frozenset[str]:
    """The X engine's LOC capture: the pseudo-inputs whose launch-frame next
    state (their PPO) the launch leaves unknown -- unknown in the capture frame
    (_derive_loc_capture gives them a placeholder False)."""
    return frozenset(
        str(entry["ppi_port"])
        for entry in pseudo_port_map.values()
        if entry.get("ppo_port") is not None
        and str(entry["ppo_port"]) in launch_unknown
    )


def _launch_values(
    scan_ctx: ScanPipelineContext,
    vector: dict[str, bool],
    captured: dict[str, bool],
) -> dict[str, bool]:
    """What a transition pattern is serialized from: the launch vector V1, which
    it loads and whose inputs it holds, and what the capture frame gives
    (`captured`) -- the functional outputs' values, compared at the capture as the
    campaign grades them, and each flop's, unloaded."""
    observed = set(scan_ctx.functional_output_order)
    for entry in scan_ctx.pseudo_port_map.values():
        if entry.get("ppo_port") is not None:
            observed.add(str(entry["ppo_port"]))
    return {
        **vector,
        **{name: bool(v) for name, v in captured.items() if name in observed},
    }


def _launch_kwargs(
    is_loc: bool, is_los: bool, head_bits: dict[int, bool]
) -> dict[str, Any]:
    """A transition pattern's launch, as the scan protocol bindings take it."""
    return {
        "loc_two_capture": is_loc,
        "los_two_capture": is_los,
        "los_launch_scan_in": dict(head_bits),
    }


def build_los_couples(
    pseudo_port_map: dict[str, dict[str, Any]],
) -> tuple[list[tuple[str, str]], list[str], dict[int, str]]:
    """Return (couple_ports, head_ppi_ports, head_ppi_by_chain) for LOS.

    couple_ports[i] = (capture_ppi_port, predecessor_ppi_port) for every scan FF
    at chain position > 0; head_ppi_ports lists the position-0 (chain-head) PPI
    ports (free launch scan-in bits); head_ppi_by_chain maps chain_id -> head PPI
    port (to read the SAT-chosen head bit per chain)."""
    by_pos: dict[tuple[int, int], dict[str, Any]] = {
        (int(e["chain_id"]), int(e["position_in_chain"])): e
        for e in pseudo_port_map.values()
    }
    couple_ports: list[tuple[str, str]] = []
    head_ports: list[str] = []
    head_by_chain: dict[int, str] = {}
    for entry in pseudo_port_map.values():
        chain = int(entry["chain_id"])
        pos = int(entry["position_in_chain"])
        ppi = str(entry["ppi_port"])
        if pos == 0:
            head_ports.append(ppi)
            head_by_chain[chain] = ppi
        else:
            pred = by_pos[(chain, pos - 1)]
            couple_ports.append((ppi, str(pred["ppi_port"])))
    return couple_ports, head_ports, head_by_chain


def los_select_nets(pseudo_port_map: dict[str, dict[str, Any]]) -> dict[str, int]:
    """Per scan flop's PPI port, the view net that is 1 while its capture set is
    selected (faultflow.scan.capture_sets): the LOS launch shift moves it only
    then. Empty with one capture set: every flop shifts."""
    return {
        str(entry["ppi_port"]): int(entry["capture_select_net_id"])
        for entry in pseudo_port_map.values()
        if entry.get("capture_select_net_id") is not None
    }


def _derive_los_capture(
    launch_vector: dict[str, bool],
    head_scan_in_by_chain: dict[int, bool],
    pseudo_port_map: dict[str, dict[str, Any]],
    capture_count: int = 1,
) -> dict[str, bool]:
    """LOS capture vector V2 over reduced PIs: each scan FF's capture-frame PPI is
    its chain predecessor's LAUNCH PPI (the shift V2[p]=V1[p-1]); the chain head's
    PPI is the fresh launch scan-in bit; real PIs are held from V1. With
    `capture_count` capture sets, the launch shift pulses the selected set's
    clocks alone: a flop of another set holds its launch value."""
    capture = {
        name: bool(value)
        for name, value in launch_vector.items()
        if not str(name).startswith(PPI_PREFIX) and not str(name).startswith(PPO_PREFIX)
    }
    by_pos: dict[tuple[int, int], dict[str, Any]] = {
        (int(e["chain_id"]), int(e["position_in_chain"])): e
        for e in pseudo_port_map.values()
    }
    selected = selected_set(launch_vector, capture_count) if capture_count > 1 else None
    for entry in pseudo_port_map.values():
        chain = int(entry["chain_id"])
        pos = int(entry["position_in_chain"])
        ppi = str(entry["ppi_port"])
        if selected is not None and int(entry["capture_set"]) != selected:
            capture[ppi] = bool(launch_vector.get(ppi, False))
        elif pos == 0:
            capture[ppi] = bool(head_scan_in_by_chain.get(chain, False))
        else:
            pred = by_pos[(chain, pos - 1)]
            capture[ppi] = bool(launch_vector.get(str(pred["ppi_port"]), False))
    return capture


def _applied_vector(
    scan_ctx: ScanPipelineContext, vector: dict[str, bool], input_order: list[str]
) -> dict[str, bool]:
    """The vector a scan candidate applies, as it is graded, stored and exported:
    what an accepted candidate adds to the run's vectors, so compaction grades
    the same one (_process_scan_candidate)."""
    # Hold async set/reset PIs at their inactive level for the whole scan test.
    # The reduced view now MODELS the async control at capture (atpg_view inserts
    # `control_active ? control_value : D` before each async FF's PPO), so the hold
    # is no longer required for golden-gate consistency. We keep it as the default
    # (conventional scan: control-tree faults excluded, never activated), and drop
    # it only when the user opts into grading reset/set faults — then the SAT is
    # free to activate the control and the modeled mux makes the control-line fault
    # observable at a PPO (implication-based detection). No-op for designs without
    # scannable async-reset/set FFs. The SAT solves have the same holds (_hold_kwargs),
    # so this changes random candidates and replayed vectors alone.
    vector = {**vector, **_held_inputs(scan_ctx, input_order)}
    # X->0 fill don't-care PIs once, at the candidate's entry. Scan ATPG leaves PIs
    # that the target fault neither controls nor observes unassigned (e.g. a core's
    # wide irq bus), but every downstream consumer -- the reduced golden gate, the
    # candidate verify, the tentative grade, dynamic compaction, and the serialized
    # stored pattern -- requires a fully specified vector. Pinning unassigned reduced
    # PIs to 0 here (rather than per-consumer) is the applied test's actual value and
    # keeps all consumers consistent. Without it, the strict C++ converters abort the
    # whole campaign with "missing PI in vector" on any real core.
    return {pi: bool(vector.get(pi, False)) for pi in input_order}


def _process_scan_candidate(
    core: Any,
    conn: sqlite3.Connection,
    *,
    scan_ctx: ScanPipelineContext,
    reduced_json_path: str,
    reduced_cell_map: str,
    generic_cell_map: str,
    db_path: str,
    campaign_id: int,
    run_id: int,
    candidate_id: int,
    vector_index: int,
    vector: dict[str, bool],
    input_order: list[str],
    source: str,
    sat_target_fault_id: int | None,
    active_rows: list[_FaultRow],
    generic_site_index: dict[str, int],
    unsupported: str,
    transition: bool = False,
    launch_mode: str = "loc",
    los_head_scan_in: dict[int, bool] | None = None,
    candidate_key: str | None = None,
    seed: Sequence[bool] | None = None,
    sat_possible: bool = False,
    new_blocks: list[tuple[int, str]] | None = None,
    detections: list[int] | None = None,
) -> tuple[bool, bool, ScanPattern | None]:
    """Return (accepted, protocol_no_progress, accepted_pattern).

    On the X engine (_x_engine) every grade is three-valued: a definite detection
    is detected, a possible one (good value known, faulty X) marks the fault
    'possible', and a pattern is accepted for either. `sat_possible`: the SAT
    target has no definite test (a POSSIBLE result), so its possible detection is
    what the candidate is for.

    `accepted_pattern` is the canonical block-level ScanPattern when the
    candidate is accepted (for export/retarget), else None.

    `new_blocks`: the (fault_id, pattern) blocks this candidate commits are
    appended to it, so the caller keeps the blocked set without re-reading it.
    `detections`: an accepted candidate's credited fault ids are appended to it,
    so the caller keeps the round's active set without re-reading it.

    `vector` is the launch state V1 (over reduced PIs). For transition the capture
    vector V2 is derived from V1: LOC couples capture PPI = launch PPO; LOS shifts,
    capture PPI = predecessor's launch PPI plus the per-chain head scan-in bit
    (`los_head_scan_in`). The reduced-view expectation, scan-pattern unload, and
    golden gate use the frame-1 (V2) materialization, and grading runs two captures.

    `seed` (compressed designs): the free bits the candidate's solve or random fill
    chose; the decompressor's channel words are taken from them when they make the
    vector's load (_decompressed).
    """
    vector = _applied_vector(scan_ctx, vector, input_order)
    is_los = transition and launch_mode == "los"
    is_loc = transition and launch_mode == "loc"
    head_bits = los_head_scan_in or {}
    pattern_key_str = pattern_key(vector, input_order)
    # Tracking/blocking key: V1 for LOC/stuck-at; V1 ‖ head-bits for LOS (V2 is
    # shift(V1) plus the free head bits, so V1 alone is not unique). Distinct from
    # launch_pattern, which is always the length-N V1 launch frame.
    track_key = candidate_key if candidate_key is not None else pattern_key_str
    x_engine = _x_engine(scan_ctx)
    # The X engine: the view's outputs this vector leaves unknown (don't-care) --
    # for a transition, those of the capture frame, which the pattern observes.
    unknown_outputs: frozenset[str] = frozenset()
    # The X engine's LOC capture: pseudo-inputs the launch leaves unknown.
    capture_unknown: frozenset[str] = frozenset()
    if x_engine:
        materialized_launch, unknown_outputs = _materialize_reduced_outputs_x(
            core,
            reduced_json_path,
            reduced_cell_map,
            vector,
            input_order,
            scan_ctx.functional_output_order,
            scan_ctx.pseudo_port_map,
            unsupported,
        )
    else:
        materialized_launch = _materialize_reduced_outputs(
            core,
            reduced_json_path,
            reduced_cell_map,
            vector,
            input_order,
            scan_ctx.functional_output_order,
            scan_ctx.pseudo_port_map,
            unsupported,
        )
    if transition:
        if is_los:
            capture_vector = _derive_los_capture(
                vector,
                head_bits,
                scan_ctx.pseudo_port_map,
                len(scan_ctx.capture_sets),
            )
        else:
            capture_vector = _derive_loc_capture(
                materialized_launch, vector, scan_ctx.pseudo_port_map
            )
            if x_engine:
                capture_unknown = _loc_capture_unknown(
                    unknown_outputs, scan_ctx.pseudo_port_map
                )
        # Frame-1 outputs: PPO unload + functional PO response after the launch.
        if x_engine:
            reduced_expectation, unknown_outputs = _materialize_reduced_outputs_x(
                core,
                reduced_json_path,
                reduced_cell_map,
                capture_vector,
                input_order,
                scan_ctx.functional_output_order,
                scan_ctx.pseudo_port_map,
                unsupported,
                capture_unknown,
                launch_vector=vector,
            )
        else:
            reduced_expectation = _materialize_reduced_outputs(
                core,
                reduced_json_path,
                reduced_cell_map,
                capture_vector,
                input_order,
                scan_ctx.functional_output_order,
                scan_ctx.pseudo_port_map,
                unsupported,
            )
        serialize_input = _launch_values(scan_ctx, vector, reduced_expectation)
        vector_pattern = pattern_key(capture_vector, input_order)
        launch_pattern = pattern_key_str
    else:
        capture_vector = {}
        reduced_expectation = materialized_launch
        serialize_input = materialized_launch
        vector_pattern = pattern_key_str
        launch_pattern = ""

    scan_pattern = _serialize(scan_ctx, serialize_input, unknown_outputs)
    if scan_ctx.decompressor is not None:
        # What the chip shifts in: the gate, the protocol sims and the export
        # all see the decompressor's whole stream for the candidate's words.
        scan_pattern = _decompressed(
            scan_ctx, vector, scan_pattern, head_bits if is_los else {}, seed
        )
    if transition:
        # What a tester applies between the load and the capture: a launch pulse
        # (LOC), or one more shift with these scan-in bits (LOS), every chain's.
        chains = range(len(scan_ctx.manifest.get("scan_inputs", [])))
        scan_pattern = replace(
            scan_pattern,
            launch=launch_mode,
            launch_scan_in=(
                {chain: bool(head_bits.get(chain, False)) for chain in chains}
                if is_los
                else {}
            ),
        )
    insert_pending_candidate(
        conn,
        campaign_id=campaign_id,
        run_id=run_id,
        candidate_id=candidate_id,
        pattern=track_key,
        source=source,
        sat_target_fault_id=sat_target_fault_id,
    )
    conn.commit()

    # The golden gate: the pattern on the generic netlist, the full scan protocol,
    # must give what the reduced view expects.
    try:
        reduced_protocol_matches(
            scan_ctx.cfg,
            scan_ctx.manifest,
            scan_ctx.generic_json,
            scan_pattern,
            reduced_vector=reduced_expectation,
            functional_output_order=_observed_outputs(scan_ctx, unknown_outputs),
            loc_two_capture=is_loc,
            los_two_capture=is_los,
            los_launch_scan_in=head_bits,
            x_unknown_nets=scan_ctx.x_unknown_nets if x_engine else None,
        )
    except Exception as exc:
        conn.execute(
            """
            UPDATE atpg_candidates
            SET status = 'aborted'
            WHERE campaign_id = ? AND run_id = ? AND candidate_id = ?
            """,
            (campaign_id, run_id, candidate_id),
        )
        conn.execute(
            """
            UPDATE runs
            SET status = 'aborted', completed_at = CURRENT_TIMESTAMP,
                candidates_aborted = candidates_aborted + 1
            WHERE id = ? AND campaign_id = ?
            """,
            (run_id, campaign_id),
        )
        conn.commit()
        raise RunnerError(f"golden_sequence_failed: {exc}") from exc
    reduced_view_rejections: list[CandidateRejection] = []

    if source == "sat" and sat_target_fault_id is not None:
        if transition and x_engine:
            # 2 definite, 1 possible: a POSSIBLE solve's candidate needs 1.
            reduced_detected = int(
                core.verify_transition_candidate_x(
                    reduced_json_path,
                    reduced_cell_map,
                    db_path,
                    sat_target_fault_id,
                    vector,
                    capture_vector,
                    unsupported,
                    capture_unknown=sorted(capture_unknown),
                )
            ) >= (1 if sat_possible else 2)
        elif transition:
            reduced_detected = core.verify_transition_candidate(
                reduced_json_path,
                reduced_cell_map,
                db_path,
                sat_target_fault_id,
                vector,
                capture_vector,
                unsupported,
            )
        elif x_engine:
            # 2 definite, 1 possible: a POSSIBLE solve's candidate needs 1.
            reduced_detected = int(
                core.verify_fault_candidate_x(
                    reduced_json_path,
                    reduced_cell_map,
                    db_path,
                    sat_target_fault_id,
                    vector,
                    unsupported,
                )
            ) >= (1 if sat_possible else 2)
        else:
            reduced_detected = core.verify_fault_candidate(
                reduced_json_path,
                reduced_cell_map,
                db_path,
                sat_target_fault_id,
                vector,
                unsupported,
            )
        if not reduced_detected:
            reduced_view_rejections.append(
                CandidateRejection(sat_target_fault_id, "tier_a_reduced_mismatch")
            )
            commit = CandidateCommit(
                status="rejected",
                vector_index=vector_index,
                reduced_view_rejections=reduced_view_rejections,
            )
            commit_candidate(
                conn,
                campaign_id=campaign_id,
                run_id=run_id,
                candidate_id=candidate_id,
                commit=commit,
            )
            return False, True, None

    # Build pre-loaded records from active_rows (already in memory — no DB round-trips).
    # Each tuple: (fault_id, compiled_net_index, type: 0=SA0/1=SA1).
    # active_rows may contain stale (already-detected) faults between random vectors;
    # mark_fault_detected guards against overwrites with AND status='undetected'.
    _preloaded = [
        (row.fault_id, row.net_index, fault_type_to_sa_code(row.fault_type))
        for row in active_rows
    ]
    sim_threads = resolve_sim_threads(scan_ctx.cfg.simulation.sim_threads)
    # The X engine's possible detections (good value known, faulty X).
    possible: set[int] = set()
    tentative: set[int]
    if transition and x_engine:
        found = dict(
            core.compaction_pair_detections_preloaded_x(
                reduced_json_path,
                reduced_cell_map,
                vector,
                capture_vector,
                input_order,
                _preloaded,
                unsupported,
                capture_unknown=sorted(capture_unknown),
            )
        )
        tentative = {int(fault_id) for fault_id in found["definite"]}
        possible = {int(fault_id) for fault_id in found["possible"]}
    elif transition:
        tentative = set(
            core.simulate_transition_tentative_preloaded(
                reduced_json_path,
                reduced_cell_map,
                _preloaded,
                vector,
                capture_vector,
                input_order,
                unsupported,
                sim_threads=sim_threads,
            )
        )
    elif x_engine:
        found = dict(
            core.compaction_detections_preloaded_x(
                reduced_json_path,
                reduced_cell_map,
                vector,
                input_order,
                _preloaded,
                unsupported,
            )
        )
        tentative = {int(fault_id) for fault_id in found["definite"]}
        possible = {int(fault_id) for fault_id in found["possible"]}
    else:
        tentative = set(
            core.simulate_tentative_preloaded(
                reduced_json_path,
                reduced_cell_map,
                _preloaded,
                vector,
                input_order,
                unsupported,
                sim_threads=sim_threads,
            )
        )
    # The reduced pseudo-PI/PO view grades a fault exactly as the full
    # load+capture+unload scan protocol would wherever the fault leaves the shift
    # alone: the unload is then a fault-independent permutation of the captured
    # bits, and the per-candidate golden gate above (reduced_protocol_matches)
    # proves fault-free reduced==protocol on every unload bit + functional PO. A
    # scan flop's Q-stem does not: the bits of the flops before it in the chain
    # shift out through the stuck Q, so an effect the view shows only at their
    # PPOs may never reach the scan output. Every active Q-stem fault is graded
    # below instead, on what the unload shows; the view's other detections are
    # trusted directly.
    qstem_active = set(_active_q_stem_fault_ids(active_rows, scan_ctx.q_stem_site_keys))
    reduced_trusted = sorted(tentative - qstem_active)
    # The Q-stems the view shows (the X engine: possibly too), for a stuck-at.
    view_shown: set[int] = set()
    if transition:
        # The X engine's possible detections too: the view powers each latch (and
        # loop) up unknown at the launch, where the load has left a value the
        # protocol knows -- a definite detection holds whatever that value is,
        # a possible one may be an unknown the chip does not have.
        protocol_sim_fault_ids = sorted(qstem_active | possible)
        view_possible = frozenset(possible)
        possible = set()  # the protocol grade decides them
    else:
        view_shown = qstem_active & (tentative | possible)
        possible -= qstem_active
        protocol_sim_fault_ids = sorted(qstem_active)
    # The X engine: a stuck-at's possible detection the protocol runs in the load
    # (off the scan path, in a graph holding a latch or a loop) is the protocol's
    # to decide, as a transition's is. The view powers each latch and loop up
    # unknown at the capture; on the chip the load, the fault acting in it, has
    # left a value there: unknown still (an enable stuck closed), or one that
    # shows the fault, or one that hides it. A definite detection holds whatever
    # that value is.
    load_checked: list[int] = []
    if x_engine and not transition and possible:
        load_checked = _load_active_ids(
            core,
            scan_ctx,
            generic_cell_map,
            unsupported,
            active_rows,
            generic_site_index,
            possible,
        )
        possible -= set(load_checked)

    if (
        not reduced_trusted
        and not protocol_sim_fault_ids
        and not possible
        and not load_checked
    ):
        if source == "sat" and sat_target_fault_id is not None:
            reduced_view_rejections.append(
                CandidateRejection(sat_target_fault_id, "tier_a_reduced_mismatch")
            )
            commit = CandidateCommit(
                status="rejected",
                vector_index=vector_index,
                reduced_view_rejections=reduced_view_rejections,
            )
        else:
            commit = CandidateCommit(status="rejected", vector_index=vector_index)
        commit_candidate(
            conn,
            campaign_id=campaign_id,
            run_id=run_id,
            candidate_id=candidate_id,
            commit=commit,
        )
        return False, source == "sat", None

    # Faults the reduced view shows, Q-stems aside, are trusted from the cheap grade.
    passed_fault_ids: list[int] = list(reduced_trusted)
    protocol_sim_rejections: list[CandidateRejection] = []
    blocked: list[tuple[int, str]] = []

    # Q-stem faults. Stuck-at: credit the scan-unload chain-integrity case from the
    # capture value (a stuck Q gives its own unloaded bit the stuck value, so SA0 is
    # detected if the flop captured 1 and SA1 if it captured 0), then the full
    # protocol sim for those it leaves that the view shows -- at an output, or in
    # another flop, which the unload may hide -- and for the SAT target.
    # Transition: full two-frame protocol sim for all.
    if protocol_sim_fault_ids:
        if not transition:
            row_by_id = {row.fault_id: row for row in active_rows}
            # Left to the protocol sim: the SAT target and the ones the view shows
            # when their capture value doesn't credit them, and every Q-stem of a
            # flop that captures a blackbox output's unknown value. That flop's own
            # unload bit is masked, but a stuck Q still corrupts each upstream bit
            # it shifts out, and the protocol sim compares those.
            protocol_ids: list[int] = []
            for fault_id in protocol_sim_fault_ids:
                row = row_by_id.get(fault_id)
                if row is None:
                    continue
                ppo_port = scan_ctx.q_stem_to_ppo.get(row.fault_site_key)
                if ppo_port is None:
                    continue
                # The X engine: a flop this pattern makes capture X likewise.
                if ppo_port in scan_ctx.x_mask.ppo_ports or ppo_port in unknown_outputs:
                    protocol_ids.append(fault_id)
                    continue
                cap_val = bool(reduced_expectation.get(ppo_port, False))
                detected = (
                    cap_val
                    if fault_type_to_sa_code(row.fault_type) == 0
                    else not cap_val
                )
                if detected:
                    passed_fault_ids.append(fault_id)
                elif fault_id in view_shown or (
                    source == "sat" and fault_id == sat_target_fault_id
                ):
                    protocol_ids.append(fault_id)
            if protocol_ids:
                specs: list[tuple[int, int]] = []
                for fault_id in protocol_ids:
                    row = row_by_id[fault_id]
                    generic_cidx = generic_site_index.get(row.fault_site_key)
                    if generic_cidx is None:
                        raise RunnerError(
                            "generic compiled index missing for site "
                            f"{row.fault_site_key}"
                        )
                    specs.append((generic_cidx, fault_type_to_sa_code(row.fault_type)))
                if x_engine:
                    outcome_by_index = {
                        index: {"definite": "pass", "possible": "possible"}.get(
                            str(lane["outcome"]), "none"
                        )
                        for index, lane in enumerate(
                            _protocol_faults_x(
                                core,
                                scan_ctx,
                                scan_pattern,
                                generic_cell_map,
                                unsupported,
                                specs,
                                unknown_outputs,
                            )
                        )
                    }
                else:
                    protocol_fault_sim_kwargs = _protocol_fault_sim_kwargs(
                        scan_ctx, scan_pattern
                    )
                    protocol_fault_sim_result = dict(
                        core.simulate_scan_protocol_faults(
                            str(scan_ctx.generic_json),
                            generic_cell_map,
                            faults=specs,
                            unsupported_policy=unsupported,
                            loc_two_capture=is_loc,
                            los_two_capture=is_los,
                            los_launch_scan_in=head_bits,
                            sim_threads=sim_threads,
                            **protocol_fault_sim_kwargs,
                        )
                    )
                    outcome_by_index = {
                        int(dict(lane)["fault_index"]): str(dict(lane).get("outcome"))
                        for batch in protocol_fault_sim_result.get("batches", [])
                        for lane in batch.get("lanes", [])
                    }
                for index, fault_id in enumerate(protocol_ids):
                    if outcome_by_index.get(index) == "pass":
                        passed_fault_ids.append(fault_id)
                    elif outcome_by_index.get(index) == "possible":
                        possible.add(fault_id)
                    elif source == "sat" and fault_id == sat_target_fault_id:
                        protocol_sim_rejections.append(
                            CandidateRejection(fault_id, "no_capture_or_unload_effect")
                        )
                        blocked.append((fault_id, track_key))
        else:
            # Transition faults: full protocol sim required (two-frame detection).
            row_by_id = {row.fault_id: row for row in active_rows}
            simulated_fault_ids: list[int] = []
            protocol_fault_specs: list[tuple[int, int]] = []
            for fault_id in protocol_sim_fault_ids:
                row = row_by_id.get(fault_id)
                if row is None:
                    continue
                if not _launch_known(scan_ctx, row):
                    if source == "sat" and fault_id == sat_target_fault_id:
                        protocol_sim_rejections.append(
                            CandidateRejection(fault_id, "no_capture_or_unload_effect")
                        )
                        blocked.append((fault_id, track_key))
                    continue
                generic_cidx = generic_site_index.get(row.fault_site_key)
                if generic_cidx is None:
                    raise RunnerError(
                        f"generic compiled index missing for site {row.fault_site_key}"
                    )
                simulated_fault_ids.append(fault_id)
                protocol_fault_specs.append(
                    (generic_cidx, fault_type_to_sa_code(row.fault_type))
                )

            all_lanes: list[dict[str, object]] = []
            if x_engine:
                # The X protocol: a lane credited only with its launch known.
                for lane in _protocol_faults_x(
                    core,
                    scan_ctx,
                    scan_pattern,
                    generic_cell_map,
                    unsupported,
                    protocol_fault_specs,
                    unknown_outputs,
                    launch=_launch_kwargs(is_loc, is_los, head_bits),
                ):
                    outcome = str(lane["outcome"])
                    all_lanes.append(
                        {"outcome": {"definite": "pass"}.get(outcome, outcome)}
                    )
            else:
                protocol_fault_sim_kwargs = _protocol_fault_sim_kwargs(
                    scan_ctx, scan_pattern
                )
                protocol_fault_sim_result = dict(
                    core.simulate_scan_protocol_faults(
                        str(scan_ctx.generic_json),
                        generic_cell_map,
                        faults=protocol_fault_specs,
                        unsupported_policy=unsupported,
                        loc_two_capture=is_loc,
                        los_two_capture=is_los,
                        los_launch_scan_in=head_bits,
                        sim_threads=sim_threads,
                        **protocol_fault_sim_kwargs,
                    )
                )
                for batch in protocol_fault_sim_result.get("batches", []):
                    for lane in batch.get("lanes", []):
                        all_lanes.append(dict(lane))
            # A miss is rejected and blocked only where SAT could hand this
            # pattern back for the fault: the fault it targeted, or one the
            # reduced view (SAT's model) predicted it detects. Blocking every
            # missed Q-stem fault stores the pattern once per fault, for faults
            # whose solves could never return it.
            for fault_id, lane in zip(simulated_fault_ids, all_lanes):
                if str(lane.get("outcome")) == "pass":
                    passed_fault_ids.append(fault_id)
                elif str(lane.get("outcome")) == "possible":
                    possible.add(fault_id)
                elif (
                    fault_id in tentative
                    or fault_id in view_possible
                    or (source == "sat" and fault_id == sat_target_fault_id)
                ):
                    protocol_sim_rejections.append(
                        CandidateRejection(fault_id, "no_capture_or_unload_effect")
                    )
                    blocked.append((fault_id, track_key))

    if load_checked:
        row_by_id = {row.fault_id: row for row in active_rows}
        load_specs = [
            (
                generic_site_index[row_by_id[fault_id].fault_site_key],
                fault_type_to_sa_code(row_by_id[fault_id].fault_type),
            )
            for fault_id in load_checked
        ]
        for fault_id, lane in zip(
            load_checked,
            _protocol_faults_x(
                core,
                scan_ctx,
                scan_pattern,
                generic_cell_map,
                unsupported,
                load_specs,
                unknown_outputs,
            ),
        ):
            outcome = str(lane["outcome"])
            if outcome == "definite":
                passed_fault_ids.append(fault_id)
            elif outcome == "possible":
                possible.add(fault_id)
            elif source == "sat" and fault_id == sat_target_fault_id:
                protocol_sim_rejections.append(
                    CandidateRejection(fault_id, "no_capture_or_unload_effect")
                )
                blocked.append((fault_id, track_key))

    # A definite detection outranks a possible one.
    possible -= set(passed_fault_ids)
    passed_fault_ids, possible, indistinguishable = _seen_through_compactor(
        core,
        scan_ctx,
        scan_pattern,
        generic_cell_map,
        unsupported,
        active_rows,
        generic_site_index,
        passed_fault_ids,
        possible,
        is_loc=is_loc,
        is_los=is_los,
        head_bits=head_bits,
        unknown_outputs=unknown_outputs,
    )
    if indistinguishable:
        _reject_compaction_indistinguishable(
            indistinguishable, track_key, protocol_sim_rejections, blocked
        )

    # The X engine: a possible detection is progress only for a fault not yet
    # possibly detected.
    status_by_id = {row.fault_id: row.status for row in active_rows}
    new_possible = sorted(
        fid for fid in possible if status_by_id.get(fid) == "undetected"
    )
    if not passed_fault_ids and not new_possible:
        commit = CandidateCommit(
            status="rejected",
            vector_index=vector_index,
            reduced_view_rejections=reduced_view_rejections,
            protocol_sim_rejections=protocol_sim_rejections,
            blocked_patterns=blocked,
        )
        commit_candidate(
            conn,
            campaign_id=campaign_id,
            run_id=run_id,
            candidate_id=candidate_id,
            commit=commit,
        )
        if new_blocks is not None:
            new_blocks.extend(blocked)
        return False, source == "sat", None

    vector_id = append_vector_row(
        conn,
        campaign_id=campaign_id,
        run_id=run_id,
        source="scan_native_sat_atpg",
        vector_index=vector_index,
        pattern=vector_pattern,
        launch_pattern=launch_pattern,
    )
    commit = CandidateCommit(
        status="accepted",
        vector_index=vector_index,
        accepted_vector_id=vector_id,
        detections=passed_fault_ids,
        protocol_sim_rejections=protocol_sim_rejections,
        blocked_patterns=blocked,
        possible=new_possible,
    )
    commit_candidate(
        conn,
        campaign_id=campaign_id,
        run_id=run_id,
        candidate_id=candidate_id,
        commit=commit,
    )
    if new_blocks is not None:
        new_blocks.extend(blocked)
    if detections is not None:
        detections.extend(passed_fault_ids)
    conn.execute(
        "UPDATE runs SET vector_count = ? WHERE id = ?",
        (vector_index, run_id),
    )
    conn.commit()
    return True, False, scan_pattern


@shuts_down_pools
def run_progressive_scan_atpg(
    cfg: FaultflowConfig,
    netlist: Path,
    redundancy_model: str,
    *,
    campaign_id: int,
    scan_ctx: ScanPipelineContext,
    max_rounds: int | None = None,
    target_coverage: float | None = None,
    db_path: Path | None = None,
    cell_map_path: Path | None = None,
    vector_source: str = "scan_native_sat_atpg",
    transition: bool = False,
    launch_mode: str = "loc",
    scan_pattern_out: Path | None = None,
    launches: Sequence[dict[str, bool]] | None = None,
) -> tuple[VectorSet, AtpgStats, int, float, float]:
    """The scan ATPG loop. `launches` (a stuck-at run only): the launch vectors of
    launch-on-capture patterns this run's tests are added to. They are graded in
    place of the random fill, and each test solved after them is kept as launch on
    capture where that detects its target (faultflow.scan.combined)."""
    from faultflow.runner.runner import _atpg_pi_names, _load_core

    # Accepted block-level scan patterns, collected for export when
    # scan_pattern_out is set (used by SoC retargeting). One per accepted vector.
    accepted_patterns: list[ScanPattern] = []

    if launches is not None:
        from faultflow.scan.combined import LaunchFirst, refuse_top_up

        if transition:
            raise RunnerError("launch-on-capture patterns top up a stuck-at run only")
        refuse_top_up(cfg, scan_ctx)

    los = transition and launch_mode == "los"
    los_couple_ports: list[tuple[str, str]] = []
    los_head_ports: list[str] = []
    los_head_by_chain: dict[int, str] = {}
    # With capture sets, a flop shifts at the launch only in its set.
    los_selects: dict[str, int] = {}
    if los:
        los_couple_ports, los_head_ports, los_head_by_chain = build_los_couples(
            scan_ctx.pseudo_port_map
        )
        los_selects = los_select_nets(scan_ctx.pseudo_port_map)

    core = _load_core()
    if core is None:
        raise RunnerError(
            "C++ extension _faultflow_core is required. "
            "Run: cmake --build build -- -j2"
        )

    effective_max_rounds = max_rounds if max_rounds is not None else cfg.atpg.max_rounds
    effective_target = (
        target_coverage if target_coverage is not None else cfg.report.threshold
    )
    if effective_max_rounds < 1:
        raise RunnerError("max_rounds must be >= 1")
    if not 0.0 < effective_target <= 100.0:
        raise RunnerError("target coverage must be in (0, 100]")

    input_order = _atpg_pi_names(netlist, cfg.top)
    effective_db_path = str(db_path if db_path is not None else cfg.db_path)
    reduced_json_path = str(netlist)
    scan_cell_map = resolve_scan_cell_map(cfg)
    reduced_cell_map = str(
        cell_map_path if cell_map_path is not None else scan_cell_map
    )
    generic_cell_map = str(scan_cell_map)
    # The graph policy: the unsupported-cell policy, "+x" on the X engine, whose
    # every load reads unknown values (SimulationConfig.graph_policy).
    unsupported = cfg.simulation.graph_policy
    x_engine = cfg.simulation.engine == "x"
    possible_credit = cfg.fault_model.possible_credit
    # Every GENERIC-netlist load needs the blackbox list: a blackbox instance's
    # cell type is usually absent from the cell map, so a load without it fails
    # outright under unsupported_cells = fail. Reduced-view loads need none --
    # build_scan_atpg_view models blackboxes opaque, so the view has none.
    bb = list(cfg.blackbox_instances)
    _require_x_mask(
        scan_ctx, reduced_json_path, launch_mode_key(transition, launch_mode)
    )
    if scan_ctx.x_mask.nets:
        log.info(
            "atpg   unknown values (blackbox outputs, frozen non-scan flops) reach "
            "%d observation points (%d scan flops, %d outputs): unobserved, "
            "don't-care in every pattern",
            len(scan_ctx.x_mask.nets),
            len(scan_ctx.x_mask.ppo_ports),
            len(scan_ctx.x_mask.outputs),
        )
    if x_engine:
        log.info(
            "atpg   X engine: blackbox outputs and frozen non-scan flops unknown, "
            "every flop powered up unknown; possibly detected faults credited "
            "%.0f%%",
            possible_credit,
        )

    execution_map, exclusions = build_scan_execution_map(
        core,
        scan_ctx.generic_json,
        reduced_json_path,
        generic_cell_map,
        reduced_cell_map,
        unsupported,
        scan_ctx.pseudo_port_map,
        scan_ctx.manifest,
        blackbox_instances=bb,
        clock_nets=_clock_tree_nets(scan_ctx),
    )
    # For transition faults in multi-domain designs, tag cross-domain fault sites.
    if cfg.fault_model.model == "transition":
        clock_nets_raw = scan_ctx.manifest.get("clock_nets", [])
        if isinstance(clock_nets_raw, list) and len(clock_nets_raw) > 1:
            cross_domain_ids = compute_cross_domain_net_ids(
                scan_ctx.generic_json,
                scan_ctx.manifest,
                groups=_clock_group_nets(scan_ctx),
            )
            if cross_domain_ids:
                generic_rows: list[dict[str, Any]] = list(
                    core.list_site_keys(
                        str(scan_ctx.generic_json), generic_cell_map, unsupported, bb
                    )
                )
                exclusions = tag_cross_domain_exclusions(
                    generic_rows, cross_domain_ids, exclusions
                )
                n_xd = sum(1 for v in exclusions.values() if v == "cross_domain")
                log.info(
                    "cross-domain: tagged %d fault sites excluded_cross_domain",
                    n_xd,
                )
    # An IEEE 1500 WSP's own logic: its program and holds keep it still through
    # the test, which leaves it to the WSP's own test (excluded_wsp) -- before
    # JTAG's tags, which its programmed flops' faults would otherwise get.
    wsp_keys: frozenset[str] = frozenset()
    manifest_wrapper = scan_ctx.manifest.get("wrapper")
    if isinstance(manifest_wrapper, dict) and manifest_wrapper.get("control") == "wsp":
        _, wsp_module = _top_module(
            json.loads(scan_ctx.generic_json.read_text(encoding="utf-8")),
            str(scan_ctx.manifest.get("top", cfg.top)),
        )
        wsp_keys = wsp_sites(
            [
                dict(row)
                for row in core.list_site_keys(
                    str(scan_ctx.generic_json), generic_cell_map, unsupported, bb
                )
            ],
            wsp_module,
            json.loads(Path(generic_cell_map).read_text(encoding="utf-8")),
            manifest_wrapper,
        )
        log.info(
            "wsp: %d fault sites left to the IEEE 1500 WSP's own test (excluded_wsp)",
            len(wsp_keys),
        )
    # Non-scan cells: their own faults, and what only they see, are left to
    # JTAG (ff.py jtag) -- tagged before any SAT, which would otherwise call
    # them redundant -- and so are the stuck-ats that could release a flop the
    # view ties in reset. A settled flop's own faults are reset faults.
    jtag_keys: set[str] = set()
    reset_keys: set[str] = set()
    pin_keys: set[str] = set()
    if scan_ctx.nonscan is not None:
        top_name = str(scan_ctx.manifest.get("top", cfg.top))
        _, generic_module = _top_module(
            json.loads(scan_ctx.generic_json.read_text(encoding="utf-8")), top_name
        )
        site_rows = list(
            core.list_site_keys(
                str(scan_ctx.generic_json), generic_cell_map, unsupported, bb
            )
        )
        jtag_keys = (
            jtag_sites(
                site_rows,
                generic_module,
                json.loads(Path(generic_cell_map).read_text(encoding="utf-8")),
                scan_ctx.nonscan,
                tdo=cfg.jtag.tdo,
                blackbox_instances=bb,
                tap_inputs=(
                    cfg.jtag.tck,
                    cfg.jtag.tms,
                    cfg.jtag.tdi,
                    cfg.jtag.trst_n,
                ),
            )
            - wsp_keys
        )
        if isinstance(manifest_wrapper, dict) and manifest_wrapper.get("access"):
            # A control a SoC's TAP drives, where it enters a boundary cell, is
            # the cell's.
            jtag_keys -= tap_boundary_sites(
                site_rows,
                generic_module,
                json.loads(Path(generic_cell_map).read_text(encoding="utf-8")),
                manifest_wrapper,
            )
        reset_keys = settled_sites(site_rows, scan_ctx.nonscan)
        pin_keys = _boundary_pin_sites(
            cfg, site_rows, generic_module, Path(generic_cell_map)
        )
        log.info(
            "non-scan: %d fault sites left to JTAG (excluded_jtag), %d of settled "
            "flops (excluded_reset); %d-pulse preamble",
            len(jtag_keys),
            len(reset_keys),
            scan_ctx.nonscan.preamble,
        )
    # A wrapped block in a wrapper test mode: the other mode's faults are left to
    # it (faultflow.wrap.sides); and with stuck-ats, what could let the unknown
    # environment past the held mode pins has no test here (x_mask).
    decoupled_faults: frozenset[tuple[str, str]] = frozenset()
    if scan_ctx.wrapper is not None and scan_ctx.wrapper_scope is not None:
        _, graded_module = _top_module(
            json.loads(scan_ctx.generic_json.read_text(encoding="utf-8")),
            str(scan_ctx.manifest.get("top", cfg.top)),
        )
        decoupled_faults = decoupled(
            [
                dict(row)
                for row in core.list_site_keys(
                    str(scan_ctx.generic_json), generic_cell_map, unsupported, bb
                )
            ],
            scan_ctx.wrapper,
            scan_ctx.wrapper_scope,
            module=graded_module,
        )
        if isinstance(manifest_wrapper, dict) and manifest_wrapper.get("access"):
            # A SoC's TAP is no wrapper mode's: what JTAG owns stays JTAG's.
            decoupled_faults = frozenset(
                fault for fault in decoupled_faults if fault[0] not in jtag_keys
            )
    if (
        wsp_keys
        and isinstance(manifest_wrapper, dict)
        and isinstance(manifest_wrapper.get("access"), dict)
    ):
        # The WSPs behind a SoC's TAP: the TAP's program tests their logic.
        jtag_keys |= wsp_keys
        wsp_keys = frozenset()
    # Clock paths and settled flops have no test at all, so no other fault may
    # collapse into theirs and go ungraded with them: the collapser must know them.
    # A fault left to another test (JTAG, a WSP, the other wrapper mode) can stand
    # for those collapsed into it, which that test grades through it.
    core.ensure_faults_enumerated(
        str(scan_ctx.generic_json),
        generic_cell_map,
        effective_db_path,
        campaign_id,
        cfg.fault_model.include_clock_faults,
        cfg.fault_model.include_reset_faults,
        cfg.fault_model.collapsing,
        unsupported,
        bb,
        clock_sites={key for key, kind in exclusions.items() if kind == "clock"},
        reset_sites=reset_keys,
    )
    release = frozenset() if transition else scan_ctx.x_mask.release_faults
    with connect(effective_db_path) as conn:
        init_schema(conn)
        apply_scan_execution_map(
            conn,
            campaign_id,
            execution_map,
            exclusions,
            jtag_sites=jtag_keys,
            jtag_faults=(
                scan_ctx.nonscan.release_faults
                if scan_ctx.nonscan is not None
                else frozenset()
            ),
            reset_sites=reset_keys,
            decoupled_faults=decoupled_faults,
            wsp_sites=wsp_keys,
            observed_pin_sites=pin_keys,
        )
        released = mark_blackbox_unresolved(conn, campaign_id, release)
    if scan_ctx.wrapper_scope is not None:
        log.info(
            "wrapper: the faults %s owns left to it (excluded_wbr_decoupled); %d "
            "that would let the environment in (blackbox_unresolved)",
            "EXTEST" if scan_ctx.wrapper_scope == "intest" else "INTEST",
            released,
        )
    core.invalidate_stale_redundant(effective_db_path, campaign_id, redundancy_model)
    # With blackboxes opaque and non-scan cells tied in the view, UNSAT alone
    # can't tell a redundant fault from one only lifting the holds, or a
    # blackbox, could test: the UNSAT branch re-solves on these twins, in this
    # order, which can.
    twin_args = (
        core,
        scan_ctx,
        reduced_json_path,
        generic_cell_map,
        reduced_cell_map,
        unsupported,
        bb,
        execution_map,
    )
    twins = [
        (label, twin)
        for label, twin in (
            ("hold", _build_hold_twin(*twin_args)),
            ("blackbox", _build_blackbox_twin(*twin_args)),
        )
        if twin is not None
    ]
    held_inputs = _held_inputs(scan_ctx, input_order)
    # The solves hold the resets inactive: UNSAT, a fault may still have a test with
    # one active. The view with its resets free tells, as the twins do.
    reset_free = _Twin(reduced_json_path, execution_map) if held_inputs else None
    unresolved = {"hold": 0, "blackbox": 0, "unknown": 0, "compression": 0}

    generic_site_index = build_site_key_index(
        core, scan_ctx.generic_json, generic_cell_map, unsupported, bb
    )

    with connect(effective_db_path) as conn:
        init_schema(conn)
        _pre = summary(conn, campaign_id=campaign_id, possible_credit=possible_credit)
        _initial_active = _active_fault_rows(conn, campaign_id)
        # Blocked patterns are read once per run (a resumed campaign's, for the
        # faults still undetected), then kept up to date from the candidates'
        # commits: the table grows with every round and isn't re-read.
        db_blocked = load_blocked_patterns(conn, campaign_id, undetected_only=True)
    log.info(
        "atpg   %d active faults  %d denominator  target=%.1f%%  max_rounds=%d",
        len(_initial_active),
        _pre.get("denominator", 0),
        effective_target,
        effective_max_rounds,
    )

    stats = AtpgStats()
    vectors: list[dict[str, bool]] = []
    seen_patterns: set[str] = set()
    rejected_patterns: dict[int, set[str]] = {}
    # Blocks committed since db_blocked was last brought up to date.
    new_blocks: list[tuple[int, str]] = []
    candidate_counter = 0
    # X engine: faults SAT found no definite test for (a POSSIBLE result), or
    # possibly detected faults SAT proved nothing more of. Neither SAT nor
    # grading targets them again this run.
    x_bounded: set[int] = set()

    atpg_seconds = 0.0
    fault_sim_seconds = 0.0
    prev_coverage = 0.0

    with connect(effective_db_path) as conn:
        init_schema(conn)
        conn.execute(
            """
            INSERT INTO runs(campaign_id, status, vector_source, vector_count)
            VALUES (?, 'running', ?, 0)
            """,
            (campaign_id, vector_source),
        )
        conn.commit()
        run_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])

    # Escalating SAT tiers (see sat_tiers): each fault starts at the smallest tier
    # and only moves up a tier once it has aborted. prior_timeout_count persists
    # across rounds so a fault that keeps aborting is given progressively more
    # budget.
    tiers = sat_tiers(cfg.atpg)
    ceiling = CeilingWatch(cfg.atpg)
    prior_timeout_count: dict[int, int] = {}
    if len(tiers) > effective_max_rounds:
        log.warning(
            "atpg   %s has %d tiers but only %d rounds are "
            "allowed; the longest tiers will never be reached",
            schedule_key(cfg.atpg),
            len(tiers),
            effective_max_rounds,
        )

    # Cone-size fault ordering (atpg.order_by_cone_size): the structural cone size
    # is computed per-round for only the current active set (lazy — faults detected
    # by earlier rounds never pay the BFS cost). Skipped for transition faults,
    # whose two-frame cone is not captured by the single-frame size.
    order_faults = cfg.atpg.order_by_cone_size and not transition
    if cfg.atpg.order_by_cone_size and transition:
        log.info(
            "atpg   cone-size ordering not applied to transition faults; "
            "using enumeration order"
        )

    # Parallel SAT solving: warm the process-local graph cache before forking so
    # child processes inherit the compiled graph via copy-on-write (read-only pages
    # are shared without re-loading). Workers==1 means serial; fork unavailable on
    # Windows/spawn but we run in WSL where fork is always present.
    _parallel = cfg.atpg.workers > 1
    _executor: ProcessPoolExecutor | None = None
    if _parallel:
        log.info(
            "atpg   warming graph cache before forking %d worker processes",
            cfg.atpg.workers,
        )
        core.compute_fault_cone_sizes(
            reduced_json_path, reduced_cell_map, [], [], unsupported
        )
        try:
            # Each worker gets the held inputs and the decompressor's seed rows
            # once, inherited through the fork, not pickled into every task.
            _executor = tracked(
                ProcessPoolExecutor(
                    max_workers=cfg.atpg.workers,
                    mp_context=get_context("fork"),
                    initializer=install_constraints,
                    initargs=(
                        {
                            **_hold_kwargs(held_inputs),
                            **_seed_kwargs(scan_ctx, los=los),
                        },
                    ),
                )
            )
        except Exception as _fork_exc:
            log.warning(
                "atpg   fork-based worker pool unavailable (%s); serial fallback",
                _fork_exc,
            )
            _parallel = False

    # Determine the solve kind once — same for every fault in this campaign.
    if los:
        _solve_kind = "los_transition"
    elif transition:
        _solve_kind = "broadside_transition"
    else:
        _solve_kind = "scan_stuck_at"

    # OT structural reconvergence preflight (cfg.atpg.preflight, stuck-at only):
    # reconvergent-site faults are sorted last and their SAT tier is bumped by 1
    # so the smallest tier is skipped -- these faults are likely hard and waste
    # the smallest budget. Ordering only: a reconvergent stem is no
    # redundancy proof (its faults, and each branch's, can be testable), so every
    # verdict still comes from SAT. Falls back silently if opentest is not on
    # PATH or the preflight subprocess fails.
    _preflight: PreflightData | None = None
    _reconv_ids: frozenset[int] = frozenset()
    if cfg.atpg.preflight and not transition:
        _opentest_bin = shutil.which("opentest") or shutil.which("opentest-cli")
        if _opentest_bin:
            _lib = str(cfg.cell_lib).lower()
            _tech = cfg.atpg.preflight_tech or (
                "osu035" if ("osu035" in _lib or "osu" in _lib) else "sky130"
            )
            _preflight = run_preflight(
                Path(reduced_json_path),
                Path(reduced_json_path).parent / "preflight",
                _opentest_bin,
                _tech,
            )
            if _preflight:
                _reconv_ids = _preflight.fanout_yosys_ids
                log.info("atpg   preflight: %d reconvergent stems", len(_reconv_ids))

    _easy_reserve = cfg.atpg.easy_fault_reserve
    if _parallel and _easy_reserve > 0 and cfg.atpg.workers >= 4:
        log.info(
            "atpg   easy/hard split: %d easy slots + %d hard slots per wave "
            "(workers=%d, easy_fault_reserve=%d)",
            _easy_reserve,
            cfg.atpg.workers - _easy_reserve,
            cfg.atpg.workers,
            _easy_reserve,
        )

    def solve(
        fault_id: int, blocked: list[str], tier: SatTier, *, seeded: bool
    ) -> dict[str, Any]:
        """One scan SAT solve on the view at `tier`, its resets held inactive;
        `seeded`: through the decompressor (no constraint without compression)."""
        constraints = _hold_kwargs(held_inputs)
        if seeded:
            constraints.update(_seed_kwargs(scan_ctx, los=los))
        if los:
            return dict(
                core.solve_scan_los_transition_fault_atpg(
                    reduced_json_path,
                    reduced_cell_map,
                    effective_db_path,
                    fault_id,
                    los_couple_ports,
                    los_head_ports,
                    blocked,
                    tier.conflicts,
                    tier.seconds,
                    unsupported,
                    cone_restrict=cfg.atpg.cone_restrict,
                    select_nets=los_selects,
                    **constraints,
                )
            )
        if transition:
            return dict(
                core.solve_scan_transition_fault_atpg(
                    reduced_json_path,
                    reduced_cell_map,
                    effective_db_path,
                    fault_id,
                    blocked,
                    tier.conflicts,
                    tier.seconds,
                    unsupported,
                    cone_restrict=cfg.atpg.cone_restrict,
                    **constraints,
                )
            )
        return dict(
            core.solve_fault_atpg(
                reduced_json_path,
                reduced_cell_map,
                effective_db_path,
                fault_id,
                blocked,
                tier.conflicts,
                tier.seconds,
                unsupported,
                **constraints,
            )
        )

    head_chain_by_port = {port: chain for chain, port in los_head_by_chain.items()}

    def untestable_by(
        row: _FaultRow, tier: SatTier, *, proven: bool, blocked: Sequence[str] = ()
    ) -> str | None:
        """What only keeps a fault the view can't test from a test: "hold" if
        there is one with a reset active or on the hold twin, "blackbox" if only
        the blackbox-transparent twin has one, "unknown" (the X engine) if some
        value of an unknown no twin frees would show it, or None. `proven`: SAT
        proved the view has no test (UNSAT), so None means redundant; else (a
        POSSIBLE solve whose candidate earned no credit) a test exists for some
        value of the unknowns. `blocked`: the patterns the UNSAT solve could not
        return. With some it isn't a proof the twins can classify; the resets
        alone are freed then, those patterns still blocked."""
        unknown_blocks = not proven
        tried = [] if blocked else list(twins)
        if reset_free is not None:
            tried.insert(0, ("hold", reset_free))
        for label, twin in tried:
            verdict = _twin_result(
                core,
                twin,
                db_path=effective_db_path,
                fault_id=row.fault_id,
                site_key=row.fault_site_key,
                cell_map=reduced_cell_map,
                conflict_limit=tier.conflicts,
                timeout=tier.seconds,
                unsupported=unsupported,
                cone_restrict=cfg.atpg.cone_restrict,
                transition=transition,
                los=los,
                los_couple_ports=los_couple_ports,
                los_head_ports=los_head_ports,
                los_selects=los_selects,
                blocked=blocked,
            )
            if verdict == "POSSIBLE":
                # The X engine: what this twin frees doesn't settle it; an
                # unknown value it keeps blocks it.
                unknown_blocks = True
                continue
            if verdict != "UNSAT":
                return label
        # An unknown no twin frees -- a latch's or loop's state, a floating bus,
        # an x bit -- not a blackbox: the blackbox twin makes those transparent.
        return "unknown" if unknown_blocks else None

    def settle_possible(
        row: _FaultRow, tier: SatTier, outcomes: dict[int, str]
    ) -> None:
        """After a POSSIBLE solve (the X engine): a target its candidate left
        undetected -- graded where the good machine is unknown too -- is, like an
        UNSAT fault, classified by what the twins free; never redundant. One only
        an unknown blocks gets the SAT outcome "possible" in `outcomes`, which
        the report reads (unknown_unresolved)."""
        if _fault_status(effective_db_path, row.fault_id) != "undetected":
            return
        label = untestable_by(row, tier, proven=False) or "unknown"
        if label == "hold":
            core.mark_fault_hold_unresolved(effective_db_path, row.fault_id)
        elif label == "blackbox":
            core.mark_fault_blackbox_unresolved(effective_db_path, row.fault_id)
        else:
            outcomes[row.fault_id] = "possible"
        unresolved[label] += 1

    def random_key(vector: dict[str, bool], heads: dict[int, bool]) -> str:
        """A random candidate's dedup/blocking key: V1, launching on shift
        followed by its launch-shift scan-in bits in head-port order (V1 ‖
        head-bits, length-compatible with LOS blocked keys)."""
        key = pattern_key(vector, input_order)
        if los:
            key += "".join(
                "1" if heads.get(head_chain_by_port[port], False) else "0"
                for port in los_head_ports
            )
        return key

    # Parallel SAT solves a round in WAVES of still-active faults, never the
    # whole round at once: the processing loop walks the sorted active faults,
    # and on reaching one no wave has solved it solves the next `wave_size`
    # faults still active, in that order. Every result of a wave is processed
    # (its candidates graded, the faults they detect dropped) before the next
    # wave goes out, so a fault an earlier vector detected never reaches the
    # solver, and only one wave's results -- each SAT result with its whole
    # vector -- are held at a time. Pre-solving the whole round held ~76,000
    # transition results on picorv32a LOC (~22 GB, killed).
    wave_size = max(cfg.atpg.workers, 1) * SAT_WAVE_FACTOR

    def solve_wave(
        executor: ProcessPoolExecutor,
        rows: list[_FaultRow],
        heartbeat: SolveHeartbeat,
        solved_before: int,
    ) -> dict[int, tuple[str, dict]]:
        """One wave in the worker pool: (result, solved) by fault id. Easy/hard
        interleaving reorders only the submission; results are keyed."""
        dispatch_rows = (
            interleave_easy_hard(rows, cfg.atpg.workers, _easy_reserve)
            if _easy_reserve > 0 and cfg.atpg.workers >= 4
            else rows
        )
        wave_args: list[Any] = [
            (
                _solve_kind,
                reduced_json_path,
                reduced_cell_map,
                effective_db_path,
                row.fault_id,
                sorted(
                    db_blocked.get(row.fault_id, set())
                    | rejected_patterns.get(row.fault_id, set())
                ),
                tier_for(tiers, prior_timeout_count, row.fault_id).conflicts,
                tier_for(tiers, prior_timeout_count, row.fault_id).seconds,
                unsupported,
                cfg.atpg.cone_restrict,
                list(los_couple_ports) if los else [],
                list(los_head_ports) if los else [],
                [],  # bb_instances: the reduced view models blackboxes opaque
                cfg.atpg.incremental_sat,  # scan_stuck_at ignores it for now
                dict(los_selects),
            )
            for row in dispatch_rows
        ]
        results: dict[int, tuple[str, dict]] = {}
        try:
            for fid, res, slv in executor.map(solve_fault_worker, wave_args):
                results[int(fid)] = (res, dict(slv))
                heartbeat.tick(solved_before + len(results))
        except BrokenProcessPool as exc:
            # A worker process DIED (typically OOM-killed). The pool is
            # permanently broken: swallowing this used to turn every remaining
            # fault of every remaining round into a silent UNKNOWN and
            # "complete" with garbage coverage. Fail loudly with the remedy;
            # DB state written so far is preserved.
            executor.shutdown(wait=False, cancel_futures=True)
            raise RunnerError(
                "parallel SAT worker process died mid-wave (likely "
                "out-of-memory). Progress so far is saved; re-run with "
                "fewer workers (atpg.workers) and/or "
                "atpg.incremental_sat=false to cut per-worker memory."
            ) from exc
        except Exception as exc:
            log.warning(
                "atpg   parallel wave error (%s); "
                "faults absent from results will be treated as UNKNOWN",
                exc,
            )
        return results

    terminal = "MAX_ROUNDS"
    # Every candidate of the run is graded on this one connection: init_schema
    # once, and connect()'s page cache stays warm from one candidate to the
    # next. `with candidate_conn` commits on exit, as a candidate's own
    # connection's `with` did.
    candidate_conn = connect(effective_db_path)
    init_schema(candidate_conn)
    # Random fill runs ONCE (round 1): up to random_vectors patterns, or until
    # fault coverage crosses random_stop_coverage -- then SAT mode for the rest.
    switched_to_sat = False
    launch_first: LaunchFirst | None = None
    if launches is not None:
        launch_first = LaunchFirst(
            core=core,
            scan_ctx=scan_ctx,
            reduced_json_path=reduced_json_path,
            reduced_cell_map=reduced_cell_map,
            generic_cell_map=generic_cell_map,
            input_order=input_order,
            generic_site_index=generic_site_index,
            unsupported=unsupported,
            campaign_id=campaign_id,
            run_id=run_id,
        )
        sim_started = time.perf_counter()
        given = launch_first.accept_given(
            candidate_conn,
            launches,
            _initial_active,
            GradeHeartbeat(
                log,
                0,
                len(launches),
                lambda: _live_detected(effective_db_path, campaign_id),
            ).tick,
        )
        fault_sim_seconds += time.perf_counter() - sim_started
        vectors += [_applied_vector(scan_ctx, v, input_order) for v, _ in given]
        accepted_patterns += [pattern for _, pattern in given]
        candidate_counter = len(launches)
        stats.generated_vectors += len(launches)
        stats.accepted_vectors += len(given)
        stats.rejected_candidates += len(launches) - len(given)
        switched_to_sat = True
    for round_idx in range(1, effective_max_rounds + 1):
        stats.rounds = round_idx
        round_tracker = _RoundTracker()
        with connect(effective_db_path) as conn:
            init_schema(conn)
            prev_detected, prev_redundant = _fault_counts(conn, campaign_id)
            prev_possible = _possible_count(conn, campaign_id)
            active_rows = [
                row
                for row in _active_fault_rows(conn, campaign_id)
                if row.fault_id not in x_bounded
            ]

        active_ids = [row.fault_id for row in active_rows]
        if not active_ids:
            terminal = "COMPLETE"
            break

        # Each random candidate is (V1, LOS launch-shift scan-in bits by chain,
        # the free bits they came from). Compressed, all come from random
        # decompressor channel words; otherwise the head bits are 0.
        random_batch: list[_Candidate] = []
        if not switched_to_sat:
            random_started = time.perf_counter()
            random_batch = (
                _seeded_random_vectors(
                    core, input_order, scan_ctx, cfg.atpg.random_vectors, los=los
                )
                if scan_ctx.decompressor is not None
                else [
                    (vector, {}, None)
                    for vector in core.atpg_random_vectors(
                        input_order, cfg.atpg.random_vectors, ATPGRANDOM_SEED
                    )
                ]
            )
            atpg_seconds += time.perf_counter() - random_started
        new_random: list[_Candidate] = []
        for vector, heads, seed in random_batch:
            key = random_key(vector, heads)
            if key in seen_patterns:
                continue
            seen_patterns.add(key)
            new_random.append((vector, heads, seed))
        heartbeat = GradeHeartbeat(
            log,
            round_idx,
            len(new_random),
            lambda: _live_detected(effective_db_path, campaign_id),
        )
        random_denom = _coverage_denominator(effective_db_path, campaign_id)
        graded_random = 0
        for offset, (vector, heads, seed) in enumerate(new_random):
            stats.generated_vectors += 1
            candidate_counter += 1
            vector_index = len(vectors) + 1
            sim_started = time.perf_counter()
            with candidate_conn as conn:
                accepted, protocol_no_progress, accepted_pattern = (
                    _process_scan_candidate(
                        core,
                        conn,
                        scan_ctx=scan_ctx,
                        reduced_json_path=reduced_json_path,
                        reduced_cell_map=reduced_cell_map,
                        generic_cell_map=generic_cell_map,
                        db_path=effective_db_path,
                        campaign_id=campaign_id,
                        run_id=run_id,
                        candidate_id=candidate_counter,
                        vector_index=vector_index,
                        vector=vector,
                        input_order=input_order,
                        source="random",
                        sat_target_fault_id=None,
                        active_rows=active_rows,
                        generic_site_index=generic_site_index,
                        unsupported=unsupported,
                        transition=transition,
                        launch_mode=launch_mode,
                        los_head_scan_in=heads if los else None,
                        candidate_key=random_key(vector, heads) if los else None,
                        seed=seed,
                        new_blocks=new_blocks,
                    )
                )
            fault_sim_seconds += time.perf_counter() - sim_started
            if accepted:
                vectors.append(_applied_vector(scan_ctx, vector, input_order))
                stats.accepted_vectors += 1
                if accepted_pattern is not None:
                    accepted_patterns.append(accepted_pattern)
            else:
                stats.rejected_candidates += 1
                if protocol_no_progress:
                    round_tracker.sat_outcomes.append("protocol_no_progress")
                    stats.protocol_no_progress_rounds += 1
            graded_random = offset + 1
            heartbeat.tick(offset + 1)
            if _random_stop_reached(
                effective_db_path,
                campaign_id,
                random_denom,
                cfg.atpg.random_stop_coverage,
            ):
                log.info(
                    "atpg   random-fill reached %.1f%% coverage after %d/%d "
                    "vectors; switching to SAT",
                    cfg.atpg.random_stop_coverage,
                    offset + 1,
                    len(new_random),
                )
                break
        if not switched_to_sat:
            # Release the patterns of any random vectors we did not grade so SAT
            # can generate them for the remaining faults; then stay in SAT mode.
            for _v, _h, _ in new_random[graded_random:]:
                seen_patterns.discard(random_key(_v, _h))
            switched_to_sat = True
            if cfg.atpg.random_only:
                # Deliberately incomplete "pure random" terminal mode for
                # methodology comparisons -- never dispatch SAT for whatever
                # random sampling left undetected.
                terminal = "RANDOM_ONLY"
                break

        with connect(effective_db_path) as conn:
            init_schema(conn)
            active_rows = [
                row
                for row in _active_fault_rows(conn, campaign_id)
                if row.fault_id not in x_bounded
            ]
            rejection_reasons = (
                load_rejection_reasons(conn, campaign_id)
                if scan_ctx.compaction_map is not None
                else {}
            )
        # The blocks committed since the last SAT phase reach the solver from
        # this one on, where re-reading the table brought them in before.
        for blocked_id, pattern in new_blocks:
            db_blocked.setdefault(blocked_id, set()).add(pattern)
        new_blocks.clear()

        # Phase A: seed a tier-skip for reconvergent-site faults so they start at
        # the second SAT tier (skipping the smallest attempt). This is done
        # once per round, before the sort and before parallel dispatch, so both
        # paths pick up the updated prior_timeout_count.
        if _reconv_ids:
            for _row in active_rows:
                if _row.net_id in _reconv_ids:
                    prior_timeout_count[_row.fault_id] = max(
                        1, prior_timeout_count.get(_row.fault_id, 0)
                    )

        # Sort: (1) reconvergent-site faults last (no cone BFS on the full set),
        # (2) smallest cone first within each group — computed lazily for the
        # current round's active set only (faults detected in prior rounds skip it).
        if (order_faults or _reconv_ids) and active_rows:
            _round_cone_sizes: dict[int, int] = (
                _cone_size_map(
                    core,
                    reduced_json_path,
                    reduced_cell_map,
                    active_rows,
                    unsupported,
                )
                if order_faults
                else {}
            )
            active_rows = sorted(
                active_rows,
                key=lambda r: (
                    r.net_id in _reconv_ids,
                    _round_cone_sizes.get(r.fault_id, 1 << 30) if order_faults else 0,
                ),
            )

        current_active_ids = {row.fault_id for row in active_rows}

        # Parallel: the current wave's results by fault id (see solve_wave).
        # workers==1 leaves it empty and the serial solve path below runs
        # unchanged (A/B control).
        _parallel_results: dict[int, tuple[str, dict]] = {}
        _wave_pos = 0  # next index into active_rows no wave has taken yet
        # Heartbeat for the silent scan SAT-solve phase (parallel wave + serial
        # fallback) so a long round visibly progresses instead of looking hung.
        _solve_hb = SolveHeartbeat(
            log,
            round_idx,
            len(active_rows),
            lambda: _live_detected(effective_db_path, campaign_id),
        )
        _solved_count = 0
        # Per-fault SAT outcome (timeout/unknown) for this round's reason report.
        _sat_outcomes: dict[int, str] = {}

        for row in active_rows:
            fault_id = row.fault_id
            if fault_id not in current_active_ids:
                # Detected by an earlier candidate of the round: what its wave
                # solved for it is dropped unread.
                _parallel_results.pop(fault_id, None)
                continue
            if (
                _parallel
                and _executor is not None
                and fault_id not in _parallel_results
            ):
                # The next wave: the faults still active from here on, in
                # the sorted order. Each earlier wave's results have all been
                # read or dropped by now (the loop visits active_rows in order).
                _wave_rows: list[_FaultRow] = []
                while _wave_pos < len(active_rows) and len(_wave_rows) < wave_size:
                    _next_row = active_rows[_wave_pos]
                    _wave_pos += 1
                    if _next_row.fault_id in current_active_ids:
                        _wave_rows.append(_next_row)
                if _wave_rows:
                    _wave_started = time.perf_counter()
                    _wave_results = solve_wave(
                        _executor, _wave_rows, _solve_hb, _solved_count
                    )
                    atpg_seconds += time.perf_counter() - _wave_started
                    _solved_count += len(_wave_results)
                    _parallel_results.update(_wave_results)
                    # Each entry is released once read: no second reference.
                    del _wave_results
            blocked = sorted(
                db_blocked.get(fault_id, set()) | rejected_patterns.get(fault_id, set())
            )
            tier = tier_for(tiers, prior_timeout_count, fault_id)
            if _parallel_results:
                # Parallel path: result already computed by a worker process.
                # pop, not get: a fault is read once, and a SAT result holds
                # its whole vector (launch and capture for a transition).
                _pre_res, _pre_slv = _parallel_results.pop(
                    fault_id, ("UNKNOWN", {"result": "UNKNOWN"})
                )
                solved = dict(_pre_slv)
                result = _pre_res
                ceiling.note(result, float(solved.get("solve_seconds", 0.0)))
            else:
                solve_started = time.perf_counter()
                solved = solve(fault_id, blocked, tier, seeded=True)
                solve_seconds = time.perf_counter() - solve_started
                atpg_seconds += solve_seconds
                result = str(solved["result"])
                ceiling.note(result, solve_seconds)
                _solved_count += 1
                _solve_hb.tick(_solved_count)
            if result in ("SAT", "POSSIBLE"):
                # POSSIBLE (the X engine): no vector detects the fault definitely;
                # this one shows it for some value of the unknowns. Its candidate
                # is graded for that, and the fault not targeted again this run.
                sat_possible = result == "POSSIBLE"
                if sat_possible:
                    stats.possible += 1
                    x_bounded.add(fault_id)
                else:
                    stats.sat += 1
                # Transition SAT returns launch/capture; the launch (V1) is the
                # candidate, and V2 is re-derived inside the candidate processor.
                candidate = dict(solved["launch"] if transition else solved["vector"])
                stats.generated_vectors += 1
                # LOS: capture (V2) carries the SAT-chosen free head scan-in bits;
                # the dedup/blocking key is V1 ‖ head-bits (in head_ports order).
                los_head_scan_in_sat: dict[int, bool] | None = None
                if los:
                    capture = dict(solved["capture"])
                    los_head_scan_in_sat = {
                        ch: bool(capture.get(port, False))
                        for ch, port in los_head_by_chain.items()
                    }
                    key = pattern_key(candidate, input_order) + "".join(
                        "1" if bool(capture.get(port, False)) else "0"
                        for port in los_head_ports
                    )
                else:
                    key = pattern_key(candidate, input_order)
                if key in seen_patterns:
                    rejected_patterns.setdefault(fault_id, set()).add(key)
                    round_tracker.sat_outcomes.append(
                        "POSSIBLE" if sat_possible else "protocol_no_progress"
                    )
                    stats.protocol_no_progress_rounds += 1
                    if sat_possible:
                        # Graded already, with the pattern that made it.
                        settle_possible(row, tier, _sat_outcomes)
                    continue
                candidate_counter += 1
                vector_index = len(vectors) + 1
                sim_started = time.perf_counter()
                candidate_detections: list[int] = []
                launched = (
                    launch_first.accept(
                        candidate_conn,
                        candidate,
                        [r for r in active_rows if r.fault_id in current_active_ids],
                        candidate_id=candidate_counter,
                        vector_index=vector_index,
                        target=fault_id,
                    )
                    if launch_first is not None
                    else None
                )
                if launched is not None:
                    accepted, protocol_no_progress = True, False
                    accepted_pattern, found_ids = launched
                    candidate_detections.extend(found_ids)
                else:
                    with candidate_conn as conn:
                        accepted, protocol_no_progress, accepted_pattern = (
                            _process_scan_candidate(
                                core,
                                conn,
                                scan_ctx=scan_ctx,
                                reduced_json_path=reduced_json_path,
                                reduced_cell_map=reduced_cell_map,
                                generic_cell_map=generic_cell_map,
                                db_path=effective_db_path,
                                campaign_id=campaign_id,
                                run_id=run_id,
                                candidate_id=candidate_counter,
                                vector_index=vector_index,
                                vector=candidate,
                                input_order=input_order,
                                source="sat",
                                sat_target_fault_id=fault_id,
                                active_rows=active_rows,
                                generic_site_index=generic_site_index,
                                unsupported=unsupported,
                                transition=transition,
                                launch_mode=launch_mode,
                                los_head_scan_in=los_head_scan_in_sat,
                                candidate_key=key if los else None,
                                seed=solved.get("seed") or None,
                                sat_possible=sat_possible,
                                new_blocks=new_blocks,
                                detections=candidate_detections,
                            )
                        )
                fault_sim_seconds += time.perf_counter() - sim_started
                if sat_possible:
                    settle_possible(row, tier, _sat_outcomes)
                if accepted:
                    # A load applied as launch on capture (launch_first) may still
                    # come back as another fault's single capture.
                    if launched is None:
                        seen_patterns.add(key)
                    vectors.append(_applied_vector(scan_ctx, candidate, input_order))
                    stats.accepted_vectors += 1
                    round_tracker.sat_outcomes.append(result)
                    if accepted_pattern is not None:
                        accepted_patterns.append(accepted_pattern)
                    # Only a candidate's detections change the status of a
                    # fault the loop has yet to visit (an UNSAT mark is on the
                    # fault just solved), so dropping them gives what re-reading
                    # the active faults gave, without the read.
                    current_active_ids.difference_update(candidate_detections)
                else:
                    stats.rejected_candidates += 1
                    rejected_patterns.setdefault(fault_id, set()).add(key)
                    round_tracker.sat_outcomes.append(
                        "POSSIBLE"
                        if sat_possible
                        else "protocol_no_progress" if protocol_no_progress else "SAT"
                    )
                    if protocol_no_progress:
                        stats.protocol_no_progress_rounds += 1
            elif result == "UNSAT":
                stats.unsat += 1
                q_stem = row.fault_site_key in scan_ctx.q_stem_site_keys
                if row.status == "possible":
                    # The X engine possibly detected it. For a Q-stem the view
                    # says nothing of the shift its stuck Q corrupts: it keeps
                    # the credit. Otherwise no value of the unknowns shows it in
                    # the view, so that credit came from the X engine treating
                    # correlated unknowns as independent: it is classified below
                    # as an undetected fault is.
                    x_bounded.add(fault_id)
                    if q_stem:
                        continue
                    with connect(effective_db_path) as conn:
                        conn.execute(
                            "UPDATE faults SET status = 'undetected' "
                            "WHERE id = ? AND status = 'possible'",
                            (fault_id,),
                        )
                        conn.commit()
                # Through the decompressor UNSAT proves no redundancy: solved
                # again without it, a test (or no verdict: a redundant one
                # needs a proof) makes the fault testable, only not through
                # this decompressor -- compression_unresolved (Tessent's AU.EDT).
                testable_free = False
                if scan_ctx.decompressor is not None and not q_stem:
                    solve_started = time.perf_counter()
                    testable_free = (
                        solve(fault_id, blocked, tier, seeded=False)["result"]
                        != "UNSAT"
                    )
                    atpg_seconds += time.perf_counter() - solve_started
                if q_stem:
                    core.mark_fault_protocol_unresolved(effective_db_path, fault_id)
                elif testable_free:
                    core.mark_fault_compression_unresolved(effective_db_path, fault_id)
                    unresolved["compression"] += 1
                elif _is_compaction_only_rejected(rejection_reasons.get(fault_id)):
                    core.mark_fault_compaction_unresolved(effective_db_path, fault_id)
                else:
                    untestable = untestable_by(row, tier, proven=True, blocked=blocked)
                    if untestable == "hold":
                        core.mark_fault_hold_unresolved(effective_db_path, fault_id)
                    elif untestable == "blackbox":
                        core.mark_fault_blackbox_unresolved(effective_db_path, fault_id)
                    elif untestable == "unknown":
                        # A twin shows it for some value of an unknown: not
                        # redundant, only possibly testable; not targeted
                        # again this run.
                        _sat_outcomes[fault_id] = "possible"
                        x_bounded.add(fault_id)
                    else:
                        core.mark_fault_redundant(
                            effective_db_path, fault_id, redundancy_model
                        )
                    if untestable is not None:
                        unresolved[untestable] += 1
            elif result == "TIMEOUT":
                stats.timeout += 1
                round_tracker.sat_outcomes.append("TIMEOUT")
                prior_timeout_count[fault_id] = prior_timeout_count.get(fault_id, 0) + 1
                _sat_outcomes[fault_id] = "timeout"
            else:
                stats.unknown += 1
                round_tracker.sat_outcomes.append("UNKNOWN")
                prior_timeout_count[fault_id] = prior_timeout_count.get(fault_id, 0) + 1
                _sat_outcomes[fault_id] = "unknown"

        with connect(effective_db_path) as conn:
            init_schema(conn)
            record_sat_outcomes(conn, campaign_id, _sat_outcomes, round_idx)
            conn.commit()
            data = summary(
                conn, campaign_id=campaign_id, possible_credit=possible_credit
            )
            detected, redundant = _fault_counts(conn, campaign_id)
            possible_now = _possible_count(conn, campaign_id)
            active_rows_end = _active_fault_rows(conn, campaign_id)
            active_remaining = len(active_rows_end)
            active_ids_end = [row.fault_id for row in active_rows_end]
            coverage = data["coverage_percent"]

        _cov = coverage or 0.0
        log.info(
            "atpg   round %2d/%d  sat=%d unsat=%d timeout=%d"
            "  coverage=%.2f%% (%+.2f%%)  vectors=%d",
            round_idx,
            effective_max_rounds,
            stats.sat,
            stats.unsat,
            stats.timeout,
            _cov,
            _cov - prev_coverage,
            stats.accepted_vectors,
        )
        prev_coverage = _cov

        if active_remaining == 0:
            terminal = "COMPLETE"
            break
        if coverage is not None and coverage >= effective_target:
            terminal = "THRESHOLD_MET"
            break
        if _should_stall(
            detected=detected,
            redundant=redundant,
            prev_detected=prev_detected,
            prev_redundant=prev_redundant,
            round_outcomes=round_tracker.sat_outcomes,
            possible=possible_now,
            prev_possible=prev_possible,
        ) and not _escalation_headroom(active_ids_end, prior_timeout_count, tiers):
            with connect(effective_db_path) as conn:
                init_schema(conn)
                _termination_sweep_q_stems(conn, campaign_id, scan_ctx.q_stem_site_keys)
            terminal = "STALLED"
            break

    candidate_conn.close()
    if _executor is not None:
        _executor.shutdown(wait=False)

    log.info("atpg   terminated: %s", terminal)
    ceiling.warn()
    if unresolved["hold"]:
        log.info(
            "atpg   %d faults are testable only with a held input free: [scan] hold, "
            "or a reset held inactive (hold_unresolved)",
            unresolved["hold"],
        )
    if unresolved["blackbox"]:
        log.info(
            "atpg   %d faults are testable only through a blackbox "
            "(blackbox_unresolved)",
            unresolved["blackbox"],
        )
    if unresolved["unknown"]:
        log.info(
            "atpg   %d faults are testable only for some value of an unknown no "
            "scan test sets (unknown_unresolved)",
            unresolved["unknown"],
        )
    if unresolved["compression"]:
        log.info(
            "atpg   %d faults are testable, but by no load the decompressor "
            "can make (compression_unresolved)",
            unresolved["compression"],
        )

    with connect(effective_db_path) as conn:
        init_schema(conn)
        if terminal == "MAX_ROUNDS":
            _termination_sweep_q_stems(conn, campaign_id, scan_ctx.q_stem_site_keys)
        data = summary(conn, campaign_id=campaign_id, possible_credit=possible_credit)
        if data["denominator"] == 0:
            raise RunnerError("denominator is zero after progressive ATPG")
        core.complete_run_with_atpg(
            effective_db_path,
            run_id,
            float(data["coverage_percent"] or 0.0),
            terminal,
            stats.rounds,
            stats.sat,
            stats.unsat,
            stats.timeout,
            stats.unknown,
            stats.rejected_candidates,
            stats.generated_vectors,
            stats.accepted_vectors,
        )

    stats.terminal_reason = terminal
    if scan_pattern_out is not None and accepted_patterns:
        from faultflow.scan.pattern_export import scan_pattern_to_dict

        scan_pattern_out.parent.mkdir(parents=True, exist_ok=True)
        # Compact: indented, a pattern's bits took a line each, about 12 bytes a bit.
        scan_pattern_out.write_text(
            json.dumps(
                [scan_pattern_to_dict(p) for p in accepted_patterns],
                separators=(",", ":"),
            )
            + "\n",
            encoding="utf-8",
        )
    return (
        VectorSet(vector_source, input_order, vectors),
        stats,
        run_id,
        atpg_seconds,
        fault_sim_seconds,
    )


def _grade_launch_candidate(
    core: Any,
    *,
    scan_ctx: ScanPipelineContext,
    reduced_json_path: str,
    reduced_cell_map: str,
    generic_cell_map: str,
    vector: dict[str, bool],
    input_order: list[str],
    fault_ids: list[int],
    row_by_id: dict[int, _FaultRow],
    generic_site_index: dict[str, int],
    unsupported: str,
    launch_mode: str,
    los_head_scan_in: dict[int, bool] | None,
    possible_out: set[int] | None = None,
) -> set[int]:
    """Re-grade one launch candidate (V1) against  via the two-capture
    scan-protocol sim on the generic netlist. Returns the detected subset. This is
    the same authoritative engine the forward pipeline grades with, so it is safe
    for coverage-preserving compaction (unlike a single-frame regrade). On the X
    engine the subset detected definitely; those only possibly detected go to
    `possible_out`."""
    is_los = launch_mode == "los"
    is_loc = launch_mode == "loc"
    head_bits = los_head_scan_in or {}
    if _x_engine(scan_ctx):
        return _grade_launch_candidate_x(
            core,
            scan_ctx=scan_ctx,
            reduced_json_path=reduced_json_path,
            reduced_cell_map=reduced_cell_map,
            generic_cell_map=generic_cell_map,
            vector=vector,
            input_order=input_order,
            fault_ids=fault_ids,
            row_by_id=row_by_id,
            generic_site_index=generic_site_index,
            unsupported=unsupported,
            is_loc=is_loc,
            is_los=is_los,
            head_bits=head_bits,
            possible_out=possible_out if possible_out is not None else set(),
        )
    scan_pattern, _ = _launch_scan_pattern(
        core,
        scan_ctx,
        reduced_json_path,
        reduced_cell_map,
        vector,
        input_order,
        unsupported,
        launch_mode,
        head_bits,
    )
    sim_ids: list[int] = []
    specs: list[tuple[int, int]] = []
    for fault_id in fault_ids:
        row = row_by_id.get(fault_id)
        if row is None:
            continue
        cidx = generic_site_index.get(row.fault_site_key)
        if cidx is None:
            continue
        sim_ids.append(fault_id)
        specs.append((cidx, fault_type_to_sa_code(row.fault_type)))
    if not specs:
        return set()

    kwargs = _protocol_fault_sim_kwargs(scan_ctx, scan_pattern)
    result = dict(
        core.simulate_scan_protocol_faults(
            str(scan_ctx.generic_json),
            generic_cell_map,
            faults=specs,
            unsupported_policy=unsupported,
            loc_two_capture=is_loc,
            los_two_capture=is_los,
            los_launch_scan_in=head_bits,
            sim_threads=resolve_sim_threads(scan_ctx.cfg.simulation.sim_threads),
            **kwargs,
        )
    )
    lanes = [
        dict(lane)
        for batch in result.get("batches", [])
        for lane in batch.get("lanes", [])
    ]
    passed = [
        fault_id
        for fault_id, lane in zip(sim_ids, lanes)
        if str(lane.get("outcome")) == "pass"
    ]
    # What a tester sees through the compactor, as the forward pass credited it.
    seen, _, _ = _seen_through_compactor(
        core,
        scan_ctx,
        scan_pattern,
        generic_cell_map,
        unsupported,
        list(row_by_id.values()),
        generic_site_index,
        passed,
        is_loc=is_loc,
        is_los=is_los,
        head_bits=head_bits,
    )
    return set(seen)


def _grade_launch_candidate_x(
    core: Any,
    *,
    scan_ctx: ScanPipelineContext,
    reduced_json_path: str,
    reduced_cell_map: str,
    generic_cell_map: str,
    vector: dict[str, bool],
    input_order: list[str],
    fault_ids: list[int],
    row_by_id: dict[int, _FaultRow],
    generic_site_index: dict[str, int],
    unsupported: str,
    is_loc: bool,
    is_los: bool,
    head_bits: dict[int, bool],
    possible_out: set[int],
) -> set[int]:
    """_grade_launch_candidate on the X engine: the pattern built as the forward
    pipeline builds it (a LOC capture's unknown pseudo-inputs, the capture
    frame's unknown outputs don't-care), graded by the X protocol. Returns the
    definite detections; the possible ones go to `possible_out`."""
    scan_pattern, unknown_outputs = _launch_scan_pattern(
        core,
        scan_ctx,
        reduced_json_path,
        reduced_cell_map,
        vector,
        input_order,
        unsupported,
        "los" if is_los else "loc",
        head_bits,
    )
    sim_ids: list[int] = []
    specs: list[tuple[int, int]] = []
    for fault_id in fault_ids:
        row = row_by_id.get(fault_id)
        cidx = generic_site_index.get(row.fault_site_key) if row else None
        if row is None or cidx is None:
            continue
        sim_ids.append(fault_id)
        specs.append((cidx, fault_type_to_sa_code(row.fault_type)))
    if not specs:
        return set()
    lanes = _protocol_faults_x(
        core,
        scan_ctx,
        scan_pattern,
        generic_cell_map,
        unsupported,
        specs,
        unknown_outputs,
        launch=_launch_kwargs(is_loc, is_los, head_bits),
    )
    passed = [
        fault_id
        for fault_id, lane in zip(sim_ids, lanes)
        if str(lane["outcome"]) == "definite"
    ]
    possible = {
        fault_id
        for fault_id, lane in zip(sim_ids, lanes)
        if str(lane["outcome"]) == "possible"
    }
    # What a tester sees through the compactor, as the forward pass credited it.
    seen, seen_possible, _ = _seen_through_compactor(
        core,
        scan_ctx,
        scan_pattern,
        generic_cell_map,
        unsupported,
        list(row_by_id.values()),
        generic_site_index,
        passed,
        possible,
        is_loc=is_loc,
        is_los=is_los,
        head_bits=head_bits,
        unknown_outputs=unknown_outputs,
    )
    possible_out.update(seen_possible)
    return set(seen)


def _launch_capture(
    core: Any,
    scan_ctx: ScanPipelineContext,
    reduced_json_path: str,
    reduced_cell_map: str,
    vector: dict[str, bool],
    input_order: list[str],
    unsupported: str,
    launch_mode: str,
    head_bits: dict[int, bool],
) -> tuple[dict[str, bool], frozenset[str]]:
    """The capture frame a launch vector (V1) leads to, as the forward pass derives
    it, and its inputs the launch leaves unknown (the X engine's LOC capture; none
    otherwise)."""
    if launch_mode == "los":
        capture = _derive_los_capture(
            vector, head_bits, scan_ctx.pseudo_port_map, len(scan_ctx.capture_sets)
        )
        return capture, frozenset()
    launched, unknown = _vector_outputs(
        core,
        scan_ctx,
        reduced_json_path,
        reduced_cell_map,
        vector,
        input_order,
        unsupported,
    )
    return (
        _derive_loc_capture(launched, vector, scan_ctx.pseudo_port_map),
        _loc_capture_unknown(unknown, scan_ctx.pseudo_port_map),
    )


def _launch_scan_pattern(
    core: Any,
    scan_ctx: ScanPipelineContext,
    reduced_json_path: str,
    reduced_cell_map: str,
    vector: dict[str, bool],
    input_order: list[str],
    unsupported: str,
    launch_mode: str,
    head_bits: dict[int, bool],
) -> tuple[ScanPattern, frozenset[str]]:
    """A launch vector's scan pattern, as the forward pass builds it: loaded with V1,
    comparing the capture frame's outputs and unloading what it captures; and the
    outputs that frame leaves unknown (the X engine's; none on the two-valued one)."""
    capture, capture_unknown = _launch_capture(
        core,
        scan_ctx,
        reduced_json_path,
        reduced_cell_map,
        vector,
        input_order,
        unsupported,
        launch_mode,
        head_bits,
    )
    unknown_outputs: frozenset[str] = frozenset()
    if _x_engine(scan_ctx):
        captured, unknown_outputs = _materialize_reduced_outputs_x(
            core,
            reduced_json_path,
            reduced_cell_map,
            capture,
            input_order,
            scan_ctx.functional_output_order,
            scan_ctx.pseudo_port_map,
            unsupported,
            capture_unknown,
            launch_vector=vector,
        )
    else:
        captured = _materialize_reduced_outputs(
            core,
            reduced_json_path,
            reduced_cell_map,
            capture,
            input_order,
            scan_ctx.functional_output_order,
            scan_ctx.pseudo_port_map,
            unsupported,
        )
    pattern = _serialize(
        scan_ctx, _launch_values(scan_ctx, vector, captured), unknown_outputs
    )
    if scan_ctx.decompressor is not None:
        pattern = _decompressed(scan_ctx, vector, pattern, head_bits)
    chains = range(len(scan_ctx.manifest.get("scan_inputs", [])))
    launch_scan_in = (
        {chain: bool(head_bits.get(chain, False)) for chain in chains}
        if launch_mode == "los"
        else {}
    )
    return (
        replace(pattern, launch=launch_mode, launch_scan_in=launch_scan_in),
        unknown_outputs,
    )


def _launch_view_detections(
    core: Any,
    scan_ctx: ScanPipelineContext,
    reduced_json_path: str,
    reduced_cell_map: str,
    vector: dict[str, bool],
    input_order: list[str],
    unsupported: str,
    launch_mode: str,
    head_bits: dict[int, bool],
    targets: list[tuple[int, int, int]],
) -> tuple[set[int], set[int]]:
    """The targets a launch vector and its capture frame detect on the reduced view:
    definitely, and only possibly (the X engine's; none on the two-valued one)."""
    capture, capture_unknown = _launch_capture(
        core,
        scan_ctx,
        reduced_json_path,
        reduced_cell_map,
        vector,
        input_order,
        unsupported,
        launch_mode,
        head_bits,
    )
    if _x_engine(scan_ctx):
        found = core.compaction_pair_detections_preloaded_x(
            reduced_json_path,
            reduced_cell_map,
            vector,
            capture,
            input_order,
            targets,
            unsupported,
            capture_unknown=sorted(capture_unknown),
        )
        definite = set(found["definite"])
        return definite, set(found["possible"]) - definite
    detected = core.simulate_transition_tentative_preloaded(
        reduced_json_path,
        reduced_cell_map,
        targets,
        vector,
        capture,
        input_order,
        unsupported,
        sim_threads=resolve_sim_threads(scan_ctx.cfg.simulation.sim_threads),
    )
    return set(detected), set()


def _merged_launches(
    core: Any,
    scan_ctx: ScanPipelineContext,
    reduced_json_path: str,
    reduced_cell_map: str,
    input_order: list[str],
    unsupported: str,
    contributions: Sequence[tuple[dict[str, bool], set[int]]],
    targets_by_id: dict[int, _FaultTarget],
    pack_orders: int,
) -> list[dict[str, bool]]:
    """Fewer launch-on-capture vectors for the same detections, as
    runner.compaction._merged_vectors merges stuck-at ones: each of
    ``contributions`` (a launch vector and the targets it is kept for) cut to the
    inputs it needs over both frames, and those that agree merged. Every merge's
    capture frame is derived anew and the pair simulated on the view; a target the
    view doesn't show is left out, for the caller's protocol grade to keep."""
    from faultflow.runner.compaction import (
        _order_cubes,
        _pack_cubes,
        _pattern,
        _triples,
    )

    def detect(launch: dict[str, bool], targets: set[int]) -> set[int]:
        definite, _ = _launch_view_detections(
            core,
            scan_ctx,
            reduced_json_path,
            reduced_cell_map,
            launch,
            input_order,
            unsupported,
            "loc",
            {},
            _triples(targets, targets_by_id),
        )
        return definite

    shown = [(launch, detect(launch, targets)) for launch, targets in contributions]
    shown = [(launch, targets) for launch, targets in shown if targets]
    needed = core.compaction_needed_inputs(
        reduced_json_path,
        reduced_cell_map,
        [_pattern(launch, input_order) for launch, _ in shown],
        input_order,
        [_triples(targets, targets_by_id) for _, targets in shown],
        unsupported,
        threads=resolve_sim_threads(scan_ctx.cfg.simulation.sim_threads),
        capture_from={
            str(entry["ppi_port"]): str(entry["ppo_port"])
            for entry in scan_ctx.pseudo_port_map.values()
            if entry.get("ppo_port") is not None
        },
    )
    cubes = [
        {
            "spec": {input_order[k]: bool(launch.get(input_order[k])) for k in inputs},
            "vector": launch,
            "newly": targets,
        }
        for (launch, targets), inputs in zip(shown, needed)
    ]
    orders = [2, 0, 1, *range(3, pack_orders)][: max(1, pack_orders)]
    packings = (_pack_cubes(detect, _order_cubes(cubes, order)) for order in orders)
    return min(packings, key=len)


def compact_run_scan_transition(
    core: Any,
    *,
    scan_ctx: ScanPipelineContext,
    reduced_json_path: str,
    reduced_cell_map: str,
    generic_cell_map: str,
    db_path: str,
    campaign_id: int,
    run_id: int,
    vectors: VectorSet,
    unsupported: str,
    launch_mode: str,
    kept_out: list[int] | None = None,
    launches_out: list[dict[str, bool]] | None = None,
    merge: bool = False,
    pack_orders: int = 1,
) -> tuple[VectorSet, int, float]:
    """Reverse-order static compaction of scan transition vectors.

    Each kept launch (V1) is re-graded against the remaining-undetected detected
    set via the two-capture scan-protocol sim, so coverage is preserved exactly;
    the reduced view says which of them it is worth running for.
    Returns (compacted_vectors, new_run_id, raw_count). ``kept_out``: filled with
    the indices of the kept vectors in the run, in order, a merged one's past the
    last of them; ``launches_out``: with the kept vectors' launch frames.
    ``merge``: launch-on-capture dynamic compaction. The kept vectors are merged
    (_merged_launches), then the same reverse pass keeps the set again from the
    merged vectors and the raw ones, all graded by the protocol: whatever merging
    lost a raw vector gives back. The smaller of the two sets is written, without
    its spare vectors (runner.compaction._drop_spares)."""
    if merge and (launch_mode != "loc" or scan_ctx.decompressor is not None):
        raise RunnerError(
            "only launch-on-capture patterns loaded without the decompressor merge"
        )
    from faultflow.runner.compaction import (
        _compaction_targets,
        _decode,
        _drop_spares,
        _insert_compacted_run,
        _pattern,
        _triples,
    )

    input_order = vectors.input_order
    with connect(db_path) as conn:
        init_schema(conn)
        rows = conn.execute(
            """
            SELECT pattern, launch_pattern
            FROM vectors
            WHERE campaign_id = ? AND run_id = ?
            ORDER BY vector_index
            """,
            (campaign_id, run_id),
        ).fetchall()
        targets_by_id, _ = _compaction_targets(conn, campaign_id, unsupported)
        detected_rows = _detected_fault_rows(conn, campaign_id)
        # The X engine keeps its possible detections too: a possibly detected
        # target is kept by either kind, a detected one by a definite one.
        x_engine = _x_engine(scan_ctx)
        possible_rows = (
            _detected_fault_rows(conn, campaign_id, status="possible")
            if x_engine
            else []
        )
    raw_count = len(rows)
    if raw_count == 0:
        return vectors, run_id, float(raw_count)

    row_by_id = {row.fault_id: row for row in [*detected_rows, *possible_rows]}
    possible_ids = {row.fault_id for row in possible_rows}
    generic_site_index = build_site_key_index(
        core,
        scan_ctx.generic_json,
        generic_cell_map,
        unsupported,
        scan_ctx.cfg.blackbox_instances,
    )
    _couples, _heads, head_by_chain = build_los_couples(scan_ctx.pseudo_port_map)

    launches: list[dict[str, bool]] = []
    captures: list[dict[str, bool]] = []
    head_bits_list: list[dict[int, bool]] = []
    for row in rows:
        launch = _decode(str(row["launch_pattern"]), input_order)
        capture = _decode(str(row["pattern"]), input_order)
        launches.append(launch)
        captures.append(capture)
        if launch_mode == "los":
            head_bits_list.append(
                {
                    ch: bool(capture.get(port, False))
                    for ch, port in head_by_chain.items()
                }
            )
        else:
            head_bits_list.append({})

    def credit(idx: int, fault_ids: Collection[int]) -> set[int]:
        """Which of these faults launch ``idx`` keeps, by the protocol."""
        possible: set[int] = set()
        detected = _grade_launch_candidate(
            core,
            scan_ctx=scan_ctx,
            reduced_json_path=reduced_json_path,
            reduced_cell_map=reduced_cell_map,
            generic_cell_map=generic_cell_map,
            vector=launches[idx],
            input_order=input_order,
            fault_ids=sorted(fault_ids),
            row_by_id=row_by_id,
            generic_site_index=generic_site_index,
            unsupported=unsupported,
            launch_mode=launch_mode,
            los_head_scan_in=head_bits_list[idx],
            possible_out=possible,
        )
        return (detected | (possible & possible_ids)) & set(fault_ids)

    def select(order: list[int]) -> tuple[list[int], dict[int, set[int]]]:
        """Of the launches in ``order``, the ones kept going through them in that
        order, as sorted indices, and what each is kept for."""
        remaining = set(row_by_id)
        kept: set[int] = set()
        kept_for: dict[int, set[int]] = {}
        for idx in order:
            if not remaining:
                break
            shown, maybe = _launch_view_detections(
                core,
                scan_ctx,
                reduced_json_path,
                reduced_cell_map,
                launches[idx],
                input_order,
                unsupported,
                launch_mode,
                head_bits_list[idx],
                _triples(remaining, targets_by_id),
            )
            worth = shown | maybe
            newly = credit(idx, worth) if worth else set()
            if newly:
                kept.add(idx)
                kept_for[idx] = newly
                remaining -= newly
        # What the protocol shows where the view doesn't (a scan flop's Q-stem can be):
        # by a kept launch if one shows it, else by the first other one that does.
        for idx in sorted(order, key=lambda i: i not in kept):
            if not remaining:
                break
            newly = credit(idx, remaining)
            if newly:
                kept.add(idx)
                remaining -= newly
        if remaining:
            log.warning(
                "compact  %d transition credits are reproduced by no launch",
                len(remaining),
            )
        return sorted(kept), kept_for

    started = time.perf_counter()
    kept_indices, kept_for = select(list(range(raw_count - 1, -1, -1)))
    if merge and len(kept_for) > 1:
        merged = _merged_launches(
            core,
            scan_ctx,
            reduced_json_path,
            reduced_cell_map,
            input_order,
            unsupported,
            [(launches[i], targets) for i, targets in kept_for.items()],
            targets_by_id,
            pack_orders,
        )
        for launch in merged:
            capture, _ = _launch_capture(
                core,
                scan_ctx,
                reduced_json_path,
                reduced_cell_map,
                launch,
                input_order,
                unsupported,
                launch_mode,
                {},
            )
            launches.append(launch)
            captures.append(capture)
            head_bits_list.append({})
        with_merged, _ = select(list(range(len(launches) - 1, -1, -1)))
        log.info(
            "compact  merging: %d -> %d scan transition pairs",
            len(kept_indices),
            len(with_merged),
        )
        if len(with_merged) < len(kept_indices):
            kept_indices = with_merged
        kept_indices, _ = _drop_spares(select, kept_indices)
    if kept_out is not None:
        kept_out[:] = kept_indices
    if launches_out is not None:
        launches_out[:] = [launches[i] for i in kept_indices]

    source = f"compacted_{vectors.source}"
    capture_patterns = [_pattern(captures[i], input_order) for i in kept_indices]
    launch_patterns = [_pattern(launches[i], input_order) for i in kept_indices]
    with connect(db_path) as conn:
        init_schema(conn)
        with conn:
            new_run_id = _insert_compacted_run(conn, run_id, source, len(kept_indices))
    if capture_patterns:
        core.append_vectors(
            db_path,
            campaign_id,
            new_run_id,
            source,
            capture_patterns,
            1,
            launch_patterns,
        )

    with connect(db_path) as conn:
        init_schema(conn)
        coverage = summary(
            conn,
            campaign_id=campaign_id,
            possible_credit=scan_ctx.cfg.fault_model.possible_credit,
        )["coverage_percent"]
    log.info(
        "compact  %d -> %d scan transition pairs  (-%d)  %.2fs  coverage=%.3f%%",
        raw_count,
        len(kept_indices),
        raw_count - len(kept_indices),
        time.perf_counter() - started,
        float(coverage or 0.0),
    )
    kept_captures = [captures[i] for i in kept_indices]
    return VectorSet(source, input_order, kept_captures), new_run_id, float(raw_count)
