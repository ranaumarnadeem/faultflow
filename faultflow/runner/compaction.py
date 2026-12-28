from __future__ import annotations

import logging
import random
import sqlite3
import time
from typing import Any, Callable, NamedTuple, Sequence

from faultflow.atpg import VectorSet
from faultflow.db import connect, init_schema, summary
from faultflow.db.sqlite import DEFAULT_POSSIBLE_CREDIT
from faultflow.runner.runner import RunnerError, _load_core
from faultflow.scan.site_resolution import fault_type_to_sa_code

log = logging.getLogger(__name__)


def _pattern(vector: dict[str, bool], input_order: list[str]) -> str:
    return "".join("1" if vector.get(name, False) else "0" for name in input_order)


def _decode(pattern: str, input_order: list[str]) -> dict[str, bool]:
    if len(pattern) != len(input_order):
        raise RunnerError(
            f"vector pattern length {len(pattern)} != {len(input_order)} PIs"
        )
    return {name: pattern[i] == "1" for i, name in enumerate(input_order)}


def _detected_fault_ids(conn: sqlite3.Connection, campaign_id: int) -> list[int]:
    rows = conn.execute(
        """
        SELECT id
        FROM faults
        WHERE campaign_id = ?
          AND status = 'detected'
          AND exclusion = 'none'
          AND collapsed_into IS NULL
        ORDER BY id
        """,
        (campaign_id,),
    ).fetchall()
    return [int(row["id"]) for row in rows]


class _FaultTarget(NamedTuple):
    fault_id: int
    net_index: int
    type_code: int


class ProtocolRegrade(NamedTuple):
    """The X engine's scan stuck-at compaction: the targets whose possible
    detection on the reduced view the full scan protocol decides, as the forward
    pass let it (scan.detection_pipeline.load_regrade), and that decision for a
    vector: ``grade(vector, fault_ids)`` -> (definitely, possibly detected)."""

    fault_ids: frozenset[int]
    grade: Callable[[dict[str, bool], set[int]], tuple[set[int], set[int]]]


class QStemCredit(NamedTuple):
    """Scan stuck-at compaction's scan-flop Q-stem targets, and the credit the
    forward pass gives one for a vector: ``viewed`` one the reduced view shows --
    the flops before it in the chain shift out through the stuck Q, so the unload
    may hide what the view shows --, ``capture`` one it doesn't, by the flop's
    captured value -- a stuck Q corrupts its own unload bit -- or the full protocol
    where that value is unknown, and ``protocol`` by the full scan protocol, as the
    forward pass graded its SAT target. Each is ``(vector, fault_ids)`` ->
    (definitely, possibly detected) (scan.detection_pipeline.q_stem_credit)."""

    fault_ids: frozenset[int]
    viewed: Callable[[dict[str, bool], set[int]], tuple[set[int], set[int]]]
    capture: Callable[[dict[str, bool], set[int]], tuple[set[int], set[int]]]
    protocol: Callable[[dict[str, bool], set[int]], tuple[set[int], set[int]]]


def _detected_fault_targets(
    conn: sqlite3.Connection,
    campaign_id: int,
    statuses: tuple[str, ...] = ("detected",),
) -> dict[int, _FaultTarget]:
    """Same WHERE clause as _detected_fault_ids, plus the (net_index, type)
    every compaction_detections_preloaded call needs. Loaded ONCE per
    compact_run* call and reused across every vector in its loop -- the C++
    side (atpg::detect_with_vector/detect_with_pair) does no DB access at all
    given these, unlike core.compaction_detections/compaction_pair_detections
    (which re-open the DB and re-fetch the whole target set on every call).
    The X engine's compaction also keeps its 'possible' faults."""
    marks = ", ".join("?" for _ in statuses)
    rows = conn.execute(
        f"""
        SELECT id, COALESCE(atpg_compiled_net_index, compiled_net_index) AS net_index,
               fault_type
        FROM faults
        WHERE campaign_id = ?
          AND status IN ({marks})
          AND exclusion = 'none'
          AND collapsed_into IS NULL
        ORDER BY id
        """,
        (campaign_id, *statuses),
    ).fetchall()
    return {
        int(row["id"]): _FaultTarget(
            int(row["id"]),
            int(row["net_index"]),
            fault_type_to_sa_code(str(row["fault_type"])),
        )
        for row in rows
    }


