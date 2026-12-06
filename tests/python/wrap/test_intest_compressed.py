"""INTEST of a pin-wrapped block with scan compression.

The block's wrapper chains (the wrapper's boundary cells on chains of their own) are
scan chains like the core's, so scan-compress puts them behind the decompressor and
INTEST loads them through it: its patterns are channel words, the wrapper's mode pins
held at (1, 0) and whatever drives the wrapped ports unknown. The pattern replays on
the composed chip's cells and on FaultFlow's own simulator, alone and overlapped.

Nothing covered this before: the path has no refusal."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from scan_replay import replay_on_cells
from wrap_flow import scanned

ENVIRONMENT = ["d0", "d1"]
COMPRESSION = "\n[compression]\nenabled = true\nchannels = 4\n"


@pytest.fixture
def flow_tools() -> None:
    from faultflow.runner.runner import _load_core

    if shutil.which("yosys") is None or _load_core() is None:
        pytest.skip("needs Yosys on PATH and the C++ core")
    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")


@pytest.mark.integration
def test_intest_of_a_compressed_wrapped_block_loads_through_the_decompressor(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from faultflow.cli import main
    from faultflow.config import load_config
    from faultflow.runner.runner import _load_core
    from faultflow.scan.cell_map import resolve_scan_cell_map
    from faultflow.scan.chip_replay import replay_patterns

    monkeypatch.chdir(tmp_path)
    ofs = scanned(tmp_path, COMPRESSION, scan="chains = 2\n")
    patterns = tmp_path / "intest_patterns.json"
    for step in (
        ["scan-compress"],
        ["intest", "--export-patterns", str(patterns)],
    ):
        assert main([*step, "--top", "chip", "-c", str(ofs)]) == 0, step
    cfg = load_config(ofs, "chip")
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    exported = json.loads(patterns.read_text(encoding="utf-8"))
    assert exported
    kinds = {chain["kind"] for chain in manifest["chains"]}
    assert kinds == {"core", "wrapper"}
    assert len(manifest["compression"]["scan_in_ports"]) == len(manifest["chains"])
    for pattern in exported:
        values = pattern["capture_pi_values"]
        assert (values["wbr_intest"], values["wbr_extest"]) == (True, False)
        # Channel words are the whole load; nothing of the environment.
        assert pattern["channel_seqs"] and not {"d0", "d1", "y"} & set(values)
    assert (
        replay_on_cells(cfg, patterns, tmp_path / "replay", unknown_inputs=ENVIRONMENT)
        == []
    )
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
