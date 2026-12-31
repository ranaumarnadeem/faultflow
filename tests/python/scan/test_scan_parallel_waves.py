"""The scan ATPG loop's parallel path solves a round in bounded waves.

With ``[atpg] workers > 1``, run_progressive_scan_atpg used to pre-solve EVERY
active fault of a round in the worker pool, and keep every result (a SAT
result with its whole vector: launch and capture for a transition) before it
processed a single candidate. On picorv32a LOC, ~76,000 faults are still
active after random fill: the parent grew to ~22 GB and was killed after
2h12m. One worker finishes the same 300 candidates in ~600 s, because the
serial loop never solves a fault an earlier vector of the round detected.

The loop now dispatches the round in waves of ``workers * SAT_WAVE_FACTOR``
still-active faults, in the sorted active order; a wave's results are all
processed (candidates graded, detected faults dropped) before the next wave is
solved, and each result is released once read. These tests patch
``ProcessPoolExecutor.map`` to run the real ``solve_fault_worker`` in this
process, so every wave is recorded and the verdicts are the real ones.
"""

from __future__ import annotations

import gc
import json
import weakref
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from faultflow.config import load_config
from faultflow.db import connect, init_schema
from faultflow.db.campaign import ensure_campaign
from faultflow.runner.progressive_atpg import SAT_WAVE_FACTOR, redundancy_model_id
from faultflow.runner.runner import RunnerError, _load_core
from faultflow.scan import stitch_scan_json
from faultflow.scan.atpg_view import build_scan_atpg_view
from faultflow.scan.detection_pipeline import (
    build_scan_pipeline_context,
    run_progressive_scan_atpg,
)
from faultflow.scan.reports import hash_file, manifest_from_result, utc_timestamp

ROOT = Path(__file__).resolve().parents[3]
CELL_MAP = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
TOP = "flop_bank"

# (model lines, transition, launch_mode) per fault model the scan loop solves.
MODELS = {
    "stuck_at": ("", False, "loc"),
    "loc": ("model = transition\nlaunch = loc\n", True, "loc"),
    "los": ("model = transition\nlaunch = los\n", True, "los"),
}


def _flop_bank_json(n: int) -> dict[str, object]:
    """`n` independent bits, D_i -> flop -> Q_i -> inverter -> Y_i: enough
    faults for several waves at a small worker count, and a vector that tests
    one bit's faults tests other bits' faults too (a later wave must not solve
    them)."""
    ports: dict[str, Any] = {"CLK": {"direction": "input", "bits": [2]}}
    cells: dict[str, Any] = {}
    netnames: dict[str, Any] = {"CLK": {"hide_name": 0, "bits": [2], "attributes": {}}}
    for i in range(n):
        d, q, y = 3 * i + 3, 3 * i + 4, 3 * i + 5
        ports[f"D{i}"] = {"direction": "input", "bits": [d]}
        ports[f"Y{i}"] = {"direction": "output", "bits": [y]}
        cells[f"u_ff{i}"] = {
            "hide_name": 0,
            "type": "sky130_fd_sc_hd__dfxtp_1",
            "parameters": {},
            "attributes": {},
            "port_directions": {"CLK": "input", "D": "input", "Q": "output"},
            "connections": {"CLK": [2], "D": [d], "Q": [q]},
        }
        cells[f"u_inv{i}"] = {
            "hide_name": 0,
            "type": "sky130_fd_sc_hd__inv_1",
            "parameters": {},
            "attributes": {},
            "port_directions": {"A": "input", "Y": "output"},
            "connections": {"A": [q], "Y": [y]},
        }
        for name, bit in ((f"D{i}", d), (f"Q{i}", q), (f"Y{i}", y)):
            netnames[name] = {"hide_name": 0, "bits": [bit], "attributes": {}}
    return {
        "modules": {
            TOP: {
                "attributes": {"top": "1"},
                "ports": ports,
                "cells": cells,
                "netnames": netnames,
            }
        }
    }