def _possible_fault_ids(conn: sqlite3.Connection, campaign_id: int) -> set[int]:
    rows = conn.execute(
        "SELECT id FROM faults WHERE campaign_id = ? AND status = 'possible' "
        "AND exclusion = 'none' AND collapsed_into IS NULL",
        (campaign_id,),
    ).fetchall()
    return {int(row["id"]) for row in rows}


def _compaction_targets(
    conn: sqlite3.Connection, campaign_id: int, unsupported: str
) -> tuple[dict[int, _FaultTarget], set[int]]:
    """The faults a compacted set must keep, and those of them only possibly
    detected: the X engine's ('+x' graph policy) keep their possible detections
    too, so their credit survives compaction."""
    if not unsupported.endswith("+x"):
        return _detected_fault_targets(conn, campaign_id), set()
    return (
        _detected_fault_targets(conn, campaign_id, ("detected", "possible")),
        _possible_fault_ids(conn, campaign_id),
    )


def _detector(
    core: Any,
    *,
    json_path: str,
    cell_map_path: str,
    input_order: list[str],
    targets_by_id: dict[int, _FaultTarget],
    possible_ids: set[int],
    unsupported: str,
    blackbox_instances: Sequence[str],
    protocol: ProtocolRegrade | None = None,
) -> Callable[[dict[str, bool], set[int]], set[int]]:
    """detect(vector, targets): the targets the vector keeps. Two-valued: the
    ones it detects. The X engine: a detected target only by a definite
    detection, a possible one by either kind -- and a possible detection on the
    view of one of ``protocol``'s targets is what the protocol finds instead."""
    blackbox = list(blackbox_instances)

    if unsupported.endswith("+x"):

        def detect_x(vector: dict[str, bool], targets: set[int]) -> set[int]:
            found = core.compaction_detections_preloaded_x(
                json_path,
                cell_map_path,
                vector,
                input_order,
                _triples(targets, targets_by_id),
                unsupported,
                blackbox,
            )
            definite = set(found["definite"])
            possible = set(found["possible"]) - definite
            decided = set() if protocol is None else possible & protocol.fault_ids
            if protocol is not None and decided:
                shown, maybe = protocol.grade(vector, decided)
                definite |= shown & decided
                possible = (possible - decided) | ((maybe - shown) & decided)
            return definite | (possible & possible_ids)

        return detect_x

    def detect(vector: dict[str, bool], targets: set[int]) -> set[int]:
        return set(
            core.compaction_detections_preloaded(
                json_path,
                cell_map_path,
                vector,
                input_order,
                _triples(targets, targets_by_id),
                unsupported,
                blackbox,
            )
        )

    return detect


def _keep_q_stem_credits(
    vectors: Sequence[dict[str, bool]],
    order: Sequence[int],
    kept: list[int],
    left: set[int],
    possible_ids: set[int],
    q_stems: QStemCredit,
    visible: Callable[[dict[str, bool], set[int]], set[int]] | None,
) -> tuple[list[int], set[int]]:
    """The reverse pass keeps a vector for what the reduced view shows. ``left``:
    the scan flops' Q-stems no vector shows both there and at the unload. Each is
    kept as the forward pass credited it -- by the flop's captured value, else by
    the full protocol: by a kept vector if one credits it, else by adding the
    first other vector of ``order`` that does. A detected target
    needs a definite credit, a possible one either; with a compactor, one a
    tester sees (``visible``). Returns (the kept vectors' indices, sorted; the
    targets no vector credits). With nothing left, the kept vectors are as they
    were."""
    keep = set(kept)
    left = set(left)
    for grade in (q_stems.capture, q_stems.protocol):
        for idx in sorted(order, key=lambda i: i not in keep):
            if not left:
                break
            definite, maybe = grade(vectors[idx], left)
            found = (definite | (maybe & possible_ids)) & left
            if found and visible is not None:
                found = visible(vectors[idx], found) & left
            if found:
                left -= found
                keep.add(idx)
    return sorted(keep), left


