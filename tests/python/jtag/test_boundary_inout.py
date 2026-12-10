"""``ff.py jtag`` on a boundary register with inout pads (X2): a pad the chip drives
through a tri-state driver, which the register's mode muxes feed, and which the tester
drives while the register has released it. Graded on the X engine, where the tester's
own driver joins the pad's bus.

- mbist-insert accepts the tri-state drivers under [simulation] engine = x only;
- the program (warptap's version 2, ``inout`` pins) passes the golden gate and the
  gate-level replay, and credits faults of the pad's driver, the cells and the pad;
- the bit-parallel grade is the scalar one;
- scan, which doesn't drive the pads, still credits nothing the full protocol and the
  cells don't reproduce."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from boundary_chip import TOP, flow, skip_unless_inout_warptap
from faultflow.cli import main

pytestmark = pytest.mark.integration

X_ENGINE = "\n[simulation]\nengine = x\n"
SCAN = (
    ["init"],
    ["scan"],
    ["scan-check"],
    ["sim", "--scan", "--export-patterns", "patterns.json"],
)


def _db(cfg: Any, out: Path) -> Path:
    return cfg.db_path if cfg.db_path.is_absolute() else out / cfg.db_path


def _report(cfg: Any, out: Path) -> dict[str, Any]:
    path = cfg.coverage_json_path
    path = path if path.is_absolute() else out / path
    return dict(json.loads(path.read_text(encoding="utf-8")))


@pytest.fixture(scope="module")
def inout_chip(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Any]:
    skip_unless_inout_warptap()
    return flow(
        tmp_path_factory, "boundary_inout.yml", (*SCAN, ["jtag"]), extra=X_ENGINE
    )


def test_a_design_drives_z_only_through_a_mux_with_a_z_operand() -> None:
    from faultflow.mbist.insert import has_tristate_driver

    def netlist(cell: dict[str, Any]) -> dict[str, Any]:
        return {"modules": {"top": {"cells": {"c": cell}}}}

    pad = {"type": "$mux", "connections": {"A": ["z"], "B": [2], "Y": [3]}}
    assert has_tristate_driver(netlist(pad))
    assert not has_tristate_driver(netlist({**pad, "connections": {"A": [4]}}))
    assert not has_tristate_driver(
        netlist({"type": "$and", "connections": {"A": ["z"]}})
    )
    assert not has_tristate_driver({"modules": {"top": {}}})


def test_only_a_design_with_a_tristate_driver_maps_it(
    inout_chip: tuple[Path, Any],
) -> None:
    """The extra passes shift Yosys's name counters: a design without a tri-state
    driver keeps the synthesis, and so the cell names, the two-valued engine gets."""
    out, _ = inout_chip
    assert (out / "synth" / "x_tristate_map.v").is_file()


def test_the_two_valued_engine_refuses_the_tristate_drivers(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    from faultflow.mbist.insert import InsertError

    skip_unless_inout_warptap()
    with pytest.raises(InsertError, match="engine = x"):
        flow(tmp_path_factory, "boundary_inout.yml", steps=())


def test_the_program_has_the_pads_as_inout_pins(inout_chip: tuple[Path, Any]) -> None:
    out, cfg = inout_chip
    export = out / "program.json"
    ofs = out / f"{TOP}_mbist.ofs"
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(out)
        step = [
            "jtag",
            "--top",
            TOP,
            "-c",
            str(ofs),
            "--force",
            "--export",
            str(export),
        ]
        assert main(step) == 0
    data = json.loads(export.read_text(encoding="utf-8"))
    inouts = [(p["port"], p["bit"]) for p in data["pins"] if p["direction"] == "inout"]
    assert inouts == [("pad", None), ("dq", 0), ("dq", 1)]


def test_the_pads_are_graded(inout_chip: tuple[Path, Any]) -> None:
    out, cfg = inout_chip
    report = _report(cfg, out)
    assert report["jtag"]["detected"] > 0
    with sqlite3.connect(_db(cfg, out)) as conn:
        (run,) = conn.execute("SELECT MAX(id) FROM jtag_runs").fetchone()
        rows = conn.execute(
            "SELECT f.fault_site_key, f.fault_type FROM jtag_detections d "
            "JOIN faults f ON f.id = d.fault_id WHERE d.run_id = ?",
            (run,),
        ).fetchall()
    assert rows


def test_the_bit_parallel_grade_is_the_scalar_one(
    inout_chip: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every sixth fault graded both ways (the scalar reference takes tens of minutes
    on all of them), in the graph with the tester drivers: the same detected and
    possible."""
    from faultflow.jtag.command import (
        _build_setup,
        _in_graph,
        _program,
        _test_access,
    )
    from faultflow.jtag.grade import FaultRow, grade_faults
    from faultflow.runner.runner import _load_core
    from faultflow.scan.cell_map import resolve_scan_cell_map

    out, cfg = inout_chip
    monkeypatch.chdir(out)
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    netlist = Path(manifest["generic_json"])
    access = _test_access(cfg)
    program = _program(cfg, None, access)
    core = _load_core()
    setup = _build_setup(core, cfg, netlist, access, program)
    assert [pin for pin, *_ in setup.inouts] == ["pad", "dq[0]", "dq[1]"]
    cell_map = resolve_scan_cell_map(cfg)
    policy = f"{cfg.simulation.unsupported_cells}+io+x"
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
    faults = _in_graph(core, netlist, cell_map, policy, [], faults)[::6]
    args = (core, netlist, cell_map, program, setup, faults)
    kwargs: dict[str, Any] = {"unsupported": policy, "blackbox": [], "unknowns": True}
    fast = grade_faults(*args, sim_threads=2, **kwargs)
    slow = grade_faults(*args, reference=True, sim_threads=4, **kwargs)
    assert fast.detected == slow.detected and fast.detected
    assert fast.possible == slow.possible


def test_scan_credits_nothing_the_x_protocol_does_not_reproduce(
    inout_chip: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each fault scan credits (definitely, or possibly) at a pad, its driver or its
    cells is one its exported patterns show on the scalar X scan protocol of the
    scanned netlist. (The X engine's scan campaign of a boundary chip over-credits nine
    faults on the scan flops that drive ``q`` -- the same ones with or without inouts,
    see test_boundary_x -- so only those may be missing.)"""
    from x_scan_replay import not_reproduced

    out, cfg = inout_chip
    monkeypatch.chdir(out)
    missing = not_reproduced(cfg, TOP, out / "patterns.json", "stuck_at", "loc", False)
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    data = json.loads(Path(manifest["generic_json"]).read_text(encoding="utf-8"))
    names: dict[int, str] = {}
    for name, net in data["modules"][TOP]["netnames"].items():
        for bit in net["bits"]:
            if isinstance(bit, int):
                names.setdefault(bit, name)
    where = {names.get(int(key.split(":")[1])) for key, *_ in missing}
    assert where <= {"q", "q_pre_bsr"}, missing


def test_its_patterns_replay_on_real_cells(
    inout_chip: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from scan_replay import replay_on_cells

    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")
    out, cfg = inout_chip
    monkeypatch.chdir(out)
    assert replay_on_cells(cfg, out / "patterns.json", out / "replay") == []


def test_the_gate_level_replay_agrees(
    inout_chip: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")
    out, cfg = inout_chip
    monkeypatch.chdir(out)
    ofs = out / f"{TOP}_mbist.ofs"
    for step in (["scan-techmap"], ["jtag", "--force", "--verify"]):
        assert main([*step, "--top", TOP, "-c", str(ofs)]) == 0, step