def _run_bank(
    tmp_path: Path, *, model: str, workers: int, n: int = 12
) -> tuple[Any, int]:
    """One scan ATPG round on the flop bank: no random fill, so every fault
    goes to SAT. Returns (cfg, campaign_id)."""
    model_lines, transition, launch_mode = MODELS[model]
    tmp_path.mkdir(parents=True, exist_ok=True)
    source = tmp_path / f"{TOP}.json"
    source.write_text(json.dumps(_flop_bank_json(n), indent=2) + "\n", encoding="utf-8")
    cfg_path = tmp_path / "config.ofs"
    cfg_path.write_text(
        f"""
[design]
netlist = {source}
cell_lib = {CELL_MAP}
output_root = {tmp_path / "output"}
[fault_model]
{model_lines}collapsing = false
[simulation]
unsupported_cells = fail
[atpg]
mode = comb
random_vectors = 0
max_rounds = 1
workers = {workers}
""".strip() + "\n",
        encoding="utf-8",
    )
    cfg = load_config(cfg_path, TOP)
    assert cfg.atpg.workers == workers
    cfg.ensure_workspace()
    generic = cfg.scan_json_path
    techmap = cfg.generated_scripts_dir / "faultflow_scanff_map.v"
    techmap.write_text("// test\n", encoding="utf-8")
    result = stitch_scan_json(source, CELL_MAP, TOP, generic)
    manifest = manifest_from_result(result, source, techmap, None)
    manifest["latest_check"] = {
        "timestamp": utc_timestamp(),
        "status": "PASS",
        "warnings": [],
        "errors": [],
        "normal_mode": {"vector_count": 0},
        "generic_json_hash": hash_file(generic),
    }
    cfg.scan_manifest_path.write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    view, pseudo_port_map = build_scan_atpg_view(
        json.loads(generic.read_text(encoding="utf-8")), manifest
    )
    atpg_view = cfg.intermediate_dir / "scan_atpg_view.json"
    atpg_view.write_text(json.dumps(view, indent=2) + "\n", encoding="utf-8")

    from faultflow.runner.runner import _port_names

    functional_outputs = [
        port
        for port in _port_names(atpg_view, cfg.top, "output")
        if not port.startswith("__ppo_")
    ]
    scan_ctx = build_scan_pipeline_context(
        cfg, manifest, generic, pseudo_port_map, functional_outputs
    )
    fp = {
        "top": cfg.top,
        "netlist_hash": f"bank-{model}",
        "cell_lib_hash": "cell-test",
        "config_hash": "cfg-test",
        "template_hash": "tmpl-test",
        "yosys_version": "yosys",
        "faultflow_version": "test",
        "collapsing": 0,
        "unsupported_cells": "fail",
        "include_clock_faults": 0,
        "include_reset_faults": 0,
        "fault_model": "transition" if transition else "stuck_at",
        "manifest_hash": str(manifest.get("generic_json_hash", "")),
        "atpg_view_schema_ver": "scan-atpg-view-observe-buf-1",
    }
    with connect(cfg.db_path) as conn:
        init_schema(conn)
        campaign_id = ensure_campaign(conn, "scan", fp)
    run_progressive_scan_atpg(
        cfg,
        atpg_view,
        redundancy_model_id(fp),
        campaign_id=campaign_id,
        scan_ctx=scan_ctx,
        max_rounds=1,
        target_coverage=100.0,
        transition=transition,
        launch_mode=launch_mode,
    )
    return cfg, campaign_id


def _results(db_path: Path, campaign_id: int) -> tuple[list[tuple], list[tuple]]:
    """Every per-fault verdict and every accepted vector of the campaign."""
    with connect(db_path) as conn:
        init_schema(conn)
        faults = [
            tuple(row)
            for row in conn.execute(
                "SELECT id, status, detected_by_vector, protocol_unresolved "
                "FROM faults WHERE campaign_id = ? ORDER BY id",
                (campaign_id,),
            )
        ]
        vectors = [
            tuple(row)
            for row in conn.execute(
                "SELECT vector_index, pattern, launch_pattern FROM vectors "
                "WHERE campaign_id = ? ORDER BY vector_index",
                (campaign_id,),
            )
        ]
    return faults, vectors


