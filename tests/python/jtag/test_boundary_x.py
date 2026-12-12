"""``ff.py jtag`` on a boundary register whose chip has unknown values
([simulation] engine = x).

- An output from a flop nothing resets is graded, not refused: an unknown is
  compared nowhere the program doesn't care, and where the fault-free chip is
  unknown no fault is credited.
- A fault only possibly detected is decided over multiple observation times;
  what stays possible is recorded, reported and credited at the possible credit.
- With nothing unknown the grade is the two-valued engine's, fault for fault.
- The two-valued engine still refuses (test_boundary_grade)."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from boundary_chip import flow

pytestmark = pytest.mark.integration

X_ENGINE = "\n[simulation]\nengine = x\n"
SCAN = (["init"], ["scan"], ["scan-check"], ["sim", "--scan"])


def _db(cfg: Any, out: Path) -> Path:
    return cfg.db_path if cfg.db_path.is_absolute() else out / cfg.db_path


def _report(cfg: Any, out: Path) -> dict[str, Any]:
    path = cfg.coverage_json_path
    path = path if path.is_absolute() else out / path
    return dict(json.loads(path.read_text(encoding="utf-8")))


def _found(cfg: Any, out: Path, table: str) -> set[tuple[str, str]]:
    """(site key, fault type) of the latest JTAG run's rows of ``table``."""
    with sqlite3.connect(_db(cfg, out)) as conn:
        (run,) = conn.execute("SELECT MAX(id) FROM jtag_runs").fetchone()
        return {
            (str(k), str(t).lower())
            for k, t in conn.execute(
                f"SELECT f.fault_site_key, f.fault_type FROM {table} d "
                "JOIN faults f ON f.id = d.fault_id WHERE d.run_id = ?",
                (run,),
            )
        }


@pytest.fixture(scope="module")
def unreset(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Any]:
    return flow(
        tmp_path_factory, "boundary_unreset.yml", (*SCAN, ["jtag"]), extra=X_ENGINE
    )


def test_an_output_from_an_unreset_flop_is_graded(unreset: tuple[Path, Any]) -> None:
    out, cfg = unreset
    report = _report(cfg, out)
    detected = _found(cfg, out, "jtag_detections")
    assert detected and report["jtag"]["detected"] > 0
    possible = _found(cfg, out, "jtag_possible")
    assert not possible & detected
    assert report["jtag"].get("possible", 0) == len(possible)


