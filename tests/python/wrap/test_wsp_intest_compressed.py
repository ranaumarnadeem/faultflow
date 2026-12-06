"""INTEST of a wrapped block whose IEEE 1500 WSP controls the wrapper
([wrap] control = wsp), with scan compression.

Every pattern starts with the program that loads WP_INTEST into the block's WIR (the
test setup, wrap.wsp_setup): the WSP's pins are inputs of the core, and the
decompressor around it takes no part in the program -- every channel and the scan
enable at 0, the decompressor reseeding from the first load. The block's wrapper chains
are scan chains behind the decompressor, loaded as the core's are. The patterns
replay on the composed chip's sky130 cells -- the wrapped inputs at X -- and on
FaultFlow's own simulator, alone and overlapped, and every credit is reproduced in
the full protocol, whatever the environment holds."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from faultflow.wrap.wsp_setup import HELD
from scan_credit import (
    compressed_credit_not_reproduced,
    credit_not_reproduced,
    environment_dependent,
)
from scan_replay import replay_on_cells
from wrap_flow import scanned

WSP = "control = wsp\n"
ENVIRONMENT = ["d0", "d1"]
# wrck is a scan clock too: the decompressor's is the core's.
COMPRESSION = "\n[compression]\nenabled = true\nchannels = 4\nclock = clk\n"


@pytest.fixture
def flow_tools() -> None:
    from faultflow.runner.runner import _load_core

    if shutil.which("yosys") is None or _load_core() is None:
        pytest.skip("needs Yosys on PATH and the C++ core")
    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")


@pytest.mark.integration
def test_wsp_intest_of_a_compressed_block_loads_the_instruction_then_the_words(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from faultflow.cli import main
    from faultflow.config import load_config
    from faultflow.runner.runner import _load_core
    from faultflow.scan.cell_map import resolve_scan_cell_map
    from faultflow.scan.chip_replay import replay_patterns
    from faultflow.scan.setup import setup_to_list
    from faultflow.wrap.wsp_setup import mode_program

    monkeypatch.chdir(tmp_path)
    ofs = scanned(tmp_path, COMPRESSION, wrap=WSP, scan="chains = 2\n")
    patterns = tmp_path / "intest_patterns.json"
    for step in (
        ["scan-compress"],
        ["intest", "--export-patterns", str(patterns)],
    ):
        assert main([*step, "--top", "chip", "-c", str(ofs)]) == 0, step
    cfg = load_config(ofs, "chip")
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    exported = json.loads(patterns.read_text(encoding="utf-8"))
    assert exported and manifest["compression"]["enabled"]
    program = setup_to_list(mode_program(manifest["wrapper"], "intest"))
    for pattern in exported:
        assert pattern["setup"] == program
        values = pattern["capture_pi_values"]
        assert {role: int(values[role]) for role in HELD} == HELD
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
    assert credit_not_reproduced(cfg, patterns) == []
    assert environment_dependent(cfg, patterns, ENVIRONMENT) == []
    assert compressed_credit_not_reproduced(cfg, patterns) == {
        "not_reproduced": [],
        "golden": [],
    }
    # Without the program the WIR isn't WP_INTEST: the cells don't hold.
    bare = tmp_path / "no_setup.json"
    bare.write_text(
        json.dumps([{**p, "setup": []} for p in exported]), encoding="utf-8"
    )
    assert replay_on_cells(
        cfg, bare, tmp_path / "replay_bare", unknown_inputs=ENVIRONMENT
    )