def _triples(
    fault_ids: set[int] | list[int], targets_by_id: dict[int, _FaultTarget]
) -> list[tuple[int, int, int]]:
    return [
        (t.fault_id, t.net_index, t.type_code)
        for t in (targets_by_id[fid] for fid in sorted(fault_ids))
    ]


def _insert_compacted_run(
    conn: sqlite3.Connection,
    raw_run_id: int,
    source: str,
    vector_count: int,
) -> int:
    # Copy the ATPG stat columns from the raw run so the report (which reads the
    # latest run by id) shows the real rounds/sat/unsat/terminal/coverage rather
    # than zeros. The timing columns are refreshed afterwards by
    # Runner._write_run_timings against the returned run id.
    conn.execute(
        """
        INSERT INTO runs(
            campaign_id, status, completed_at, vector_source, vector_count,
            initial_ff_state, atpg_generation_seconds, fault_simulation_seconds,
            total_sim_seconds, coverage, atpg_terminal_reason, atpg_rounds,
            atpg_sat, atpg_unsat, atpg_timeout, atpg_unknown,
            atpg_rejected_candidates, atpg_generated_vectors,
            atpg_accepted_vectors, protocol_no_progress_rounds, candidates_aborted)
        SELECT
            campaign_id, 'complete', CURRENT_TIMESTAMP, ?, ?,
            initial_ff_state, atpg_generation_seconds, fault_simulation_seconds,
            total_sim_seconds, coverage, atpg_terminal_reason, atpg_rounds,
            atpg_sat, atpg_unsat, atpg_timeout, atpg_unknown,
            atpg_rejected_candidates, atpg_generated_vectors,
            atpg_accepted_vectors, protocol_no_progress_rounds, candidates_aborted
        FROM runs
        WHERE id = ?
        """,
        (source, vector_count, raw_run_id),
    )
    return int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])


def _drop_spares(
    select: Callable[[list[int]], tuple[list[int], dict[int, set[int]]]],
    kept: list[int],
    last: Callable[[int], bool] = lambda index: False,
) -> tuple[list[int], dict[int, set[int]]]:
    """The ``kept`` patterns of a reverse pass without those the others make spare:
    ``select`` keeps the set again from them alone, in forward order -- a pattern an
    earlier one, chosen after it, made spare goes --, then with the one kept for the
    most targets first, the ``last`` ones after the others: only for what those leave.
    Returns ``select``'s answer: ``select(order)`` -> (the kept indices, sorted; what
    each is kept for), the first of ``order`` first. Every target one of ``kept`` keeps
    is kept again, by the same grade."""
    fewer, kept_for = select(kept)
    fewer, kept_for = select(
        sorted(fewer, key=lambda i: (last(i), -len(kept_for.get(i, ())), i))
    )
    log.info("compact  spare patterns: %d -> %d", len(kept), len(fewer))
    return fewer, kept_for


