"""A two-transistor-model library small enough for CI: an inverter, a NAND2, a NAND2
with a buffer behind it, and cells no table is built for."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from faultflow.external_tools import find_tool

# The NMOS are the stronger, so a stuck-on one pulls the output low against a PMOS.
MODELS = """\
.model toy_nmos nmos level=1 vto=0.4 kp=600u lambda=0.05 cgso=3e-10 cgdo=3e-10 cj=1m
.model toy_pmos pmos level=1 vto=-0.4 kp=60u lambda=0.05 cgso=3e-10 cgdo=3e-10 cj=1m
"""
_AREA = "ad=0.3p as=0.3p"
NETLIST = f"""\
* toy cells
.subckt toy__inv_1 A VGND VPWR Y
M0 Y A VPWR VPWR toy_pmos W=2u L=0.18u {_AREA}
M1 Y A VGND VGND toy_nmos W=1u L=0.18u {_AREA}
.ends
.subckt toy__nand2_1 A B VGND VPWR Y
M0 Y A VPWR VPWR toy_pmos W=1u L=0.18u {_AREA}
M1 VPWR B Y VPWR toy_pmos W=1u L=0.18u {_AREA}
M2 Y A mid VGND toy_nmos W=2u L=0.18u {_AREA}
M3 mid B VGND VGND
+ toy_nmos W=2u L=0.18u {_AREA}
.ends
.subckt toy__nand2_2 A B VGND VPWR Y
M0 Y A VPWR VPWR toy_pmos W=2u L=0.18u {_AREA}
M1 VPWR B Y VPWR toy_pmos W=2u L=0.18u {_AREA}
M2 Y A mid VGND toy_nmos W=4u L=0.18u {_AREA}
M3 mid B VGND VGND toy_nmos W=4u L=0.18u {_AREA}
.ends
.subckt toy__and2_1 A B VGND VPWR X
M0 n A VPWR VPWR toy_pmos W=1u L=0.18u {_AREA}
M1 VPWR B n VPWR toy_pmos W=1u L=0.18u {_AREA}
M2 n A mid VGND toy_nmos W=2u L=0.18u {_AREA}
M3 mid B VGND VGND toy_nmos W=2u L=0.18u {_AREA}
M4 X n VPWR VPWR toy_pmos W=2u L=0.18u {_AREA}
M5 X n VGND VGND toy_nmos W=1u L=0.18u {_AREA}
.ends
.subckt toy__dff_1 CLK D Q VGND VPWR
M0 Q D VGND VGND toy_nmos W=1u L=0.18u
.ends
.subckt toy__tie_1 VGND VPWR HI
R0 HI VPWR 10
.ends
.subckt toy__res_1 A VGND VPWR Y
R0 A Y 10
.ends
.subckt toy__fill_1 VGND VPWR
.ends
"""


def gate(kind: str, inputs: list[str], output: str) -> dict[str, object]:
    return {
        "node_type": "GATE",
        "gate_type": kind,
        "inputs": inputs,
        "outputs": {output: output},
    }


CELL_MAP: dict[str, object] = {
    "toy__inv_*": gate("INV", ["A"], "Y"),
    "toy__nand2_*": gate("NAND2", ["A", "B"], "Y"),
    "toy__and2_*": gate("AND2", ["A", "B"], "X"),
    "toy__res_*": gate("BUF", ["A"], "Y"),
    "toy__dff_*": {
        "node_type": "FF",
        "inputs": ["CLK", "D"],
        "outputs": {"Q": "Q"},
        "ff": {"clock": "CLK", "data": "D", "output": "Q"},
    },
    "toy__tie_*": {
        "node_type": "CONST",
        "gate_type": "CONST1",
        "inputs": [],
        "outputs": {"HI": "HI"},
    },
    "toy__fill_*": {"unsupported": True},
}


def write_library(folder: Path, cell_map: dict[str, object] | None = None) -> list[str]:
    """The library's files, and the flags that name them."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "toy.spice").write_text(NETLIST, encoding="utf-8")
    (folder / "models.spice").write_text(MODELS, encoding="utf-8")
    text = json.dumps(cell_map or CELL_MAP)
    (folder / "map.json").write_text(text, encoding="utf-8")
    return [
        *("--library", "toy", "--netlist", str(folder / "toy.spice")),
        *("--models", str(folder / "models.spice")),
        *("--cell-map", str(folder / "map.json"), "--volts", "1.8"),
    ]


def need(*simulators: str) -> None:
    """Skip without a simulator, or fail where CI must have it."""
    for name in simulators:
        if find_tool(name) is None:
            if os.environ.get("FAULTFLOW_REQUIRE_SPICE") == "1":
                pytest.fail(f"{name} is required (FAULTFLOW_REQUIRE_SPICE=1)")
            pytest.skip(f"needs {name}")
