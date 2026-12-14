"""With pattern compaction on ([atpg] compaction, reverse by default), a scan run's
exported patterns (--export-patterns) are the ones compaction kept, in their order:
what write-patterns, STIL and retargeting take is the compacted set, and it still
shows every credit on the full protocol. With compaction off, every pattern the
ATPG accepted, as before."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from scan_credit import credit_not_reproduced

from faultflow.runner.runner import RunnerError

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


def _chip(reset: bool = False) -> dict[str, Any]:
    """Four flops in a line of logic: compaction drops patterns from its stuck-at
    and its launch-on-capture transition runs. ``reset``: one flop has an
    asynchronous reset from the input rst_n, which scan holds inactive."""
    second = (
        _cell(HD + "dfrtp_1", CLK=2, D=13, RESET_B=7, Q=14)
        if reset
        else _cell(DFXTP, CLK=2, D=13, Q=14)
    )
    cells = {
        "g0": _cell(HD + "xor2_1", A=3, B=4, X=10),
        "r0": _cell(DFXTP, CLK=2, D=10, Q=11),
        "g1": _cell(HD + "and2_1", A=3, B=5, X=12),
        "g2": _cell(HD + "or2_1", A=12, B=6, X=13),
        "r1": second,
        "g3": _cell(HD + "nand2_1", A=11, B=14, Y=15),
        "r2": _cell(DFXTP, CLK=2, D=15, Q=16),
        "g4": _cell(HD + "xor2_1", A=16, B=5, X=17),
        "r3": _cell(DFXTP, CLK=2, D=17, Q=18),
        "g5": _cell(HD + "nor2_1", A=18, B=14, Y=19),
        "g6": _cell(HD + "and2_1", A=19, B=4, X=20),
    }
    ports: dict[str, Any] = {
        name: {"direction": "input", "bits": [bit]}
        for name, bit in (("clk", 2), ("a", 3), ("b", 4), ("c", 5), ("d", 6))
    }
    if reset:
        ports["rst_n"] = {"direction": "input", "bits": [7]}
    ports["y"] = {"direction": "output", "bits": [20]}
    module = {"attributes": {"top": "1"}, "ports": ports, "cells": cells}
    return {"modules": {TOP: {**module, "netnames": {}}}}


@pytest.fixture
def flow_tools() -> None:
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")


def _run(
    tmp_path: Path, model: str, compaction: str, reset: bool = False
) -> tuple[Any, Path]:
    """init, scan, scan-check and sim --scan --export-patterns on the chip."""
    from faultflow.cli import main
    from faultflow.config import load_config

    netlist = tmp_path / "chip.json"
    netlist.write_text(json.dumps(_chip(reset)), encoding="utf-8")
    ofs = tmp_path / "chip.ofs"
    ofs.write_text(
        f"[design]\nnetlist = {netlist}\ncell_lib = {CELL_MAP}\nliberty = {LIBERTY}\n"
        f"[fault_model]\nmodel = {model}\ncollapsing = false\n"
        f"[atpg]\ncompaction = {compaction}\n[scan]\nchains = 1\n",
        encoding="utf-8",
    )
    patterns = tmp_path / "patterns.json"
    for step in (["init"], ["scan"], ["scan-check"]):
        assert main([*step, "--top", TOP, "-c", str(ofs)]) == 0, step
    sim = ["sim", "--scan", "--export-patterns", str(patterns)]
    assert main([*sim, "--top", TOP, "-c", str(ofs)]) == 0
    return load_config(ofs, TOP), patterns


def _runs(cfg: Any) -> list[tuple[str, list[tuple[str, str]]]]:
    """Each run of the scan campaign: its source and its vectors' (pattern, launch
    pattern), in order."""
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
                    (str(pattern), str(launch or ""))
                    for pattern, launch in conn.execute(
                        "SELECT pattern, launch_pattern FROM vectors "
                        "WHERE run_id = ? ORDER BY vector_index",
                        (run,),
                    )
                ],
            )
            for run, source in runs
        ]
    finally:
        conn.close()


def _kept_indices(raw: list[tuple[str, str]], kept: list[tuple[str, str]]) -> list[int]:
    """Where each kept vector is in the raw run (compaction keeps them in order)."""
    indices: list[int] = []
    for vector in kept:
        start = indices[-1] + 1 if indices else 0
        indices.append(raw.index(vector, start))
    return indices


@pytest.mark.integration
@pytest.mark.parametrize(
    ("model", "compact"),
    [
        ("stuck_at", "faultflow.runner.compaction.compact_run"),
        ("transition", "faultflow.scan.detection_pipeline.compact_run_scan_transition"),
    ],
)
def test_with_compaction_the_export_holds_the_kept_patterns(
    tmp_path: Path,
    flow_tools: None,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    compact: str,
) -> None:
    """The export is the compacted run's patterns, each the pattern the forward
    pass exported for that vector, and they still show every credit."""
    import importlib

    module_name, name = compact.rsplit(".", 1)
    module = importlib.import_module(module_name)
    original = getattr(module, name)
    patterns = tmp_path / "patterns.json"
    every = tmp_path / "every.json"

    def keep_every(*args: Any, **kwargs: Any) -> Any:
        # What the forward pass exported: every pattern it accepted.
        shutil.copyfile(patterns, every)
        return original(*args, **kwargs)

    monkeypatch.setattr(module, name, keep_every)
    monkeypatch.chdir(tmp_path)
    cfg, exported = _run(tmp_path, model, "reverse")
    runs = _runs(cfg)
    raw = [v for source, v in runs if not source.startswith("compacted_")][-1]
    kept = [v for source, v in runs if source.startswith("compacted_")][-1]
    assert 0 < len(kept) < len(raw), (len(kept), len(raw))
    accepted = json.loads(every.read_text(encoding="utf-8"))
    assert len(accepted) == len(raw)
    written = json.loads(exported.read_text(encoding="utf-8"))
    assert written == [accepted[i] for i in _kept_indices(raw, kept)]
    assert credit_not_reproduced(cfg, exported, loc=model == "transition") == []


@pytest.mark.integration
def test_compaction_grades_each_vector_as_the_scan_test_applies_it(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The forward pass holds an asynchronous reset inactive and sets every PI
    the ATPG left open to 0 before it grades, stores and exports a vector;
    compaction grades the same vector, never the reset active (which would drop
    the only pattern for a credit, or keep one for what it detects with the
    flop held clear). The stored compacted run is what the export holds."""
    import faultflow.runner.compaction as compaction

    original = compaction.compact_run
    graded: list[dict[str, bool]] = []

    def record(*args: Any, **kwargs: Any) -> Any:
        graded.extend(kwargs["vectors"].vectors)
        return original(*args, **kwargs)

    monkeypatch.setattr(compaction, "compact_run", record)
    monkeypatch.chdir(tmp_path)
    cfg, exported = _run(tmp_path, "stuck_at", "reverse", reset=True)
    assert graded
    assert [vector.get("rst_n") for vector in graded] == [True] * len(graded)
    raw = [v for source, v in _runs(cfg) if not source.startswith("compacted_")][-1]
    assert len(graded) == len(raw)
    assert credit_not_reproduced(cfg, exported) == []


