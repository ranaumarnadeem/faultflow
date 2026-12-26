from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any, cast

import pytest

from faultflow.db import connect, init_schema, summary
from faultflow.db.candidates import (
    CandidateCommit,
    CandidateRejection,
    commit_candidate,
    insert_pending_candidate,
    load_blocked_patterns,
)
from faultflow.config import CompressionConfig
from faultflow.scan.compaction import CompactionMap, build_compactor_fanout
from faultflow.runner.progressive_atpg import (
    _should_stall,
    pattern_key,
    redundancy_model_id,
)
from faultflow.scan.atpg_view import build_scan_atpg_view
from faultflow.scan.detection_pipeline import (
    ScanPipelineContext,
    build_scan_pipeline_context,
    run_progressive_scan_atpg,
)
from faultflow.scan.site_resolution import build_site_key_index
from faultflow.scan.site_resolution import (
    apply_scan_execution_map,
    build_scan_execution_map,
)
from db_v3_helpers import insert_campaign, insert_fault_row, insert_run

ROOT = Path(__file__).resolve().parents[3]
CELL_MAP = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
RECONVERGE = ROOT / "tests/cpp/fixtures/tiny_reconverge.json"


def test_should_stall_rejects_protocol_no_progress_outcomes() -> None:
    """A `protocol_no_progress` outcome means the round loop's own fix already
    added that exact pattern to the fault's `rejected_patterns` -- permanently
    blocking it in the fault's CNF (`add_blocking_clause`). That is never a
    sign of exhaustion the way TIMEOUT/UNKNOWN are: it always means the fault
    has fresh, unexplored search space waiting for its very next attempt. A
    round is genuinely stalled only when every outcome is a real per-attempt
    exhaustion signal (TIMEOUT/UNKNOWN) or the round tried nothing at all;
    `max_rounds` remains the honest backstop for a fault that keeps colliding
    round after round.
    """
    assert not _should_stall(
        detected=1,
        redundant=0,
        prev_detected=1,
        prev_redundant=0,
        round_outcomes=["protocol_no_progress", "TIMEOUT"],
    )
    assert _should_stall(
        detected=1,
        redundant=0,
        prev_detected=1,
        prev_redundant=0,
        round_outcomes=["TIMEOUT", "UNKNOWN"],
    )
    assert _should_stall(
        detected=0,
        redundant=0,
        prev_detected=0,
        prev_redundant=0,
        round_outcomes=[],
    )
    assert not _should_stall(
        detected=1,
        redundant=0,
        prev_detected=1,
        prev_redundant=0,
        round_outcomes=["SAT"],
    )


def test_composite_vector_fk_rejects_cross_campaign_accepted_vector(
    tmp_path: Path,
) -> None:
    db = tmp_path / "fk.sqlite"
    with connect(db) as conn:
        init_schema(conn)
        comb = insert_campaign(conn, campaign_type="comb")
        scan = insert_campaign(conn, campaign_type="scan", top="scan_top")
        run_id = insert_run(conn, comb)
        conn.execute(
            """
            INSERT INTO vectors(campaign_id, run_id, source, vector_index, pattern)
            VALUES (?, ?, 'scan_native_sat_atpg', 1, '0')
            """,
            (comb, run_id),
        )
        vector_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        with pytest.raises(Exception):
            conn.execute(
                """
                INSERT INTO atpg_candidates(
                  campaign_id, run_id, candidate_id, pattern, source, status,
                  accepted_vector_id
                ) VALUES (?, ?, 1, '0', 'sat', 'accepted', ?)
                """,
                (scan, run_id, vector_id),
            )
            conn.commit()


def test_candidate_rejection_requires_parent_candidate(tmp_path: Path) -> None:
    db = tmp_path / "reject_fk.sqlite"
    with connect(db) as conn:
        init_schema(conn)
        campaign_id = insert_campaign(conn, campaign_type="scan", top="scan_top")
        run_id = insert_run(conn, campaign_id)
        insert_fault_row(
            conn,
            campaign_id,
            net_id=1,
            net_name="a",
            compiled_net_index=1,
            fault_type="sa0",
            status="undetected",
        )
        fault_id = int(conn.execute("SELECT id FROM faults").fetchone()[0])
        with pytest.raises(Exception):
            conn.execute(
                """
                INSERT INTO candidate_rejections(
                  campaign_id, run_id, candidate_id, fault_id, reason_code
                ) VALUES (?, ?, 99, ?, 'no_capture_or_unload_effect')
                """,
                (campaign_id, run_id, fault_id),
            )
            conn.commit()


def test_blocked_patterns_reload_after_commit(tmp_path: Path) -> None:
    db = tmp_path / "blocked.sqlite"
    with connect(db) as conn:
        init_schema(conn)
        campaign_id = insert_campaign(conn, campaign_type="scan", top="scan_top")
        run_id = insert_run(conn, campaign_id)
        insert_fault_row(
            conn,
            campaign_id,
            net_id=3,
            net_name="n3",
            compiled_net_index=3,
            fault_type="sa1",
            status="undetected",
        )
        fault_id = int(conn.execute("SELECT id FROM faults").fetchone()[0])
        insert_pending_candidate(
            conn,
            campaign_id=campaign_id,
            run_id=run_id,
            candidate_id=1,
            pattern="10",
            source="sat",
            sat_target_fault_id=fault_id,
        )
        commit_candidate(
            conn,
            campaign_id=campaign_id,
            run_id=run_id,
            candidate_id=1,
            commit=CandidateCommit(
                status="rejected",
                vector_index=1,
                protocol_sim_rejections=[
                    CandidateRejection(fault_id, "no_capture_or_unload_effect")
                ],
                blocked_patterns=[(fault_id, "10")],
            ),
        )
        conn.commit()
        blocked = load_blocked_patterns(conn, campaign_id)
    assert blocked[fault_id] == {"10"}


def _d_fanout_generic_and_manifest() -> tuple[dict[str, Any], dict[str, Any]]:
    generic = {
        "modules": {
            "tiny_d_fanout": {
                "attributes": {"top": "1"},
                "ports": {
                    "CLK": {"direction": "input", "bits": [2]},
                    "scan_in": {"direction": "input", "bits": [3]},
                    "scan_en": {"direction": "input", "bits": [4]},
                    "D": {"direction": "input", "bits": [5]},
                    "B": {"direction": "input", "bits": [6]},
                    "Q": {"direction": "output", "bits": [7]},
                    "scan_out": {"direction": "output", "bits": [7]},
                    "Y": {"direction": "output", "bits": [9]},
                },
                "cells": {
                    "u0": {
                        "type": "$scanff_faultflow",
                        "parameters": {},
                        "attributes": {},
                        "connections": {
                            "CLK": [2],
                            "D": [5],
                            "SDI": [3],
                            "SE": [4],
                            "Q": [7],
                        },
                    },
                    "u_and": {
                        "type": "sky130_fd_sc_hd__and2_1",
                        "parameters": {},
                        "attributes": {},
                        "connections": {"A": [5], "B": [6], "X": [9]},
                    },
                },
                "netnames": {
                    "CLK": {"hide_name": 0, "bits": [2], "attributes": {}},
                    "D": {"hide_name": 0, "bits": [5], "attributes": {}},
                    "B": {"hide_name": 0, "bits": [6], "attributes": {}},
                    "Q": {"hide_name": 0, "bits": [7], "attributes": {}},
                    "Y": {"hide_name": 0, "bits": [9], "attributes": {}},
                },
            }
        }
    }
    manifest = {
        "top": "tiny_d_fanout",
        "clock_net": 2,
        "scan_enable": "scan_en",
        "scan_inputs": ["scan_in"],
        "scan_outputs": ["scan_out"],
        "max_chain_length": 1,
        "cells": [
            {
                "instance": "u0",
                "chain_index": 0,
                "chain_position": 0,
                "q_net": 7,
                "data_net": 5,
            }
        ],
    }
    return generic, manifest


@pytest.mark.golden
def test_fanout_branch_site_keys_end_to_end_on_generic(
    tmp_path: Path, require_cpp_core: None
) -> None:
    import _faultflow_core as core  # type: ignore[import-not-found]

    generic, manifest = _d_fanout_generic_and_manifest()
    generic_path = tmp_path / "tiny_d_fanout_scan_generic.json"
    generic_path.write_text(json.dumps(generic, indent=2) + "\n", encoding="utf-8")
    _, port_map = build_scan_atpg_view(generic, manifest)
    boundary = port_map["u0"]["boundary"]
    branch_key = str(boundary["d_boundary_site_key"])
    stem_key = str(boundary["q_stem_site_key"])

    site_rows = core.list_site_keys(str(generic_path), str(CELL_MAP), "fail")
    keys = {str(row["site_key"]) for row in site_rows}
    assert "net:5:stem" in keys
    assert "net:5:branch:u0:D" in keys
    assert branch_key == "net:5:branch:u0:D"
    assert stem_key == "net:7:stem"

    index = build_site_key_index(core, generic_path, CELL_MAP, "fail")
    assert branch_key in index
    assert stem_key in index
    assert index[branch_key] != index[stem_key]


@pytest.mark.golden
def test_reduced_only_pseudo_sites_never_become_canonical_faults(
    tmp_path: Path, require_cpp_core: None
) -> None:
    import _faultflow_core as core  # type: ignore[import-not-found]

    generic, manifest = _d_fanout_generic_and_manifest()
    generic_path = tmp_path / "generic.json"
    generic_path.write_text(json.dumps(generic, indent=2) + "\n", encoding="utf-8")
    reduced, port_map = build_scan_atpg_view(generic, manifest)
    reduced_path = tmp_path / "reduced.json"
    reduced_path.write_text(json.dumps(reduced, indent=2) + "\n", encoding="utf-8")

    generic_keys = {
        str(row["site_key"])
        for row in core.list_site_keys(str(generic_path), str(CELL_MAP), "fail")
    }
    reduced_rows = core.list_site_keys(str(reduced_path), str(CELL_MAP), "fail")
    ppi_net_ids = {int(entry["ppi_net_id"]) for entry in port_map.values()}
    reduced_only = [
        row
        for row in reduced_rows
        if str(row["site_key"]) not in generic_keys
        and int(row["yosys_net_id"]) in ppi_net_ids
    ]
    assert reduced_only
    assert all(str(row["site_key"]) not in generic_keys for row in reduced_only)


