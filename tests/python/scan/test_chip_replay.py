"""A tester program replayed on the chip itself, on FaultFlow's own simulator
(faultflow.scan.chip_replay), and the same verdict as the cells give.

The scan grade simulates the core; with scan compression or compaction the chip a
tester connects to is the composed netlist -- the decompressor and the compactor
around the core -- which nothing in the product simulates. The replay does, from
tester_program.cycles, fault-free, comparing every output a cycle compares."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from clock_designs import TOP, ring, run_steps, write_design
from faultflow.config import load_config

COMPRESSION = "[compression]\nenabled = true\nchannels = 8\n"
COMPACTION = "[compaction]\nenabled = true\nchannels = 2\n"

CHIPS = {
    "plain": ((), ""),
    "compressed": (("scan-compress",), COMPRESSION),
    "compacted": (("scan-compact",), COMPACTION),
    "both": (("scan-compress", "scan-compact"), f"{COMPRESSION}\n{COMPACTION}"),
}


@pytest.fixture
def flow_tools() -> None:
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    if shutil.which("yosys") is None:
        pytest.skip("needs Yosys on PATH")
    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")


def _flow(tmp_path: Path, shape: str) -> tuple[Any, Path, dict[str, Any]]:
    compose, extra = CHIPS[shape]
    ofs = write_design(tmp_path, ring(), f"[scan]\nchains = 3\n\n{extra}")
    patterns = tmp_path / "patterns.json"
    steps = [["init"], ["scan"], ["scan-check"], *[[s] for s in compose]]
    steps.append(["sim", "--scan", "--export-patterns", str(patterns)])
    assert run_steps(ofs, *steps) == [0] * len(steps)
    cfg = load_config(ofs, TOP)
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    return cfg, patterns, manifest


def _replay(
    cfg: Any,
    manifest: dict[str, Any],
    patterns: list[dict[str, Any]],
    *,
    overlap: bool,
) -> list[str]:
    from faultflow.runner.runner import _load_core
    from faultflow.scan.cell_map import resolve_scan_cell_map
    from faultflow.scan.chip_replay import replay_patterns

    return replay_patterns(
        _load_core(),
        manifest,
        patterns,
        resolve_scan_cell_map(cfg),
        unsupported=cfg.simulation.unsupported_cells,
        blackbox_instances=cfg.blackbox_instances,
        overlap=overlap,
    )


@pytest.mark.integration
@pytest.mark.parametrize("shape", list(CHIPS))
def test_every_pattern_replays_on_the_chip_as_on_the_cells(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    """Alone and overlapped, on the plain scanned chip and on each composed one."""
    from scan_replay import replay_on_cells

    monkeypatch.chdir(tmp_path)
    cfg, patterns, manifest = _flow(tmp_path, shape)
    exported = json.loads(patterns.read_text(encoding="utf-8"))
    assert exported
    for overlap in (False, True):
        assert _replay(cfg, manifest, exported, overlap=overlap) == [], overlap
    assert replay_on_cells(cfg, patterns, tmp_path / "replay") == []


@pytest.mark.integration
def test_the_replay_sees_a_channel_word_that_is_not_the_patterns(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The continuous decompressor takes a word on every shift: with the words of
    the later shifts flipped the chains load something else, and the replay says
    where it compares -- which also proves a clean replay means something."""
    monkeypatch.chdir(tmp_path)
    cfg, patterns, manifest = _flow(tmp_path, "compressed")
    exported = json.loads(patterns.read_text(encoding="utf-8"))
    for pattern in exported:
        for seq in pattern["channel_seqs"].values():
            for t in range(1, len(seq)):
                seq[t] = not seq[t]
    problems = _replay(cfg, manifest, exported, overlap=False)
    assert problems
    assert all(": expected " in p and ", chip " in p for p in problems)


@pytest.mark.integration
def test_the_replay_names_the_output_whose_expected_bit_is_wrong(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg, patterns, manifest = _flow(tmp_path, "plain")
    exported = json.loads(patterns.read_text(encoding="utf-8"))
    chain, bits = next(
        (c, b)
        for c, b in exported[0]["expected_unload"].items()
        if b and b[0] in (0, 1)
    )
    bits[0] = not bits[0]
    (problem,) = [
        p
        for p in _replay(cfg, manifest, exported, overlap=False)
        if f"scan_out_{chain}" in p
    ]
    assert problem.startswith("pattern 0 unload, cycle ")
    assert f"scan_out_{chain}: expected" in problem
