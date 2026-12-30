from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Sequence
from typing import Any, cast

from faultflow.config import FaultflowConfig
from faultflow.db import (
    CAMPAIGN_TYPE_SCAN_BYPASS,
    SCAN_CAMPAIGN_TYPES,
    latest_campaign_id,
    summary,
)
from faultflow.db.sqlite import DEFAULT_POSSIBLE_CREDIT

# The coverage schema ships with the package; resolve it relative to this file so
# validation works from ANY working directory. A cwd-relative Path("schemas/...")
# crashed every coverage-producing command (sim/intest/extest/project) whenever it
# was run from outside the repo root -- after the ATPG had already completed.
_SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schemas/coverage.schema.json"


class CoverageError(RuntimeError):
    pass


def _fingerprint(conn: sqlite3.Connection, campaign_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM campaigns WHERE id = ?",
        (campaign_id,),
    ).fetchone()
    return dict(row) if row is not None else {}


def _per_node(
    conn: sqlite3.Connection,
    campaign_id: int,
    possible_credit: float = DEFAULT_POSSIBLE_CREDIT,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT
          net_id,
          MIN(net_name) AS net_name,
          COUNT(*) AS total_faults,
          SUM(CASE WHEN status = 'detected' THEN 1 ELSE 0 END) AS detected,
          SUM(CASE WHEN status = 'undetected' AND exclusion = 'none'
                    AND collapsed_into IS NULL THEN 1 ELSE 0 END) AS undetected,
          SUM(CASE WHEN status = 'possible' AND exclusion = 'none'
                    AND collapsed_into IS NULL THEN 1 ELSE 0 END) AS possible,
          SUM(CASE WHEN collapsed_into IS NOT NULL THEN 1 ELSE 0 END) AS collapsed,
          SUM(CASE WHEN exclusion != 'none' THEN 1 ELSE 0 END) AS excluded
        FROM faults
        WHERE campaign_id = ?
        GROUP BY net_id
        ORDER BY net_id
        """,
        (campaign_id,),
    ).fetchall()
    nodes: list[dict[str, Any]] = []
    for row in rows:
        total = int(row["total_faults"] or 0)
        detected = int(row["detected"] or 0)
        possible = int(row["possible"] or 0)
        eligible = total - int(row["collapsed"] or 0) - int(row["excluded"] or 0)
        credited = detected + possible * possible_credit / 100.0
        coverage = None if eligible == 0 else 100.0 * credited / eligible
        node: dict[str, Any] = {
            "net_id": int(row["net_id"]),
            "net_name": row["net_name"],
            "total_faults": total,
            "detected": detected,
            "undetected": int(row["undetected"] or 0),
            "collapsed": int(row["collapsed"] or 0),
            "excluded": int(row["excluded"] or 0),
            "coverage_percent": coverage,
        }
        if possible:
            # The X engine's possibly detected faults (credited in coverage).
            node["possible"] = possible
        nodes.append(node)
    return nodes


def _possible_faults(
    conn: sqlite3.Connection, campaign_id: int
) -> list[dict[str, Any]]:
    """The faults the X engine only possibly detected: the good output known,
    the faulty one unknown, never a definite difference."""
    rows = conn.execute(
        """
        SELECT id, net_id, net_name, fault_type, fault_site_key
        FROM faults
        WHERE campaign_id = ?
          AND status = 'possible'
          AND exclusion = 'none'
          AND collapsed_into IS NULL
        ORDER BY net_id, fault_type
        """,
        (campaign_id,),
    ).fetchall()
    return [
        {
            "id": int(row["id"]),
            "net_id": int(row["net_id"]),
            "net_name": row["net_name"],
            "fault_type": row["fault_type"],
            "fault_site_key": row["fault_site_key"],
        }
        for row in rows
    ]


def _blackbox_boundary(
    fp: dict[str, Any],
    blackbox_instances: tuple[str, ...],
    unknown_cells: Sequence[str] = (),
) -> str:
    """How a blackboxed instance's boundary was modeled -- a documented coverage
    assumption. A scan campaign models it opaque: its inputs are unobserved,
    and its outputs are whatever blackbox_output_values says -- unknown by
    default, so no observation point they reach gets credit (scan.x_mask).
    The scan protocol can neither set a memory's outputs, know them, nor
    observe its inputs -- an IEEE 1500 wrapper's EXTEST (scan_extest) no more
    than any other scan test. A combinational campaign models it as a test
    interface (inputs observable, outputs controllable), parallel to scan
    pseudo-PI/PO. Unknown cells (unsupported_cells = blackbox) are opaque in
    every campaign: nothing their outputs reach is observed, and their inputs
    are not."""
    if not blackbox_instances:
        return "opaque" if unknown_cells else "none"
    scan = fp.get("campaign_type") in SCAN_CAMPAIGN_TYPES
    return "opaque" if scan else "pseudo_port"


def _policy(
    fp: dict[str, Any],
    blackbox_instances: tuple[str, ...] = (),
    blackbox_output_values: tuple[tuple[str, str], ...] = (),
    unknown_cells: Sequence[str] = (),
    engine: str = "two_valued",
    possible_credit: float = DEFAULT_POSSIBLE_CREDIT,
) -> dict[str, Any]:
    policy: dict[str, Any] = {
        "unsupported_cells": fp.get("unsupported_cells", "fail"),
        "include_clock_faults": bool(fp.get("include_clock_faults", 0)),
        "include_reset_faults": bool(fp.get("include_reset_faults", 0)),
        "collapsing": bool(fp.get("collapsing", 0)),
        "blackbox_instances": list(blackbox_instances),
        "blackbox_boundary": _blackbox_boundary(fp, blackbox_instances, unknown_cells),
    }
    if policy["unsupported_cells"] == "blackbox":
        # The cells left out of the model: their outputs unknown everywhere.
        policy["unknown_cells"] = sorted(unknown_cells)
    if policy["blackbox_boundary"] == "opaque":
        # What each opaque blackbox's outputs hold in the scan test: "x"
        # (unknown) or "0" ([blackbox] output_value).
        policy["blackbox_output_values"] = dict(blackbox_output_values)
    if engine != "two_valued":
        # The X engine: x/z bits unknown, and each possibly detected fault
        # credited this percent of a detection.
        policy["engine"] = engine
        policy["possible_credit_percent"] = possible_credit
    if fp.get("campaign_type") == CAMPAIGN_TYPE_SCAN_BYPASS:
        # Through the compression bypass: the chip as if it had no decompressor
        # and no compactor.
        policy["scan_access"] = "bypass"
    return policy


def _sat_outcomes(conn: sqlite3.Connection, campaign_id: int) -> dict[int, str]:
    """Per-fault SAT outcome (timeout/unknown) recorded during ATPG, if the
    side table exists (it may not on a pre-feature database)."""
    exists = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='fault_sat_outcome'"
        ).fetchone()
        is not None
    )
    if not exists:
        return {}
    return {
        int(row["fault_id"]): str(row["outcome"])
        for row in conn.execute(
            "SELECT fault_id, outcome FROM fault_sat_outcome WHERE campaign_id = ?",
            (campaign_id,),
        )
    }


def _undetected_reason(
    protocol_unresolved: bool,
    compression_unresolved: bool,
    compaction_unresolved: bool,
    sat_outcome: str | None,
    blackbox_unresolved: bool = False,
    hold_unresolved: bool = False,
) -> str:
    """Classify an undetected fault. protocol_unresolved (the simulator could not
    resolve it) is structural; compression_unresolved means no load the scan
    decompressor can make tests the fault, though a test exists (SAT UNSAT
    through the decompressor, not without it -- see the UNSAT branch of
    detection_pipeline.run_progressive_scan_atpg; Tessent's AU.EDT) --
    compaction_unresolved means every witness SAT could find detected this
    fault through the real, uncompacted scan-out ports, but its diff aliased
    to zero at every compacted output bit, every cycle (see
    detection_pipeline._is_compaction_only_rejected) -- both mean the fault
    genuinely has a functional test, it's just not deliverable/observable
    through the compressor/compactor, so it stays counted as undetected
    rather than excluded; blackbox_unresolved means it has a test only if a
    blackbox (memory) could be driven or observed, which no scan test can do
    (see detection_pipeline._twin_result; Tessent's AU.BB), and
    hold_unresolved that it has one only if the scan flops' resets, held
    inactive, or the [scan] hold inputs, and the non-scan flops they keep in
    reset, were free (Tessent's AU.PC), both counted the same way;
    a recorded SAT verdict gives timeout/unknown, or (the X engine) possible --
    unknown_unresolved: a test shows it only for some value of an unknown no test
    sets (a latch's or loop's state, a floating bus, an x bit); no record at all
    means it was never SAT-attempted (or its pattern was rejected without a
    verdict). Tier C refines the residue into structurally_uncontrollable."""
    if protocol_unresolved:
        return "structurally_unresolved"
    if compression_unresolved:
        return "compression_unresolved"
    if compaction_unresolved:
        return "compaction_unresolved"
    if blackbox_unresolved:
        return "blackbox_unresolved"
    if hold_unresolved:
        return "hold_unresolved"
    if sat_outcome == "possible":
        return "unknown_unresolved"
    if sat_outcome == "timeout":
        return "sat_timeout"
    if sat_outcome == "unknown":
        return "solver_unknown"
    return "never_attempted"


def _undetected_faults(
    conn: sqlite3.Connection, campaign_id: int
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT id, net_id, net_name, fault_type, fault_site_key,
               protocol_unresolved, compression_unresolved, compaction_unresolved,
               blackbox_unresolved, hold_unresolved
        FROM faults
        WHERE campaign_id = ?
          AND status = 'undetected'
          AND exclusion = 'none'
          AND collapsed_into IS NULL
        ORDER BY net_id, fault_type
        """,
        (campaign_id,),
    ).fetchall()
    outcomes = _sat_outcomes(conn, campaign_id)
    faults: list[dict[str, Any]] = []
    for row in rows:
        po = bool(row["protocol_unresolved"])
        co = bool(row["compression_unresolved"])
        cao = bool(row["compaction_unresolved"])
        bbo = bool(row["blackbox_unresolved"])
        ho = bool(row["hold_unresolved"])
        sat_outcome = outcomes.get(int(row["id"]))
        fault: dict[str, Any] = {
            "id": int(row["id"]),
            "net_id": int(row["net_id"]),
            "net_name": row["net_name"],
            "fault_type": row["fault_type"],
            "fault_site_key": row["fault_site_key"],
            "protocol_unresolved": po,
            "compression_unresolved": co,
            "compaction_unresolved": cao,
            "blackbox_unresolved": bbo,
            "hold_unresolved": ho,
            "reason": _undetected_reason(po, co, cao, sat_outcome, bbo, ho),
        }
        if sat_outcome in ("timeout", "unknown"):
            fault["sat_outcome"] = sat_outcome
        faults.append(fault)
    return faults


def _reconvergent_stems(conn: sqlite3.Connection, campaign_id: int) -> list[int]:
    """The OpenTestability reconvergent stem Yosys net IDs persisted for the
    campaign (empty if preflight did not run / the side table is absent)."""
    exists = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='reconvergent_stems'"
        ).fetchone()
        is not None
    )
    if not exists:
        return []
    return [
        int(row["yosys_net_id"])
        for row in conn.execute(
            "SELECT yosys_net_id FROM reconvergent_stems WHERE campaign_id = ?",
            (campaign_id,),
        )
    ]


def _net_names_by_id(
    conn: sqlite3.Connection, campaign_id: int, net_ids: list[int]
) -> dict[int, str]:
    """Resolve Yosys net IDs to human-readable names via the faults table (a stem
    is a fault site, so its name is recorded there)."""
    names: dict[int, str] = {}
    # In chunks: SQLite refuses more than 32766 variables a statement.
    for start in range(0, len(net_ids), 900):
        chunk = net_ids[start : start + 900]
        placeholders = ",".join("?" * len(chunk))
        for row in conn.execute(
            "SELECT DISTINCT net_id, net_name FROM faults "
            f"WHERE campaign_id = ? AND net_id IN ({placeholders})",
            [campaign_id, *chunk],
        ):
            names[int(row["net_id"])] = str(row["net_name"])
    return names


def _annotate_structural_reasons(
    conn: sqlite3.Connection,
    cfg: FaultflowConfig,
    campaign_id: int,
    undetected: list[dict[str, Any]],
    unsupported_policy: str,
) -> None:
    """Best-effort: reclassify undetected faults the solver never resolved as
    ``structurally_uncontrollable`` when no PI/pseudo-PI structurally reaches the
    site (the solver can never justify it), and tag the site as its own bottleneck.
    Uses the native C++ cone reachability over the original netlist, so it is
    COMBINATIONAL-only (the scan reduced view needs different net indices). Wrapped
    so any failure -- no core extension, unreadable netlist -- silently leaves the
    Tier-A/B reasons intact; the report is never blocked."""
    candidates = [
        f
        for f in undetected
        if f["reason"]
        in ("never_attempted", "sat_hard", "sat_timeout", "solver_unknown")
    ]
    if not candidates:
        return
    try:
        from faultflow.runner.runner import _load_core

        core = _load_core()
        if core is None:
            return
        ids = [int(f["id"]) for f in candidates]
        net_by_id: dict[int, int] = {}
        # In chunks: SQLite refuses more than 32766 variables a statement.
        for start in range(0, len(ids), 900):
            chunk = ids[start : start + 900]
            placeholders = ",".join("?" * len(chunk))
            for r in conn.execute(
                "SELECT id, COALESCE(atpg_compiled_net_index, compiled_net_index) "
                f"AS idx FROM faults WHERE id IN ({placeholders})",
                chunk,
            ):
                net_by_id[int(r["id"])] = int(r["idx"])
        fault_ids = [fid for fid in ids if fid in net_by_id]
        if not fault_ids:
            return
        net_indices = [net_by_id[fid] for fid in fault_ids]
        stems = _reconvergent_stems(conn, campaign_id)
        reasons = core.compute_fault_structural_reasons(
            str(cfg.netlist),
            str(cfg.cell_lib),
            fault_ids,
            net_indices,
            unsupported_policy,
            list(cfg.blackbox_instances),
            stems,
        )
        by_id = {f["id"]: f for f in candidates}
        pending: list[tuple[dict[str, Any], int]] = []
        for fid in fault_ids:
            info = reasons.get(fid)
            if info is None:
                continue
            fault = by_id[fid]
            if not info.get("reachable_from_pi", True):
                # Uncontrollable: the site itself is the bottleneck.
                fault["reason"] = "structurally_uncontrollable"
                fault["bottleneck_net"] = fault["net_name"]
            else:
                # Controllable but SAT-hard: the reconvergent stem on its cone is
                # the test-point candidate (resolved to a name below).
                stem = int(info.get("bottleneck_yosys_id", -1) or -1)
                if stem >= 0:
                    pending.append((fault, stem))
        if pending:
            names = _net_names_by_id(
                conn, campaign_id, sorted({stem for _, stem in pending})
            )
            for fault, stem in pending:
                fault["bottleneck_net"] = names.get(stem, str(stem))
    except Exception:
        return


def _reason_summary(
    data: dict[str, Any], undetected: list[dict[str, Any]]
) -> dict[str, int]:
    """Breakdown of the coverage gap by reason — answers 'of what isn't detected,
    how much is provably redundant vs SAT-hard vs structural'. Redundant/collapsed/
    excluded come from the summary counts; the undetected split comes from the
    per-fault `reason`."""
    by_reason: dict[str, int] = {}
    for fault in undetected:
        key = str(fault.get("reason", "sat_hard"))
        by_reason[key] = by_reason.get(key, 0) + 1
    excluded = sum(
        int(data.get(k, 0))
        for k in (
            "excluded_blackbox",
            "excluded_clock",
            "excluded_reset",
            "excluded_scan",
            "excluded_scan_internal",
            "excluded_scan_chain",
            "excluded_cross_domain",
            "excluded_wbr_decoupled",
            "excluded_jtag",
            "excluded_wsp",
        )
    )
    summary = {
        "proven_redundant": int(data.get("redundant", 0)),
        "collapsed": int(data.get("collapsed", 0)),
        "excluded": excluded,
    }
    summary.update(by_reason)
    return summary


def _latest_run(conn: sqlite3.Connection, campaign_id: int) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT id, vector_source, vector_count, atpg_generation_seconds,
               fault_simulation_seconds, total_sim_seconds, coverage,
               atpg_terminal_reason, atpg_rounds, atpg_sat, atpg_unsat,
               atpg_timeout, atpg_unknown, atpg_rejected_candidates,
               atpg_generated_vectors, atpg_accepted_vectors,
               protocol_no_progress_rounds, candidates_aborted
        FROM runs
        WHERE campaign_id = ?
        ORDER BY id DESC
        LIMIT 1
        """,
        (campaign_id,),
    ).fetchone()
    return dict(row) if row is not None else {}


def _validate_report(report: dict[str, Any]) -> None:
    if not _SCHEMA_PATH.exists():
        raise CoverageError(f"missing coverage schema: {_SCHEMA_PATH}")
    try:
        from jsonschema import Draft202012Validator  # type: ignore[import-untyped]
    except ImportError:  # pragma: no cover - local fallback for minimal envs
        _validate_report_shape(report)
        return
    schema = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(report)


def _validate_report_shape(report: dict[str, Any]) -> None:
    required = {
        "metadata",
        "policy",
        "summary",
        "run",
        "per_node",
        "undetected_faults",
    }
    missing = required - set(report)
    if missing:
        raise CoverageError(f"coverage report missing keys: {sorted(missing)}")
    summary_required = {
        "total_raw_faults",
        "structural_eligible",
        "denominator",
        "detected",
        "undetected",
        "possible",
        "possible_credit_percent",
        "redundant",
        "collapsed",
        "excluded_blackbox",
        "excluded_clock",
        "excluded_reset",
        "excluded_scan",
        "excluded_scan_internal",
        "excluded_scan_chain",
        "excluded_cross_domain",
        "excluded_wbr_decoupled",
        "excluded_jtag",
        "excluded_wsp",
        "protocol_unresolved",
        "compression_unresolved",
        "compaction_unresolved",
        "blackbox_unresolved",
        "hold_unresolved",
        "fault_coverage_percent",
        "test_coverage_percent",
        "coverage_percent",
    }
    summary_missing = summary_required - set(report["summary"])
    if summary_missing:
        raise CoverageError(f"coverage summary missing keys: {sorted(summary_missing)}")
    if not isinstance(report["per_node"], list) or not isinstance(
        report["undetected_faults"], list
    ):
        raise CoverageError("coverage report node/fault sections must be arrays")


def _autombist_categories(
    conn: sqlite3.Connection,
    cfg: FaultflowConfig,
    campaign_id: int,
    campaign_type: str,
    jtag_detected: frozenset[int] | None = None,
) -> dict[str, Any] | None:
    """Coverage by autoMBIST instance category, for a netlist built from an
    autoMBIST manifest ([autombist] manifest). A scan campaign's fault sites
    name the scan ATPG view's nets and cells. With JTAG results, each category
    also counts scan and JTAG credit together."""
    if cfg.autombist_manifest is None:
        return None
    from faultflow.integrations.autombist import load_autombist_manifest
    from faultflow.integrations.autombist_coverage import (
        category_coverage,
        instance_categories,
    )

    netlist = cfg.netlist
    view = cfg.intermediate_dir / "scan_atpg_view.json"
    if campaign_type in ("scan", "scan_bypass") and view.exists():
        netlist = view
    return category_coverage(
        conn,
        campaign_id,
        netlist_json=netlist,
        cell_map_json=cfg.cell_lib,
        top=cfg.top,
        categories=instance_categories(load_autombist_manifest(cfg.autombist_manifest)),
        jtag_detected=jtag_detected,
    )


def _memory_instances(cfg: FaultflowConfig) -> list[str]:
    """The memory instances of the autoMBIST manifest ([autombist] manifest), which
    MBIST tests; none without a manifest."""
    if cfg.autombist_manifest is None:
        return []
    from faultflow.integrations.autombist import load_autombist_manifest
    from faultflow.integrations.autombist_coverage import instance_categories

    categories = instance_categories(load_autombist_manifest(cfg.autombist_manifest))
    return sorted(path for path, kind in categories.items() if kind == "memory")


def _category_lines(
    categories: dict[str, Any], jtag: bool, nonscan: bool = False
) -> list[str]:
    from faultflow.integrations.autombist_coverage import JTAG_CATEGORIES

    # hold_unresolved only where there may be some: non-scan cells, or a reset held.
    holds = nonscan or any(entry["hold_unresolved"] for entry in categories.values())
    lines = [
        "autombist categories (detected / denominator, blackbox_unresolved"
        + (", hold_unresolved):" if holds else "):")
    ]
    for name, entry in categories.items():
        percent = entry["coverage_percent"]
        line = (
            f"  {name:17s} {entry['detected']:6d} / {entry['denominator']:<6d} "
            f"{entry['blackbox_unresolved']:6d}  "
            + (f"{entry['hold_unresolved']:6d}  " if holds else "")
            + ("n/a" if percent is None else f"{percent:.3f}%")
        )
        if "combined_detected" in entry:
            combined = entry["combined_coverage_percent"]
            line += (
                f"  with jtag {entry['combined_detected']} / "
                f"{entry['combined_denominator']} "
                + ("n/a" if combined is None else f"{combined:.3f}%")
            )
        lines.append(line)
    if JTAG_CATEGORIES & set(categories) and nonscan:
        lines.append(
            "  note: the TAP and the IJTAG network run non-scan ([scan] "
            "nonscan_cells): scan leaves their faults to JTAG (excluded_jtag)"
            + (
                ", and ff.py jtag's network-integrity program graded them "
                "through TCK (with jtag)"
                if jtag
                else "; ff.py jtag grades them"
            )
        )
    elif JTAG_CATEGORIES & set(categories):
        lines.append(
            "  note: scan patterns graded the TAP and the IJTAG network (--scan-tap), "
            "though they are test instruments tested through TCK by ff.py jtag"
            + (
                ", whose network-integrity program graded them too (with jtag)"
                if jtag
                else "; ff.py jtag has not graded them"
            )
        )
    return lines


def _jtag_lines(jtag: dict[str, Any], combined: dict[str, Any]) -> list[str]:
    def percent(value: float | None) -> str:
        return "n/a" if value is None else f"{value:.3f}"

    lines = [
        f"jtag (TCK program, {jtag['tck_periods']} periods, "
        f"{len(jtag['tests'])} tests):",
        f"  graded:              {jtag['graded']}",
        f"  detected:            {jtag['detected']}",
        f"  detected_only_jtag:  {jtag['detected_only_by_jtag']}",
        f"  reset_path_ungraded: {jtag['reset_path_ungraded']}",
        f"  scan_redundant_conflicts: {len(jtag['scan_redundant_conflicts'])}",
        "combined (scan + jtag):",
        f"  denominator:         {combined['denominator']}",
        f"  detected:            {combined['detected']}",
        f"  redundant:           {combined['redundant']}",
        f"  fault_coverage_%:    {percent(combined['fault_coverage_percent'])}",
        f"  test_coverage_%:     {percent(combined['test_coverage_percent'])}",
    ]
    if "possible" in jtag:
        lines.insert(3, f"  possible:            {jtag['possible']}")
    if "possible" in combined:
        lines.append(
            f"  possible:            {combined['possible']}  (credited "
            f"{combined['possible_credit_percent']:g}% each)"
        )
    return lines


def _translate_scan_net_name(net_name: str) -> str:
    if net_name.startswith("__ppi_"):
        instance = net_name.removeprefix("__ppi_")
        return f"{instance}.Q"
    if net_name.startswith("__ppo_"):
        instance = net_name.removeprefix("__ppo_")
        return f"{instance}.D"
    return net_name


def write_reports(
    conn: sqlite3.Connection,
    cfg: FaultflowConfig,
    scan_context: dict[str, Any] | None = None,
    campaign_id: int | None = None,
    unknown_cells: Sequence[str] = (),
    suffix: str = "",
) -> tuple[Path, Path, dict[str, Any]]:
    """Write a campaign's coverage report, as JSON and as text. ``suffix`` is added to
    both files' names, for a campaign reported beside another one's."""
    cfg.ensure_workspace()
    top = cfg.top
    if campaign_id is None:
        campaign_type = "scan" if scan_context is not None else "comb"
        resolved = latest_campaign_id(conn, campaign_type)
        if resolved is None:
            raise CoverageError(f"no {campaign_type} campaign in database")
        campaign_id = resolved
    possible_credit = cfg.fault_model.possible_credit
    data = summary(conn, campaign_id=campaign_id, possible_credit=possible_credit)
    if data["denominator"] == 0:
        raise CoverageError("denominator is zero")
    invariant = (
        data["denominator"]
        + data.get("redundant", 0)
        + data["collapsed"]
        + data["excluded_blackbox"]
        + data["excluded_clock"]
        + data["excluded_reset"]
        + data["excluded_scan"]
        + data.get("excluded_cross_domain", 0)
        + data.get("excluded_wbr_decoupled", 0)
        + data.get("excluded_jtag", 0)
        + data.get("excluded_wsp", 0)
    )
    if data["total_raw_faults"] != invariant:
        raise CoverageError(
            "coverage denominator invariant failed: "
            f"total_raw_faults={data['total_raw_faults']} invariant={invariant}"
        )

    fp = _fingerprint(conn, campaign_id)
    fault_model = str(fp.get("fault_model", "stuck_at"))
    data["fault_model"] = fault_model
    per_node = _per_node(conn, campaign_id, possible_credit)
    undetected = _undetected_faults(conn, campaign_id)
    possible = _possible_faults(conn, campaign_id)
    if fault_model == "transition":
        # STR/STF reuse the SA0/SA1 fault rows; relabel for the transition report.
        _str_stf = {"sa0": "str", "sa1": "stf"}
        for fault in [*undetected, *possible]:
            ft = str(fault["fault_type"]).lower()
            fault["fault_type"] = _str_stf.get(ft, ft)
    if scan_context is not None:
        # Relabel reduced-view pseudo-ports (__ppi_/__ppo_) back to FF.Q / FF.D.
        for node in per_node:
            node["net_name"] = _translate_scan_net_name(str(node["net_name"]))
        for fault in [*undetected, *possible]:
            fault["net_name"] = _translate_scan_net_name(str(fault["net_name"]))
    else:
        # Combinational only: refine never-resolved faults into
        # structurally_uncontrollable via native cone reachability (best-effort).
        # The campaign's own graph (the X engine's builds another).
        policy_string = str(fp.get("unsupported_cells", "fail")) + (
            "+x" if cfg.simulation.engine == "x" else ""
        )
        _annotate_structural_reasons(conn, cfg, campaign_id, undetected, policy_string)

    report = {
        "metadata": {
            "top": top,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "faultflow_version": fp.get("faultflow_version", "pipeline-v1"),
            "yosys_version": fp.get("yosys_version", ""),
            "netlist_hash": fp.get("netlist_hash", ""),
            "cell_lib_hash": fp.get("cell_lib_hash", ""),
            "config_hash": fp.get("config_hash", ""),
            "template_hash": fp.get("template_hash", ""),
        },
        "policy": _policy(
            fp,
            cfg.blackbox_instances,
            cfg.blackbox_output_values,
            unknown_cells,
            engine=cfg.simulation.engine,
            possible_credit=possible_credit,
        ),
        "summary": data,
        "run": _latest_run(conn, campaign_id),
        "per_node": per_node,
        "reason_summary": _reason_summary(data, undetected),
        "undetected_faults": undetected,
    }
    if possible:
        report["possible_faults"] = possible
    if scan_context is not None:
        run = cast(dict[str, Any], report["run"])
        run["scan_mode"] = True
        run["scan_manifest_hash"] = scan_context.get("manifest_hash", "")
    from faultflow.jtag import store as jtag_store

    jtag_blocks = jtag_store.report_blocks(conn, campaign_id, data)
    jtag_detected: frozenset[int] | None = None
    if jtag_blocks is not None:
        report["jtag"], report["combined"] = jtag_blocks
        jtag_run = jtag_store.latest_run(conn, campaign_id)
        assert jtag_run is not None
        jtag_detected = jtag_store.detected_fault_ids(conn, int(jtag_run["id"]))
    from faultflow.wrap import wsp_grade

    wsp_block = wsp_grade.report_block(conn, campaign_id, data)
    if wsp_block is not None:
        report["wsp"] = wsp_block
    graded_by: dict[str, Any] | None = None
    if scan_context is not None:
        from faultflow.reporter.graded_by import graded_by_block

        graded_by = graded_by_block(
            conn, campaign_id, data, memories=_memory_instances(cfg)
        )
        report["graded_by"] = graded_by
    categories = _autombist_categories(
        conn, cfg, campaign_id, str(fp.get("campaign_type", "")), jtag_detected
    )
    if categories is not None:
        report["autombist_categories"] = categories
    wrapper = scan_context.get("wrapper") if scan_context is not None else None
    if wrapper is not None:
        from faultflow.wrap.report import wrapper_coverage

        report["wrapper"] = wrapper_coverage(
            conn,
            campaign_id,
            module=wrapper["module"],
            cell_map=wrapper["cell_map"],
            wrapper=wrapper["record"],
            mode=str(wrapper["mode"]),
        )
    _validate_report(report)
    run = cast(dict[str, Any], report["run"])
    json_path, txt_path = (
        path.with_stem(path.stem + suffix)
        for path in (cfg.coverage_json_path, cfg.coverage_report_path)
    )
    json_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    txt = [
        f"faultflow coverage report for {top}",
        f"fault_model:         {fault_model}",
    ]
    if scan_context is not None:
        txt.extend(
            [
                "scan_mode:           true",
                *(
                    ["scan_access:         bypass (the compression bypass)"]
                    if cfg.scan_bypass
                    else []
                ),
                "excluded_faults:     scan-cell-internal, scan-path-only (Q->SDI)",
                "",
            ]
        )
    txt.extend(
        [
            "",
            f"total_raw_faults:    {data['total_raw_faults']}",
            f"structural_eligible: {data['structural_eligible']}",
            f"denominator:         {data['denominator']}",
            f"detected:            {data['detected']}",
            f"undetected:          {data['undetected']}",
        ]
    )
    if cfg.simulation.engine == "x" or data.get("possible"):
        txt.append(
            f"possible:            {data['possible']}  (credited "
            f"{data['possible_credit_percent']:g}% each)"
        )
    txt.extend(
        [
            f"redundant:           {data.get('redundant', 0)}",
            f"collapsed:           {data['collapsed']}",
            f"excluded_blackbox:   {data['excluded_blackbox']}",
            f"excluded_clock:      {data['excluded_clock']}",
            f"excluded_reset:      {data['excluded_reset']}",
            f"excluded_scan:       {data['excluded_scan']}",
            f"excluded_scan_internal:{data['excluded_scan_internal']}",
            f"excluded_scan_chain:{data['excluded_scan_chain']}",
            f"excluded_cross_domain:{data.get('excluded_cross_domain', 0)}",
            f"excluded_wbr_decoupled:{data.get('excluded_wbr_decoupled', 0)}",
            f"excluded_jtag:       {data.get('excluded_jtag', 0)}",
            f"excluded_wsp:        {data.get('excluded_wsp', 0)}",
            f"protocol_unresolved: {data['protocol_unresolved']}",
            f"compression_unresolved: {data.get('compression_unresolved', 0)}",
            f"compaction_unresolved: {data.get('compaction_unresolved', 0)}",
            f"blackbox_unresolved: {data.get('blackbox_unresolved', 0)}",
            f"hold_unresolved:     {data.get('hold_unresolved', 0)}",
            f"fault_coverage_%:    {data['fault_coverage_percent']:.3f}",
            f"test_coverage_%:     {data['test_coverage_percent']:.3f}",
            f"coverage_percent:    {data['coverage_percent']:.3f}",
            "",
            "run:",
            f"vector_source:       {run.get('vector_source', '')}",
            f"vector_count:        {run.get('vector_count', 0)}",
            "atpg_seconds:        "
            f"{float(run.get('atpg_generation_seconds', 0.0)):.3f}",
            "fault_sim_seconds:   "
            f"{float(run.get('fault_simulation_seconds', 0.0)):.3f}",
            "total_sim_seconds:   " f"{float(run.get('total_sim_seconds', 0.0)):.3f}",
            f"atpg_terminal:       {run.get('atpg_terminal_reason', '') or 'n/a'}",
            f"atpg_rounds:         {run.get('atpg_rounds', 0)}",
            f"atpg_sat:            {run.get('atpg_sat', 0)}",
            f"atpg_unsat:          {run.get('atpg_unsat', 0)}",
            f"atpg_timeout:        {run.get('atpg_timeout', 0)}",
            f"atpg_unknown:        {run.get('atpg_unknown', 0)}",
            f"atpg_rejected:       {run.get('atpg_rejected_candidates', 0)}",
            "",
            "policy:",
            f"unsupported_cells:   {_policy_text(report, 'unsupported_cells')}",
            f"include_clock_faults:{_policy_text(report, 'include_clock_faults')}",
            f"include_reset_faults:{_policy_text(report, 'include_reset_faults')}",
            f"collapsing:          {_policy_text(report, 'collapsing')}",
            *_unknown_cell_lines(report),
            "",
            "coverage gap by reason:",
        ]
    )
    for _rk, _rv in sorted(cast(dict[str, int], report["reason_summary"]).items()):
        txt.append(f"  {_rk}: {_rv}")
    txt.append("")
    if jtag_blocks is not None:
        txt.extend(_jtag_lines(*jtag_blocks))
    if wsp_block is not None:
        txt.extend(wsp_grade.wsp_lines(wsp_block))
        txt.append("")
    if graded_by is not None:
        from faultflow.reporter.graded_by import graded_by_lines

        txt.extend(graded_by_lines(graded_by))
        txt.append("")
    if categories is not None:
        txt.extend(
            _category_lines(
                categories, jtag_blocks is not None, bool(cfg.scan.nonscan_cells)
            )
        )
        txt.append("")
    if "wrapper" in report:
        from faultflow.wrap.report import wrapper_lines

        txt.extend(wrapper_lines(cast(dict[str, Any], report["wrapper"])))
        txt.append("")
    txt.append("undetected faults:")
    for fault in cast(list[dict[str, Any]], report["undetected_faults"]):
        txt.append(
            f"- id={fault['id']} net={fault['net_id']} "
            f"name={fault['net_name']} type={fault['fault_type']}"
            f" site={fault.get('fault_site_key', '')}"
            f" reason={fault.get('reason', '')}"
        )
    if "possible_faults" in report:
        txt.append("")
        txt.append(
            "possibly detected faults (good output known, faulty unknown; "
            f"credited {data['possible_credit_percent']:g}%):"
        )
        for fault in cast(list[dict[str, Any]], report["possible_faults"]):
            txt.append(
                f"- id={fault['id']} net={fault['net_id']} "
                f"name={fault['net_name']} type={fault['fault_type']}"
                f" site={fault.get('fault_site_key', '')}"
            )
    txt.append("")
    txt_path.write_text("\n".join(txt), encoding="utf-8")
    return json_path, txt_path, report


def _unknown_cell_lines(report: dict[str, Any]) -> list[str]:
    """The cells unsupported_cells = blackbox left out: their outputs unknown,
    so nothing they reach is credited (blackbox_unresolved)."""
    cells = cast(dict[str, Any], report["policy"]).get("unknown_cells")
    if cells is None:
        return []
    return [f"unknown_cells:       {', '.join(cells) if cells else 'none'}"]


def _policy_text(report: dict[str, Any], key: str) -> Any:
    return cast(dict[str, Any], report["policy"])[key]