def _merged_vectors(
    core: Any,
    detect: Callable[[dict[str, bool], set[int]], set[int]],
    contributions: Sequence[tuple[dict[str, bool], set[int]]],
    *,
    json_path: str,
    cell_map_path: str,
    input_order: list[str],
    targets_by_id: dict[int, _FaultTarget],
    unsupported: str,
    blackbox_instances: Sequence[str],
    pack_orders: int,
    threads: int,
) -> list[dict[str, bool]]:
    """Fewer vectors for the same detections: each of ``contributions`` (a kept
    vector and the targets it is kept for) cut to the inputs it needs for them
    (core.compaction_needed_inputs: the others can take any value), and those
    that agree on every input both need merged into one vector, every merge
    simulated (_pack_cubes). The fewest of ``pack_orders`` packing orders, the
    first the one that merged best on ISCAS-89 and picorv32a: most needed inputs
    first."""
    needed = core.compaction_needed_inputs(
        json_path,
        cell_map_path,
        [_pattern(vector, input_order) for vector, _ in contributions],
        input_order,
        [_triples(targets, targets_by_id) for _, targets in contributions],
        unsupported,
        list(blackbox_instances),
        threads,
    )
    cubes = [
        {
            "spec": {input_order[k]: bool(vector.get(input_order[k])) for k in inputs},
            "vector": vector,
            "newly": targets,
        }
        for (vector, targets), inputs in zip(contributions, needed)
    ]
    orders = [2, 0, 1, *range(3, pack_orders)][: max(1, pack_orders)]
    packings = (_pack_cubes(detect, _order_cubes(cubes, order)) for order in orders)
    return min(packings, key=len)


