from __future__ import annotations

import logging
import shutil
import sqlite3
import time
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from multiprocessing import get_context
from pathlib import Path
from typing import Any, Sequence

from faultflow.atpg import VectorSet
from faultflow.config import (
    AtpgConfig,
    FaultflowConfig,
    SatTier,
    interleave_easy_hard,
    parse_conflict_schedule,
    resolve_sim_threads,
    sat_tiers,
)
from faultflow.db import (
    CAMPAIGN_TYPE_COMB,
    CAMPAIGN_TYPE_SCAN,
    connect,
    init_schema,
    record_reconvergent_stems,
    record_sat_outcomes,
    summary,
)
from faultflow.runner.parallel_solve import solve_fault_worker
from faultflow.runner.pools import shuts_down_pools, tracked
from faultflow.runner.runner import RunnerError
from faultflow.testpoint.preflight import PreflightData, run_preflight

log = logging.getLogger(__name__)

# Heartbeat interval (seconds) for intra-round grading progress. A round can grade
# hundreds of vectors over many minutes; without this the run looks frozen and you
# can only guess from CPU/RAM whether it is still working.
GRADE_PROGRESS_INTERVAL = 15.0


def _live_detected(db_path: str, campaign_id: int) -> int:
    """Current detected-fault count for the campaign (for the live heartbeat)."""
    with connect(db_path) as conn:
        init_schema(conn)
        detected, _ = _fault_counts(conn, campaign_id)
    return detected


def _coverage_denominator(db_path: str, campaign_id: int) -> int:
    """In-scope fault count (the fault-coverage denominator): not excluded, not
    collapsed. Stable across a run, so compute it once per random phase."""
    with connect(db_path) as conn:
        init_schema(conn)
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM faults WHERE campaign_id = ? "
            "AND exclusion = 'none' AND collapsed_into IS NULL",
            (campaign_id,),
        ).fetchone()
    return int(row["n"] or 0)


def _random_stop_reached(
    db_path: str, campaign_id: int, denominator: int, threshold: float
) -> bool:
    """True once random-phase fault coverage (detected / in-scope denominator)
    has reached ``threshold`` percent -- the signal to stop grading further
    random vectors and switch to SAT. ``threshold <= 0`` disables the switch."""
    if threshold <= 0.0 or denominator <= 0:
        return False
    return 100.0 * _live_detected(db_path, campaign_id) / denominator >= threshold


class GradeHeartbeat:
    """Throttled INFO heartbeat for a round's vector-grading phase.

    Emits at most one line per `interval` seconds showing how many vectors have
    been graded and the LIVE detected-fault count with its delta since the last
    tick — so a long ATPG round visibly makes progress (or visibly stalls) rather
    than running silent until the round-end summary. On by default (INFO).
    """

    def __init__(
        self,
        logger: logging.Logger,
        round_idx: int,
        total: int,
        detected_fn: Callable[[], int],
        interval: float = GRADE_PROGRESS_INTERVAL,
    ) -> None:
        self._logger = logger
        self._round = round_idx
        self._total = total
        self._detected_fn = detected_fn
        self._interval = interval
        now = time.perf_counter()
        self._start = now
        self._last = now
        self._prev: int | None = None

    def tick(self, done: int) -> None:
        now = time.perf_counter()
        if now - self._last < self._interval:
            return
        self._last = now
        detected = self._detected_fn()
        delta = 0 if self._prev is None else detected - self._prev
        self._prev = detected
        self._logger.info(
            "atpg   round %2d  graded %d/%d vectors  detected=%d (+%d)  elapsed=%.0fs",
            self._round,
            done,
            self._total,
            detected,
            delta,
            now - self._start,
        )


class SolveHeartbeat:
    """Throttled INFO heartbeat for a round's SAT-solve phase.

    The parallel wave (``executor.map``) blocks while CaDiCaL solves up to a few
    hundred faults — silent for many minutes, indistinguishable from a hang.
    Emits at most one line per `interval` seconds with faults solved so far, the
    LIVE detected count and its delta, and a rough ETA (linear extrapolation from
    the current solve rate). Mirrors GradeHeartbeat; on by default (INFO).
    """

    def __init__(
        self,
        logger: logging.Logger,
        round_idx: int,
        total: int,
        detected_fn: Callable[[], int],
        interval: float = GRADE_PROGRESS_INTERVAL,
    ) -> None:
        self._logger = logger
        self._round = round_idx
        self._total = total
        self._detected_fn = detected_fn
        self._interval = interval
        now = time.perf_counter()
        self._start = now
        self._last = now
        self._prev: int | None = None

    def tick(self, done: int) -> None:
        now = time.perf_counter()
        if now - self._last < self._interval:
            return
        self._last = now
        detected = self._detected_fn()
        delta = 0 if self._prev is None else detected - self._prev
        self._prev = detected
        elapsed = now - self._start
        eta = (elapsed / done) * (self._total - done) if done > 0 else 0.0
        self._logger.info(
            "atpg   round %2d  solved %d/%d faults  detected=%d (+%d)  "
            "elapsed=%.0fs  ~ETA=%.0fs",
            self._round,
            done,
            self._total,
            detected,
            delta,
            elapsed,
            eta,
        )


DEFAULT_MAX_ATPG_ROUNDS = 20
ATPGRANDOM_SEED = 0x5EED5EED
# Parallel SAT is dispatched in waves of (workers * this) survivors instead of
# pre-solving every active fault up front: a pattern accepted in an earlier wave
# fault-drops later faults, so they never reach the solver (saves SAT work on
# wide circuits). Larger = better worker utilization but less drop benefit.
SAT_WAVE_FACTOR = 8


@dataclass
class AtpgStats:
    rounds: int = 0
    sat: int = 0
    unsat: int = 0
    timeout: int = 0
    unknown: int = 0
    rejected_candidates: int = 0
    generated_vectors: int = 0
    accepted_vectors: int = 0
    protocol_no_progress_rounds: int = 0
    # X engine: SAT results with no definite test, only a possible one.
    possible: int = 0
    terminal_reason: str = "COMPLETE"


@dataclass
class _RoundTracker:
    sat_outcomes: list[str] = field(default_factory=list)


def pattern_key(vector: dict[str, bool], input_order: list[str]) -> str:
    """Canonical string key for a PI assignment, used to dedupe candidate vectors.

    `input_order` lists only the design's real top-level input ports. A solved
    vector may also carry blackbox pseudo-PI keys (``__bbpi_<net_id>``, see
    ``ordered_pis`` in fault_solver.cpp) that are not in `input_order` at all --
    e.g. a fully-blackboxed EXTEST assembly has zero real ports, so
    `input_order` is empty. Any such extra keys are appended, sorted, so two
    vectors that differ only in pseudo-PI values are never wrongly collapsed
    onto the same key (which previously discarded every SAT-found candidate
    after the first as a false "duplicate" whenever `input_order` was empty).
    """
    extra = sorted(set(vector) - set(input_order))
    ordered = list(input_order) + extra
    return "".join("1" if vector.get(name, False) else "0" for name in ordered)


def redundancy_model_id(fp: dict[str, Any]) -> str:
    return "|".join(
        [
            str(fp["netlist_hash"]),
            str(fp["cell_lib_hash"]),
            str(fp["collapsing"]),
            str(fp["unsupported_cells"]),
            str(fp["include_clock_faults"]),
            str(fp["include_reset_faults"]),
            # Transition UNSAT-redundancy is model-specific: a fault redundant
            # under stuck-at need not be redundant under transition, so the model
            # is part of the redundancy fingerprint.
            str(fp.get("fault_model", "stuck_at")),
            # Launch mode too: an LOC-redundant fault may be LOS-testable (the
            # extra free scan-in head bit), so loc/los redundancy must not alias.
            str(fp.get("launch", "loc")),
            # Blackbox changes the graph (pseudo-PI/TP boundary), so UNSAT-redundant
            # classifications from one blackbox config must not survive to another.
            str(sorted(fp.get("blackbox_instances", []))),
            # The IEEE 1500 wrapper's mode changes what the test controls and
            # observes, so a fault redundant in FUNCTIONAL may be testable in
            # INTEST or EXTEST.
            str(fp.get("test_mode", "functional")),
        ]
        # The X engine's graph reads x/z bits as unknown (two-valued: 0), so a
        # fault redundant there need not be here. Only off the default, so a
        # two-valued campaign keeps its redundant faults.
        + (
            [f"engine={fp['engine']}"]
            if fp.get("engine", "two_valued") != "two_valued"
            else []
        )
    )