@pytest.mark.golden
def test_generic_canonical_faults_map_to_reduced_execution_sites(
    tmp_path: Path, require_cpp_core: None
) -> None:
    import _faultflow_core as core  # type: ignore[import-not-found]

    generic, manifest = _d_fanout_generic_and_manifest()
    generic_path = tmp_path / "generic.json"
    generic_path.write_text(json.dumps(generic, indent=2) + "\n", encoding="utf-8")
    reduced, port_map = build_scan_atpg_view(generic, manifest)
    reduced_path = tmp_path / "reduced.json"
    reduced_path.write_text(json.dumps(reduced, indent=2) + "\n", encoding="utf-8")

    execution, exclusions = build_scan_execution_map(
        core,
        generic_path,
        reduced_path,
        CELL_MAP,
        CELL_MAP,
        "fail",
        port_map,
        manifest,
    )
    assert "net:7:stem" in execution
    assert "net:5:branch:u0:D" in execution
    assert exclusions["net:3:stem"] == "scan_chain"
    assert exclusions["net:4:stem"] == "scan_internal"

    db = tmp_path / "mapping.sqlite"
    with connect(db) as conn:
        init_schema(conn)
        campaign_id = insert_campaign(conn, campaign_type="scan")
    core.ensure_faults_enumerated(
        str(generic_path),
        str(CELL_MAP),
        str(db),
        campaign_id,
        False,
        False,
        False,
        "fail",
    )
    with connect(db) as conn:
        init_schema(conn)
        apply_scan_execution_map(conn, campaign_id, execution, exclusions)
        missing = conn.execute(
            """
            SELECT COUNT(*) AS n
            FROM faults
            WHERE campaign_id = ? AND exclusion = 'none'
              AND atpg_compiled_net_index IS NULL
            """,
            (campaign_id,),
        ).fetchone()
        reduced_only_count = conn.execute(
            """
            SELECT COUNT(*) AS n
            FROM faults
            WHERE campaign_id = ? AND net_id IN (?, ?)
            """,
            (
                campaign_id,
                int(port_map["u0"]["ppi_net_id"]),
                int(port_map["u0"]["ppo_net_id"]),
            ),
        ).fetchone()
        exclusion_rows = conn.execute(
            """
            SELECT fault_site_key, exclusion
            FROM faults
            WHERE campaign_id = ?
              AND exclusion IN ('scan_internal', 'scan_chain')
            """,
            (campaign_id,),
        ).fetchall()
    assert missing is not None and int(missing["n"]) == 0
    assert reduced_only_count is not None and int(reduced_only_count["n"]) == 0
    tagged = {
        str(row["fault_site_key"]): str(row["exclusion"]) for row in exclusion_rows
    }
    assert tagged["net:3:stem"] == "scan_chain"
    assert tagged["net:4:stem"] == "scan_internal"


@pytest.mark.golden
def test_reconverge_fanout_branches_enumerate_distinct_site_keys(
    require_cpp_core: None,
) -> None:
    import _faultflow_core as core  # type: ignore[import-not-found]

    rows = core.list_site_keys(str(RECONVERGE), str(CELL_MAP), "fail")
    keys = {str(row["site_key"]) for row in rows}
    assert "net:2:stem" in keys
    assert "net:2:branch:u0:A" in keys
    assert "net:2:branch:u1:A" in keys


def _add_blackbox_memory(module: dict[str, Any]) -> str:
    """Give tiny_dff a blackboxed memory `u_mem`, whose cell type is absent
    from the cell map: Y = u_mem.dout & A, so a test for Y s-a-0 needs
    dout = 1; u_mem.din = BUF(D), a buffer whose output reaches nothing but
    the memory; and u_mem.cfg = {1'b1, 1'b0}, tie-offs nothing else uses.
    Returns the config section that lists the memory."""

    def cell(
        kind: str, dirs: dict[str, str], conns: dict[str, list[int | str]]
    ) -> dict:
        return {
            "hide_name": 0,
            "type": kind,
            "parameters": {},
            "attributes": {},
            "port_directions": dirs,
            "connections": conns,
        }

    module["ports"]["A"] = {"direction": "input", "bits": [5]}
    module["ports"]["Y"] = {"direction": "output", "bits": [7]}
    module["cells"]["u_mem"] = cell(
        "sram_like",
        {"din": "input", "cfg": "input", "dout": "output"},
        {"din": [8], "cfg": ["0", "1"], "dout": [6]},
    )
    module["cells"]["g_and"] = cell(
        "sky130_fd_sc_hd__and2_1",
        {"A": "input", "B": "input", "X": "output"},
        {"A": [6], "B": [5], "X": [7]},
    )
    module["cells"]["g_buf"] = cell(
        "sky130_fd_sc_hd__buf_1", {"A": "input", "X": "output"}, {"A": [3], "X": [8]}
    )
    for name, bit in (("A", 5), ("dout", 6), ("Y", 7), ("din", 8)):
        module["netnames"][name] = {"hide_name": 0, "bits": [bit], "attributes": {}}
    return "[blackbox]\ninstances = u_mem\n"


def _tiny_dff_scan_workspace(
    tmp_path: Path,
    *,
    with_memory: bool = False,
    launch_mode: str | None = None,
) -> tuple[Any, Path, Path, ScanPipelineContext, dict[str, object]]:
    """`launch_mode` (x_mask.launch_mode_key: None for stuck-at) is the mode
    the memory's X mask is computed for."""
    from faultflow.config import load_config
    from faultflow.scan import stitch_scan_json
    from faultflow.scan.reports import hash_file, manifest_from_result, utc_timestamp

    module: dict[str, Any] = {
        "attributes": {"top": "1"},
        "ports": {
            "CLK": {"direction": "input", "bits": [2]},
            "D": {"direction": "input", "bits": [3]},
            "Q": {"direction": "output", "bits": [4]},
        },
        "cells": {
            "u0": {
                "hide_name": 0,
                "type": "sky130_fd_sc_hd__dfxtp_1",
                "parameters": {},
                "attributes": {},
                "port_directions": {
                    "CLK": "input",
                    "D": "input",
                    "Q": "output",
                },
                "connections": {"CLK": [2], "D": [3], "Q": [4]},
            }
        },
        "netnames": {
            "CLK": {"hide_name": 0, "bits": [2], "attributes": {}},
            "D": {"hide_name": 0, "bits": [3], "attributes": {}},
            "Q": {"hide_name": 0, "bits": [4], "attributes": {}},
        },
    }
    blackbox_section = _add_blackbox_memory(module) if with_memory else ""
    source = tmp_path / "tiny_dff.json"
    source.write_text(
        json.dumps({"modules": {"tiny_dff": module}}, indent=2) + "\n",
        encoding="utf-8",
    )
    cfg_path = tmp_path / "config.ofs"
    cfg_path.write_text(
        f"""
[design]
netlist = {source}
cell_lib = {CELL_MAP}
[fault_model]
collapsing = false
[simulation]
unsupported_cells = fail
[atpg]
mode = comb
random_vectors = 0
max_rounds = 3
""".strip() + "\n" + blackbox_section,
        encoding="utf-8",
    )
    cfg = load_config(cfg_path, "tiny_dff")
    cfg.ensure_workspace()
    generic = cfg.scan_json_path
    techmap = cfg.generated_scripts_dir / "faultflow_scanff_map.v"
    techmap.write_text("// test\n", encoding="utf-8")
    result = stitch_scan_json(source, CELL_MAP, "tiny_dff", generic)
    manifest = manifest_from_result(result, source, techmap, None)
    manifest["latest_check"] = {
        "timestamp": utc_timestamp(),
        "status": "PASS",
        "warnings": [],
        "errors": [],
        "normal_mode": {"vector_count": 0},
        "generic_json_hash": hash_file(generic),
    }
    manifest_path = cfg.scan_manifest_path
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    view, pseudo_port_map = build_scan_atpg_view(
        json.loads(generic.read_text(encoding="utf-8")),
        manifest,
        blackbox_instances=cfg.blackbox_instances,
    )
    atpg_view = cfg.intermediate_dir / "scan_atpg_view.json"
    atpg_view.write_text(json.dumps(view, indent=2) + "\n", encoding="utf-8")

    from faultflow.runner.runner import _port_names

    functional_outputs = [
        port
        for port in _port_names(atpg_view, cfg.top, "output")
        if not port.startswith("__ppo_")
    ]
    x_mask = None
    if with_memory:
        from faultflow.runner.runner import _load_core
        from faultflow.scan.x_mask import mask_scan_view

        x_mask = mask_scan_view(
            _load_core(),
            cfg,
            view,
            atpg_view,
            manifest,
            generic,
            functional_outputs,
            launch_mode=launch_mode,
        )
    scan_ctx = build_scan_pipeline_context(
        cfg, manifest, generic, pseudo_port_map, functional_outputs, x_mask=x_mask
    )
    fp = {
        "top": cfg.top,
        "netlist_hash": "scan-test",
        "cell_lib_hash": "cell-test",
        "config_hash": "cfg-test",
        "template_hash": "tmpl-test",
        "yosys_version": "yosys",
        "faultflow_version": "test",
        "collapsing": 0,
        "unsupported_cells": "fail",
        "include_clock_faults": 0,
        "include_reset_faults": 0,
        "manifest_hash": str(manifest.get("generic_json_hash", "")),
        "atpg_view_schema_ver": "scan-atpg-view-observe-buf-1",
    }
    return cfg, atpg_view, generic, scan_ctx, fp


