"""A chip whose test mode is a register a test setup program loads, and the scan flow
over it (shared by the setup-program tests).

The chip: mode, u_cfg__q, loads cfg_in when cfg_en is 1, else keeps its value. The
ring r0 -> r1 -> r2 reads d1 in place of d0 when mode is 1."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from faultflow.config import load_config
from faultflow.scan.setup import SETUP_FORMAT

ROOT = Path(__file__).resolve().parents[2]
CELL_MAP_PATH = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
LIBERTY = ROOT / "cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib"
TOP = "modechip"
DFXTP = "sky130_fd_sc_hd__dfxtp_1"
MUX = "sky130_fd_sc_hd__mux2_1"

# cfg_clk, a level, rises with cfg_en and cfg_in at 1; the test holds it at 0.
OWN_CLOCK = [
    {"inputs": {"cfg_en": 1, "cfg_in": 1}},
    {"inputs": {"cfg_en": 1, "cfg_in": 1, "cfg_clk": 1}},
]
# On the scan clock: one pulse with cfg_en and cfg_in at 1; the test holds cfg_en
# at 0, so the mux keeps the register's value while clk pulses on.
SCAN_CLOCK = [{"inputs": {"cfg_en": 1, "cfg_in": 1}, "pulse": ["clk"]}]


def _cell(kind: str, **conns: int | str) -> dict[str, Any]:
    outputs = ("Q", "X", "Y")
    return {
        "hide_name": 0,
        "type": kind,
        "parameters": {},
        "attributes": {},
        "port_directions": {p: "output" if p in outputs else "input" for p in conns},
        "connections": {p: [n] for p, n in conns.items()},
    }


def _gate(kind: str, a: int, b: int, x: int) -> dict[str, Any]:
    return _cell(f"sky130_fd_sc_hd__{kind}_1", A=a, B=b, X=x)


def chip(cfg_clock: str) -> dict[str, Any]:
    """clk 2, d0 4, d1 5, cfg_clk 6, cfg_en 7, cfg_in 8; mode 10. The mode register
    on `cfg_clock` ("clk" or "cfg_clk"); r0 = mux(d0, d1, mode) ^ r2,
    r1 = r0 & d1, r2 = r1 | d0; y = r2 ^ r0."""
    clock = {"clk": 2, "cfg_clk": 6}[cfg_clock]
    cells = {
        "u_cfg__m": _cell(MUX, A0=10, A1=8, S=7, X=11),
        "u_cfg__q": _cell(DFXTP, CLK=clock, D=11, Q=10),
        "g_m": _cell(MUX, A0=4, A1=5, S=10, X=13),
        "g_x": _gate("xor2", 13, 19, 14),
        "r0": _cell(DFXTP, CLK=2, D=14, Q=15),
        "g_a": _gate("and2", 15, 5, 16),
        "r1": _cell(DFXTP, CLK=2, D=16, Q=17),
        "g_o": _gate("or2", 17, 4, 18),
        "r2": _cell(DFXTP, CLK=2, D=18, Q=19),
        "g_y": _gate("xor2", 19, 15, 20),
    }
    inputs = {"clk": 2, "d0": 4, "d1": 5, "cfg_clk": 6, "cfg_en": 7, "cfg_in": 8}
    ports = {n: {"direction": "input", "bits": [b]} for n, b in inputs.items()}
    ports["y"] = {"direction": "output", "bits": [20]}
    module = {"attributes": {"top": "1"}, "ports": ports, "cells": cells}
    module["netnames"] = {}
    return {"modules": {TOP: module}}


def write_design(
    work: Path,
    cfg_clock: str,
    program: Sequence[Any],
    hold: str,
    *,
    scan: str = "chains = 1\n",
    sections: str = "",
) -> Path:
    """The chip, its test setup program and the config; the config's path."""
    netlist = work / "chip.json"
    netlist.write_text(json.dumps(chip(cfg_clock)), encoding="utf-8")
    setup = work / "setup.json"
    setup.write_text(
        json.dumps({"format": SETUP_FORMAT, "cycles": list(program)}), encoding="utf-8"
    )
    ofs = work / "chip.ofs"
    ofs.write_text(
        f"[design]\nnetlist = {netlist}\ncell_lib = {CELL_MAP_PATH}\n"
        f"liberty = {LIBERTY}\n\n[fault_model]\ncollapsing = false\n\n"
        f"[scan]\n{scan}nonscan_cells = u_cfg__*\nhold = {hold}\n"
        f"test_setup = {setup}\n\n{sections}",
        encoding="utf-8",
    )
    return ofs


def run_flow(
    work: Path,
    cfg_clock: str,
    program: Sequence[Any],
    hold: str,
    *,
    scan: str = "chains = 1\n",
    sections: str = "",
    compose: Sequence[str] = (),
) -> tuple[Any, Path]:
    """init, scan, scan-check, the `compose` steps (scan-compress, scan-compact) and
    sim --scan with the test setup program; the config and the exported patterns'
    path."""
    from faultflow.cli import main

    ofs = write_design(work, cfg_clock, program, hold, scan=scan, sections=sections)
    patterns = work / "patterns.json"
    steps = [["init"], ["scan"], ["scan-check"], *[[s] for s in compose]]
    steps.append(["sim", "--scan", "--export-patterns", str(patterns)])
    for step in steps:
        assert main([*step, "--top", TOP, "-c", str(ofs)]) == 0, step
    return load_config(ofs, TOP), patterns