def _x_mode(policy: str) -> bool:
    """A graph policy of the X engine ([simulation] engine = x): see
    SimulationConfig.graph_policy."""
    return policy.endswith("+x")


def _possible_count(conn: sqlite3.Connection, campaign_id: int) -> int:
    """The faults the X engine only possibly detected (none two-valued)."""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM faults WHERE campaign_id = ? AND status = "
        "'possible' AND exclusion = 'none' AND collapsed_into IS NULL",
        (campaign_id,),
    ).fetchone()
    return int(row["n"] or 0)


def _active_fault_rows(conn: sqlite3.Connection, campaign_id: int) -> list[sqlite3.Row]:
    # A possibly detected fault (the X engine's) is still a target: a later
    # vector may detect it definitely.
    return conn.execute(
        """
        SELECT id,
               COALESCE(atpg_compiled_net_index, compiled_net_index) AS net_index
        FROM faults
        WHERE campaign_id = ?
          AND status IN ('undetected', 'possible')
          AND exclusion = 'none'
          AND collapsed_into IS NULL
          AND protocol_unresolved = 0
          AND blackbox_unresolved = 0
        ORDER BY id
        """,
        (campaign_id,),
    ).fetchall()


class _UnknownCellTwin:
    """The transparent twin of a netlist whose unknown cells (unsupported_cells
    = blackbox: missing from the cell map, or mapped "unsupported") have
    unknown outputs, so nothing their values reach is observed: the same
    netlist with those cells as [blackbox] instances, outputs driven and
    inputs observed. A fault UNSAT in the netlist is re-solved there: a test
    there (or no verdict -- redundant needs a proof) means only an unknown
    cell blocks it, blackbox_unresolved (Tessent's AU.BB), never redundant."""

    def __init__(
        self,
        core: Any,
        json_path: str,
        cell_map: str,
        unsupported: str,
        blackbox_instances: list[str],
    ) -> None:
        unknown = (
            list(
                core.unknown_cell_instances(
                    json_path, cell_map, unsupported, blackbox_instances
                )
            )
            if unsupported.removesuffix("+x") == "blackbox"
            else []
        )
        self.unknown_cells = unknown
        self.instances = [*blackbox_instances, *unknown]
        self._index: dict[int, int] = {}
        if not unknown:
            return
        twin_by_site = {
            str(row["site_key"]): int(row["compiled_net_index"])
            for row in core.list_site_keys(
                json_path, cell_map, unsupported, self.instances
            )
        }
        for row in core.list_site_keys(
            json_path, cell_map, unsupported, blackbox_instances
        ):
            site = str(row["site_key"])
            if site not in twin_by_site:
                raise RunnerError(
                    f"unknown-cell twin has no fault site {site}: a bug in the "
                    "twin, not the design"
                )
            self._index[int(row["compiled_net_index"])] = twin_by_site[site]

    def __bool__(self) -> bool:
        return bool(self.unknown_cells)

    def testable(
        self,
        core: Any,
        *,
        json_path: str,
        cell_map: str,
        db_path: str,
        fault_id: int,
        net_index: int,
        conflict_limit: int,
        timeout: int,
        unsupported: str,
        cone_restrict: bool,
        transition: bool,
    ) -> bool:
        solve = (
            core.solve_transition_fault_atpg if transition else core.solve_fault_atpg
        )
        solved = solve(
            json_path,
            cell_map,
            db_path,
            fault_id,
            [],
            conflict_limit,
            timeout,
            unsupported,
            blackbox_instances=self.instances,
            cone_restrict=cone_restrict,
            net_index_override=self._index[net_index],
        )
        return str(solved["result"]) != "UNSAT"


def _cone_size_order(
    core: Any,
    json_path: str,
    cell_map: str,
    rows: list[sqlite3.Row],
    unsupported: str,
    blackbox_instances: list[str],
) -> dict[int, int]:
    """Structural cone size per fault id, for smallest-cone-first ordering.

    One batched C++ call over the shared cached graph. The size is purely
    structural, so it is computed once and reused across rounds.
    """
    sizes = core.compute_fault_cone_sizes(
        json_path,
        cell_map,
        [int(row["id"]) for row in rows],
        [int(row["net_index"]) for row in rows],
        unsupported,
        blackbox_instances,
    )
    return {int(fault_id): int(size) for fault_id, size in sizes.items()}


def _fault_counts(conn: sqlite3.Connection, campaign_id: int) -> tuple[int, int]:
    row = conn.execute(
        """
        SELECT
          SUM(CASE WHEN status = 'detected' AND exclusion = 'none'
                    AND collapsed_into IS NULL THEN 1 ELSE 0 END) AS detected,
          SUM(CASE WHEN status = 'redundant' AND exclusion = 'none'
                    AND collapsed_into IS NULL THEN 1 ELSE 0 END) AS redundant
        FROM faults
        WHERE campaign_id = ?
        """,
        (campaign_id,),
    ).fetchone()
    return int(row["detected"] or 0), int(row["redundant"] or 0)


def _append_unique_vectors(
    vectors: list[dict[str, bool]],
    seen_patterns: set[str],
    input_order: list[str],
    batch: list[dict[str, bool]],
) -> list[dict[str, bool]]:
    accepted: list[dict[str, bool]] = []
    for vector in batch:
        key = pattern_key(vector, input_order)
        if key in seen_patterns:
            continue
        seen_patterns.add(key)
        vectors.append(vector)
        accepted.append(vector)
    return accepted


def _accept_and_simulate(
    core: Any,
    *,
    json_path: str,
    cell_map_path: str,
    db_path: str,
    campaign_id: int,
    run_id: int,
    vector_source: str,
    vector: dict[str, bool],
    input_order: list[str],
    fault_ids: list[int],
    vector_index: int,
    unsupported: str,
    blackbox_instances: list[str],
    sim_threads: int = 1,
    on_vector_accepted: Callable[[dict[str, bool], int | None], None] | None,
) -> set[int]:
    """Returns the fault ids this vector detected, so a caller grading several
    vectors against the same starting fault_ids in one pass (e.g. a
    random-fill round) can shrink its own list between vectors instead of
    re-querying every remaining vector's fault records against the full,
    un-shrunk set -- see the random-fill loops' own comments."""
    fault_id = fault_ids[0] if len(fault_ids) == 1 else None
    if on_vector_accepted is not None:
        on_vector_accepted(vector, fault_id)
    key = pattern_key(vector, input_order)
    core.append_vectors(
        db_path, campaign_id, run_id, vector_source, [key], vector_index
    )
    # The X engine marks definite detections detected and possible ones
    # 'possible' (still targets); only the definite ones are returned.
    simulate = (
        core.simulate_incremental_x
        if _x_mode(unsupported)
        else core.simulate_incremental
    )
    detections = simulate(
        json_path,
        cell_map_path,
        db_path,
        campaign_id,
        run_id,
        [vector],
        input_order,
        fault_ids,
        vector_index,
        unsupported,
        blackbox_instances,
        sim_threads,
    )
    core.update_run_vector_count(db_path, run_id, vector_index)
    return {
        int(row["fault_id"]) for row in detections if not row.get("possible", False)
    }


def transition_pattern_key(
    launch: dict[str, bool], capture: dict[str, bool], input_order: list[str]
) -> str:
    """Combined launch||capture key for deduping transition vector pairs."""
    return pattern_key(launch, input_order) + pattern_key(capture, input_order)


def _append_unique_pairs(
    pairs: list[tuple[dict[str, bool], dict[str, bool]]],
    seen_patterns: set[str],
    input_order: list[str],
    batch: list[tuple[dict[str, bool], dict[str, bool]]],
) -> list[tuple[dict[str, bool], dict[str, bool]]]:
    accepted: list[tuple[dict[str, bool], dict[str, bool]]] = []
    for launch, capture in batch:
        key = transition_pattern_key(launch, capture, input_order)
        if key in seen_patterns:
            continue
        seen_patterns.add(key)
        pairs.append((launch, capture))
        accepted.append((launch, capture))
    return accepted