def compact_run(
    *,
    json_path: str,
    cell_map_path: str,
    db_path: str,
    campaign_id: int,
    run_id: int,
    vectors: VectorSet,
    unsupported: str,
    blackbox_instances: Sequence[str] = (),
    possible_credit: float = DEFAULT_POSSIBLE_CREDIT,
    visible: Callable[[dict[str, bool], set[int]], set[int]] | None = None,
    protocol: ProtocolRegrade | None = None,
    q_stems: QStemCredit | None = None,
    kept_out: list[int] | None = None,
    merge: bool = False,
    pack_orders: int = 1,
    threads: int = 0,
) -> tuple[VectorSet, int, int]:
    """Reverse-order fault-simulation static compaction.

    Produces a coverage-preserving subset of ``vectors`` and writes it as a new
    "compacted" run (the raw run is kept for provenance). Returns
    ``(compacted_vectors, new_run_id, raw_count)``. Coverage is unchanged because
    every fault detected by the full set is still detected by the kept subset
    (with the X engine, every possibly detected one still possibly detected).
    ``visible(vector, kept)``: of the targets a vector keeps, those it keeps as the
    campaign credited them -- a scan design's through its XOR compactor
    (detection_pipeline.compactor_visibility); None: every one.
    ``protocol``: the X engine's scan targets the forward pass let the full
    protocol decide (detection_pipeline.load_regrade), decided the same way here.
    ``q_stems``: a scan design's flop Q-stems; one the view shows is kept by a
    vector whose unload shows it too, one it shows under no such vector as the
    forward pass credited it (detection_pipeline.q_stem_credit,
    _keep_q_stem_credits).
    ``kept_out``: filled with the indices in ``vectors`` of the kept vectors, in
    order (a scan run's exported patterns are cut to them); a merged vector's is
    past the last of them, the merged ones ending the compacted set.
    ``merge``: a scan run's dynamic compaction. The kept vectors are merged where
    the inputs they need agree (_merged_vectors; ``pack_orders`` orders tried, on
    ``threads`` threads), then the same reverse pass keeps the set again from the
    merged vectors and the raw ones, every credit as above: whatever merging lost
    a raw vector gives back. The smaller of the two sets is written, without its
    spare vectors (_drop_spares).
    """
    raw_count = vectors.count
    input_order = vectors.input_order
    if raw_count == 0:
        return vectors, run_id, raw_count

    core = _load_core()
    if core is None:
        raise RunnerError(
            "C++ extension _faultflow_core is required for compaction. "
            "Run: cmake --build build -- -j2"
        )

    started = time.perf_counter()
    with connect(db_path) as conn:
        init_schema(conn)
        targets_by_id, possible_ids = _compaction_targets(
            conn, campaign_id, unsupported
        )
    detect = _detector(
        core,
        json_path=json_path,
        cell_map_path=cell_map_path,
        input_order=input_order,
        targets_by_id=targets_by_id,
        possible_ids=possible_ids,
        unsupported=unsupported,
        blackbox_instances=blackbox_instances,
        protocol=protocol,
    )

    candidates = list(vectors.vectors)

    def select(order: list[int]) -> tuple[list[int], dict[int, set[int]]]:
        """Of the candidates in ``order``, the ones kept going through them in that
        order, as sorted indices, and what each is kept for on the view."""
        remaining = set(targets_by_id)
        kept: list[int] = []
        kept_for: dict[int, set[int]] = {}
        for idx in order:
            if not remaining:
                # Everything is already covered by a kept vector; every one left
                # is redundant.
                break
            detected = detect(candidates[idx], remaining)
            if q_stems is not None and detected & q_stems.fault_ids:
                viewed = detected & q_stems.fault_ids
                definite, maybe = q_stems.viewed(candidates[idx], viewed)
                detected = (detected - viewed) | definite | (maybe & possible_ids)
            if visible is not None:
                detected = visible(candidates[idx], set(detected) & remaining)
            newly = set(detected) & remaining
            if newly:
                kept.append(idx)
                kept_for[idx] = newly
                remaining -= newly
        kept.sort()
        if q_stems is not None and remaining & q_stems.fault_ids:
            before = len(kept)
            kept, uncredited = _keep_q_stem_credits(
                candidates,
                order,
                kept,
                remaining & q_stems.fault_ids,
                possible_ids,
                q_stems,
                visible,
            )
            if len(kept) > before:
                log.info(
                    "compact  +%d vectors for scan flops' Q-stem credits the view "
                    "doesn't show",
                    len(kept) - before,
                )
            if uncredited:
                log.warning(
                    "compact  %d scan flops' Q-stem credits are reproduced by no "
                    "vector",
                    len(uncredited),
                )
        return kept, kept_for

    kept_indices, kept_for = select(list(range(raw_count - 1, -1, -1)))
    if merge and len(kept_for) > 1:
        merged = _merged_vectors(
            core,
            detect,
            [(candidates[i], targets) for i, targets in kept_for.items()],
            json_path=json_path,
            cell_map_path=cell_map_path,
            input_order=input_order,
            targets_by_id=targets_by_id,
            unsupported=unsupported,
            blackbox_instances=blackbox_instances,
            pack_orders=pack_orders,
            threads=threads,
        )
        candidates += merged
        with_merged, _ = select(list(range(len(candidates) - 1, -1, -1)))
        log.info(
            "compact  merging: %d -> %d vectors", len(kept_indices), len(with_merged)
        )
        if len(with_merged) < len(kept_indices):
            kept_indices = with_merged
        kept_indices, _ = _drop_spares(select, kept_indices)
    kept_vectors = [candidates[i] for i in kept_indices]
    if kept_out is not None:
        kept_out[:] = kept_indices

    source = f"compacted_{vectors.source}"
    patterns = [_pattern(vector, input_order) for vector in kept_vectors]
    with connect(db_path) as conn:
        init_schema(conn)
        with conn:
            new_run_id = _insert_compacted_run(conn, run_id, source, len(kept_vectors))
    if patterns:
        core.append_vectors(db_path, campaign_id, new_run_id, source, patterns, 1)

    with connect(db_path) as conn:
        init_schema(conn)
        coverage = summary(
            conn, campaign_id=campaign_id, possible_credit=possible_credit
        )["coverage_percent"]

    log.info(
        "compact  %d -> %d vectors  (-%d)  %.2fs  coverage=%.3f%%",
        raw_count,
        len(kept_vectors),
        raw_count - len(kept_vectors),
        time.perf_counter() - started,
        float(coverage or 0.0),
    )
    return VectorSet(source, input_order, kept_vectors), new_run_id, raw_count


# A vector detecting more than this many new faults is dense (few don't-cares,
# rarely merges) — kept fully specified to bound the X-extraction sim cost; only
# sparse patterns (the hard SAT-targeted faults) are X-extracted and packed.
_DYNAMIC_DENSE_FAULTS = 8