@pytest.mark.unit
@pytest.mark.golden
def test_scan_random_only_stops_before_sat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, require_cpp_core: None
) -> None:
    """random_only=true on the SCAN path must grade the random-fill batch and
    stop -- never dispatch SAT for the remainder. run_progressive_scan_atpg
    (faultflow/scan/detection_pipeline.py) is a SEPARATE round-loop
    implementation from the plain/non-scan run_progressive_native_atpg
    (faultflow/runner/progressive_atpg.py, covered by
    test_random_only_stops_before_sat in test_progressive_atpg.py) -- every
    real `ff.py sim --scan` invocation goes through this one, so the flag
    must be honored here independently."""
    import dataclasses

    monkeypatch.chdir(tmp_path)
    cfg, atpg_view, _generic, scan_ctx, fp = _tiny_dff_scan_workspace(tmp_path)
    cfg = dataclasses.replace(
        cfg,
        atpg=dataclasses.replace(cfg.atpg, random_vectors=1, random_only=True),
    )
    assert cfg.atpg.random_only is True

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        from faultflow.db.campaign import ensure_campaign

        campaign_id = ensure_campaign(conn, "scan", fp)

    model_id = redundancy_model_id(fp)
    _, stats, _run_id, _atpg_s, _sim_s = run_progressive_scan_atpg(
        cfg,
        atpg_view,
        model_id,
        campaign_id=campaign_id,
        scan_ctx=scan_ctx,
        max_rounds=3,
        target_coverage=100.0,
    )
    assert stats.terminal_reason == "RANDOM_ONLY"
    assert stats.rounds == 1
    assert stats.sat == 0
    assert stats.unsat == 0


@pytest.mark.unit
@pytest.mark.golden
def test_scan_exhausts_max_rounds_when_protocol_sim_never_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, require_cpp_core: None
) -> None:
    import faultflow.runner.runner as runner_mod

    monkeypatch.chdir(tmp_path)
    cfg, atpg_view, _generic, scan_ctx, fp = _tiny_dff_scan_workspace(tmp_path)
    core = runner_mod._load_core()
    assert core is not None

    from faultflow.runner.runner import _port_names

    input_order = _port_names(atpg_view, cfg.top, "input")

    def _sat_vector() -> dict[str, bool]:
        return {name: False for name in input_order}

    def fake_transition_solve(*_args: object, **_kwargs: object) -> dict[str, object]:
        # Transition SAT returns the launch frame (V1); capture is re-derived.
        return {"result": "SAT", "launch": _sat_vector()}

    def empty_tentative(*_args: object, **_kwargs: object) -> list[int]:
        return []

    def failing_protocol_sim(*_args: object, **kwargs: object) -> dict[str, object]:
        faults = kwargs.get("faults", [])
        assert isinstance(faults, list)
        lanes = [{"outcome": "no_capture_or_unload_effect"} for _ in faults]
        return {"batches": [{"lanes": lanes}]}

    # The protocol-no-progress rejection loop lives on the TRANSITION path. In
    # stuck-at mode a scan-FF Q-stem fault is graded by the reduced sim plus the
    # capture-value chain-integrity credit, so it only rarely reaches the
    # protocol-sim fallback -- and a single-FF SA design can never fully stall
    # (SA0/SA1 are complementary under the capture value, so one polarity always
    # passes). Transition Q-stem detection always routes through
    # simulate_scan_protocol_faults, so a sim that never confirms detection
    # produces a genuine STALL with rejected candidates.
    monkeypatch.setattr(core, "atpg_random_vectors", lambda *_a, **_k: [])
    monkeypatch.setattr(core, "solve_scan_transition_fault_atpg", fake_transition_solve)
    monkeypatch.setattr(
        core, "simulate_transition_tentative_preloaded", empty_tentative
    )
    monkeypatch.setattr(core, "simulate_scan_protocol_faults", failing_protocol_sim)
    monkeypatch.setattr(core, "verify_transition_candidate", lambda *_a, **_k: True)
    monkeypatch.setattr(
        "faultflow.scan.detection_pipeline.reduced_protocol_matches",
        lambda *_a, **_k: True,
    )

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        from faultflow.db.campaign import ensure_campaign

        campaign_id = ensure_campaign(conn, "scan", fp)

    model_id = redundancy_model_id(fp)
    _, stats, run_id, _, _ = run_progressive_scan_atpg(
        cfg,
        atpg_view,
        model_id,
        campaign_id=campaign_id,
        scan_ctx=scan_ctx,
        max_rounds=2,
        target_coverage=100.0,
        transition=True,
        launch_mode="loc",
    )

    # This mock always returns the identical vector regardless of the growing
    # `blocked` set (unlike real CaDiCaL, which is forced to vary once a
    # pattern is blocked), so every attempt is a fresh protocol_no_progress
    # rejection. Per the fix, that never counts as exhaustion on its own --
    # the run correctly keeps trying until it genuinely runs out of round
    # budget, landing on MAX_ROUNDS rather than a premature STALLED.
    assert stats.terminal_reason == "MAX_ROUNDS"
    assert stats.protocol_no_progress_rounds > 0
    assert stats.rejected_candidates > 0
    assert stats.accepted_vectors == 0

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        rejections = conn.execute(
            """
            SELECT reason_code
            FROM candidate_rejections
            WHERE campaign_id = ? AND run_id = ?
            """,
            (campaign_id, run_id),
        ).fetchall()
        pending = conn.execute(
            """
            SELECT COUNT(*) AS n
            FROM atpg_candidates
            WHERE campaign_id = ? AND run_id = ? AND status = 'pending'
            """,
            (campaign_id, run_id),
        ).fetchone()
    assert pending is not None
    assert int(pending["n"]) == 0
    assert any(
        row["reason_code"] == "no_capture_or_unload_effect" for row in rejections
    )


@pytest.mark.unit
@pytest.mark.golden
def test_golden_sequence_failure_aborts_candidate_and_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, require_cpp_core: None
) -> None:
    import faultflow.runner.runner as runner_mod

    monkeypatch.chdir(tmp_path)
    cfg, atpg_view, _generic, scan_ctx, fp = _tiny_dff_scan_workspace(tmp_path)
    core = runner_mod._load_core()
    assert core is not None

    from faultflow.runner.runner import RunnerError, _port_names

    input_order = _port_names(atpg_view, cfg.top, "input")
    candidate = {name: False for name in input_order}

    monkeypatch.setattr(core, "atpg_random_vectors", lambda *_a, **_k: [])
    monkeypatch.setattr(
        core,
        "solve_fault_atpg",
        lambda *_a, **_k: {"result": "SAT", "vector": candidate},
    )
    monkeypatch.setattr(
        "faultflow.scan.detection_pipeline.reduced_protocol_matches",
        lambda *_a, **_k: (_ for _ in ()).throw(
            RunnerError("port=Q expected=0 actual=1")
        ),
    )

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        from faultflow.db.campaign import ensure_campaign

        campaign_id = ensure_campaign(conn, "scan", fp)

    with pytest.raises(RunnerError, match="golden_sequence_failed"):
        run_progressive_scan_atpg(
            cfg,
            atpg_view,
            redundancy_model_id(fp),
            campaign_id=campaign_id,
            scan_ctx=scan_ctx,
            max_rounds=1,
            target_coverage=100.0,
        )

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        candidate_row = conn.execute(
            """
            SELECT status FROM atpg_candidates
            WHERE campaign_id = ? ORDER BY candidate_id LIMIT 1
            """,
            (campaign_id,),
        ).fetchone()
        run_row = conn.execute(
            """
            SELECT status, candidates_aborted, vector_count
            FROM runs WHERE campaign_id = ? ORDER BY id DESC LIMIT 1
            """,
            (campaign_id,),
        ).fetchone()
        detections = conn.execute(
            "SELECT COUNT(*) AS n FROM fault_detections WHERE campaign_id = ?",
            (campaign_id,),
        ).fetchone()

    assert candidate_row is not None and candidate_row["status"] == "aborted"
    assert run_row is not None and run_row["status"] == "aborted"
    assert int(run_row["candidates_aborted"]) == 1
    assert int(run_row["vector_count"]) == 0
    assert detections is not None and int(detections["n"]) == 0


@pytest.mark.unit
@pytest.mark.golden
def test_tier_a_failure_uses_locked_rejection_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, require_cpp_core: None
) -> None:
    import faultflow.runner.runner as runner_mod

    monkeypatch.chdir(tmp_path)
    cfg, atpg_view, _generic, scan_ctx, fp = _tiny_dff_scan_workspace(tmp_path)
    core = runner_mod._load_core()
    assert core is not None

    from faultflow.runner.runner import _port_names

    input_order = _port_names(atpg_view, cfg.top, "input")
    candidate = {name: False for name in input_order}

    monkeypatch.setattr(core, "atpg_random_vectors", lambda *_a, **_k: [])
    monkeypatch.setattr(
        core,
        "solve_fault_atpg",
        lambda *_a, **_k: {"result": "SAT", "vector": candidate},
    )
    monkeypatch.setattr(core, "verify_fault_candidate", lambda *_a, **_k: False)
    monkeypatch.setattr(
        "faultflow.scan.detection_pipeline.reduced_protocol_matches",
        lambda *_a, **_k: True,
    )

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        from faultflow.db.campaign import ensure_campaign

        campaign_id = ensure_campaign(conn, "scan", fp)

    run_progressive_scan_atpg(
        cfg,
        atpg_view,
        redundancy_model_id(fp),
        campaign_id=campaign_id,
        scan_ctx=scan_ctx,
        max_rounds=1,
        target_coverage=100.0,
    )

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        rows = conn.execute(
            """
            SELECT reason_code FROM candidate_rejections
            WHERE campaign_id = ?
            """,
            (campaign_id,),
        ).fetchall()
    assert rows
    assert {str(row["reason_code"]) for row in rows} == {"tier_a_reduced_mismatch"}