@pytest.mark.integration
def test_without_compaction_the_export_holds_every_accepted_pattern(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg, exported = _run(tmp_path, "stuck_at", "none")
    runs = _runs(cfg)
    assert [source for source, _ in runs] == ["scan_native_sat_atpg"]
    assert len(json.loads(exported.read_text(encoding="utf-8"))) == len(runs[0][1])


def test_the_kept_patterns_replace_the_export_in_order(tmp_path: Path) -> None:
    from faultflow.runner.runner import _keep_exported_patterns

    path = tmp_path / "patterns.json"
    path.write_text(json.dumps([{"n": i} for i in range(5)]), encoding="utf-8")
    _keep_exported_patterns(path, [1, 3, 4], 5)
    assert json.loads(path.read_text(encoding="utf-8")) == [
        {"n": 1},
        {"n": 3},
        {"n": 4},
    ]


def test_an_export_not_of_the_compacted_run_is_refused(tmp_path: Path) -> None:
    """An export with another number of patterns than the run has vectors can't be
    matched to what compaction kept: refused, never cut by guess."""
    from faultflow.runner.runner import _keep_exported_patterns

    path = tmp_path / "patterns.json"
    path.write_text(json.dumps([{"n": i} for i in range(4)]), encoding="utf-8")
    with pytest.raises(RunnerError, match="4 scan patterns.*5 vectors"):
        _keep_exported_patterns(path, [0], 5)
    assert len(json.loads(path.read_text(encoding="utf-8"))) == 4