def _extract_cube(
    detect, vector: dict[str, bool], input_order: list[str], targets: set[int]
) -> dict[str, bool]:
    """The specified-bit subset of ``vector`` that still detects ``targets``.

    A PI is a don't-care iff ``targets`` stay detected for BOTH its values (other
    bits held at ``vector``); such bits are dropped. Returns specified bits only
    ({name: bool}). 2 sims per PI — called only for sparse patterns.
    """
    spec: dict[str, bool] = {}
    for name in input_order:
        v_lo = dict(vector)
        v_lo[name] = False
        v_hi = dict(vector)
        v_hi[name] = True
        if targets.issubset(detect(v_lo, targets)) and targets.issubset(
            detect(v_hi, targets)
        ):
            continue  # don't-care
        spec[name] = bool(vector.get(name, False))
    return spec


def _cubes_compatible(a: dict[str, bool], b: dict[str, bool]) -> bool:
    """True iff no PI is specified in both cubes with conflicting values."""
    return all(b[name] == a[name] for name in b if name in a)


def _pack_cubes(detect, cubes: list[dict]) -> list[dict[str, bool]]:
    """Greedy best-fit cube merge over ``cubes`` in the given order; every merge is
    re-simulation-verified (members stay detected). Returns the packed vectors.
    Does NOT mutate the input cubes, so the same list can be packed under several
    orders. Each ``cube`` is ``{"spec": {name:bool}, "vector": {name:bool},
    "newly": set[int]}``.
    """
    open_cubes: list[dict] = []
    for cube in cubes:
        spec = cube["spec"]
        newly = cube["newly"]
        placed = False
        for oc in open_cubes:
            if not _cubes_compatible(oc["spec"], spec):
                continue
            trial = dict(oc["vector"])
            trial.update(spec)
            members = oc["members"] | newly
            if members.issubset(detect(trial, members)):
                oc["vector"] = trial
                oc["spec"] = {**oc["spec"], **spec}
                oc["members"] = members
                placed = True
                break
        if not placed:
            # Standalone: the original (fully-specified) vector detects newly.
            open_cubes.append(
                {
                    "spec": dict(spec),
                    "members": set(newly),
                    "vector": dict(cube["vector"]),
                }
            )
    return [oc["vector"] for oc in open_cubes]


def _order_cubes(cubes: list[dict], order_idx: int) -> list[dict]:
    """Cube processing order for a packing pass (PO-DTC: the order secondaries are
    tried changes how many fit). 0 = as-selected (the M3 default, so the kept best
    is always <= single-order); 1 = most don't-cares first; 2 = fewest first;
    >=3 = seeded shuffles (deterministic)."""
    if order_idx == 0:
        return list(cubes)
    if order_idx == 1:
        return sorted(cubes, key=lambda c: len(c["spec"]))
    if order_idx == 2:
        return sorted(cubes, key=lambda c: -len(c["spec"]))
    shuffled = list(cubes)
    random.Random(order_idx).shuffle(shuffled)
    return shuffled