@pytest.mark.unit
@pytest.mark.golden
def test_fault_dropping_skips_faults_detected_by_an_earlier_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, require_cpp_core: None
) -> None:
    import faultflow.runner.runner as runner_mod

    monkeypatch.chdir(tmp_path)
    cfg, atpg_view, _generic, scan_ctx, fp = _tiny_dff_scan_workspace(tmp_path)
    core = runner_mod._load_core()
    assert core is not None

    from faultflow.runner.runner import _port_names

    input_order = _port_names(atpg_view, cfg.top, "input")
    candidate = {name: False for name in input_order}
    solve_calls: list[int] = []

    def solve_once(
        _json: str,
        _cell: str,
        _db: str,
        fault_id: int,
        *_rest: object,
        **_kwargs: object,
    ) -> dict[str, object]:
        with connect(cfg.db_path) as conn:
            init_schema(conn)
            row = conn.execute(
                "SELECT status FROM faults WHERE id = ?",
                (fault_id,),
            ).fetchone()
        assert row is not None and row["status"] == "undetected"
        solve_calls.append(fault_id)
        return {"result": "SAT", "vector": candidate}

    def detect_every_active(*_args: object, **_kwargs: object) -> list[int]:
        # _args[2] is the preloaded list of (fault_id, net_index, type) tuples
        preloaded = _args[2]
        assert isinstance(preloaded, list)
        return [int(t[0]) for t in preloaded]

    def pass_every_lane(*_args: object, **kwargs: object) -> dict[str, object]:
        faults = kwargs["faults"]
        assert isinstance(faults, list)
        lanes = [{"fault_index": i, "outcome": "pass"} for i in range(len(faults))]
        return {"batches": [{"lanes": lanes}]}

    monkeypatch.setattr(core, "atpg_random_vectors", lambda *_a, **_k: [])
    monkeypatch.setattr(core, "solve_fault_atpg", solve_once)
    monkeypatch.setattr(core, "verify_fault_candidate", lambda *_a, **_k: True)
    monkeypatch.setattr(core, "simulate_tentative_preloaded", detect_every_active)
    monkeypatch.setattr(core, "simulate_scan_protocol_faults", pass_every_lane)
    monkeypatch.setattr(
        "faultflow.scan.detection_pipeline.reduced_protocol_matches",
        lambda *_a, **_k: True,
    )

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        from faultflow.db.campaign import ensure_campaign

        campaign_id = ensure_campaign(conn, "scan", fp)

    _, stats, _, _, _ = run_progressive_scan_atpg(
        cfg,
        atpg_view,
        redundancy_model_id(fp),
        campaign_id=campaign_id,
        scan_ctx=scan_ctx,
        max_rounds=1,
        target_coverage=100.0,
    )

    assert len(solve_calls) == 1
    assert stats.accepted_vectors == 1


@pytest.mark.unit
@pytest.mark.golden
def test_q_stem_unsat_sets_protocol_unresolved_not_redundant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, require_cpp_core: None
) -> None:
    import faultflow.runner.runner as runner_mod

    monkeypatch.chdir(tmp_path)
    cfg, atpg_view, _generic, scan_ctx, fp = _tiny_dff_scan_workspace(tmp_path)
    core = runner_mod._load_core()
    assert core is not None

    q_stem = next(iter(scan_ctx.q_stem_site_keys))

    def unsat_solve(
        _json: str,
        _cell: str,
        _db: str,
        fault_id: int,
        *_rest: object,
        **_kwargs: object,
    ) -> dict[str, object]:
        with connect(cfg.db_path) as conn:
            init_schema(conn)
            row = conn.execute(
                "SELECT fault_site_key FROM faults WHERE id = ?",
                (fault_id,),
            ).fetchone()
        if row is not None and str(row["fault_site_key"]) == q_stem:
            return {"result": "UNSAT", "vector": {}}
        return {"result": "TIMEOUT", "vector": {}}

    monkeypatch.setattr(core, "atpg_random_vectors", lambda *_a, **_k: [])
    monkeypatch.setattr(core, "solve_fault_atpg", unsat_solve)

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        from faultflow.db.campaign import ensure_campaign

        campaign_id = ensure_campaign(conn, "scan", fp)

    model_id = redundancy_model_id(fp)
    run_progressive_scan_atpg(
        cfg,
        atpg_view,
        model_id,
        campaign_id=campaign_id,
        scan_ctx=scan_ctx,
        max_rounds=1,
        target_coverage=100.0,
    )

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        row = conn.execute(
            """
            SELECT status, protocol_unresolved, redundancy_model_id
            FROM faults
            WHERE campaign_id = ? AND fault_site_key = ?
            """,
            (campaign_id, q_stem),
        ).fetchone()
    assert row is not None
    assert row["status"] == "undetected"
    assert int(row["protocol_unresolved"]) == 1
    assert row["redundancy_model_id"] in ("", None)


def _with_compression(scan_ctx: ScanPipelineContext) -> ScanPipelineContext:
    """The same context with 8-channel compression on, built the way a real
    campaign builds it -- the decompressor's seed program included. These tests
    exercise the round loop's handling of it; the program itself is tested
    in test_seeded_compression.py."""
    cfg = dataclasses.replace(
        scan_ctx.cfg, compression=CompressionConfig(enabled=True, channels=8)
    )
    return build_scan_pipeline_context(
        cfg,
        scan_ctx.manifest,
        scan_ctx.generic_json,
        scan_ctx.pseudo_port_map,
        scan_ctx.functional_output_order,
        x_mask=scan_ctx.x_mask,
    )


def _non_q_stem_fault_id(
    cfg: Any, generic: Path, campaign_id: int, scan_ctx: ScanPipelineContext
) -> int:
    """Populate `faults` (core.ensure_faults_enumerated -- the round loop's
    own first step, replicated here standalone since we need a real fault_id
    to seed candidate_rejections against BEFORE the round loop runs) and
    return one non-q-stem fault's id."""
    import faultflow.runner.runner as runner_mod

    core = runner_mod._load_core()
    assert core is not None
    core.ensure_faults_enumerated(
        str(generic),
        str(CELL_MAP),
        str(cfg.db_path),
        campaign_id,
        False,
        False,
        False,
        "fail",
    )
    with connect(cfg.db_path) as conn:
        init_schema(conn)
        rows = conn.execute(
            "SELECT id, fault_site_key FROM faults WHERE campaign_id = ? "
            "AND status = 'undetected'",
            (campaign_id,),
        ).fetchall()
    for row in rows:
        if str(row["fault_site_key"]) not in scan_ctx.q_stem_site_keys:
            return int(row["id"])
    raise AssertionError("no non-q-stem fault found in tiny_dff fixture")


def _seeded_solve(
    target_id: int, *, seeded: str, free: str, log: list[tuple[int, bool]]
) -> Any:
    """A solve_fault_atpg stand-in: the target's verdict through the
    decompressor (`seeded`: the call carries its seed constraints) and without
    it (`free`); every other fault times out. Logs (fault id, seeded)."""

    def solve(
        _json: str,
        _cell: str,
        _db: str,
        fault_id: int,
        *_rest: object,
        **kwargs: object,
    ) -> dict[str, object]:
        through = "seeded_inputs" in kwargs
        log.append((fault_id, through))
        if fault_id != target_id:
            return {"result": "TIMEOUT", "vector": {}}
        return {"result": seeded if through else free, "vector": {}}

    return solve


@pytest.mark.unit
def test_compressed_campaign_solves_through_the_decompressor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, require_cpp_core: None
) -> None:
    """With [compression] every scan solve carries the decompressor's seed
    constraints -- the load as a program over its free bits, and per scan cell
    the variables it XORs -- so a SAT vector is a load it can make. Without
    compression no solve does."""
    import faultflow.runner.runner as runner_mod
    from faultflow.db.campaign import ensure_campaign

    monkeypatch.chdir(tmp_path)
    cfg, atpg_view, _generic, plain_ctx, fp = _tiny_dff_scan_workspace(tmp_path)
    compressed_ctx = _with_compression(plain_ctx)
    assert compressed_ctx.seeded_inputs
    core = runner_mod._load_core()
    assert core is not None
    monkeypatch.setattr(core, "atpg_random_vectors", lambda *_a, **_k: [])
    with connect(cfg.db_path) as conn:
        init_schema(conn)
        campaign_id = ensure_campaign(conn, "scan", fp)

    for scan_ctx in (plain_ctx, compressed_ctx):
        calls: list[dict[str, object]] = []

        def timeout_solve(*_args: object, **kwargs: object) -> dict[str, object]:
            calls.append(kwargs)
            return {"result": "TIMEOUT", "vector": {}}

        monkeypatch.setattr(core, "solve_fault_atpg", timeout_solve)
        run_progressive_scan_atpg(
            cfg,
            atpg_view,
            redundancy_model_id(fp),
            campaign_id=campaign_id,
            scan_ctx=scan_ctx,
            max_rounds=1,
            target_coverage=100.0,
        )
        assert calls
        if scan_ctx is plain_ctx:
            assert not any("seeded_inputs" in kwargs for kwargs in calls)
        else:
            program = compressed_ctx.seed_program
            assert program is not None
            for kwargs in calls:
                assert kwargs["seed_width"] == program.seed_width
                assert kwargs["seed_defs"] == program.defs
                assert kwargs["seeded_inputs"] == compressed_ctx.seeded_inputs


