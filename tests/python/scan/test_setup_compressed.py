"""A test setup program ([scan] test_setup) on a chip with scan compression or
compaction.

The program's cycles set the core's own inputs and pulse its scan clocks, the scan
enable at 0; the decompressor and the compactor around the core take no part in them
(every channel at 0, nothing compared), so the program is the same on the composed
chip as on the scanned one. The chip a tester connects to is the composed netlist:
the program is checked against its pins, applied before each pattern or once, first,
when the loads overlap the unloads, and written as the STIL's test_setup macro.

Every exported pattern carries the program; on the composed chip's sky130 cells and
on FaultFlow's own simulator, alone and overlapped, the patterns unload as expected,
and the full scan protocol reproduces every credit (the compressed chip's own
protocol too). Without the program the mode register powers up unknown and they don't.

A program that shifts the chains (a pulse with the scan enable at 1) is refused with a
decompressor: it would load the chains with its ring, the grade with 0s. The chip is
setup_designs.py's."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from faultflow.scan.setup import SETUP_FORMAT
from scan_credit import compressed_credit_not_reproduced, credit_not_reproduced
from scan_replay import replay_on_cells
from setup_designs import OWN_CLOCK, SCAN_CLOCK, TOP, run_flow, write_design

COMPRESSION = "[compression]\nenabled = true\nchannels = 8\nclock = clk\n"
COMPACTION = "[compaction]\nenabled = true\nchannels = 2\n"
SCAN = "chains = 3\n"

SHAPES = {
    "compressed": (("scan-compress",), COMPRESSION),
    "compacted": (("scan-compact",), COMPACTION),
    "both": (("scan-compress", "scan-compact"), f"{COMPRESSION}\n{COMPACTION}"),
}
PROGRAMS: dict[str, tuple[str, list[dict[str, Any]], str]] = {
    "own_clock": ("cfg_clk", OWN_CLOCK, "cfg_clk:0"),
    "scan_clock": ("clk", SCAN_CLOCK, "cfg_en:0"),
}


@pytest.fixture
def flow_tools() -> None:
    from faultflow.runner.runner import _load_core

    if shutil.which("yosys") is None or _load_core() is None:
        pytest.skip("needs Yosys on PATH and the C++ core")
    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")


@pytest.mark.integration
@pytest.mark.parametrize("program", list(PROGRAMS))
@pytest.mark.parametrize("shape", list(SHAPES))
def test_patterns_with_a_setup_program_replay_on_the_composed_chip(
    tmp_path: Path,
    flow_tools: None,
    monkeypatch: pytest.MonkeyPatch,
    shape: str,
    program: str,
) -> None:
    from faultflow.runner.runner import _load_core
    from faultflow.scan.cell_map import resolve_scan_cell_map
    from faultflow.scan.chip_replay import replay_patterns

    compose, sections = SHAPES[shape]
    cfg_clock, cycles_of_setup, hold = PROGRAMS[program]
    monkeypatch.chdir(tmp_path)
    cfg, patterns = run_flow(
        tmp_path,
        cfg_clock,
        cycles_of_setup,
        hold,
        scan=SCAN,
        sections=sections,
        compose=compose,
    )
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    exported = json.loads(patterns.read_text(encoding="utf-8"))
    assert exported and all(p["setup"] == cycles_of_setup for p in exported)
    # The chip a tester connects to is the composed one.
    assert bool(manifest.get("compression", {}).get("enabled")) == (
        shape in ("compressed", "both")
    )
    # On the cells, the STIL's test_setup macro included, alone and overlapped.
    assert replay_on_cells(cfg, patterns, tmp_path / "replay") == []
    # On FaultFlow's own simulator.
    for overlap in (False, True):
        assert (
            replay_patterns(
                _load_core(),
                manifest,
                exported,
                resolve_scan_cell_map(cfg),
                unsupported=cfg.simulation.unsupported_cells,
                overlap=overlap,
            )
            == []
        ), overlap
    # Every credit, in the core's full protocol and, with a decompressor, in the
    # composed chip's own.
    assert credit_not_reproduced(cfg, patterns) == []
    if "compression" in manifest:
        assert compressed_credit_not_reproduced(cfg, patterns) == {
            "not_reproduced": [],
            "golden": [],
        }
    # Without the program the mode register powers up unknown on the cells.
    bare = tmp_path / "bare.json"
    bare.write_text(
        json.dumps([{k: v for k, v in p.items() if k != "setup"} for p in exported]),
        encoding="utf-8",
    )
    assert replay_on_cells(cfg, bare, tmp_path / "bare_replay") != []


def _compressed_flow(work: Path) -> tuple[Path, dict[str, Any]]:
    """init, scan, scan-check and scan-compress on the chip with the scan-clock
    program: the config and the scan manifest."""
    from faultflow.cli import main
    from faultflow.config import load_config

    ofs = write_design(
        work, "clk", SCAN_CLOCK, "cfg_en:0", scan=SCAN, sections=COMPRESSION
    )
    for step in (["init"], ["scan"], ["scan-check"], ["scan-compress"]):
        assert main([*step, "--top", TOP, "-c", str(ofs)]) == 0, step
    cfg = load_config(ofs, TOP)
    return ofs, json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))


def _with_mode(extra: dict[str, int]) -> dict[str, Any]:
    """The scan-clock program's one cycle, loading the mode register, with `extra`
    inputs set too: the register is programmed whatever else the cycle does, so the
    refusals under test come first."""
    return {"inputs": {"cfg_en": 1, "cfg_in": 1, **extra}, "pulse": ["clk"]}


def _refused_with(
    ofs: Path, program: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> str:
    """sim --scan with `program` as the test setup: the error it stops with."""
    from faultflow.cli import main

    (ofs.parent / "setup.json").write_text(
        json.dumps({"format": SETUP_FORMAT, "cycles": program}), encoding="utf-8"
    )
    capsys.readouterr()
    with pytest.raises(SystemExit):
        main(["sim", "--scan", "--top", TOP, "-c", str(ofs)])
    return capsys.readouterr().err


@pytest.mark.integration
def test_a_setup_that_shifts_the_chains_is_refused_before_grading(
    tmp_path: Path,
    flow_tools: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    ofs, manifest = _compressed_flow(tmp_path)
    enable = str(manifest["scan_enable"])
    err = _refused_with(ofs, [_with_mode({enable: 1})], capsys)
    assert f"{enable} at 1" in err and "decompressor" in err


@pytest.mark.integration
def test_a_setup_naming_a_pin_only_the_core_has_is_refused_before_grading(
    tmp_path: Path,
    flow_tools: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The core's scan-in ports are the decompressor's outputs, not pins of the
    chip a tester connects to."""
    monkeypatch.chdir(tmp_path)
    ofs, manifest = _compressed_flow(tmp_path)
    pin = str(manifest["scan_inputs"][0])
    err = _refused_with(ofs, [_with_mode({pin: 1})], capsys)
    assert pin in err and "not an input of the chip" in err