def compact_run_dynamic(
    *,
    json_path: str,
    cell_map_path: str,
    db_path: str,
    campaign_id: int,
    run_id: int,
    vectors: VectorSet,
    unsupported: str,
    pack_orders: int = 1,
    blackbox_instances: Sequence[str] = (),
    possible_credit: float = DEFAULT_POSSIBLE_CREDIT,
) -> tuple[VectorSet, int, int]:
    """Dynamic compaction via sim-verified cube packing.

    Selects the contributing vectors (reverse-order, like ``compact_run``),
    X-extracts each sparse vector's don't-cares, then greedily merges compatible
    cubes — RE-SIMULATING every merge to confirm all member faults stay detected.
    With ``pack_orders > 1`` (PO-DTC, M4) the cube merge is tried under several
    orders and the fewest-vector result is kept; the cubes are X-extracted ONCE
    and reused across orders. Produces NEW packed patterns, fewer than reverse when
    don't-cares allow. Coverage is preserved by construction (fault status is
    untouched; every packed pattern's members are sim-verified). Falls back to
    ``compact_run`` if packing fails to beat it or yields an invalid set, so
    dynamic is always <= reverse and always correct.
    """
    raw_count = vectors.count
    input_order = vectors.input_order
    if raw_count == 0:
        return vectors, run_id, raw_count

    core = _load_core()
    if core is None:
        raise RunnerError(
            "C++ extension _faultflow_core is required for compaction. "
            "Run: cmake --build build -- -j2"
        )

    started = time.perf_counter()
    with connect(db_path) as conn:
        init_schema(conn)
        targets_by_id, possible_ids = _compaction_targets(
            conn, campaign_id, unsupported
        )
        all_detected = set(targets_by_id)
    detect = _detector(
        core,
        json_path=json_path,
        cell_map_path=cell_map_path,
        input_order=input_order,
        targets_by_id=targets_by_id,
        possible_ids=possible_ids,
        unsupported=unsupported,
        blackbox_instances=blackbox_instances,
    )

    # 1. Contributing vectors (same selection as reverse), each with the faults it
    #    newly covers.
    remaining = set(all_detected)
    contributions: list[tuple[dict[str, bool], set[int]]] = []
    for idx in range(raw_count - 1, -1, -1):
        if not remaining:
            break
        vector = vectors.vectors[idx]
        newly = detect(vector, remaining) & remaining
        if newly:
            contributions.append((vector, newly))
            remaining.difference_update(newly)

    # 2. X-extract a cube per sparse contribution ONCE (the expensive, order-
    #    independent step). Dense patterns (>threshold faults) stay fully specified
    #    so they never merge and stand alone, exactly as reverse would keep them.
    cubes: list[dict] = []
    for vector, newly in contributions:
        if len(newly) > _DYNAMIC_DENSE_FAULTS:
            spec = {name: bool(vector.get(name, False)) for name in input_order}
        else:
            spec = _extract_cube(detect, vector, input_order, newly)
        cubes.append({"spec": spec, "vector": dict(vector), "newly": set(newly)})

    # 3. Pack under several orders (PO-DTC); keep the fewest-vector result. Order 0
    #    is the single-order default, so the kept result is always <= single-order.
    best: list[dict[str, bool]] | None = None
    for order_idx in range(max(1, pack_orders)):
        candidate = _pack_cubes(detect, _order_cubes(cubes, order_idx))
        if best is None or len(candidate) < len(best):
            best = candidate
    packed = best if best is not None else []

    # 4. Safety net: the packed set must detect every originally-detected fault and
    #    be no larger than reverse; otherwise fall back to the proven reverse result.
    packed_detected: set[int] = set()
    for vector in packed:
        packed_detected |= detect(vector, all_detected)
    if not all_detected.issubset(packed_detected) or len(packed) > len(contributions):
        log.info("compact(dynamic)  packing did not beat reverse; falling back")
        return compact_run(
            json_path=json_path,
            cell_map_path=cell_map_path,
            db_path=db_path,
            campaign_id=campaign_id,
            run_id=run_id,
            vectors=vectors,
            unsupported=unsupported,
            blackbox_instances=blackbox_instances,
            possible_credit=possible_credit,
        )

    # 5. Write the packed set as a new compacted run (mirrors compact_run).
    source = f"compacted_{vectors.source}"
    patterns = [_pattern(vector, input_order) for vector in packed]
    with connect(db_path) as conn:
        init_schema(conn)
        with conn:
            new_run_id = _insert_compacted_run(conn, run_id, source, len(packed))
    if patterns:
        core.append_vectors(db_path, campaign_id, new_run_id, source, patterns, 1)

    with connect(db_path) as conn:
        init_schema(conn)
        coverage = summary(
            conn, campaign_id=campaign_id, possible_credit=possible_credit
        )["coverage_percent"]

    log.info(
        "compact(dynamic)  %d -> %d vectors  (-%d)  %.2fs  coverage=%.3f%%",
        raw_count,
        len(packed),
        raw_count - len(packed),
        time.perf_counter() - started,
        float(coverage or 0.0),
    )
    return VectorSet(source, input_order, packed), new_run_id, raw_count