class _InlineScanPool:
    """Stands in for ProcessPoolExecutor in the scan loop: records each wave's
    solve_fault_worker tuples (kind, json, cell_map, db, fault_id, blocked,
    conflict_limit, timeout, ...) and answers an instant TIMEOUT (what the C++
    reports for a conflict-cap stop)."""

    waves: list[tuple[Any, ...]] = []

    def __init__(self, *_args: object, **_kwargs: object) -> None:
        pass

    def map(self, _fn: object, wave: Any) -> list[tuple[int, str, dict[str, object]]]:
        out = []
        for args in wave:
            _InlineScanPool.waves.append(tuple(args))
            out.append(
                (int(args[4]), "TIMEOUT", {"result": "TIMEOUT", "solve_seconds": 0.0})
            )
        return out

    def shutdown(self, *_args: object, **_kwargs: object) -> None:
        pass


@pytest.mark.unit
@pytest.mark.parametrize("workers", [1, 2])
def test_scan_loop_escalates_through_conflict_caps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    require_cpp_core: None,
    workers: int,
) -> None:
    """[atpg] sat_conflict_schedule: every scan solve, serial or in a parallel
    wave, carries the tier's conflict cap and the wall-clock ceiling, and a fault
    the cap stops moves to the next cap."""
    import faultflow.runner.runner as runner_mod
    import faultflow.scan.detection_pipeline as pipeline
    from faultflow.db.campaign import ensure_campaign

    monkeypatch.chdir(tmp_path)
    cfg, atpg_view, _generic, scan_ctx, fp = _tiny_dff_scan_workspace(tmp_path)
    cfg = dataclasses.replace(
        cfg,
        atpg=dataclasses.replace(
            cfg.atpg,
            sat_conflict_schedule="10,20,30",
            sat_ceiling_seconds=77,
            workers=workers,
        ),
    )
    scan_ctx = dataclasses.replace(scan_ctx, cfg=cfg)
    core = runner_mod._load_core()
    assert core is not None
    monkeypatch.setattr(core, "atpg_random_vectors", lambda *_a, **_k: [])
    with connect(cfg.db_path) as conn:
        init_schema(conn)
        campaign_id = ensure_campaign(conn, "scan", fp)

    seen: list[tuple[int, int, int]] = []

    def capped_solve(*args: object, **kwargs: object) -> dict[str, object]:
        seen.append(
            (
                int(cast(int, args[3])),
                int(cast(int, kwargs.get("conflict_limit", args[5]))),
                int(cast(int, kwargs.get("sat_timeout_seconds", args[6]))),
            )
        )
        return {"result": "TIMEOUT", "vector": {}}

    monkeypatch.setattr(core, "solve_fault_atpg", capped_solve)
    _InlineScanPool.waves = []
    monkeypatch.setattr(pipeline, "ProcessPoolExecutor", _InlineScanPool)
    run_progressive_scan_atpg(
        cfg,
        atpg_view,
        redundancy_model_id(fp),
        campaign_id=campaign_id,
        scan_ctx=scan_ctx,
        max_rounds=5,
        target_coverage=100.0,
    )

    if workers > 1:
        seen = [(int(a[4]), int(a[6]), int(a[7])) for a in _InlineScanPool.waves]
    per_fault: dict[int, list[tuple[int, int]]] = {}
    for fault_id, conflicts, seconds in seen:
        per_fault.setdefault(fault_id, []).append((conflicts, seconds))
    escalating = [seq for seq in per_fault.values() if len(seq) >= 3]
    assert escalating, "no fault was attempted in three rounds"
    for seq in escalating:
        assert seq[:3] == [(10, 77), (20, 77), (30, 77)]
        assert all(pair == (30, 77) for pair in seq[3:])


@pytest.mark.unit
def test_scan_ceiling_hit_warns_the_run_may_not_reproduce(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    require_cpp_core: None,
) -> None:
    """A scan solve the wall-clock ceiling stopped (it ran the whole ceiling):
    the run warns; the instant conflict-cap stops beside it don't count."""
    import time

    import faultflow.runner.runner as runner_mod
    from faultflow.db.campaign import ensure_campaign

    monkeypatch.chdir(tmp_path)
    cfg, atpg_view, _generic, scan_ctx, fp = _tiny_dff_scan_workspace(tmp_path)
    cfg = dataclasses.replace(
        cfg,
        atpg=dataclasses.replace(
            cfg.atpg, sat_conflict_schedule="10,20,30", sat_ceiling_seconds=1
        ),
    )
    scan_ctx = dataclasses.replace(scan_ctx, cfg=cfg)
    core = runner_mod._load_core()
    assert core is not None
    monkeypatch.setattr(core, "atpg_random_vectors", lambda *_a, **_k: [])
    calls: list[int] = []

    def first_slow(*_args: object, **_kwargs: object) -> dict[str, object]:
        if not calls:
            time.sleep(1.05)
        calls.append(1)
        return {"result": "TIMEOUT", "vector": {}}

    monkeypatch.setattr(core, "solve_fault_atpg", first_slow)
    with connect(cfg.db_path) as conn:
        init_schema(conn)
        campaign_id = ensure_campaign(conn, "scan", fp)

    with caplog.at_level("WARNING"):
        run_progressive_scan_atpg(
            cfg,
            atpg_view,
            redundancy_model_id(fp),
            campaign_id=campaign_id,
            scan_ctx=scan_ctx,
            max_rounds=1,
            target_coverage=100.0,
        )

    assert len(calls) > 1
    warnings = [
        r.message
        for r in caplog.records
        if r.levelname == "WARNING" and "sat_ceiling_seconds" in r.message
    ]
    assert len(warnings) == 1
    assert " 1 SAT solve(s) " in warnings[0] and "reproduce" in warnings[0]


@pytest.mark.unit
def test_unsat_only_through_the_decompressor_is_compression_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, require_cpp_core: None
) -> None:
    """UNSAT through the decompressor proves no redundancy: the fault is solved
    again without it, and a test there leaves it compression_unresolved --
    testable, not through this decompressor; undetected, never redundant."""
    import faultflow.runner.runner as runner_mod
    from faultflow.db.campaign import ensure_campaign

    monkeypatch.chdir(tmp_path)
    cfg, atpg_view, generic, scan_ctx_base, fp = _tiny_dff_scan_workspace(tmp_path)
    scan_ctx = _with_compression(scan_ctx_base)
    core = runner_mod._load_core()
    assert core is not None
    with connect(cfg.db_path) as conn:
        init_schema(conn)
        campaign_id = ensure_campaign(conn, "scan", fp)
    target_id = _non_q_stem_fault_id(cfg, generic, campaign_id, scan_ctx)

    log: list[tuple[int, bool]] = []
    monkeypatch.setattr(core, "atpg_random_vectors", lambda *_a, **_k: [])
    monkeypatch.setattr(
        core,
        "solve_fault_atpg",
        _seeded_solve(target_id, seeded="UNSAT", free="SAT", log=log),
    )
    run_progressive_scan_atpg(
        cfg,
        atpg_view,
        redundancy_model_id(fp),
        campaign_id=campaign_id,
        scan_ctx=scan_ctx,
        max_rounds=1,
        target_coverage=100.0,
    )

    assert (target_id, True) in log and (target_id, False) in log
    with connect(cfg.db_path) as conn:
        init_schema(conn)
        row = conn.execute(
            """
            SELECT status, compression_unresolved, redundancy_model_id
            FROM faults WHERE id = ?
            """,
            (target_id,),
        ).fetchone()
    assert row is not None
    assert row["status"] == "undetected"
    assert int(row["compression_unresolved"]) == 1
    assert row["redundancy_model_id"] in ("", None)


@pytest.mark.unit
def test_unsat_through_and_without_the_decompressor_is_redundant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, require_cpp_core: None
) -> None:
    import faultflow.runner.runner as runner_mod
    from faultflow.db.campaign import ensure_campaign

    monkeypatch.chdir(tmp_path)
    cfg, atpg_view, generic, scan_ctx_base, fp = _tiny_dff_scan_workspace(tmp_path)
    scan_ctx = _with_compression(scan_ctx_base)
    core = runner_mod._load_core()
    assert core is not None
    with connect(cfg.db_path) as conn:
        init_schema(conn)
        campaign_id = ensure_campaign(conn, "scan", fp)
    target_id = _non_q_stem_fault_id(cfg, generic, campaign_id, scan_ctx)

    log: list[tuple[int, bool]] = []
    monkeypatch.setattr(core, "atpg_random_vectors", lambda *_a, **_k: [])
    monkeypatch.setattr(
        core,
        "solve_fault_atpg",
        _seeded_solve(target_id, seeded="UNSAT", free="UNSAT", log=log),
    )
    model_id = redundancy_model_id(fp)
    run_progressive_scan_atpg(
        cfg,
        atpg_view,
        model_id,
        campaign_id=campaign_id,
        scan_ctx=scan_ctx,
        max_rounds=1,
        target_coverage=100.0,
    )

    assert (target_id, False) in log
    with connect(cfg.db_path) as conn:
        init_schema(conn)
        row = conn.execute(
            """
            SELECT status, compression_unresolved, redundancy_model_id
            FROM faults WHERE id = ?
            """,
            (target_id,),
        ).fetchone()
    assert row is not None
    assert row["status"] == "redundant"
    assert int(row["compression_unresolved"]) == 0
    assert row["redundancy_model_id"] == model_id


