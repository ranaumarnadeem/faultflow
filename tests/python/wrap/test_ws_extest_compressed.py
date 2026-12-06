"""WS_EXTEST of a compressed or compacted block an IEEE 1500 WSP controls.

The boundary register shifts from WSI to WSO -- plain pins of the composed chip, which
the decompressor and the compactor leave alone -- with every channel at 0. The block's
other EXTEST instruction loads the wrapper chains through their own scan ports, which
the decompressor drives: it is refused. The WS_EXTEST patterns replay on the composed
chip's cells, alone and overlapped, and on FaultFlow's own simulator, and every fault
gets the verdict it has without compression."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from scan_credit import credit_not_reproduced
from scan_replay import replay_on_cells
from wrap_flow import faults, scanned

SCAN = "chains = 1\nwrapper_chains = 2\n"
WSP = "control = wsp\n"
SERIAL = WSP + "extest_instruction = WS_EXTEST\n"
# wrck is a scan clock too: the decompressor's is the core's.
COMPRESSION = "\n[compression]\nenabled = true\nchannels = 4\nclock = clk\n"
COMPACTION = "\n[compaction]\nenabled = true\nchannels = 2\n"
SHAPES = {
    "compressed": (COMPRESSION, ["scan-compress"]),
    "both": (COMPRESSION + COMPACTION, ["scan-compress", "scan-compact"]),
}


@pytest.fixture
def flow_tools() -> None:
    from faultflow.runner.runner import _load_core

    if shutil.which("yosys") is None or _load_core() is None:
        pytest.skip("needs Yosys on PATH and the C++ core")
    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")


def _extest(
    work: Path, sections: str, steps: list[str], patch: pytest.MonkeyPatch, wrap: str
) -> tuple[Any, Path]:
    from faultflow.cli import main
    from faultflow.config import load_config

    work.mkdir(exist_ok=True)
    patch.chdir(work)
    ofs = scanned(work, sections, scan=SCAN, wrap=wrap)
    patterns = work / "extest_patterns.json"
    for step in (*steps, f"extest --export-patterns {patterns}"):
        assert main([*step.split(), "--top", "chip", "-c", str(ofs)]) == 0, step
    return load_config(ofs, "chip"), patterns


def _statuses(cfg: Any) -> dict[tuple[str, str], tuple[str, str, int]]:
    return {
        (str(r["fault_site_key"]), str(r["type"])): (
            str(r["status"]),
            str(r["exclusion"]),
            int(r["blackbox_unresolved"]),
        )
        for r in faults(cfg, "scan_extest")
    }


@pytest.mark.integration
@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_ws_extest_of_a_compressed_block_is_the_uncompressed_blocks(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    from faultflow.runner.runner import _load_core
    from faultflow.scan.cell_map import resolve_scan_cell_map
    from faultflow.scan.chip_replay import replay_patterns

    sections, steps = SHAPES[shape]
    monkeypatch.chdir(tmp_path)
    plain_cfg, _ = _extest(tmp_path / "plain", "", [], monkeypatch, SERIAL)
    monkeypatch.chdir(tmp_path)
    work = tmp_path / shape
    cfg, patterns = _extest(work, sections, steps, monkeypatch, SERIAL)
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    exported = json.loads(patterns.read_text(encoding="utf-8"))
    assert exported and manifest["compression"]["enabled"]
    # No plain port beside the WSP's: its serial path is the access.
    assert "extest" not in manifest["compression"]
    assert {p["access"] for p in exported} == {"WS_EXTEST"}
    assert not any(p.get("channel_seqs") for p in exported)
    assert replay_on_cells(cfg, patterns, work / "replay") == []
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
    assert credit_not_reproduced(cfg, patterns, campaign_type="scan_extest") == []
    assert _statuses(cfg) == _statuses(plain_cfg)
    assert any(status == "detected" for status, _, _ in _statuses(cfg).values())


@pytest.mark.integration
def test_wp_extest_of_a_compressed_wsp_block_is_refused(
    tmp_path: Path,
    flow_tools: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from faultflow.cli import main

    monkeypatch.chdir(tmp_path)
    ofs = scanned(tmp_path, COMPRESSION, scan=SCAN, wrap=WSP)
    assert main(["scan-compress", "--top", "chip", "-c", str(ofs)]) == 0
    capsys.readouterr()
    with pytest.raises(SystemExit):
        main(["extest", "--top", "chip", "-c", str(ofs)])
    assert "WS_EXTEST" in capsys.readouterr().err
