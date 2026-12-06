"""A constant only the JTAG logic reads: its stem is JTAG's, not left unresolved.

A TDR bit's clear synchronizer has a flop whose D is the constant 1. When the chip's own
logic reads no constant 1, the constant's stem has no reader in the scan view, so scan
can neither grade it nor -- before this -- leave it to JTAG. A constant a scan flop also
reads stays scan's (its branch into the JTAG flop is still JTAG's).

The chip: u_tap__sync (clk tck, D = 1) feeds u_tap__tdr (clk tck), whose output feeds
the scan flop u_a. With ``scan_reads_one``, the scan flop u_b reads the constant too."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from faultflow.scan.nonscan import analyze_nonscan, jtag_sites

ROOT = Path(__file__).resolve().parents[3]
CELL_MAP_PATH = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
CELL_MAP = json.loads(CELL_MAP_PATH.read_text(encoding="utf-8"))
DFXTP = "sky130_fd_sc_hd__dfxtp_1"
TOP = "const_chip"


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


def _design(scan_reads_one: bool) -> dict[str, Any]:
    ports = {"clk": 2, "tck": 5}
    outputs = {"q_a": 40}
    cells = {
        "u_tap__sync": _cell(DFXTP, CLK=5, D="1", Q=10),
        "u_tap__tdr": _cell(DFXTP, CLK=5, D=10, Q=20),
        "u_a": _cell(DFXTP, CLK=2, D=20, Q=40),
    }
    if scan_reads_one:
        cells["u_b"] = _cell(DFXTP, CLK=2, D="1", Q=41)
        outputs["q_b"] = 41
    return {
        "modules": {
            TOP: {
                "attributes": {"top": "1"},
                "ports": {
                    **{
                        n: {"direction": "input", "bits": [b]} for n, b in ports.items()
                    },
                    **{
                        n: {"direction": "output", "bits": [b]}
                        for n, b in outputs.items()
                    },
                },
                "cells": cells,
                "netnames": {},
            }
        }
    }


def _sites(tmp_path: Path, scan_reads_one: bool) -> tuple[set[str], set[str]]:
    from faultflow.runner.runner import _load_core

    core = _load_core()
    assert core is not None
    design = _design(scan_reads_one)
    netlist = tmp_path / "chip.json"
    netlist.write_text(json.dumps(design), encoding="utf-8")
    rows = list(core.list_site_keys(str(netlist), str(CELL_MAP_PATH), "fail", []))
    manifest = {
        "clock_nets": [2],
        "scan_inputs": ["scan_in_0"],
        "scan_enable": "scan_en",
        "ineligible_ffs": [
            {"instance": name, "cell_type": "x", "reason": "nonscan_policy"}
            for name in ("u_tap__sync", "u_tap__tdr")
        ],
    }
    module = design["modules"][TOP]
    setup = analyze_nonscan(
        module,
        manifest,
        CELL_MAP,
        globs=("u_tap__*",),
        holds=[("tck", 0)],
        scan_reset_holds={},
    )
    sites = jtag_sites(rows, module, CELL_MAP, setup, tdo=None)
    return sites, {str(row["site_key"]) for row in rows}


@pytest.mark.unit
def test_a_constant_only_the_jtag_flops_read_is_a_jtag_site(
    tmp_path: Path, require_cpp_core: None
) -> None:
    sites, keys = _sites(tmp_path, scan_reads_one=False)
    assert "net:-2:stem" in keys
    assert "net:-2:stem" in sites
    # What the flops drive on to the scan flop is the access path, as before.
    assert {"net:10:stem", "net:20:stem"} <= sites


def _programmed_sites(tmp_path: Path) -> set[str]:
    """The JTAG sites of a chip whose TDR bit a setup program loads: u_tap__tdr
    (clk tck, D = din) feeds the decode g_dec = tdr & mode, which feeds the scan
    flop u_a; mode is a core input."""
    from faultflow.runner.runner import _load_core
    from faultflow.scan.setup import SetupCycle

    core = _load_core()
    assert core is not None
    and2 = "sky130_fd_sc_hd__and2_1"
    ports = {"clk": 2, "tck": 5, "din": 6, "mode": 7}
    cells = {
        "u_tap__tdr": _cell(DFXTP, CLK=5, D=6, Q=20),
        "g_dec": _cell(and2, A=20, B=7, X=30),
        "g_only": _cell(and2, A=20, B="1", X=31),
        "u_a": _cell(DFXTP, CLK=2, D=30, Q=40),
        "u_b": _cell(DFXTP, CLK=2, D=31, Q=41),
    }
    design = {
        "modules": {
            TOP: {
                "attributes": {"top": "1"},
                "ports": {
                    **{
                        n: {"direction": "input", "bits": [b]} for n, b in ports.items()
                    },
                    "q_a": {"direction": "output", "bits": [40]},
                    "q_b": {"direction": "output", "bits": [41]},
                },
                "cells": cells,
                "netnames": {},
            }
        }
    }
    netlist = tmp_path / "chip.json"
    netlist.write_text(json.dumps(design), encoding="utf-8")
    rows = list(core.list_site_keys(str(netlist), str(CELL_MAP_PATH), "fail", []))
    manifest = {
        "clock_nets": [2],
        "scan_inputs": ["scan_in_0"],
        "scan_enable": "scan_en",
        "ineligible_ffs": [
            {"instance": "u_tap__tdr", "cell_type": "x", "reason": "nonscan_policy"}
        ],
    }
    module = design["modules"][TOP]
    program = (
        SetupCycle((("din", 1), ("tck", 0))),
        SetupCycle((("din", 1), ("tck", 1))),
    )
    setup = analyze_nonscan(
        module,
        manifest,
        CELL_MAP,
        globs=("u_tap__*",),
        holds=[("tck", 0)],
        scan_reset_holds={},
        setup=program,
    )
    assert [f.programmed for f in setup.flops] == [True]
    out = jtag_sites(rows, module, CELL_MAP, setup, tdo=None)
    return out


@pytest.mark.unit
def test_logic_made_of_a_programmed_bit_is_the_chips_not_test_access(
    tmp_path: Path, require_cpp_core: None
) -> None:
    """A TDR bit the setup program loads is a test-mode control: its own net and the
    branches into what reads it are test access, but the gates the chip builds from
    it -- with a core input, or with nothing but constants -- are the chip's logic, and
    scan grades them at the value the program loaded."""
    sites = _programmed_sites(tmp_path)
    assert {
        "net:20:stem",
        "net:20:branch:g_dec:A",
        "net:20:branch:g_only:A",
    } <= sites
    assert not {"net:30:stem", "net:31:stem", "net:30:branch:u_a:D"} & sites
    assert not {"net:31:branch:u_b:D"} & sites


@pytest.mark.unit
def test_a_constant_a_scan_flop_reads_too_stays_scans(
    tmp_path: Path, require_cpp_core: None
) -> None:
    sites, keys = _sites(tmp_path, scan_reads_one=True)
    assert "net:-2:stem" in keys
    assert "net:-2:stem" not in sites
    # Its branch into the JTAG flop is JTAG's, the scan flop's is scan's.
    assert "net:-2:branch:u_tap__sync:D" in sites
    assert "net:-2:branch:u_b:D" not in sites