def compact_run_transition(
    *,
    json_path: str,
    cell_map_path: str,
    db_path: str,
    campaign_id: int,
    run_id: int,
    vectors: VectorSet,
    unsupported: str,
    blackbox_instances: Sequence[str] = (),
    possible_credit: float = DEFAULT_POSSIBLE_CREDIT,
) -> tuple[VectorSet, int, int]:
    """Reverse-order TWO-FRAME (transition) static compaction.

    Each test is a (launch, capture) pair: capture frames are in ``vectors``,
    launch frames are read from the DB ``vectors.launch_pattern`` column for this
    run. Re-grading uses the qualified two-frame transition sim (the same engine
    that detected the faults), so coverage is preserved. Kept pairs are written to
    a new compacted run with both columns populated. With the X engine ('+x'
    graph policy) a detected target is kept by a definite detection and a possibly
    detected one by either kind, as compact_run does.
    """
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
        targets_by_id, possible_ids = _compaction_targets(
            conn, campaign_id, unsupported
        )
        remaining: set[int] = set(targets_by_id)
    pairs = [
        (
            _decode(str(row["launch_pattern"]), input_order),
            _decode(str(row["pattern"]), input_order),
        )
        for row in rows
    ]
    raw_count = len(pairs)
    if raw_count == 0:
        return vectors, run_id, raw_count

    core = _load_core()
    if core is None:
        raise RunnerError(
            "C++ extension _faultflow_core is required for compaction. "
            "Run: cmake --build build -- -j2"
        )

    def detect(
        launch: dict[str, bool], capture: dict[str, bool], targets: set[int]
    ) -> set[int]:
        triples = _triples(targets, targets_by_id)
        if unsupported.endswith("+x"):
            found = core.compaction_pair_detections_preloaded_x(
                json_path,
                cell_map_path,
                launch,
                capture,
                input_order,
                triples,
                unsupported,
                list(blackbox_instances),
            )
            return set(found["definite"]) | (set(found["possible"]) & possible_ids)
        return set(
            core.compaction_pair_detections_preloaded(
                json_path,
                cell_map_path,
                launch,
                capture,
                input_order,
                triples,
                unsupported,
                list(blackbox_instances),
            )
        )

    started = time.perf_counter()
    kept_indices: list[int] = []
    for idx in range(raw_count - 1, -1, -1):
        if not remaining:
            break
        launch, capture = pairs[idx]
        detected = detect(launch, capture, remaining)
        newly = [fid for fid in sorted(detected) if fid in remaining]
        if newly:
            kept_indices.append(idx)
            remaining.difference_update(newly)
    kept_indices.sort()
    kept_pairs = [pairs[i] for i in kept_indices]

    source = f"compacted_{vectors.source}"
    capture_patterns = [_pattern(capture, input_order) for _l, capture in kept_pairs]
    launch_patterns = [_pattern(launch, input_order) for launch, _c in kept_pairs]
    with connect(db_path) as conn:
        init_schema(conn)
        with conn:
            new_run_id = _insert_compacted_run(conn, run_id, source, len(kept_pairs))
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
            conn, campaign_id=campaign_id, possible_credit=possible_credit
        )["coverage_percent"]

    log.info(
        "compact  %d -> %d transition pairs  (-%d)  %.2fs  coverage=%.3f%%",
        raw_count,
        len(kept_pairs),
        raw_count - len(kept_pairs),
        time.perf_counter() - started,
        float(coverage or 0.0),
    )
    kept_captures = [capture for _l, capture in kept_pairs]
    return VectorSet(source, input_order, kept_captures), new_run_id, raw_count