def _with_fake_compaction(scan_ctx: ScanPipelineContext) -> ScanPipelineContext:
    """Attach a minimal CompactionMap to an otherwise-real ScanPipelineContext
    so the round loop's rejection_reasons-loading branch (gated on
    `compaction_map is not None`) actually executes -- these tests only
    exercise the UNSAT-branch classification logic, not compaction_map's own
    (separately tested) construction."""
    return dataclasses.replace(scan_ctx, compaction_map=CompactionMap(1, [[0]]))


@pytest.mark.unit
def test_build_scan_pipeline_context_populates_compaction_map(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from faultflow.config import CompactionConfig

    monkeypatch.chdir(tmp_path)
    cfg, _atpg_view, generic, scan_ctx, _fp = _tiny_dff_scan_workspace(tmp_path)
    # Compaction disabled by default (the workspace config has no
    # [compaction] section) -- confirm the no-op case first.
    assert scan_ctx.compaction_map is None

    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    enabled_cfg = dataclasses.replace(
        cfg, compaction=CompactionConfig(enabled=True, channels=2)
    )
    ctx_with_compaction = build_scan_pipeline_context(
        enabled_cfg,
        manifest,
        generic,
        scan_ctx.pseudo_port_map,
        scan_ctx.functional_output_order,
    )

    assert ctx_with_compaction.compaction_map is not None
    num_chains = len(manifest.get("scan_outputs", []))
    assert ctx_with_compaction.compaction_map.num_outputs == 2
    assert ctx_with_compaction.compaction_map.fanout == build_compactor_fanout(
        2, num_chains
    )


@pytest.mark.unit
def test_compaction_only_rejected_fault_unsat_sets_compaction_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, require_cpp_core: None
) -> None:
    import faultflow.runner.runner as runner_mod

    monkeypatch.chdir(tmp_path)
    cfg, atpg_view, generic, scan_ctx_base, fp = _tiny_dff_scan_workspace(tmp_path)
    scan_ctx = _with_fake_compaction(scan_ctx_base)
    core = runner_mod._load_core()
    assert core is not None

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        from faultflow.db.campaign import ensure_campaign

        campaign_id = ensure_campaign(conn, "scan", fp)

    target_id = _non_q_stem_fault_id(cfg, generic, campaign_id, scan_ctx)

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        seed_run_id = insert_run(conn, campaign_id)
        insert_pending_candidate(
            conn,
            campaign_id=campaign_id,
            run_id=seed_run_id,
            candidate_id=1,
            pattern="seed",
            source="sat",
            sat_target_fault_id=target_id,
        )
        commit_candidate(
            conn,
            campaign_id=campaign_id,
            run_id=seed_run_id,
            candidate_id=1,
            commit=CandidateCommit(
                status="rejected",
                protocol_sim_rejections=[
                    CandidateRejection(target_id, "compaction_indistinguishable")
                ],
                blocked_patterns=[(target_id, "seed")],
            ),
        )
        conn.commit()

    def unsat_solve(
        _json: str,
        _cell: str,
        _db: str,
        fault_id: int,
        *_rest: object,
        **_kwargs: object,
    ) -> dict[str, object]:
        if fault_id == target_id:
            return {"result": "UNSAT", "vector": {}}
        return {"result": "TIMEOUT", "vector": {}}

    monkeypatch.setattr(core, "atpg_random_vectors", lambda *_a, **_k: [])
    monkeypatch.setattr(core, "solve_fault_atpg", unsat_solve)

    model_id = redundancy_model_id(fp)
    run_progressive_scan_atpg(
        cfg,
        atpg_view,
        model_id,
        campaign_id=campaign_id,
        scan_ctx=scan_ctx,
        max_rounds=1,
        target_coverage=100.0,
    )

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        row = conn.execute(
            """
            SELECT status, compaction_unresolved, redundancy_model_id
            FROM faults WHERE id = ?
            """,
            (target_id,),
        ).fetchone()
    assert row is not None
    assert row["status"] == "undetected"
    assert int(row["compaction_unresolved"]) == 1
    assert row["redundancy_model_id"] in ("", None)


@pytest.mark.unit
def test_mixed_compaction_rejection_history_unsat_still_marks_redundant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, require_cpp_core: None
) -> None:
    """Regression guard: a fault whose blocked history mixes a compaction
    rejection with an unrelated (here: protocol) rejection reason must NOT be
    reclassified -- the old mark_fault_redundant behavior must be preserved
    exactly."""
    import faultflow.runner.runner as runner_mod

    monkeypatch.chdir(tmp_path)
    cfg, atpg_view, generic, scan_ctx_base, fp = _tiny_dff_scan_workspace(tmp_path)
    scan_ctx = _with_fake_compaction(scan_ctx_base)
    core = runner_mod._load_core()
    assert core is not None

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        from faultflow.db.campaign import ensure_campaign

        campaign_id = ensure_campaign(conn, "scan", fp)

    target_id = _non_q_stem_fault_id(cfg, generic, campaign_id, scan_ctx)

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        seed_run_id = insert_run(conn, campaign_id)
        insert_pending_candidate(
            conn,
            campaign_id=campaign_id,
            run_id=seed_run_id,
            candidate_id=1,
            pattern="seed1",
            source="sat",
            sat_target_fault_id=target_id,
        )
        commit_candidate(
            conn,
            campaign_id=campaign_id,
            run_id=seed_run_id,
            candidate_id=1,
            commit=CandidateCommit(
                status="rejected",
                protocol_sim_rejections=[
                    CandidateRejection(target_id, "compaction_indistinguishable")
                ],
                blocked_patterns=[(target_id, "seed1")],
            ),
        )
        insert_pending_candidate(
            conn,
            campaign_id=campaign_id,
            run_id=seed_run_id,
            candidate_id=2,
            pattern="seed2",
            source="sat",
            sat_target_fault_id=target_id,
        )
        commit_candidate(
            conn,
            campaign_id=campaign_id,
            run_id=seed_run_id,
            candidate_id=2,
            commit=CandidateCommit(
                status="rejected",
                protocol_sim_rejections=[
                    CandidateRejection(target_id, "no_capture_or_unload_effect")
                ],
                blocked_patterns=[(target_id, "seed2")],
            ),
        )
        conn.commit()

    def unsat_solve(
        _json: str,
        _cell: str,
        _db: str,
        fault_id: int,
        *_rest: object,
        **_kwargs: object,
    ) -> dict[str, object]:
        if fault_id == target_id:
            return {"result": "UNSAT", "vector": {}}
        return {"result": "TIMEOUT", "vector": {}}

    monkeypatch.setattr(core, "atpg_random_vectors", lambda *_a, **_k: [])
    monkeypatch.setattr(core, "solve_fault_atpg", unsat_solve)

    model_id = redundancy_model_id(fp)
    run_progressive_scan_atpg(
        cfg,
        atpg_view,
        model_id,
        campaign_id=campaign_id,
        scan_ctx=scan_ctx,
        max_rounds=1,
        target_coverage=100.0,
    )

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        row = conn.execute(
            """
            SELECT status, compaction_unresolved, redundancy_model_id
            FROM faults WHERE id = ?
            """,
            (target_id,),
        ).fetchone()
    assert row is not None
    assert row["status"] == "redundant"
    assert int(row["compaction_unresolved"]) == 0
    assert row["redundancy_model_id"] == model_id


def _with_compression_and_compaction(
    scan_ctx: ScanPipelineContext,
) -> ScanPipelineContext:
    """Compression (_with_compression) AND a CompactionMap on one context: the
    round loop with both active on the same campaign, proving the two compose
    rather than just each classification in isolation (see the "Combined
    Compression + Compaction" plan)."""
    return dataclasses.replace(
        _with_compression(scan_ctx), compaction_map=CompactionMap(1, [[0]])
    )


@pytest.mark.unit
def test_testable_only_without_the_decompressor_with_compaction_also_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, require_cpp_core: None
) -> None:
    """A fault UNSAT through the decompressor but testable without it is
    compression_unresolved (not compaction_unresolved, not redundant) with
    compaction ALSO active -- even when its rejection history is
    compaction-only: the decompressor verdict comes first."""
    import faultflow.runner.runner as runner_mod

    monkeypatch.chdir(tmp_path)
    cfg, atpg_view, generic, scan_ctx_base, fp = _tiny_dff_scan_workspace(tmp_path)
    scan_ctx = _with_compression_and_compaction(scan_ctx_base)
    core = runner_mod._load_core()
    assert core is not None

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        from faultflow.db.campaign import ensure_campaign

        campaign_id = ensure_campaign(conn, "scan", fp)

    target_id = _non_q_stem_fault_id(cfg, generic, campaign_id, scan_ctx)

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        seed_run_id = insert_run(conn, campaign_id)
        insert_pending_candidate(
            conn,
            campaign_id=campaign_id,
            run_id=seed_run_id,
            candidate_id=1,
            pattern="seed",
            source="sat",
            sat_target_fault_id=target_id,
        )
        commit_candidate(
            conn,
            campaign_id=campaign_id,
            run_id=seed_run_id,
            candidate_id=1,
            commit=CandidateCommit(
                status="rejected",
                protocol_sim_rejections=[
                    CandidateRejection(target_id, "compaction_indistinguishable")
                ],
                blocked_patterns=[(target_id, "seed")],
            ),
        )
        conn.commit()

    log: list[tuple[int, bool]] = []
    monkeypatch.setattr(core, "atpg_random_vectors", lambda *_a, **_k: [])
    monkeypatch.setattr(
        core,
        "solve_fault_atpg",
        _seeded_solve(target_id, seeded="UNSAT", free="SAT", log=log),
    )

    model_id = redundancy_model_id(fp)
    run_progressive_scan_atpg(
        cfg,
        atpg_view,
        model_id,
        campaign_id=campaign_id,
        scan_ctx=scan_ctx,
        max_rounds=1,
        target_coverage=100.0,
    )

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        row = conn.execute(
            """
            SELECT status, compression_unresolved, compaction_unresolved,
                   redundancy_model_id
            FROM faults WHERE id = ?
            """,
            (target_id,),
        ).fetchone()
    assert row is not None
    assert row["status"] == "undetected"
    assert int(row["compression_unresolved"]) == 1
    assert int(row["compaction_unresolved"]) == 0
    assert row["redundancy_model_id"] in ("", None)