def _accept_and_simulate_transition(
    core: Any,
    *,
    json_path: str,
    cell_map_path: str,
    db_path: str,
    campaign_id: int,
    run_id: int,
    vector_source: str,
    launch: dict[str, bool],
    capture: dict[str, bool],
    input_order: list[str],
    fault_ids: list[int],
    vector_index: int,
    unsupported: str,
    blackbox_instances: list[str],
    sim_threads: int = 1,
) -> set[int]:
    """Returns the fault ids this pair detected -- see _accept_and_simulate's
    docstring."""
    launch_key = pattern_key(launch, input_order)
    capture_key = pattern_key(capture, input_order)
    # Capture frame in `pattern`, launch frame in `launch_pattern`.
    core.append_vectors(
        db_path,
        campaign_id,
        run_id,
        vector_source,
        [capture_key],
        vector_index,
        [launch_key],
    )
    # The X engine marks definite detections detected and possible ones
    # 'possible' (still targets); only the definite ones are returned.
    simulate = (
        core.simulate_transition_incremental_x
        if _x_mode(unsupported)
        else core.simulate_transition_incremental
    )
    detections = simulate(
        json_path,
        cell_map_path,
        db_path,
        campaign_id,
        run_id,
        [(launch, capture)],
        input_order,
        fault_ids,
        vector_index,
        unsupported,
        blackbox_instances,
        sim_threads,
    )
    core.update_run_vector_count(db_path, run_id, vector_index)
    return {
        int(row["fault_id"]) for row in detections if not row.get("possible", False)
    }


# NOTE: no termination sweep here. protocol_unresolved is a scan-protocol
# concept; the scan pipeline marks its own q-stem faults with a site-key-scoped
# sweep (faultflow/scan/detection_pipeline.py::_termination_sweep_q_stems).
# A previous blanket sweep in this file stamped EVERY undetected stem fault on
# STALLED/MAX_ROUNDS, overwriting the true timeout/unknown reason in the
# coverage report and permanently hiding those faults from every grading path
# that passes skip_protocol_unresolved=true (so resume could not re-target
# them).


def _should_stall(
    *,
    detected: int,
    redundant: int,
    prev_detected: int,
    prev_redundant: int,
    round_outcomes: list[str],
    possible: int = 0,
    prev_possible: int = 0,
) -> bool:
    # A fault the X engine newly possibly detected is progress too.
    if (
        detected != prev_detected
        or redundant != prev_redundant
        or possible != prev_possible
    ):
        return False
    if not round_outcomes:
        return True
    # protocol_no_progress is deliberately NOT in this set: it fires only when
    # `rejected_patterns[fault_id]` was just updated (see the two SAT-result
    # branches in the round loops), which permanently blocks that exact
    # pattern in the fault's CNF. That is never an exhaustion signal the way
    # TIMEOUT/UNKNOWN are -- it always means the fault has fresh, unexplored
    # search space waiting for its very next attempt. Treating it as
    # stall-eligible let a single non-progress round abandon faults that were
    # never actually exhausted, just collision-blocked once. max_rounds is the
    # honest backstop for a fault that keeps colliding round after round.
    # POSSIBLE (the X engine): no definite test exists; the fault is not
    # targeted again, so a round of only those has nothing left to try.
    allowed = {"TIMEOUT", "UNKNOWN", "POSSIBLE"}
    return all(outcome in allowed for outcome in round_outcomes)


def _escalation_headroom(
    active_ids: list[int],
    prior_timeout_count: dict[int, int],
    tiers: Sequence[object],
) -> bool:
    """True while a still-active fault has an untried, larger SAT tier.

    This holds off the stall verdict: a fault that keeps aborting should be
    retried at every tier (sat_timeout_schedule, or sat_conflict_schedule) before
    the loop gives up, otherwise the largest tiers -- the whole point of the
    schedule -- would never be reached once a round stops making other progress.

    prior_timeout_count[fault] is how many times the fault has already aborted,
    which equals how many distinct tiers it has already been attempted at. A fault
    has headroom only if it has actually aborted at least once (count >= 1) AND
    has a larger tier still untried (count < number of tiers). Faults that have not
    aborted -- e.g. protocol-sim failures -- carry no headroom and must not
    suppress a stall. With no schedule (a single tier) headroom is always False, so
    the stall behaviour is exactly as before.
    """
    tier_count = len(tiers)
    return any(
        0 < prior_timeout_count.get(fault_id, 0) < tier_count for fault_id in active_ids
    )


def tier_for(
    tiers: Sequence[SatTier], prior_timeout_count: dict[int, int], fault_id: int
) -> SatTier:
    """The tier a fault is solved at: the first, one further per abort so far,
    capped at the last."""
    return tiers[min(prior_timeout_count.get(fault_id, 0), len(tiers) - 1)]


def schedule_key(atpg: AtpgConfig) -> str:
    """The [atpg] key the loop's tiers come from (for its log lines)."""
    if parse_conflict_schedule(atpg.sat_conflict_schedule):
        return "sat_conflict_schedule"
    return "sat_timeout_schedule"


class CeilingWatch:
    """Counts the fault solves the wall-clock ceiling stopped in conflict mode.

    The C++ reports any limit stop as TIMEOUT, so a conflict-cap stop and a
    wall-clock stop look alike; the ceiling's terminator starts its clock just
    before the solve, so a solve it stopped ran at least the whole ceiling. Such a
    verdict depends on machine load, which is what the conflict schedule avoids:
    the loop says so at the end. Without a conflict schedule nothing is counted
    (every tier is a wall clock there, by design).
    """

    def __init__(self, atpg: AtpgConfig) -> None:
        self.seconds: int | None = (
            atpg.sat_ceiling_seconds
            if parse_conflict_schedule(atpg.sat_conflict_schedule)
            else None
        )
        self.hits = 0

    def note(self, result: str, solve_seconds: float) -> None:
        if (
            self.seconds is not None
            and result == "TIMEOUT"
            and solve_seconds >= self.seconds
        ):
            self.hits += 1

    def warn(self) -> None:
        if self.hits:
            log.warning(
                "atpg   %d SAT solve(s) ran into the %d s wall-clock ceiling "
                "(sat_ceiling_seconds) and stopped on it: their verdicts depend "
                "on machine load, so this run may not reproduce. Raise "
                "sat_ceiling_seconds or lower the last sat_conflict_schedule cap.",
                self.hits,
                self.seconds,
            )


