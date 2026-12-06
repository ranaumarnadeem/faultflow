"""A test-data register whose clear the chip's logic drives: a TDR bit that clears on
TRST and on a synchronized chip reset, as warptap's control TDRs do.

Its clear (``trst_n & sync_q``) isn't a held input: ``sync_q`` is a flop. With trst_n
held inactive the clear is still only inactive for a test if ``sync_q`` is known,
which the test setup program ([scan] test_setup) shows -- two TCK edges in: the first
fills ``sync_q`` (its D is a constant 1), the second loads the register. Scan then ties
both at their values, as it ties any programmed flop; a program that leaves ``sync_q``
unknown, or no program at all, is refused with the old message: the clear isn't held.

The chip: u_sync__q (clocked by tck, D = 1) feeds u_rst__g = trst_n & sync_q, the clear
of u_cfg__q (clocked by tck, D = din). r0, the one scan flop, captures d & u_cfg__q."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from faultflow.scan.errors import ScanError
from faultflow.scan.nonscan import analyze_nonscan
from faultflow.scan.setup import SetupCycle

ROOT = Path(__file__).resolve().parents[3]
CELL_MAP = json.loads(
    (ROOT / "cells/sky130/sky130_fd_sc_hd.json").read_text(encoding="utf-8")
)
TOP = "tdr_chip"
DFXTP = "sky130_fd_sc_hd__dfxtp_1"
DFRTP = "sky130_fd_sc_hd__dfrtp_1"
AND2 = "sky130_fd_sc_hd__and2_1"
SCAN = "$scanff_faultflow"
# clk 2, tck 3, trst_n 4, din 5, d 6, scan_en 7, scan_in 8; sync q 10, the clear 11,
# the register 12, the gate 13, r0's q 14.
PORTS = {
    "clk": 2,
    "tck": 3,
    "trst_n": 4,
    "din": 5,
    "d": 6,
    "scan_en": 7,
    "scan_in": 8,
}


def _cell(kind: str, **conns: int | str) -> dict[str, Any]:
    return {
        "hide_name": 0,
        "type": kind,
        "parameters": {},
        "attributes": {},
        "port_directions": {
            p: "output" if p in ("Q", "X", "Y") else "input" for p in conns
        },
        "connections": {p: [n] for p, n in conns.items()},
    }


def _chip() -> dict[str, Any]:
    cells = {
        "u_sync__q": _cell(DFXTP, CLK=3, D="1", Q=10),
        "u_rst__g": _cell(AND2, A=4, B=10, X=11),
        "u_cfg__q": _cell(DFRTP, CLK=3, D=5, RESET_B=11, Q=12),
        "g_and": _cell(AND2, A=6, B=12, X=13),
        "r0": _cell(SCAN, CLK=2, D=13, SDI=8, SE=7, Q=14),
    }
    ports = {n: {"direction": "input", "bits": [b]} for n, b in PORTS.items()}
    ports["scan_out"] = {"direction": "output", "bits": [14]}
    return {
        "attributes": {"top": "1"},
        "ports": ports,
        "cells": cells,
        "netnames": {},
    }


MANIFEST = {
    "clock_nets": [2],
    "scan_inputs": ["scan_in"],
    "scan_enable": "scan_en",
    "ineligible_ffs": [
        {"instance": "u_sync__q", "cell_type": DFXTP, "reason": "nonscan_policy"},
        {"instance": "u_cfg__q", "cell_type": DFRTP, "reason": "nonscan_policy"},
    ],
}
GLOBS = ("u_sync__*", "u_rst__*", "u_cfg__*")


def _edge(**inputs: int) -> tuple[SetupCycle, SetupCycle]:
    """One TCK period: low, then high (the rising edge), with `inputs` held."""
    return (
        SetupCycle(tuple(sorted({**inputs, "tck": 0}.items()))),
        SetupCycle(tuple(sorted({**inputs, "tck": 1}.items()))),
    )


def _analyze(holds: dict[str, int], setup: tuple[SetupCycle, ...]) -> Any:
    return analyze_nonscan(
        _chip(),
        MANIFEST,
        CELL_MAP,
        globs=GLOBS,
        holds=sorted(holds.items()),
        scan_reset_holds={},
        setup=setup,
    )


@pytest.mark.unit
def test_a_clear_through_a_programmed_flop_is_proved_by_the_program(
    require_cpp_core: None,
) -> None:
    # Two edges, trst_n at 1 and din at 1: the first fills sync_q, the second
    # loads the register (its clear inactive from then on).
    program = (*_edge(trst_n=1, din=1), *_edge(trst_n=1, din=1))
    setup = _analyze({"tck": 0, "trst_n": 1}, program)
    by_name = {f.instance: f for f in setup.flops}
    assert {n: (f.value, f.programmed) for n, f in by_name.items()} == {
        "u_sync__q": (1, True),
        "u_cfg__q": (1, True),
    }
    assert setup.x_sources == ()
    # Both are JTAG's, the gate between them too.
    assert setup.owns("u_cfg__q") and setup.owns("u_rst__g")


@pytest.mark.unit
def test_a_register_the_program_loads_with_a_zero_is_programmed_to_zero(
    require_cpp_core: None,
) -> None:
    program = (*_edge(trst_n=1, din=0), *_edge(trst_n=1, din=0))
    setup = _analyze({"tck": 0, "trst_n": 1}, program)
    assert {f.instance: f.value for f in setup.flops} == {
        "u_sync__q": 1,
        "u_cfg__q": 0,
    }


@pytest.mark.unit
def test_one_edge_leaves_the_clear_unknown_and_is_refused(
    require_cpp_core: None,
) -> None:
    # After one edge sync_q is 1, but the register loaded while its clear was still
    # unknown: it may be 0 (cleared) or 1: nothing proves the clear inactive.
    with pytest.raises(ScanError, match="u_cfg__q.*clear"):
        _analyze({"tck": 0, "trst_n": 1}, _edge(trst_n=1, din=1))


@pytest.mark.unit
def test_no_program_keeps_the_old_refusal(require_cpp_core: None) -> None:
    with pytest.raises(ScanError, match="u_cfg__q.*clear isn't held"):
        _analyze({"tck": 0, "trst_n": 1}, ())


@pytest.mark.unit
def test_trst_held_active_still_forces_the_register(require_cpp_core: None) -> None:
    # Nothing changes for the held-in-reset TAP: trst_n at 0 sets the clear active
    # whatever sync_q is, and the register is forced to 0, not programmed.
    setup = _analyze({"tck": 0, "trst_n": 0}, ())
    by_name = {f.instance: f for f in setup.flops}
    assert (by_name["u_cfg__q"].value, by_name["u_cfg__q"].programmed) == (0, False)