class _WaveRecorder:
    """Stands in for ProcessPoolExecutor.map: solves each task in this process
    with the real worker, and records every wave (its fault ids, and how many
    of them were still undetected in the database when it was dispatched)."""

    def __init__(self) -> None:
        self.waves: list[list[int]] = []
        self.undetected_at_dispatch: list[int] = []

    # An instance set as ProcessPoolExecutor.map is not bound to the executor
    # (it is no descriptor): the call carries no executor argument.
    def __call__(self, fn: Any, tasks: Any, *_a: Any, **_k: Any) -> Any:
        tasks = list(tasks)
        ids = [int(task[4]) for task in tasks]
        self.waves.append(ids)
        db_path = Path(str(tasks[0][3])) if tasks else None
        if db_path is not None:
            with connect(db_path) as conn:
                marks = ",".join("?" * len(ids))
                self.undetected_at_dispatch.append(
                    int(
                        conn.execute(
                            f"SELECT COUNT(*) FROM faults WHERE id IN ({marks}) "
                            "AND status = 'undetected'",
                            ids,
                        ).fetchone()[0]
                    )
                )
        return [fn(task) for task in tasks]


def _active_at_sat_start(db_path: Path, campaign_id: int) -> int:
    """Faults the SAT phase started with (random_vectors = 0: every
    gradeable fault), counted after the run from their final dispositions."""
    with connect(db_path) as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM faults WHERE campaign_id = ? "
                "AND exclusion = 'none' AND collapsed_into IS NULL "
                "AND blackbox_unresolved = 0",
                (campaign_id,),
            ).fetchone()[0]
        )


@pytest.mark.unit
@pytest.mark.sequential
@pytest.mark.parametrize("model", sorted(MODELS))
@pytest.mark.parametrize("workers", [2, 4])
def test_scan_parallel_round_is_solved_in_bounded_waves(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    require_cpp_core: None,
    model: str,
    workers: int,
) -> None:
    """GIVEN a round with more active faults than one wave holds
    WHEN the scan loop runs with workers > 1
    THEN no single dispatch carries more than workers * SAT_WAVE_FACTOR
    faults, and the round takes more than one wave."""
    monkeypatch.chdir(tmp_path)
    recorder = _WaveRecorder()
    monkeypatch.setattr(ProcessPoolExecutor, "map", recorder)
    cfg, campaign_id = _run_bank(tmp_path, model=model, workers=workers, n=24)

    wave_size = workers * SAT_WAVE_FACTOR
    assert (
        _active_at_sat_start(cfg.db_path, campaign_id) > wave_size
    ), "the design must give more active faults than one wave"
    assert recorder.waves, "the parallel path was never used"
    assert max(len(wave) for wave in recorder.waves) <= wave_size, (
        f"a dispatch carried {max(len(w) for w in recorder.waves)} faults; "
        f"a wave holds at most {wave_size}"
    )
    assert len(recorder.waves) >= 2


@pytest.mark.unit
@pytest.mark.sequential
@pytest.mark.parametrize("model", sorted(MODELS))
def test_scan_parallel_never_solves_a_fault_an_earlier_wave_detected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    require_cpp_core: None,
    model: str,
) -> None:
    """GIVEN vectors of one wave that detect faults further down the round
    WHEN the next wave is dispatched
    THEN it carries only faults still undetected, each fault is dispatched at
    most once, and fewer faults reach the solver than the round started with
    (the old path solved them all)."""
    monkeypatch.chdir(tmp_path)
    recorder = _WaveRecorder()
    monkeypatch.setattr(ProcessPoolExecutor, "map", recorder)
    cfg, campaign_id = _run_bank(tmp_path, model=model, workers=2, n=24)

    dispatched = [fid for wave in recorder.waves for fid in wave]
    assert len(dispatched) == len(set(dispatched)), "a fault was solved twice"
    assert recorder.undetected_at_dispatch == [
        len(wave) for wave in recorder.waves
    ], "a wave carried a fault an earlier candidate had already detected"
    assert len(dispatched) < _active_at_sat_start(cfg.db_path, campaign_id)


