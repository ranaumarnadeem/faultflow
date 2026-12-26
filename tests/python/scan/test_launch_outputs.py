"""A transition pattern compares the functional outputs at its capture.

The launch and the capture frame are both graded at the outputs, so the campaign
credits what shows at one alone; the exported launch patterns gave the outputs no
value, and no tester compared them. They carry the capture frame's now -- not the
launch frame's, and none for an output that frame leaves unknown."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from scan_credit import credit_not_reproduced
from scan_replay import replay_on_cells

ROOT = Path(__file__).resolve().parents[3]
CELL_MAP = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
LIBERTY = ROOT / "cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib"
TOP = "chip"
HD = "sky130_fd_sc_hd__"


def _cell(kind: str, **conns: int) -> dict[str, Any]:
    outputs = ("Q", "X", "dout")
    return {
        "hide_name": 0,
        "type": kind,
        "parameters": {},
        "attributes": {},
        "port_directions": {p: "output" if p in outputs else "input" for p in conns},
        "connections": {p: [n] for p, n in conns.items()},
    }


def _chip() -> dict[str, Any]:
    """r captures a & b, m the blackbox's unknown output (net 8). Seen at an output
    alone: y = r & a; z = dout & r, known (0) while r is 0; w = m | b, known (1)
    while b is 1 -- and, launched on shift, always: m then holds a shifted bit."""
    ports = {
        **{
            name: {"direction": "input", "bits": [bit]}
            for name, bit in (("clk", 2), ("a", 3), ("b", 4), ("mdin", 11))
        },
        **{
            name: {"direction": "output", "bits": [bit]}
            for name, bit in (("y", 7), ("z", 9), ("w", 12))
        },
    }
    cells = {
        "g_d": _cell(HD + "and2_1", A=3, B=4, X=5),
        "r": _cell(HD + "dfxtp_1", CLK=2, D=5, Q=6),
        "g_y": _cell(HD + "and2_1", A=6, B=3, X=7),
        "u_mem": _cell("sram_like", din=11, dout=8),
        "g_z": _cell(HD + "and2_1", A=8, B=6, X=9),
        "m": _cell(HD + "dfxtp_1", CLK=2, D=8, Q=10),
        "g_w": _cell(HD + "or2_1", A=10, B=4, X=12),
    }
    module = {"attributes": {"top": "1"}, "ports": ports, "cells": cells}
    return {"modules": {TOP: {**module, "netnames": {}}}}


@pytest.fixture
def flow_tools() -> None:
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    if any(shutil.which(tool) is None for tool in ("yosys", "iverilog", "vvp")):
        pytest.skip("needs Yosys and iverilog")


def _campaign(tmp_path: Path, engine: str, launch: str) -> tuple[Any, Path]:
    from faultflow.cli import main
    from faultflow.config import load_config

    netlist = tmp_path / "chip.json"
    netlist.write_text(json.dumps(_chip()), encoding="utf-8")
    ofs = tmp_path / "chip.ofs"
    ofs.write_text(
        f"[design]\nnetlist = {netlist}\ncell_lib = {CELL_MAP}\nliberty = {LIBERTY}\n"
        f"[fault_model]\nmodel = transition\nlaunch = {launch}\ncollapsing = false\n"
        f"[simulation]\nengine = {engine}\n[atpg]\nrandom_vectors = 8\n"
        "[scan]\nchains = 1\n[blackbox]\ninstances = u_mem\n",
        encoding="utf-8",
    )
    patterns = tmp_path / "patterns.json"
    steps = [["init"], ["scan"], ["scan-check"]]
    for step in [*steps, ["sim", "--scan", "--export-patterns", str(patterns)]]:
        assert main([*step, "--top", TOP, "-c", str(ofs)]) == 0, step
    return load_config(ofs, TOP), patterns


def _credited(cfg: Any) -> set[tuple[str, str]]:
    conn = sqlite3.connect(cfg.db_path)
    try:
        rows = conn.execute(
            "SELECT fault_site_key, fault_type FROM faults WHERE status = 'detected'"
        ).fetchall()
    finally:
        conn.close()
    return {(str(key), str(kind)) for key, kind in rows}


@pytest.mark.integration
@pytest.mark.parametrize("engine", ["two_valued", "x"])
@pytest.mark.parametrize("launch", ["loc", "los"])
def test_launch_patterns_compare_the_capture_frames_outputs(
    tmp_path: Path,
    flow_tools: None,
    monkeypatch: pytest.MonkeyPatch,
    engine: str,
    launch: str,
) -> None:
    from faultflow.scan.tester_program import chip_of, cycles

    monkeypatch.chdir(tmp_path)
    cfg, patterns = _campaign(tmp_path, engine, launch)
    # Both transitions of y's net, which no flop captures.
    assert {("net:7:stem", "sa0"), ("net:7:stem", "sa1")} <= _credited(cfg)
    assert credit_not_reproduced(cfg, patterns, loc=launch == "loc") == []
    # On the cells: the values are those before the capture edge, and an output
    # the blackbox leaves unknown there would differ if it were compared.
    assert replay_on_cells(cfg, patterns, tmp_path / "replay") == []

    exported = json.loads(patterns.read_text(encoding="utf-8"))
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    program = cycles(chip_of(manifest), exported)
    captures = [c for c in program if c.phase == "capture"]
    assert len(captures) == len(exported) > 0
    assert {c.expect["y"] for c in captures} == {0, 1}
    assert all(not c.expect for c in program if c.phase == "launch")
    for capture in captures:
        known = {"y"} if launch == "loc" else {"y", "w"}
        if engine == "x" and launch == "loc":
            # What the launch left: r = a & b, m unknown.
            a, b = capture.inputs["a"], capture.inputs["b"]
            known |= {"z"} if not (a and b) else set()
            known |= {"w"} if b else set()
        shown = set(capture.expect)
        # Launched on shift, r is a shifted bit: z only where the X engine knows it.
        assert (shown - {"z"} if engine == "x" and launch == "los" else shown) == known
