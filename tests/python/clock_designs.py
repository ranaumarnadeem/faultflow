"""Small hand-built sky130 netlists with one, two or three scan clocks, and the
helpers to run them through ff.py (tests/python/scan/test_declared_clocks.py,
test_capture_sets.py)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
CELL_MAP_PATH = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
LIBERTY = ROOT / "cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib"
TOP = "chip"
DFXTP = "sky130_fd_sc_hd__dfxtp_1"


def cell(kind: str, **conns: int | str) -> dict[str, Any]:
    outputs = ("Q", "X", "Y")
    return {
        "hide_name": 0,
        "type": kind,
        "parameters": {},
        "attributes": {},
        "port_directions": {p: "output" if p in outputs else "input" for p in conns},
        "connections": {p: [n] for p, n in conns.items()},
    }


def gate(kind: str, a: int, b: int, x: int) -> dict[str, Any]:
    return cell(f"sky130_fd_sc_hd__{kind}_1", A=a, B=b, X=x)


def chip(
    cells: dict[str, Any], inputs: dict[str, int], outputs: dict[str, int]
) -> dict[str, Any]:
    ports = {
        **{n: {"direction": "input", "bits": [b]} for n, b in inputs.items()},
        **{n: {"direction": "output", "bits": [b]} for n, b in outputs.items()},
    }
    module = {"attributes": {"top": "1"}, "ports": ports, "cells": cells}
    module["netnames"] = {}
    return {"modules": {TOP: module}}


def ring() -> dict[str, Any]:
    """One clock, clk 2: r0 = d0 ^ r2, r1 = r0 & d1, r2 = r1 | d0; y = r2 ^ r0."""
    cells = {
        "g_x": gate("xor2", 4, 19, 14),
        "r0": cell(DFXTP, CLK=2, D=14, Q=15),
        "g_a": gate("and2", 15, 5, 16),
        "r1": cell(DFXTP, CLK=2, D=16, Q=17),
        "g_o": gate("or2", 17, 4, 18),
        "r2": cell(DFXTP, CLK=2, D=18, Q=19),
        "g_y": gate("xor2", 19, 15, 20),
    }
    return chip(cells, {"clk": 2, "d0": 4, "d1": 5}, {"y": 20})


def two_domains() -> dict[str, Any]:
    """clk_a 2 clocks a0 and a1, clk_b 3 clocks b0 and b1; no flop of one feeds a
    flop of the other (they meet at y only), so the two may capture together
    whatever their off levels: a clock idling high captures on its pulse's
    trailing edge, after the other's leading one."""
    cells = {
        "g_x": gate("xor2", 4, 5, 14),
        "a0": cell(DFXTP, CLK=2, D=14, Q=15),
        "g_a": gate("and2", 15, 5, 16),
        "a1": cell(DFXTP, CLK=2, D=16, Q=17),
        "g_o": gate("or2", 21, 4, 18),
        "b0": cell(DFXTP, CLK=3, D=18, Q=19),
        "g_b": gate("xor2", 19, 5, 20),
        "b1": cell(DFXTP, CLK=3, D=20, Q=21),
        "g_y": gate("and2", 21, 17, 22),
    }
    return chip(cells, {"clk_a": 2, "clk_b": 3, "d0": 4, "d1": 5}, {"y": 22})


def crossing_domains() -> dict[str, Any]:
    """clk_a 2 clocks a0 and a1, clk_b 3 clocks b0 and b1, and a1 feeds b0: a
    data path from one domain into the other, so the two never capture in one
    pulse (a tester's clocks for them aren't synchronous)."""
    cells = {
        "g_x": gate("xor2", 4, 5, 14),
        "a0": cell(DFXTP, CLK=2, D=14, Q=15),
        "g_a": gate("and2", 15, 5, 16),
        "a1": cell(DFXTP, CLK=2, D=16, Q=17),
        "g_o": gate("or2", 17, 4, 18),
        "b0": cell(DFXTP, CLK=3, D=18, Q=19),
        "g_b": gate("xor2", 19, 5, 20),
        "b1": cell(DFXTP, CLK=3, D=20, Q=21),
        "g_y": gate("and2", 21, 15, 22),
    }
    return chip(cells, {"clk_a": 2, "clk_b": 3, "d0": 4, "d1": 5}, {"y": 22})


DFRTN = "sky130_fd_sc_hd__dfrtn_1"


def negedge_mix() -> dict[str, Any]:
    """One clock, clk 2, both edges: r0 = d0 ^ r2 and r2 = n1 | d0 on its rising
    edge, n1 = r0 & d1 on its falling edge (a dfrtn, its reset tied off);
    y = r2 ^ n1."""
    cells = {
        "g_x": gate("xor2", 4, 19, 14),
        "r0": cell(DFXTP, CLK=2, D=14, Q=15),
        "g_a": gate("and2", 15, 5, 16),
        "n1": cell(DFRTN, CLK_N=2, D=16, RESET_B="1", Q=17),
        "g_o": gate("or2", 17, 4, 18),
        "r2": cell(DFXTP, CLK=2, D=18, Q=19),
        "g_y": gate("xor2", 19, 17, 20),
    }
    return chip(cells, {"clk": 2, "d0": 4, "d1": 5}, {"y": 20})


def inverted_mix() -> dict[str, Any]:
    """negedge_mix with n1 a rising-edge flop behind an inverter of clk: the same
    falling-edge capture."""
    design = negedge_mix()
    cells = design["modules"][TOP]["cells"]
    cells["n1"] = cell(DFXTP, CLK=30, D=16, Q=17)
    cells["g_ck"] = cell("sky130_fd_sc_hd__inv_1", A=2, Y=30)
    return design


def write_design(work: Path, design: dict[str, Any], sections: str) -> Path:
    """`design` as work/chip.json and an .ofs for it with `sections` after
    [design]."""
    netlist = work / "chip.json"
    netlist.write_text(json.dumps(design), encoding="utf-8")
    ofs = work / "chip.ofs"
    ofs.write_text(
        f"[design]\nnetlist = {netlist}\ntop = {TOP}\ncell_lib = {CELL_MAP_PATH}\n"
        f"liberty = {LIBERTY}\n\n{sections}",
        encoding="utf-8",
    )
    return ofs


def run_steps(ofs: Path, *steps: list[str]) -> list[int]:
    """Each ff.py step's exit status, stopping at the first that fails (an error
    exits instead of returning)."""
    from faultflow.cli import main

    codes: list[int] = []
    for step in steps:
        try:
            codes.append(main([*step, "--top", TOP, "-c", str(ofs)]))
        except SystemExit as exc:
            codes.append(int(exc.code or 0))
        if codes[-1]:
            break
    return codes