@pytest.mark.unit
@pytest.mark.sequential
@pytest.mark.parametrize("model", ["stuck_at", "loc"])
def test_scan_parallel_releases_each_result_once_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    require_cpp_core: None,
    model: str,
) -> None:
    """GIVEN results that carry a marker object
    WHEN a later wave is dispatched
    THEN no earlier wave's result is still reachable, read or skipped (a
    fault detected before its turn), except the working copy of the one fault
    processed last. The old path kept every result of the round."""
    monkeypatch.chdir(tmp_path)

    class _Marker:
        pass

    markers: list[weakref.ReferenceType[_Marker]] = []
    # Recorded, not asserted, inside map: the loop's `except Exception` around
    # a wave would swallow an AssertionError raised there.
    alive_at_dispatch: list[int] = []

    def marked_map(_self: object, fn: Any, tasks: Any, *_a: Any, **_k: Any) -> Any:
        if markers:
            gc.collect()
            alive_at_dispatch.append(sum(ref() is not None for ref in markers))
        out = []
        for task in tasks:
            fid, result, solved = fn(task)
            marker = _Marker()
            markers.append(weakref.ref(marker))
            out.append((fid, result, {**solved, "_marker": marker}))
        return out

    monkeypatch.setattr(ProcessPoolExecutor, "map", marked_map)
    _run_bank(tmp_path, model=model, workers=2, n=24)

    assert alive_at_dispatch, "the round never took a second wave"
    assert (
        max(alive_at_dispatch) <= 1
    ), f"earlier waves' results still reachable at a dispatch: {alive_at_dispatch}"


@pytest.mark.unit
@pytest.mark.sequential
@pytest.mark.parametrize("model", ["stuck_at", "loc"])
def test_scan_parallel_waves_are_deterministic_and_match_serial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    require_cpp_core: None,
    model: str,
) -> None:
    """GIVEN the same campaign run twice at workers = 2 and once at workers = 1
    WHEN the parallel runs dispatch their waves
    THEN both dispatch the same waves (same fault ids, same order), and all
    three end with the same verdict per fault and the same vectors: results
    are keyed by fault id and processed in the sorted active order."""
    monkeypatch.chdir(tmp_path)
    runs = []
    for name, workers in (("a", 2), ("b", 2), ("serial", 1)):
        recorder = _WaveRecorder()
        monkeypatch.setattr(ProcessPoolExecutor, "map", recorder)
        cfg, campaign_id = _run_bank(tmp_path / name, model=model, workers=workers)
        runs.append((recorder.waves, _results(cfg.db_path, campaign_id)))

    (waves_a, results_a), (waves_b, results_b), (waves_serial, results_serial) = runs
    assert waves_serial == []
    assert len(waves_a) >= 2
    assert waves_a == waves_b
    assert results_a == results_b
    assert results_a == results_serial
    assert any(row[1] == "detected" for row in results_a[0])


@pytest.mark.parametrize(
    ("model", "solver"),
    [
        ("stuck_at", "solve_fault_atpg"),
        ("loc", "solve_scan_transition_fault_atpg"),
        ("los", "solve_scan_los_transition_fault_atpg"),
    ],
)
def test_a_solve_that_raises_in_a_worker_stops_the_scan_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str, solver: str
) -> None:
    core = _load_core()
    if core is None:
        pytest.skip("C++ extension _faultflow_core is required")

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("the binding changed")

    monkeypatch.setattr(core, solver, broken)  # the forked workers inherit it
    with pytest.raises(RunnerError, match="the binding changed"):
        _run_bank(tmp_path, model=model, workers=2)