def test_the_bit_parallel_grade_is_the_scalar_one(
    unreset: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every fault graded both ways: the same detected and possible."""
    from faultflow.jtag.command import _build_setup, _program, _test_access
    from faultflow.jtag.grade import FaultRow, grade_faults
    from faultflow.runner.runner import _load_core
    from faultflow.scan.cell_map import resolve_scan_cell_map

    out, cfg = unreset
    monkeypatch.chdir(out)
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    netlist = Path(manifest["generic_json"])
    access = _test_access(cfg)
    program = _program(cfg, None, access)
    core = _load_core()
    setup = _build_setup(core, cfg, netlist, access, program)
    with sqlite3.connect(_db(cfg, out)) as conn:
        faults = [
            FaultRow(int(i), str(k), str(t).lower(), int(n))
            for i, k, t, n in conn.execute(
                "SELECT id, fault_site_key, fault_type, compiled_net_index "
                "FROM faults WHERE exclusion IN ('none', 'jtag') "
                "AND collapsed_into IS NULL AND campaign_id = "
                "(SELECT MAX(id) FROM campaigns WHERE campaign_type = 'scan') "
                "ORDER BY id"
            )
        ]
    args = (core, netlist, resolve_scan_cell_map(cfg), program, setup, faults)
    kwargs = dict(
        unsupported=cfg.simulation.graph_policy,
        blackbox=list(cfg.blackbox_instances),
        unknowns=True,
    )
    fast = grade_faults(*args, sim_threads=2, **kwargs)
    slow = grade_faults(*args, reference=True, sim_threads=4, **kwargs)
    assert fast.detected == slow.detected and fast.detected
    assert fast.possible == slow.possible


def test_the_gate_level_replay_agrees(
    unreset: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from faultflow.cli import main

    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")
    out, cfg = unreset
    monkeypatch.chdir(out)
    ofs = out / "access_top_mbist.ofs"
    for step in (["scan-techmap"], ["jtag", "--force", "--verify"]):
        assert main([*step, "--top", "access_top", "-c", str(ofs)]) == 0, step


def test_with_nothing_unknown_it_grades_as_the_two_valued_engine(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    steps = (*SCAN, ["jtag"])
    two_out, two_cfg = flow(tmp_path_factory, "boundary.yml", steps)
    x_out, x_cfg = flow(tmp_path_factory, "boundary.yml", steps, extra=X_ENGINE)
    # No tri-state driver: the X run synthesizes as the two-valued one does, so the
    # cells (and the site keys naming them) are the same.
    assert not (x_out / "synth" / "x_tristate_map.v").exists()
    two = _found(two_cfg, two_out, "jtag_detections")
    assert two and _found(x_cfg, x_out, "jtag_detections") == two
    assert _found(x_cfg, x_out, "jtag_possible") == set()


@pytest.fixture(scope="module")
def engine_given(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Any]:
    """The unreset chip on a two-valued config, its scan campaign run with
    ``sim --scan --engine x``."""
    steps = (*SCAN[:3], ["sim", "--scan", "--engine", "x"], ["jtag"])
    return flow(tmp_path_factory, "boundary_unreset.yml", steps)


def test_jtag_grades_on_the_engine_the_campaign_was_run_with(
    engine_given: tuple[Path, Any], unreset: tuple[Path, Any]
) -> None:
    """The campaign's faults are the X engine's graph's: graded and reported as with
    [simulation] engine = x in the config (the two-valued engine refuses the chip)."""
    out, cfg = engine_given
    x_out, x_cfg = unreset
    assert cfg.simulation.engine == "two_valued"
    detected = _found(cfg, out, "jtag_detections")
    assert detected and detected == _found(x_cfg, x_out, "jtag_detections")
    assert _found(cfg, out, "jtag_possible") == _found(x_cfg, x_out, "jtag_possible")
    assert _report(cfg, out)["policy"].get("engine") == "x"


def test_jtag_finds_the_campaigns_faults_by_site_key(
    engine_given: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fault's compiled index is its campaign's graph's: the grade looks each one
    up by site key in the graph it simulates, so wrong stored indices change
    nothing."""
    from faultflow.jtag.command import run_jtag

    out, cfg = engine_given
    monkeypatch.chdir(out)
    before = _found(cfg, out, "jtag_detections")
    flip = (
        "UPDATE faults SET compiled_net_index = "
        "(SELECT MAX(compiled_net_index) FROM faults) - compiled_net_index"
    )
    with sqlite3.connect(_db(cfg, out)) as conn:
        conn.execute(flip)
    try:
        run_jtag(cfg, force=True)
        assert _found(cfg, out, "jtag_detections") == before
    finally:
        with sqlite3.connect(_db(cfg, out)) as conn:
            conn.execute(flip)


def test_the_x_scan_campaign_of_a_boundary_chip_is_reproduced(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nine of its credits are seen only at q[1..3], through the mode muxes: the
    replay compares every bit of the bus (test_x_scan_replay)."""
    from x_scan_replay import not_reproduced

    steps = (*SCAN[:3], ["sim", "--scan", "--export-patterns", "patterns.json"])
    out, cfg = flow(tmp_path_factory, "boundary.yml", steps, extra=X_ENGINE)
    monkeypatch.chdir(out)
    missing = not_reproduced(
        cfg, "access_top", out / "patterns.json", "stuck_at", "loc", False
    )
    assert missing == []
