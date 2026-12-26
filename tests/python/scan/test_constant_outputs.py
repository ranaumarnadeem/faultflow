"""An output port tied to a constant is compared like any other.

The scan view observes every output port, a constant one too: stuck at the other
value, the constant's net shows there, and the campaign credits it. The exported
patterns left those outputs out, so no tester compared what the credit rests on. An
output bit nothing drives ("x") has no value to compare and earns no credit."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from scan_credit import credit_not_reproduced
from x_scan_replay import not_reproduced

ROOT = Path(__file__).resolve().parents[3]
CELL_MAP = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
LIBERTY = ROOT / "cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib"
TOP = "chip"
HD = "sky130_fd_sc_hd__"


def _cell(kind: str, **conns: int) -> dict[str, Any]:
    return {
        "hide_name": 0,
        "type": HD + kind,
        "parameters": {},
        "attributes": {},
        "port_directions": {p: "output" if p in ("Q", "X") else "input" for p in conns},
        "connections": {p: [n] for p, n in conns.items()},
    }


def _chip(**outputs: list[int | str]) -> dict[str, Any]:
    """r captures a & b; net 7 = r & a. `outputs`: the output ports' bits."""
    ports: dict[str, Any] = {
        name: {"direction": "input", "bits": [bit]}
        for name, bit in (("clk", 2), ("a", 3), ("b", 4))
    }
    ports.update({n: {"direction": "output", "bits": b} for n, b in outputs.items()})
    cells = {
        "g_d": _cell("and2_1", A=3, B=4, X=5),
        "r": _cell("dfxtp_1", CLK=2, D=5, Q=6),
        "g_y": _cell("and2_1", A=6, B=3, X=7),
    }
    module = {"attributes": {"top": "1"}, "ports": ports, "cells": cells}
    return {"modules": {TOP: {**module, "netnames": {}}}}


def _campaign(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    engine: str,
    chip: dict[str, Any],
) -> tuple[Any, Path]:
    from faultflow.cli import main
    from faultflow.config import load_config

    monkeypatch.chdir(tmp_path)
    netlist = tmp_path / "chip.json"
    netlist.write_text(json.dumps(chip), encoding="utf-8")
    ofs = tmp_path / "chip.ofs"
    ofs.write_text(
        f"[design]\nnetlist = {netlist}\ncell_lib = {CELL_MAP}\nliberty = {LIBERTY}\n"
        f"[fault_model]\ncollapsing = false\n[simulation]\nengine = {engine}\n"
        "[scan]\nchains = 1\n",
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
            "SELECT fault_site_key, fault_type FROM faults WHERE status = 'detected' "
            "AND campaign_id = (SELECT MAX(id) FROM campaigns "
            "WHERE campaign_type = 'scan')"
        ).fetchall()
    finally:
        conn.close()
    return {(str(key), str(kind)) for key, kind in rows}


ENGINES = ["two_valued", "x"]


@pytest.mark.integration
@pytest.mark.parametrize("engine", ENGINES)
def test_patterns_compare_constant_outputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    require_cpp_core: None,
    engine: str,
) -> None:
    from faultflow.scan.tester_program import chip_of, cycles

    chip = _chip(y=[7], low=["0"], high=["1"], bus=["1", 7, "0"], open=["x"])
    cfg, patterns = _campaign(tmp_path, monkeypatch, engine, chip)
    # The constants' stems, stuck at the other value, show at those outputs alone.
    constants = {("net:-1:stem", "sa1"), ("net:-2:stem", "sa0")}
    assert constants <= _credited(cfg)
    assert credit_not_reproduced(cfg, patterns) == []
    if engine == "x":
        assert not_reproduced(cfg, TOP, patterns, "stuck_at", "loc", False) == []

    exported = json.loads(patterns.read_text(encoding="utf-8"))
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    captures = [
        c.expect for c in cycles(chip_of(manifest), exported) if c.phase == "capture"
    ]
    assert len(captures) == len(exported) > 0
    for expect in captures:
        assert set(expect) == {"y", "low", "high", "bus[0]", "bus[1]", "bus[2]"}
        assert (expect["low"], expect["high"]) == (0, 1)
        assert (expect["bus[0]"], expect["bus[2]"]) == (1, 0)


@pytest.mark.integration
@pytest.mark.parametrize("engine", ENGINES)
def test_an_undriven_output_credits_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    require_cpp_core: None,
    engine: str,
) -> None:
    """The two-valued core reads "x" as the constant 0, whose stem stuck at 1 then
    shows at an output no tester can compare."""
    cfg, patterns = _campaign(
        tmp_path, monkeypatch, engine, _chip(y=[7], open=["x"], bus=[7, "z"])
    )
    assert ("net:-1:stem", "sa1") not in _credited(cfg)
    assert credit_not_reproduced(cfg, patterns) == []
    for pattern in json.loads(patterns.read_text(encoding="utf-8")):
        assert {"open", "bus[1]"}.isdisjoint(pattern["capture_pi_values"])