@shuts_down_pools
def run_progressive_native_atpg(
    cfg: FaultflowConfig,
    netlist: Path,
    redundancy_model: str,
    *,
    campaign_id: int,
    max_rounds: int | None = None,
    target_coverage: float | None = None,
    db_path: Path | None = None,
    cell_map_path: Path | None = None,
    vector_source: str = "native_sat_atpg",
    campaign_type: str = CAMPAIGN_TYPE_COMB,
    on_vector_accepted: Callable[[dict[str, bool], int | None], None] | None = None,
    scan_ctx: Any | None = None,
    scan_pattern_out: Path | None = None,
    launches: Sequence[dict[str, bool]] | None = None,
) -> tuple[VectorSet, AtpgStats, int, float, float]:
    from faultflow.runner.runner import _atpg_pi_names, _load_core

    if cfg.simulation.engine == "x" and campaign_type not in (
        CAMPAIGN_TYPE_COMB,
        CAMPAIGN_TYPE_SCAN,
    ):
        raise RunnerError(f"simulation.engine = x grades no {campaign_type} campaign")
    if campaign_type == CAMPAIGN_TYPE_SCAN:
        if scan_ctx is None:
            raise RunnerError("scan_ctx is required for scan progressive ATPG")
        from faultflow.scan.detection_pipeline import run_progressive_scan_atpg

        return run_progressive_scan_atpg(
            cfg,
            netlist,
            redundancy_model,
            campaign_id=campaign_id,
            scan_ctx=scan_ctx,
            max_rounds=max_rounds,
            target_coverage=target_coverage,
            db_path=db_path,
            cell_map_path=cell_map_path,
            vector_source=vector_source,
            transition=cfg.fault_model.model == "transition",
            launch_mode=cfg.fault_model.launch,
            scan_pattern_out=scan_pattern_out,
            launches=launches,
        )

    del scan_ctx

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

    json_path = str(netlist)

    effective_cell_map = str(
        cell_map_path if cell_map_path is not None else cfg.cell_lib
    )
    # The graph policy: the unsupported-cell policy, "+x" for the X engine.
    unsupported = cfg.simulation.graph_policy
    x_mode = _x_mode(unsupported)
    possible_credit = cfg.fault_model.possible_credit

    bb_instances = list(cfg.blackbox_instances)
    unknown_twin = _UnknownCellTwin(
        core, json_path, effective_cell_map, unsupported, bb_instances
    )
    sim_threads = resolve_sim_threads(cfg.simulation.sim_threads)
    if sim_threads > 1:
        log.info("parallel fault grading across %d threads", sim_threads)
    if x_mode:
        log.info(
            "atpg   X engine: x/z bits unknown, possibly detected faults credited "
            "%.0f%%",
            possible_credit,
        )
    core.ensure_faults_enumerated(
        json_path,
        effective_cell_map,
        effective_db_path,
        campaign_id,
        cfg.fault_model.include_clock_faults,
        cfg.fault_model.include_reset_faults,
        cfg.fault_model.collapsing,
        unsupported,
        bb_instances,
    )
    core.invalidate_stale_redundant(effective_db_path, campaign_id, redundancy_model)

    with connect(effective_db_path) as conn:
        init_schema(conn)
        _pre = summary(conn, campaign_id=campaign_id, possible_credit=possible_credit)
        _initial_active = _active_fault_rows(conn, campaign_id)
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
    # X engine: faults SAT proved no vector detects definitely (a POSSIBLE
    # result). Neither SAT nor grading targets them again this run.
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
    # and only escalates after it aborts. prior_timeout_count persists across
    # rounds so a repeatedly-aborting fault gets more budget.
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

    # Cone-size fault ordering (atpg.order_by_cone_size): structural cone size is
    # computed lazily per wave (W faults at a time) so faults that are detected by
    # pattern grading never pay the BFS cost.
    order_faults = cfg.atpg.order_by_cone_size

    # Parallel SAT solving — same fork+copy-on-write scheme as the scan pipeline.
    _parallel = cfg.atpg.workers > 1
    _executor: ProcessPoolExecutor | None = None
    if _parallel:
        log.info(
            "atpg   warming graph cache before forking %d worker processes",
            cfg.atpg.workers,
        )
        core.compute_fault_cone_sizes(
            json_path, effective_cell_map, [], [], unsupported
        )
        try:
            _executor = tracked(
                ProcessPoolExecutor(
                    max_workers=cfg.atpg.workers,
                    mp_context=get_context("fork"),
                )
            )
        except Exception as _fork_exc:
            log.warning(
                "atpg   fork-based worker pool unavailable (%s); serial fallback",
                _fork_exc,
            )
            _parallel = False

    # OT structural reconvergence preflight (cfg.atpg.preflight): reconvergent-
    # site faults sorted last + tier bumped to skip the smallest SAT tier.
    # Ordering only: a reconvergent stem is no redundancy proof (its faults, and
    # each branch's, can be testable), so every verdict still comes from SAT.
    # Falls back silently if opentest is not on PATH.
    _preflight: PreflightData | None = None
    _reconv_fault_ids: frozenset[int] = frozenset()
    if cfg.atpg.preflight:
        _opentest_bin = shutil.which("opentest") or shutil.which("opentest-cli")
        if _opentest_bin:
            _lib = str(cfg.cell_lib).lower()
            _tech = cfg.atpg.preflight_tech or (
                "osu035" if ("osu035" in _lib or "osu" in _lib) else "sky130"
            )
            _preflight = run_preflight(
                Path(json_path),
                Path(json_path).parent / "preflight",
                _opentest_bin,
                _tech,
            )
            if _preflight:
                # Build fault_id → net_id mapping from DB (one query).
                with connect(effective_db_path) as conn:
                    _fid_to_netid: dict[int, int] = {
                        int(r["id"]): int(r["net_id"])
                        for r in conn.execute(
                            "SELECT id, net_id FROM faults WHERE campaign_id = ?",
                            (campaign_id,),
                        ).fetchall()
                    }
                    # Persist the pre-computed reconvergent stems so the coverage
                    # report can name them as bottleneck_net (one write/campaign).
                    init_schema(conn)
                    record_reconvergent_stems(
                        conn, campaign_id, _preflight.fanout_yosys_ids
                    )
                    conn.commit()
                _reconv_fault_ids = frozenset(
                    fid
                    for fid, nid in _fid_to_netid.items()
                    if nid in _preflight.fanout_yosys_ids
                )
                log.info(
                    "atpg   preflight: %d reconvergent stems",
                    len(_preflight.fanout_yosys_ids),
                )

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

    terminal = "MAX_ROUNDS"
    # The random-fill phase runs ONCE (round 1): it grades up to random_vectors
    # vectors, or stops early the moment fault coverage crosses
    # random_stop_coverage. After that the run is in SAT mode for every
    # remaining round -- no more random fill.
    switched_to_sat = False
    for round_idx in range(1, effective_max_rounds + 1):
        stats.rounds = round_idx
        round_tracker = _RoundTracker()
        with connect(effective_db_path) as conn:
            init_schema(conn)
            prev_detected, prev_redundant = _fault_counts(conn, campaign_id)
            prev_possible = _possible_count(conn, campaign_id)
            active_rows = _active_fault_rows(conn, campaign_id)
            active_ids = [
                int(row["id"]) for row in active_rows if int(row["id"]) not in x_bounded
            ]

        if not active_ids:
            terminal = "COMPLETE"
            break

        if not switched_to_sat:
            atpg_started = time.perf_counter()
            random_batch = core.atpg_random_vectors(
                input_order, cfg.atpg.random_vectors, ATPGRANDOM_SEED
            )
            atpg_seconds += time.perf_counter() - atpg_started
            new_random = _append_unique_vectors(
                vectors, seen_patterns, input_order, list(random_batch)
            )
            if new_random:
                base_index = len(vectors) - len(new_random) + 1
                heartbeat = GradeHeartbeat(
                    log,
                    round_idx,
                    len(new_random),
                    lambda: _live_detected(effective_db_path, campaign_id),
                )
                random_denom = _coverage_denominator(effective_db_path, campaign_id)
                # Shrinks as vectors are graded, so each subsequent vector's
                # fault-record load is against only the still-undetected
                # faults from THIS round, not the full round-start set every
                # time (previously fault_ids stayed the static `active_ids`
                # for all random_vectors iterations -- a real, measured cost
                # on large designs: db::load_faults re-queries the whole
                # un-shrunk list, chunked, every single vector).
                random_remaining = set(active_ids)
                graded = 0
                for offset, vector in enumerate(new_random):
                    if not random_remaining:
                        break
                    vector_index = base_index + offset
                    sim_started = time.perf_counter()
                    newly = _accept_and_simulate(
                        core,
                        json_path=json_path,
                        cell_map_path=effective_cell_map,
                        db_path=effective_db_path,
                        campaign_id=campaign_id,
                        run_id=run_id,
                        vector_source=vector_source,
                        vector=vector,
                        input_order=input_order,
                        fault_ids=sorted(random_remaining),
                        vector_index=vector_index,
                        unsupported=unsupported,
                        blackbox_instances=bb_instances,
                        sim_threads=sim_threads,
                        on_vector_accepted=on_vector_accepted,
                    )
                    random_remaining.difference_update(newly)
                    fault_sim_seconds += time.perf_counter() - sim_started
                    graded += 1
                    heartbeat.tick(offset + 1)
                    if _random_stop_reached(
                        effective_db_path,
                        campaign_id,
                        random_denom,
                        cfg.atpg.random_stop_coverage,
                    ):
                        log.info(
                            "atpg   random-fill reached %.1f%% coverage after "
                            "%d/%d vectors; switching to SAT",
                            cfg.atpg.random_stop_coverage,
                            graded,
                            len(new_random),
                        )
                        break
                # Drop the random vectors we chose not to grade -- and release
                # their patterns from seen_patterns so SAT may generate them for
                # the remaining faults (they are exactly the tail-fault vectors).
                if graded < len(new_random):
                    for _v in new_random[graded:]:
                        seen_patterns.discard(pattern_key(_v, input_order))
                    del vectors[base_index - 1 + graded :]
                stats.generated_vectors += graded
                stats.accepted_vectors += graded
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
                if int(row["id"]) not in x_bounded
            ]
            active_ids = [int(row["id"]) for row in active_rows]

        # O(N) dict for per-wave row lookup without re-scanning active_rows.
        row_by_id: dict[int, Any] = {int(r["id"]): r for r in active_rows}

        # Phase A: seed tier-skip for reconvergent-site faults before sort and
        # before parallel dispatch so both paths pick up the updated count.
        if _reconv_fault_ids:
            for _fid in active_ids:
                if _fid in _reconv_fault_ids:
                    prior_timeout_count[_fid] = max(1, prior_timeout_count.get(_fid, 0))

        # Sort: reconvergent-site faults last (no cone BFS cost on the full set).
        # Cone-size ordering within each group is applied lazily per dispatch wave.
        if _reconv_fault_ids and active_ids:
            active_ids = sorted(
                active_ids,
                key=lambda fid: fid in _reconv_fault_ids,
            )

        # M1: grade each accepted SAT pattern against every still-undetected
        # fault this round (fortuitous-detection dropping), then skip the faults
        # a prior pattern already covered instead of re-solving them. Mirrors the
        # random branch (fault_ids=active_ids) and the scan path.
        drop_sat = cfg.atpg.fault_drop_sat
        remaining = set(active_ids)

        # Parallel SAT is dispatched lazily in WAVES of survivors rather than
        # pre-solving every active fault up front. As the processing loop advances
        # in active_ids order (easy→hard, the deterministic accept order), the next
        # wave of up-to wave_size still-undetected faults is solved in parallel just
        # before it is needed. A pattern accepted earlier fault-drops later faults,
        # which are then excluded from their wave and never reach the solver.
        # workers==1 leaves _parallel_results empty and each survivor is solved
        # serially in the body below (already optimal).
        _parallel_results: dict[int, tuple[str, dict]] = {}
        wave_size = max(cfg.atpg.workers, 1) * SAT_WAVE_FACTOR
        _wave_pos = 0  # next index into active_ids not yet dispatched to a wave
        # Heartbeat for the otherwise-silent SAT-solve phase (parallel wave +
        # serial fallback). Counts faults whose verdict has come back this round.
        _solve_hb = SolveHeartbeat(
            log,
            round_idx,
            len(active_ids),
            lambda: _live_detected(effective_db_path, campaign_id),
        )
        _solved_count = 0
        # Per-fault SAT outcome (timeout/unknown) for this round's reason report,
        # batch-written at round end (one txn) rather than per fault.
        _sat_outcomes: dict[int, str] = {}

        for fault_id in active_ids:
            if drop_sat and fault_id not in remaining:
                # Detected by an earlier pattern of the round: what its wave
                # solved for it is dropped unread.
                _parallel_results.pop(fault_id, None)
                continue
            if (
                _parallel
                and _executor is not None
                and fault_id not in _parallel_results
            ):
                # Build the next wave from survivors only, in active_ids order.
                # Interleave easy/hard within the wave for executor balance
                # (results are keyed by fault_id, so dispatch order is immaterial).
                _wave_ids: list[int] = []
                while _wave_pos < len(active_ids) and len(_wave_ids) < wave_size:
                    _wfid = active_ids[_wave_pos]
                    _wave_pos += 1
                    if (not drop_sat) or (_wfid in remaining):
                        _wave_ids.append(_wfid)
                if _wave_ids:
                    if order_faults:
                        _wave_rows = [row_by_id[_wid] for _wid in _wave_ids]
                        _wave_cone_sizes = _cone_size_order(
                            core,
                            json_path,
                            effective_cell_map,
                            _wave_rows,
                            unsupported,
                            bb_instances,
                        )
                        _wave_ids.sort(
                            key=lambda _wid: _wave_cone_sizes.get(_wid, 1 << 30)
                        )
                    _dispatch_ids = (
                        interleave_easy_hard(_wave_ids, cfg.atpg.workers, _easy_reserve)
                        if _easy_reserve > 0 and cfg.atpg.workers >= 4
                        else _wave_ids
                    )
                    _wave_args: list[Any] = [
                        (
                            "native_stuck_at",
                            json_path,
                            effective_cell_map,
                            effective_db_path,
                            fid,
                            sorted(rejected_patterns.get(fid, set())),
                            tier_for(tiers, prior_timeout_count, fid).conflicts,
                            tier_for(tiers, prior_timeout_count, fid).seconds,
                            unsupported,
                            cfg.atpg.cone_restrict,
                            [],  # los_couple_ports: native path is stuck-at only
                            [],  # los_head_ports
                            list(bb_instances),
                            cfg.atpg.incremental_sat,
                        )
                        for fid in _dispatch_ids
                    ]
                    _wave_started = time.perf_counter()
                    try:
                        for _fid, _res, _slv in _executor.map(
                            solve_fault_worker, _wave_args
                        ):
                            _parallel_results[int(_fid)] = (_res, dict(_slv))
                            _solved_count += 1
                            _solve_hb.tick(_solved_count)
                    except BrokenProcessPool as _exc:
                        # A worker process DIED (typically OOM-killed). The pool
                        # is permanently broken: swallowing this used to turn
                        # every remaining fault of every remaining round into a
                        # silent UNKNOWN and "complete" with garbage coverage.
                        # Fail loudly with the remedy instead; DB state written
                        # so far (detections, vectors) is preserved.
                        _executor.shutdown(wait=False, cancel_futures=True)
                        raise RunnerError(
                            "parallel SAT worker process died mid-wave (likely "
                            "out-of-memory). Progress so far is saved; re-run "
                            "with fewer workers (atpg.workers) and/or "
                            "atpg.incremental_sat=false to cut per-worker "
                            "memory."
                        ) from _exc
                    except Exception as _exc:
                        log.warning(
                            "atpg   parallel wave error (%s); faults absent from "
                            "results will be treated as UNKNOWN",
                            _exc,
                        )
                    atpg_seconds += time.perf_counter() - _wave_started
            blocked = sorted(rejected_patterns.get(fault_id, set()))
            tier = tier_for(tiers, prior_timeout_count, fault_id)
            if _parallel_results:
                # pop, not get: each fault_id in active_ids is read exactly
                # once (this loop never revisits one), and a wave's results
                # can include a full SAT 'vector' assignment per detected
                # fault -- leaving consumed entries in the dict for the rest
                # of a large round accumulates real memory (profiled: this is
                # the dominant per-fault growth in the ATPG parent process,
                # not the SAT solver itself). Popping bounds _parallel_results
                # to roughly one wave's outstanding results instead of the
                # whole round's.
                _pre_res, _pre_slv = _parallel_results.pop(
                    fault_id, ("UNKNOWN", {"result": "UNKNOWN"})
                )
                solved = dict(_pre_slv)
                result = _pre_res
                ceiling.note(result, float(solved.get("solve_seconds", 0.0)))
            else:
                atpg_started = time.perf_counter()
                solved = dict(
                    core.solve_fault_atpg(
                        json_path,
                        effective_cell_map,
                        effective_db_path,
                        fault_id,
                        blocked,
                        tier.conflicts,
                        tier.seconds,
                        unsupported,
                        bb_instances,
                        cfg.atpg.cone_restrict,
                        cfg.atpg.incremental_sat,
                    )
                )
                solve_seconds = time.perf_counter() - atpg_started
                atpg_seconds += solve_seconds
                result = str(solved["result"])
                ceiling.note(result, solve_seconds)
                _solved_count += 1
                _solve_hb.tick(_solved_count)
            if result == "SAT":
                stats.sat += 1
                candidate = dict(solved["vector"])
                stats.generated_vectors += 1
                key = pattern_key(candidate, input_order)
                if key in seen_patterns:
                    rejected_patterns.setdefault(fault_id, set()).add(key)
                    round_tracker.sat_outcomes.append("protocol_no_progress")
                    stats.protocol_no_progress_rounds += 1
                    continue
                sim_started = time.perf_counter()
                # The X engine accepts a definite detection only (2).
                verified = (
                    core.verify_fault_candidate_x(
                        json_path,
                        effective_cell_map,
                        effective_db_path,
                        fault_id,
                        candidate,
                        unsupported,
                        bb_instances,
                    )
                    == 2
                    if x_mode
                    else core.verify_fault_candidate(
                        json_path,
                        effective_cell_map,
                        effective_db_path,
                        fault_id,
                        candidate,
                        unsupported,
                        bb_instances,
                    )
                )
                fault_sim_seconds += time.perf_counter() - sim_started
                if verified:
                    seen_patterns.add(key)
                    vectors.append(candidate)
                    stats.accepted_vectors += 1
                    vector_index = len(vectors)
                    sim_started = time.perf_counter()
                    newly = _accept_and_simulate(
                        core,
                        json_path=json_path,
                        cell_map_path=effective_cell_map,
                        db_path=effective_db_path,
                        campaign_id=campaign_id,
                        run_id=run_id,
                        vector_source=vector_source,
                        vector=candidate,
                        input_order=input_order,
                        fault_ids=sorted(remaining) if drop_sat else [fault_id],
                        vector_index=vector_index,
                        unsupported=unsupported,
                        blackbox_instances=bb_instances,
                        sim_threads=sim_threads,
                        on_vector_accepted=on_vector_accepted,
                    )
                    fault_sim_seconds += time.perf_counter() - sim_started
                    if drop_sat:
                        # A pure in-memory diff, not a DB re-query: `newly`
                        # already IS this vector's detected set. A fault
                        # this same round's earlier UNSAT results marked
                        # redundant (core.mark_fault_redundant, below) can
                        # linger in `remaining` under this approach instead
                        # of being dropped immediately, but harmlessly --
                        # each fault_id is visited once by the outer loop
                        # (so a stale entry is never wrongly re-skipped) and
                        # load_active_fault_records re-checks live DB status
                        # before including anything in a simulation batch
                        # (so a stale entry is never wrongly re-simulated).
                        # Previously this re-queried the WHOLE campaign's
                        # active-fault list from a fresh connection on every
                        # single accepted vector -- the "per-accepted-vector
                        # full active-fault re-read" lead from
                        # deep_audit_fixes.md.
                        remaining.difference_update(newly)
                    round_tracker.sat_outcomes.append("SAT")
                else:
                    stats.rejected_candidates += 1
                    rejected_patterns.setdefault(fault_id, set()).add(key)
                    round_tracker.sat_outcomes.append("protocol_no_progress")
                    stats.protocol_no_progress_rounds += 1
            elif result == "POSSIBLE":
                # X engine: no vector detects this fault definitely, so it is
                # not a target again this run. The vector shows it for some
                # value of the unknowns; it is kept when the X engine grades it a
                # possible detection (the credit of [fault_model] possible_credit).
                stats.possible += 1
                round_tracker.sat_outcomes.append("POSSIBLE")
                x_bounded.add(fault_id)
                # Left undetected, it is reported as only possibly testable
                # (unknown_unresolved); a credited fault never reads it.
                _sat_outcomes[fault_id] = "possible"
                candidate = dict(solved["vector"])
                key = pattern_key(candidate, input_order)
                if (
                    key not in seen_patterns
                    and core.verify_fault_candidate_x(
                        json_path,
                        effective_cell_map,
                        effective_db_path,
                        fault_id,
                        candidate,
                        unsupported,
                        bb_instances,
                    )
                    >= 1
                ):
                    seen_patterns.add(key)
                    vectors.append(candidate)
                    stats.generated_vectors += 1
                    stats.accepted_vectors += 1
                    sim_started = time.perf_counter()
                    newly = _accept_and_simulate(
                        core,
                        json_path=json_path,
                        cell_map_path=effective_cell_map,
                        db_path=effective_db_path,
                        campaign_id=campaign_id,
                        run_id=run_id,
                        vector_source=vector_source,
                        vector=candidate,
                        input_order=input_order,
                        fault_ids=(
                            sorted(remaining | {fault_id}) if drop_sat else [fault_id]
                        ),
                        vector_index=len(vectors),
                        unsupported=unsupported,
                        blackbox_instances=bb_instances,
                        sim_threads=sim_threads,
                        on_vector_accepted=on_vector_accepted,
                    )
                    fault_sim_seconds += time.perf_counter() - sim_started
                    if drop_sat:
                        remaining.difference_update(newly)
                remaining.discard(fault_id)
            elif result == "UNSAT":
                stats.unsat += 1
                if blocked:
                    # UNSAT with this fault's own earlier tests blocked proves only
                    # that no other pattern tests it, not that it is redundant: one
                    # of the blocked ones may (a duplicate never graded against it).
                    _sat_outcomes[fault_id] = "unknown"
                    round_tracker.sat_outcomes.append("UNKNOWN")
                elif unknown_twin and unknown_twin.testable(
                    core,
                    json_path=json_path,
                    cell_map=effective_cell_map,
                    db_path=effective_db_path,
                    fault_id=fault_id,
                    net_index=int(row_by_id[fault_id]["net_index"]),
                    conflict_limit=tier.conflicts,
                    timeout=tier.seconds,
                    unsupported=unsupported,
                    cone_restrict=cfg.atpg.cone_restrict,
                    transition=False,
                ):
                    core.mark_fault_blackbox_unresolved(effective_db_path, fault_id)
                else:
                    core.mark_fault_redundant(
                        effective_db_path, fault_id, redundancy_model
                    )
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
            possible = _possible_count(conn, campaign_id)
            active_rows_end = _active_fault_rows(conn, campaign_id)
            active_remaining = len(active_rows_end)
            active_ids_end = [int(row["id"]) for row in active_rows_end]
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
            possible=possible,
            prev_possible=prev_possible,
            round_outcomes=round_tracker.sat_outcomes,
        ) and not _escalation_headroom(active_ids_end, prior_timeout_count, tiers):
            terminal = "STALLED"
            break

    if _executor is not None:
        _executor.shutdown(wait=False)

    log.info("atpg   terminated: %s", terminal)
    ceiling.warn()

    with connect(effective_db_path) as conn:
        init_schema(conn)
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
    return (
        VectorSet(vector_source, input_order, vectors),
        stats,
        run_id,
        atpg_seconds,
        fault_sim_seconds,
    )


