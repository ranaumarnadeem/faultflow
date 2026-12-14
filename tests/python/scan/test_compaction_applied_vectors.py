"""Scan stuck-at compaction grades each accepted vector as the scan test applies it.

The forward pass holds an asynchronous set/reset input inactive and sets every PI
the ATPG left open to 0 before it grades, stores and exports a vector. Compaction
must grade that same vector, never the one the solver returned with the reset
active: that would drop the only pattern for a credit, or keep one for what it
detects with the flop held clear."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from scan_credit import credit_not_reproduced

ROOT = Path(__file__).resolve().parents[3]
CELL_MAP = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
LIBERTY = ROOT / "cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib"
TOP = "chip"
HD = "sky130_fd_sc_hd__"
DFXTP = HD + "dfxtp_1"


def _cell(kind: str, **conns: int) -> dict[str, Any]:
    outputs = ("Q", "X", "Y")
    return {
        "hide_name": 0,
        "type": kind,
        "parameters": {},
        "attributes": {},
        "port_directions": {p: "output" if p in outputs else "input" for p in conns},
        "connections": {p: [n] for p, n in conns.items()},
    }


def _chip() -> dict[str, Any]:
    """Four flops in a line of logic; r1 has an asynchronous reset from the input
    rst_n, which scan holds inactive."""
    cells = {
        "g0": _cell(HD + "xor2_1", A=3, B=4, X=10),
        "r0": _cell(DFXTP, CLK=2, D=10, Q=11),
        "g1": _cell(HD + "and2_1", A=3, B=5, X=12),
        "g2": _cell(HD + "or2_1", A=12, B=6, X=13),
        "r1": _cell(HD + "dfrtp_1", CLK=2, D=13, RESET_B=7, Q=14),
        "g3": _cell(HD + "nand2_1", A=11, B=14, Y=15),
        "r2": _cell(DFXTP, CLK=2, D=15, Q=16),
        "g4": _cell(HD + "xor2_1", A=16, B=5, X=17),
        "r3": _cell(DFXTP, CLK=2, D=17, Q=18),
        "g5": _cell(HD + "nor2_1", A=18, B=14, Y=19),
        "g6": _cell(HD + "and2_1", A=19, B=4, X=20),
    }
    ports: dict[str, Any] = {
        name: {"direction": "input", "bits": [bit]}
        for name, bit in (
            ("clk", 2),
            ("a", 3),
            ("b", 4),
            ("c", 5),
            ("d", 6),
            ("rst_n", 7),
        )
    }
    ports["y"] = {"direction": "output", "bits": [20]}
    module = {"attributes": {"top": "1"}, "ports": ports, "cells": cells}
    return {"modules": {TOP: {**module, "netnames": {}}}}


@pytest.fixture
def flow_tools() -> None:
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")


def _run(tmp_path: Path) -> tuple[Any, Path]:
    """init, scan, scan-check and sim --scan --export-patterns on the chip, with
    reverse compaction."""
    from faultflow.cli import main
    from faultflow.config import load_config

    netlist = tmp_path / "chip.json"
    netlist.write_text(json.dumps(_chip()), encoding="utf-8")
    ofs = tmp_path / "chip.ofs"
    ofs.write_text(
        f"[design]\nnetlist = {netlist}\ncell_lib = {CELL_MAP}\nliberty = {LIBERTY}\n"
        "[fault_model]\nmodel = stuck_at\ncollapsing = false\n"
        "[atpg]\ncompaction = reverse\n[scan]\nchains = 1\n",
        encoding="utf-8",
    )
    patterns = tmp_path / "patterns.json"
    for step in (["init"], ["scan"], ["scan-check"]):
        assert main([*step, "--top", TOP, "-c", str(ofs)]) == 0, step
    sim = ["sim", "--scan", "--export-patterns", str(patterns)]
    assert main([*sim, "--top", TOP, "-c", str(ofs)]) == 0
    return load_config(ofs, TOP), patterns


def _runs(cfg: Any) -> list[tuple[str, list[str]]]:
    """Each run of the scan campaign: its source and its vectors' patterns, in
    order."""
    conn = sqlite3.connect(cfg.db_path)
    try:
        (campaign_id,) = conn.execute(
            "SELECT MAX(id) FROM campaigns WHERE campaign_type = 'scan'"
        ).fetchone()
        runs = conn.execute(
            "SELECT id, vector_source FROM runs WHERE campaign_id = ? ORDER BY id",
            (campaign_id,),
        ).fetchall()
        return [
            (
                str(source),
                [
                    str(pattern)
                    for (pattern,) in conn.execute(
                        "SELECT pattern FROM vectors WHERE run_id = ? "
                        "ORDER BY vector_index",
                        (run,),
                    )
                ],
            )
            for run, source in runs
        ]
    finally:
        conn.close()


def _kept_indices(raw: list[str], kept: list[str]) -> list[int]:
    """Where each kept vector is in the raw run (compaction keeps them in order)."""
    indices: list[int] = []
    for vector in kept:
        start = indices[-1] + 1 if indices else 0
        indices.append(raw.index(vector, start))
    return indices


@pytest.mark.integration
def test_compaction_grades_each_vector_as_the_scan_test_applies_it(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import faultflow.runner.compaction as compaction

    original = compaction.compact_run
    graded: list[dict[str, bool]] = []

    def record(*args: Any, **kwargs: Any) -> Any:
        graded.extend(kwargs["vectors"].vectors)
        return original(*args, **kwargs)

    monkeypatch.setattr(compaction, "compact_run", record)
    monkeypatch.chdir(tmp_path)
    cfg, exported = _run(tmp_path)
    assert graded
    assert [vector.get("rst_n") for vector in graded] == [True] * len(graded)

    runs = _runs(cfg)
    raw = [v for source, v in runs if not source.startswith("compacted_")][-1]
    kept = [v for source, v in runs if source.startswith("compacted_")][-1]
    assert len(graded) == len(raw)
    # The export holds every accepted pattern, one per raw vector, in order: the
    # kept ones alone must still show every credit on the full protocol.
    patterns = json.loads(exported.read_text(encoding="utf-8"))
    assert len(patterns) == len(raw)
    kept_path = tmp_path / "kept_patterns.json"
    kept_path.write_text(
        json.dumps([patterns[i] for i in _kept_indices(raw, kept)]), encoding="utf-8"
    )
    assert credit_not_reproduced(cfg, kept_path) == []
