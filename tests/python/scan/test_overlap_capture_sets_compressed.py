"""A compressed design with more than one capture set, overlapped.

The decompressor clears its ring on the scan enable's rise, seen through a flop of the
previous scan enable on the decompressor's own clock (scan/compression.py): a pulse of
that clock with scan enable low arms it. An overlapped tester program gives one
preamble first and relies on each capture's pulse to arm the next load -- but a capture
that pulses another capture set's clocks alone (multi-clock, scan/capture_sets.py)
leaves the decompressor's clock out, and the next load starts from the old ring.

crossing_domains: clk_a and clk_b, a data path from one's flops into the other's, so
every pattern captures in one domain alone; the decompressor is on clk_a, so each clk_b
pattern's capture doesn't arm it."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from clock_designs import TOP, crossing_domains, run_steps, write_design
from faultflow.config import load_config


@pytest.fixture
def flow_tools() -> None:
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    if shutil.which("yosys") is None:
        pytest.skip("needs Yosys on PATH")
    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")


def _compressed(tmp_path: Path) -> tuple[Any, Path, list[dict[str, Any]]]:
    ofs = write_design(
        tmp_path,
        crossing_domains(),
        "[clocks]\nports = clk_a, clk_b\n\n[scan]\nchains = 2\n\n"
        "[compression]\nenabled = true\nchannels = 2\nclock = clk_a\n",
    )
    patterns = tmp_path / "patterns.json"
    steps = (
        ["init"],
        ["scan"],
        ["scan-check"],
        ["scan-compress"],
        ["sim", "--scan", "--export-patterns", str(patterns)],
    )
    assert run_steps(ofs, *steps) == [0] * len(steps)
    exported = json.loads(patterns.read_text(encoding="utf-8"))
    return load_config(ofs, TOP), patterns, exported


@pytest.mark.integration
def test_every_load_reseeds_the_decompressor_whatever_the_capture_before(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each pattern alone, and overlapped, replays on the cells: a load after a
    capture that left the decompressor's clock out starts from a cleared ring all the
    same."""
    from scan_replay import replay_on_cells

    monkeypatch.chdir(tmp_path)
    cfg, patterns, exported = _compressed(tmp_path)
    sets = {tuple(p["capture_clocks"]) for p in exported if "capture_clocks" in p}
    # Both capture sets are used: a pattern that leaves clk_a out of its capture exists.
    assert sets == {("clk_a",), ("clk_b",)}
    assert replay_on_cells(cfg, patterns, tmp_path / "replay") == []