@pytest.mark.unit
def test_compaction_only_rejected_with_compression_also_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, require_cpp_core: None
) -> None:
    """A fault whose entire rejection history is compaction-only, UNSAT
    through the decompressor and without it, must land compaction_unresolved
    (not compression_unresolved, not redundant) when compression is ALSO
    active."""
    import faultflow.runner.runner as runner_mod

    monkeypatch.chdir(tmp_path)
    cfg, atpg_view, generic, scan_ctx_base, fp = _tiny_dff_scan_workspace(tmp_path)
    scan_ctx = _with_compression_and_compaction(scan_ctx_base)
    core = runner_mod._load_core()
    assert core is not None

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        from faultflow.db.campaign import ensure_campaign

        campaign_id = ensure_campaign(conn, "scan", fp)

    target_id = _non_q_stem_fault_id(cfg, generic, campaign_id, scan_ctx)

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        seed_run_id = insert_run(conn, campaign_id)
        insert_pending_candidate(
            conn,
            campaign_id=campaign_id,
            run_id=seed_run_id,
            candidate_id=1,
            pattern="seed",
            source="sat",
            sat_target_fault_id=target_id,
        )
        commit_candidate(
            conn,
            campaign_id=campaign_id,
            run_id=seed_run_id,
            candidate_id=1,
            commit=CandidateCommit(
                status="rejected",
                protocol_sim_rejections=[
                    CandidateRejection(target_id, "compaction_indistinguishable")
                ],
                blocked_patterns=[(target_id, "seed")],
            ),
        )
        conn.commit()

    def unsat_solve(
        _json: str,
        _cell: str,
        _db: str,
        fault_id: int,
        *_rest: object,
        **_kwargs: object,
    ) -> dict[str, object]:
        if fault_id == target_id:
            return {"result": "UNSAT", "vector": {}}
        return {"result": "TIMEOUT", "vector": {}}

    monkeypatch.setattr(core, "atpg_random_vectors", lambda *_a, **_k: [])
    monkeypatch.setattr(core, "solve_fault_atpg", unsat_solve)

    model_id = redundancy_model_id(fp)
    run_progressive_scan_atpg(
        cfg,
        atpg_view,
        model_id,
        campaign_id=campaign_id,
        scan_ctx=scan_ctx,
        max_rounds=1,
        target_coverage=100.0,
    )

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        row = conn.execute(
            """
            SELECT status, compression_unresolved, compaction_unresolved,
                   redundancy_model_id
            FROM faults WHERE id = ?
            """,
            (target_id,),
        ).fetchone()
    assert row is not None
    assert row["status"] == "undetected"
    assert int(row["compression_unresolved"]) == 0
    assert int(row["compaction_unresolved"]) == 1
    assert row["redundancy_model_id"] in ("", None)


@pytest.mark.unit
def test_mixed_compaction_history_both_active_marks_redundant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, require_cpp_core: None
) -> None:
    """A fault rejected by the protocol in one round and compaction in
    another, UNSAT through the decompressor and without it (compression and
    compaction both active), must fall through to mark_fault_redundant --
    _is_compaction_only_rejected can't match a mixed reason set, and the
    decompressor's re-solve found no test either."""
    import faultflow.runner.runner as runner_mod

    monkeypatch.chdir(tmp_path)
    cfg, atpg_view, generic, scan_ctx_base, fp = _tiny_dff_scan_workspace(tmp_path)
    scan_ctx = _with_compression_and_compaction(scan_ctx_base)
    core = runner_mod._load_core()
    assert core is not None

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        from faultflow.db.campaign import ensure_campaign

        campaign_id = ensure_campaign(conn, "scan", fp)

    target_id = _non_q_stem_fault_id(cfg, generic, campaign_id, scan_ctx)

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        seed_run_id = insert_run(conn, campaign_id)
        insert_pending_candidate(
            conn,
            campaign_id=campaign_id,
            run_id=seed_run_id,
            candidate_id=1,
            pattern="seed1",
            source="sat",
            sat_target_fault_id=target_id,
        )
        commit_candidate(
            conn,
            campaign_id=campaign_id,
            run_id=seed_run_id,
            candidate_id=1,
            commit=CandidateCommit(
                status="rejected",
                protocol_sim_rejections=[
                    CandidateRejection(target_id, "no_capture_or_unload_effect")
                ],
                blocked_patterns=[(target_id, "seed1")],
            ),
        )
        insert_pending_candidate(
            conn,
            campaign_id=campaign_id,
            run_id=seed_run_id,
            candidate_id=2,
            pattern="seed2",
            source="sat",
            sat_target_fault_id=target_id,
        )
        commit_candidate(
            conn,
            campaign_id=campaign_id,
            run_id=seed_run_id,
            candidate_id=2,
            commit=CandidateCommit(
                status="rejected",
                protocol_sim_rejections=[
                    CandidateRejection(target_id, "compaction_indistinguishable")
                ],
                blocked_patterns=[(target_id, "seed2")],
            ),
        )
        conn.commit()

    def unsat_solve(
        _json: str,
        _cell: str,
        _db: str,
        fault_id: int,
        *_rest: object,
        **_kwargs: object,
    ) -> dict[str, object]:
        if fault_id == target_id:
            return {"result": "UNSAT", "vector": {}}
        return {"result": "TIMEOUT", "vector": {}}

    monkeypatch.setattr(core, "atpg_random_vectors", lambda *_a, **_k: [])
    monkeypatch.setattr(core, "solve_fault_atpg", unsat_solve)

    model_id = redundancy_model_id(fp)
    run_progressive_scan_atpg(
        cfg,
        atpg_view,
        model_id,
        campaign_id=campaign_id,
        scan_ctx=scan_ctx,
        max_rounds=1,
        target_coverage=100.0,
    )

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        row = conn.execute(
            """
            SELECT status, compression_unresolved, compaction_unresolved,
                   redundancy_model_id
            FROM faults WHERE id = ?
            """,
            (target_id,),
        ).fetchone()
    assert row is not None
    assert row["status"] == "redundant"
    assert int(row["compression_unresolved"]) == 0
    assert int(row["compaction_unresolved"]) == 0
    assert row["redundancy_model_id"] == model_id


@pytest.mark.unit
@pytest.mark.golden
def test_scan_colliding_sat_witness_does_not_permanently_stall_a_fault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, require_cpp_core: None
) -> None:
    """Regression for the same missing-`rejected_patterns`-update bug covered
    by test_progressive_atpg.py's
    test_colliding_sat_witness_does_not_permanently_stall_a_fault, but in the
    ACTUAL code path every real repro run went through: `sim --scan`
    delegates entirely to run_progressive_scan_atpg (run_progressive_native_atpg
    hands off whenever campaign_type==CAMPAIGN_TYPE_SCAN). See that test's
    docstring for the full mechanism.

    Two distinct faults' SAT witnesses collide (fault B's solver deterministically
    re-derives fault A's already-accepted vector). Accept/reject is fully mocked
    (verify_fault_candidate, simulate_tentative_preloaded, reduced_protocol_matches)
    so the test doesn't depend on tiny_dff's specific real fault semantics --
    only on whether the collision is correctly blocked on retry."""
    import faultflow.runner.runner as runner_mod

    monkeypatch.chdir(tmp_path)
    cfg, atpg_view, _generic, scan_ctx, fp = _tiny_dff_scan_workspace(tmp_path)
    core = runner_mod._load_core()
    assert core is not None

    from faultflow.runner.runner import _port_names

    input_order = _port_names(atpg_view, cfg.top, "input")
    assert input_order, "tiny_dff scan view has no reduced PIs"
    v1 = {name: (i == 0) for i, name in enumerate(input_order)}
    v2 = {name: not val for name, val in v1.items()}
    key1 = pattern_key(v1, input_order)

    fault_a_id: list[int | None] = [None]
    fault_b_id: list[int | None] = [None]

    def colliding_sat_solve(*args: object, **kwargs: object) -> dict[str, object]:
        del kwargs
        fault_id = int(cast(Any, args[3]))
        blocked = list(cast(Any, args[4]))
        if fault_a_id[0] is None:
            fault_a_id[0] = fault_id
        elif fault_b_id[0] is None and fault_id != fault_a_id[0]:
            fault_b_id[0] = fault_id
        if fault_id == fault_a_id[0]:
            return {"result": "SAT", "vector": dict(v1)}
        if fault_id == fault_b_id[0]:
            if key1 in blocked:
                return {"result": "SAT", "vector": dict(v2)}
            # Deterministic collision: fault A's witness, which does NOT
            # genuinely detect fault B (simulate_tentative_preloaded is
            # mocked below to confirm exactly that).
            return {"result": "SAT", "vector": dict(v1)}
        return {"result": "TIMEOUT", "vector": {}}

    def tentative_by_vector(*args: object, **_kwargs: object) -> list[int]:
        vector_arg = args[3]
        if vector_arg == v1 and fault_a_id[0] is not None:
            return [fault_a_id[0]]
        if vector_arg == v2 and fault_b_id[0] is not None:
            return [fault_b_id[0]]
        return []

    monkeypatch.setattr(core, "atpg_random_vectors", lambda *_a, **_k: [])
    monkeypatch.setattr(core, "solve_fault_atpg", colliding_sat_solve)
    monkeypatch.setattr(core, "verify_fault_candidate", lambda *_a, **_k: True)
    monkeypatch.setattr(core, "simulate_tentative_preloaded", tentative_by_vector)
    monkeypatch.setattr(
        "faultflow.scan.detection_pipeline.reduced_protocol_matches",
        lambda *_a, **_k: True,
    )

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        from faultflow.db.campaign import ensure_campaign

        campaign_id = ensure_campaign(conn, "scan", fp)

    model_id = redundancy_model_id(fp)
    _, stats, _, _, _ = run_progressive_scan_atpg(
        cfg,
        atpg_view,
        model_id,
        campaign_id=campaign_id,
        scan_ctx=scan_ctx,
        max_rounds=5,
        target_coverage=100.0,
    )

    assert fault_a_id[0] is not None and fault_b_id[0] is not None
    assert fault_a_id[0] != fault_b_id[0]
    assert stats.protocol_no_progress_rounds >= 1

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        fault_b = conn.execute(
            "SELECT status FROM faults WHERE id = ?", (fault_b_id[0],)
        ).fetchone()
        outcomes_b = conn.execute(
            "SELECT COUNT(*) AS n FROM fault_sat_outcome WHERE fault_id = ?",
            (fault_b_id[0],),
        ).fetchone()
    assert fault_b is not None
    # Pre-fix: stays "undetected" forever (the collision never clears).
    assert fault_b["status"] == "detected"
    assert outcomes_b is not None and int(outcomes_b["n"]) == 0