@shuts_down_pools
def run_progressive_transition_atpg(
    cfg: FaultflowConfig,
    netlist: Path,
    redundancy_model: str,
    *,
    campaign_id: int,
    max_rounds: int | None = None,
    target_coverage: float | None = None,
    db_path: Path | None = None,
    cell_map_path: Path | None = None,
    vector_source: str = "native_transition_atpg",
) -> tuple[VectorSet, AtpgStats, int, float, float]:
    """Combinational (broadside two-pattern) transition-fault progressive ATPG.

    Mirrors run_progressive_native_atpg but every vector is a launch/capture
    pair: STR/STF reuse the SA0/SA1 fault rows, solved/verified/simulated through
    the two-frame core entry points. The returned VectorSet holds capture frames;
    launch frames are persisted in the vectors.launch_pattern column.
    """
    from faultflow.runner.runner import _atpg_pi_names, _load_core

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

    json_path = str(netlist)

    effective_cell_map = str(
        cell_map_path if cell_map_path is not None else cfg.cell_lib
    )
    # The graph policy: the unsupported-cell policy, "+x" for the X engine.
    unsupported = cfg.simulation.graph_policy
    x_mode = _x_mode(unsupported)
    possible_credit = cfg.fault_model.possible_credit

    bb_instances = list(cfg.blackbox_instances)
    unknown_twin = _UnknownCellTwin(
        core, json_path, effective_cell_map, unsupported, bb_instances
    )
    sim_threads = resolve_sim_threads(cfg.simulation.sim_threads)
    if sim_threads > 1:
        log.info("parallel fault grading across %d threads", sim_threads)
    if x_mode:
        log.info(
            "atpg   X engine: a transition credited only with its launch known, "
            "possibly detected faults %.0f%%",
            possible_credit,
        )
    # Shared enumeration: STR/STF reuse the SA0/SA1 fault rows.
    core.ensure_faults_enumerated(
        json_path,
        effective_cell_map,
        effective_db_path,
        campaign_id,
        cfg.fault_model.include_clock_faults,
        cfg.fault_model.include_reset_faults,
        cfg.fault_model.collapsing,
        unsupported,
        bb_instances,
    )
    core.invalidate_stale_redundant(effective_db_path, campaign_id, redundancy_model)

    with connect(effective_db_path) as conn:
        init_schema(conn)
        _pre = summary(conn, campaign_id=campaign_id, possible_credit=possible_credit)
        _initial_active = _active_fault_rows(conn, campaign_id)
    log.info(
        "atpg   transition: %d active faults  %d denominator  target=%.1f%%"
        "  max_rounds=%d",
        len(_initial_active),
        _pre.get("denominator", 0),
        effective_target,
        effective_max_rounds,
    )

    stats = AtpgStats()
    pairs: list[tuple[dict[str, bool], dict[str, bool]]] = []
    seen_patterns: set[str] = set()
    rejected_patterns: dict[int, set[str]] = {}
    # X engine: faults SAT proved no pair detects definitely (a POSSIBLE
    # result). Neither SAT nor grading targets them again this run.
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
    # and only escalates after it aborts. prior_timeout_count persists across
    # rounds so a repeatedly-aborting fault gets more budget.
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

    if cfg.atpg.order_by_cone_size:
        log.info(
            "atpg   cone-size ordering not applied to transition faults; "
            "using enumeration order"
        )

    # Parallel SAT solving -- same fork+copy-on-write scheme as
    # run_progressive_native_atpg. Transition SAT is 4-6x more expensive
    # per-fault than stuck-at (see docs/benchmarking.md), so leaving this
    # path serial was a large, silent multiplier on wall-clock for any
    # campaign with workers > 1 configured; cfg.atpg.workers was accepted but
    # had no effect here.
    _parallel = cfg.atpg.workers > 1
    _executor: ProcessPoolExecutor | None = None
    if _parallel:
        log.info(
            "atpg   warming graph cache before forking %d worker processes",
            cfg.atpg.workers,
        )
        core.compute_fault_cone_sizes(
            json_path, effective_cell_map, [], [], unsupported
        )
        try:
            _executor = tracked(
                ProcessPoolExecutor(
                    max_workers=cfg.atpg.workers,
                    mp_context=get_context("fork"),
                )
            )
        except Exception as _fork_exc:
            log.warning(
                "atpg   fork-based worker pool unavailable (%s); serial fallback",
                _fork_exc,
            )
            _parallel = False

    terminal = "MAX_ROUNDS"
    for round_idx in range(1, effective_max_rounds + 1):
        stats.rounds = round_idx
        round_tracker = _RoundTracker()
        with connect(effective_db_path) as conn:
            init_schema(conn)
            prev_detected, prev_redundant = _fault_counts(conn, campaign_id)
            prev_possible = _possible_count(conn, campaign_id)
            active_rows = _active_fault_rows(conn, campaign_id)
            active_ids = [
                int(row["id"]) for row in active_rows if int(row["id"]) not in x_bounded
            ]

        if not active_ids:
            terminal = "COMPLETE"
            break

        atpg_started = time.perf_counter()
        random_batch = core.atpg_random_vector_pairs(
            input_order, cfg.atpg.random_vectors, ATPGRANDOM_SEED
        )
        atpg_seconds += time.perf_counter() - atpg_started
        new_random = _append_unique_pairs(
            pairs,
            seen_patterns,
            input_order,
            [(dict(launch), dict(capture)) for launch, capture in random_batch],
        )
        if new_random:
            stats.generated_vectors += len(new_random)
            stats.accepted_vectors += len(new_random)
            base_index = len(pairs) - len(new_random) + 1
            heartbeat = GradeHeartbeat(
                log,
                round_idx,
                len(new_random),
                lambda: _live_detected(effective_db_path, campaign_id),
            )
            # Shrinks as pairs are graded -- see the stuck-at random-fill
            # loop's identical comment (run_progressive_native_atpg) for why
            # a static, un-shrunk fault_ids list here is a real cost.
            random_remaining = set(active_ids)
            for offset, (launch, capture) in enumerate(new_random):
                if not random_remaining:
                    break
                vector_index = base_index + offset
                sim_started = time.perf_counter()
                newly = _accept_and_simulate_transition(
                    core,
                    json_path=json_path,
                    cell_map_path=effective_cell_map,
                    db_path=effective_db_path,
                    campaign_id=campaign_id,
                    run_id=run_id,
                    vector_source=vector_source,
                    launch=launch,
                    capture=capture,
                    input_order=input_order,
                    fault_ids=sorted(random_remaining),
                    vector_index=vector_index,
                    unsupported=unsupported,
                    blackbox_instances=bb_instances,
                    sim_threads=sim_threads,
                )
                random_remaining.difference_update(newly)
                fault_sim_seconds += time.perf_counter() - sim_started
                heartbeat.tick(offset + 1)

        if cfg.atpg.random_only:
            # Deliberately incomplete "pure random" terminal mode for
            # methodology comparisons -- never dispatch SAT for whatever
            # random sampling left undetected. Unlike the stuck-at loop,
            # random-fill here has no switched_to_sat guard (it is attempted
            # fresh every round), so this check must be unconditional on
            # new_random and re-evaluated every round; in practice it only
            # ever fires on round 1 since active_ids is non-empty and the
            # config value never changes mid-run.
            terminal = "RANDOM_ONLY"
            break

        with connect(effective_db_path) as conn:
            init_schema(conn)
            active_rows = _active_fault_rows(conn, campaign_id)
            active_ids = [
                int(row["id"]) for row in active_rows if int(row["id"]) not in x_bounded
            ]
        row_by_id: dict[int, Any] = {int(r["id"]): r for r in active_rows}

        # M1 (transition twin): grade each accepted launch/capture pair against
        # every still-undetected fault this round, then skip already-covered
        # faults instead of re-solving them. Mirrors the random branch.
        drop_sat = cfg.atpg.fault_drop_sat
        remaining = set(active_ids)

        # Parallel SAT dispatched lazily in waves of survivors, mirroring
        # run_progressive_native_atpg. No cone-size ordering or easy/hard
        # interleave here -- transition faults deliberately use enumeration
        # order (logged above). workers==1 leaves _parallel_results empty and
        # each survivor is solved serially in the body below (unchanged from
        # before this fix).
        _parallel_results: dict[int, tuple[str, dict]] = {}
        wave_size = max(cfg.atpg.workers, 1) * SAT_WAVE_FACTOR
        _wave_pos = 0
        _solve_hb = SolveHeartbeat(
            log,
            round_idx,
            len(active_ids),
            lambda: _live_detected(effective_db_path, campaign_id),
        )
        _solved_count = 0
        # Per-fault SAT outcome (timeout/unknown) for this round's reason report.
        _sat_outcomes: dict[int, str] = {}
        for fault_id in active_ids:
            if drop_sat and fault_id not in remaining:
                # Detected by an earlier pattern of the round: what its wave
                # solved for it is dropped unread.
                _parallel_results.pop(fault_id, None)
                continue
            if (
                _parallel
                and _executor is not None
                and fault_id not in _parallel_results
            ):
                # Build the next wave from survivors only, in active_ids
                # (enumeration) order.
                _wave_ids: list[int] = []
                while _wave_pos < len(active_ids) and len(_wave_ids) < wave_size:
                    _wfid = active_ids[_wave_pos]
                    _wave_pos += 1
                    if (not drop_sat) or (_wfid in remaining):
                        _wave_ids.append(_wfid)
                if _wave_ids:
                    _wave_args: list[Any] = [
                        (
                            "native_transition",
                            json_path,
                            effective_cell_map,
                            effective_db_path,
                            fid,
                            sorted(rejected_patterns.get(fid, set())),
                            tier_for(tiers, prior_timeout_count, fid).conflicts,
                            tier_for(tiers, prior_timeout_count, fid).seconds,
                            unsupported,
                            cfg.atpg.cone_restrict,
                            [],  # los_couple_ports: unused by native_transition
                            [],  # los_head_ports: unused by native_transition
                            list(bb_instances),
                            False,  # incremental: unused by native_transition
                        )
                        for fid in _wave_ids
                    ]
                    _wave_started = time.perf_counter()
                    try:
                        for _fid, _res, _slv in _executor.map(
                            solve_fault_worker, _wave_args
                        ):
                            _parallel_results[int(_fid)] = (_res, dict(_slv))
                            _solved_count += 1
                            _solve_hb.tick(_solved_count)
                    except BrokenProcessPool as _exc:
                        # A worker process DIED (typically OOM-killed). Fail
                        # loudly with the remedy rather than silently turning
                        # every remaining fault into UNKNOWN (see the
                        # matching guard in run_progressive_native_atpg). DB
                        # state written so far (detections, vectors) is kept.
                        _executor.shutdown(wait=False, cancel_futures=True)
                        raise RunnerError(
                            "parallel SAT worker process died mid-wave (likely "
                            "out-of-memory). Progress so far is saved; re-run "
                            "with fewer workers (atpg.workers) to cut "
                            "per-worker memory."
                        ) from _exc
                    except Exception as _exc:
                        log.warning(
                            "atpg   parallel wave error (%s); faults absent "
                            "from results will be treated as UNKNOWN",
                            _exc,
                        )
                    atpg_seconds += time.perf_counter() - _wave_started
            blocked = sorted(rejected_patterns.get(fault_id, set()))
            tier = tier_for(tiers, prior_timeout_count, fault_id)
            if _parallel_results:
                # pop, not get: each fault_id in active_ids is read exactly
                # once (this loop never revisits one), and a wave's results
                # can include a full SAT 'vector' assignment per detected
                # fault -- leaving consumed entries in the dict for the rest
                # of a large round accumulates real memory (profiled: this is
                # the dominant per-fault growth in the ATPG parent process,
                # not the SAT solver itself). Popping bounds _parallel_results
                # to roughly one wave's outstanding results instead of the
                # whole round's.
                _pre_res, _pre_slv = _parallel_results.pop(
                    fault_id, ("UNKNOWN", {"result": "UNKNOWN"})
                )
                solved = dict(_pre_slv)
                result = _pre_res
                ceiling.note(result, float(solved.get("solve_seconds", 0.0)))
            else:
                atpg_started = time.perf_counter()
                solved = dict(
                    core.solve_transition_fault_atpg(
                        json_path,
                        effective_cell_map,
                        effective_db_path,
                        fault_id,
                        blocked,
                        tier.conflicts,
                        tier.seconds,
                        unsupported,
                        bb_instances,
                        cfg.atpg.cone_restrict,
                    )
                )
                solve_seconds = time.perf_counter() - atpg_started
                atpg_seconds += solve_seconds
                result = str(solved["result"])
                ceiling.note(result, solve_seconds)
                _solved_count += 1
                _solve_hb.tick(_solved_count)
            if result == "SAT":
                stats.sat += 1
                launch = dict(solved["launch"])
                capture = dict(solved["capture"])
                stats.generated_vectors += 1
                key = transition_pattern_key(launch, capture, input_order)
                if key in seen_patterns:
                    rejected_patterns.setdefault(fault_id, set()).add(key)
                    round_tracker.sat_outcomes.append("protocol_no_progress")
                    stats.protocol_no_progress_rounds += 1
                    continue
                sim_started = time.perf_counter()
                # The X engine accepts a definite detection only (2).
                verified = (
                    core.verify_transition_candidate_x(
                        json_path,
                        effective_cell_map,
                        effective_db_path,
                        fault_id,
                        launch,
                        capture,
                        unsupported,
                        bb_instances,
                    )
                    == 2
                    if x_mode
                    else core.verify_transition_candidate(
                        json_path,
                        effective_cell_map,
                        effective_db_path,
                        fault_id,
                        launch,
                        capture,
                        unsupported,
                        bb_instances,
                    )
                )
                fault_sim_seconds += time.perf_counter() - sim_started
                if verified:
                    seen_patterns.add(key)
                    pairs.append((launch, capture))
                    stats.accepted_vectors += 1
                    vector_index = len(pairs)
                    sim_started = time.perf_counter()
                    newly = _accept_and_simulate_transition(
                        core,
                        json_path=json_path,
                        cell_map_path=effective_cell_map,
                        db_path=effective_db_path,
                        campaign_id=campaign_id,
                        run_id=run_id,
                        vector_source=vector_source,
                        launch=launch,
                        capture=capture,
                        input_order=input_order,
                        fault_ids=sorted(remaining) if drop_sat else [fault_id],
                        vector_index=vector_index,
                        unsupported=unsupported,
                        blackbox_instances=bb_instances,
                        sim_threads=sim_threads,
                    )
                    fault_sim_seconds += time.perf_counter() - sim_started
                    if drop_sat:
                        # Pure in-memory diff -- see the stuck-at loop's
                        # identical comment (run_progressive_native_atpg)
                        # for why this is safe and why the DB re-query it
                        # replaces was real, measured waste.
                        remaining.difference_update(newly)
                    round_tracker.sat_outcomes.append("SAT")
                else:
                    stats.rejected_candidates += 1
                    rejected_patterns.setdefault(fault_id, set()).add(key)
                    round_tracker.sat_outcomes.append("protocol_no_progress")
                    stats.protocol_no_progress_rounds += 1
            elif result == "POSSIBLE":
                # X engine: no pair detects this transition definitely, so it is
                # not a target again this run. The pair shows it for some value
                # of the unknowns; it is kept when the X engine grades it a
                # possible detection (the credit of [fault_model] possible_credit).
                stats.possible += 1
                round_tracker.sat_outcomes.append("POSSIBLE")
                x_bounded.add(fault_id)
                # Left undetected, it is reported as only possibly testable
                # (unknown_unresolved); a credited fault never reads it.
                _sat_outcomes[fault_id] = "possible"
                launch = dict(solved["launch"])
                capture = dict(solved["capture"])
                key = transition_pattern_key(launch, capture, input_order)
                if (
                    key not in seen_patterns
                    and core.verify_transition_candidate_x(
                        json_path,
                        effective_cell_map,
                        effective_db_path,
                        fault_id,
                        launch,
                        capture,
                        unsupported,
                        bb_instances,
                    )
                    >= 1
                ):
                    seen_patterns.add(key)
                    pairs.append((launch, capture))
                    stats.generated_vectors += 1
                    stats.accepted_vectors += 1
                    sim_started = time.perf_counter()
                    newly = _accept_and_simulate_transition(
                        core,
                        json_path=json_path,
                        cell_map_path=effective_cell_map,
                        db_path=effective_db_path,
                        campaign_id=campaign_id,
                        run_id=run_id,
                        vector_source=vector_source,
                        launch=launch,
                        capture=capture,
                        input_order=input_order,
                        fault_ids=(
                            sorted(remaining | {fault_id}) if drop_sat else [fault_id]
                        ),
                        vector_index=len(pairs),
                        unsupported=unsupported,
                        blackbox_instances=bb_instances,
                        sim_threads=sim_threads,
                    )
                    fault_sim_seconds += time.perf_counter() - sim_started
                    if drop_sat:
                        remaining.difference_update(newly)
                remaining.discard(fault_id)
            elif result == "UNSAT":
                stats.unsat += 1
                if blocked:
                    # UNSAT with this fault's own earlier tests blocked proves only
                    # that no other pattern pair tests it, not that it is redundant.
                    _sat_outcomes[fault_id] = "unknown"
                    round_tracker.sat_outcomes.append("UNKNOWN")
                elif unknown_twin and unknown_twin.testable(
                    core,
                    json_path=json_path,
                    cell_map=effective_cell_map,
                    db_path=effective_db_path,
                    fault_id=fault_id,
                    net_index=int(row_by_id[fault_id]["net_index"]),
                    conflict_limit=tier.conflicts,
                    timeout=tier.seconds,
                    unsupported=unsupported,
                    cone_restrict=cfg.atpg.cone_restrict,
                    transition=True,
                ):
                    core.mark_fault_blackbox_unresolved(effective_db_path, fault_id)
                else:
                    core.mark_fault_redundant(
                        effective_db_path, fault_id, redundancy_model
                    )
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
            possible = _possible_count(conn, campaign_id)
            active_rows_end = _active_fault_rows(conn, campaign_id)
            active_remaining = len(active_rows_end)
            active_ids_end = [int(row["id"]) for row in active_rows_end]
            coverage = data["coverage_percent"]

        _cov = coverage or 0.0
        log.info(
            "atpg   transition round %2d/%d  sat=%d unsat=%d timeout=%d"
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
            possible=possible,
            prev_possible=prev_possible,
            round_outcomes=round_tracker.sat_outcomes,
        ) and not _escalation_headroom(active_ids_end, prior_timeout_count, tiers):
            terminal = "STALLED"
            break

    if _executor is not None:
        _executor.shutdown(wait=False)

    log.info("atpg   transition terminated: %s", terminal)
    ceiling.warn()

    with connect(effective_db_path) as conn:
        init_schema(conn)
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
    captures = [capture for _launch, capture in pairs]
    return (
        VectorSet(vector_source, input_order, captures),
        stats,
        run_id,
        atpg_seconds,
        fault_sim_seconds,
    )