@pytest.mark.unit
@pytest.mark.golden
@pytest.mark.parametrize("outcome", ["pass", "fail"])
def test_q_stem_sa_the_view_shows_is_the_protocols_to_credit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    require_cpp_core: None,
    outcome: str,
) -> None:
    # Regression for the Q-stem PPO-bypass bug (dc559ca): a scan-FF Q-stem
    # stuck-at fault is observed in the reduced view because its Q net maps to a
    # PPI that fans out to the PPOs/POs. That functional detection must NOT be
    # discarded for the capture-value-only shortcut: a Q-stem fault whose own
    # captured D equals the stuck value (here all inputs are 0, so captured D=0)
    # was missed for SA0. Nor is it trusted directly: the flops before this one
    # shift out through the stuck Q, so the unload may lose it
    # (test_q_stem_unload_credit.py). The full protocol decides it, and it alone:
    # SA1 is credited by the captured value.
    import faultflow.runner.runner as runner_mod

    monkeypatch.chdir(tmp_path)
    cfg, atpg_view, _generic, scan_ctx, fp = _tiny_dff_scan_workspace(tmp_path)
    core = runner_mod._load_core()
    assert core is not None

    from faultflow.runner.runner import _port_names

    input_order = _port_names(atpg_view, cfg.top, "input")
    candidate = {name: False for name in input_order}
    q_stem = next(iter(scan_ctx.q_stem_site_keys))

    def detect_every_active(*_args: object, **_kwargs: object) -> list[int]:
        preloaded = _args[2]
        assert isinstance(preloaded, list)
        return [int(t[0]) for t in preloaded]

    protocol_calls: list[object] = []

    def protocol_spy(*_args: object, **kwargs: object) -> dict[str, object]:
        faults = kwargs.get("faults", [])
        assert isinstance(faults, list)
        protocol_calls.append([sa for _, sa in faults])
        lanes = [{"fault_index": i, "outcome": outcome} for i in range(len(faults))]
        return {"batches": [{"lanes": lanes}]}

    monkeypatch.setattr(core, "atpg_random_vectors", lambda *_a, **_k: [])
    monkeypatch.setattr(
        core,
        "solve_fault_atpg",
        lambda *_a, **_k: {"result": "SAT", "vector": candidate},
    )
    monkeypatch.setattr(core, "verify_fault_candidate", lambda *_a, **_k: True)
    monkeypatch.setattr(core, "simulate_tentative_preloaded", detect_every_active)
    monkeypatch.setattr(core, "simulate_scan_protocol_faults", protocol_spy)
    monkeypatch.setattr(
        "faultflow.scan.detection_pipeline.reduced_protocol_matches",
        lambda *_a, **_k: True,
    )

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        from faultflow.db.campaign import ensure_campaign

        campaign_id = ensure_campaign(conn, "scan", fp)

    run_progressive_scan_atpg(
        cfg,
        atpg_view,
        redundancy_model_id(fp),
        campaign_id=campaign_id,
        scan_ctx=scan_ctx,
        max_rounds=1,
        target_coverage=100.0,
    )

    with connect(cfg.db_path) as conn:
        init_schema(conn)
        rows = conn.execute(
            """
            SELECT fault_type, status
            FROM faults
            WHERE campaign_id = ? AND fault_site_key = ?
            """,
            (campaign_id, q_stem),
        ).fetchall()

    statuses = {str(row["fault_type"]).lower(): str(row["status"]) for row in rows}
    assert statuses.get("sa0") == ("detected" if outcome == "pass" else "undetected")
    assert statuses.get("sa1") == "detected"
    assert protocol_calls and all(call == [0] for call in protocol_calls)


def _classified_sites(
    cfg: Any, campaign_id: int
) -> tuple[set[tuple[str, str]], set[tuple[str, str]], dict[str, Any]]:
    """(blackbox_unresolved sites, redundant sites, summary) of a campaign."""
    with connect(cfg.db_path) as conn:
        init_schema(conn)
        rows = conn.execute(
            """
            SELECT fault_site_key, fault_type, status, blackbox_unresolved
            FROM faults
            WHERE campaign_id = ? AND exclusion = 'none' AND collapsed_into IS NULL
            """,
            (campaign_id,),
        ).fetchall()
        data = summary(conn, campaign_id=campaign_id)
    blocked = set()
    redundant = set()
    for row in rows:
        site = (str(row["fault_site_key"]), str(row["fault_type"]).lower())
        if int(row["blackbox_unresolved"]):
            assert row["status"] == "undetected", site
            blocked.add(site)
        if row["status"] == "redundant":
            redundant.add(site)
    return blocked, redundant, data


def _both(site: str) -> set[tuple[str, str]]:
    return {(site, "sa0"), (site, "sa1")}


# What only the memory's inputs see: u_mem.din (net 8, BUF(D)) and the
# constant nets tied off to u_mem.cfg (-1 and -2 are the netlist's constant-0
# and constant-1 nets). A tie holding a blackbox output at 0 must not hang off
# net -1, or its s-a-1 would reach Y through the tie and read as detected.
_MEMORY_INPUT_SIDE = (
    _both("net:8:stem")
    | _both("net:3:branch:g_buf:A")
    | _both("net:-1:stem")
    | _both("net:-2:stem")
)
# A constant net stuck at its own value is never excited, whatever the memory
# does: redundant.
_CONSTANT_AT_ITS_VALUE = {("net:-1:stem", "sa0"), ("net:-2:stem", "sa1")}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("launch_mode", "expected_blocked", "expected_redundant"),
    [
        (
            None,
            # Y = dout & A is the only point dout, Y and A reach, and a scan
            # test doesn't know dout: Y is unobserved. With dout tied to 0,
            # dout s-a-1 and Y s-a-1 used to read as detected at Y.
            _both("net:6:stem")
            | _both("net:7:stem")
            | _both("net:5:stem")
            | (_MEMORY_INPUT_SIDE - _CONSTANT_AT_ITS_VALUE),
            _CONSTANT_AT_ITS_VALUE,
        ),
        (
            "loc",
            # dout and Y transition only if dout changes between the frames.
            _both("net:6:stem") | _both("net:7:stem"),
            # A and D are real PIs, held launch -> capture, and the constants
            # are constant: none of them ever transitions.
            _MEMORY_INPUT_SIDE
            | _both("net:5:stem")
            | _both("net:3:stem")
            | _both("net:3:branch:u0:D"),
        ),
    ],
)
def test_unsat_only_because_of_a_blackbox_is_blackbox_unresolved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    require_cpp_core: None,
    launch_mode: str | None,
    expected_blocked: set[tuple[str, str]],
    expected_redundant: set[tuple[str, str]],
) -> None:
    """The scan view makes the memory opaque -- its inputs unobserved, and its
    output unknown, so Y, which it reaches, is unobserved too -- so a fault
    only Y or the memory's input sees is UNSAT. It is not redundant, though:
    the UNSAT branch re-solves it on the blackbox-transparent twin, finds a
    test, and marks it blackbox_unresolved (Tessent's AU.BB) -- undetected,
    counted in the denominator, and never retried. Only a fault untestable
    whatever the memory does stays redundant.

    The LOC case also pins that the twin's free dout port is not held between
    the launch and capture frames the way a real PI is: held, dout could never
    transition and its faults would be misfiled as redundant."""
    monkeypatch.chdir(tmp_path)
    cfg, atpg_view, _generic, scan_ctx, fp = _tiny_dff_scan_workspace(
        tmp_path, with_memory=True, launch_mode=launch_mode
    )
    with connect(cfg.db_path) as conn:
        init_schema(conn)
        from faultflow.db.campaign import ensure_campaign

        campaign_id = ensure_campaign(conn, "scan", fp)

    _vectors, stats, *_rest = run_progressive_scan_atpg(
        cfg,
        atpg_view,
        redundancy_model_id(fp),
        campaign_id=campaign_id,
        scan_ctx=scan_ctx,
        max_rounds=3,
        target_coverage=100.0,
        transition=launch_mode is not None,
        launch_mode=launch_mode or "loc",
    )

    blocked, redundant, data = _classified_sites(cfg, campaign_id)
    assert blocked == expected_blocked
    assert redundant == expected_redundant
    assert data["blackbox_unresolved"] == len(expected_blocked)
    # Classified once, then out of the active set: nothing is left to retry.
    assert stats.terminal_reason == "COMPLETE"
    assert stats.rounds == 1
