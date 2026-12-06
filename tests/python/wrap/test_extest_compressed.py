"""EXTEST of a pin-wrapped block with scan compression, compaction or both.

EXTEST loads the wrapper chains alone and reads them one by one: a decompressor's ring
and a compactor's XOR tree with the core's chains would leave them unknown, so
scan-compress gives each wrapper chain's head a plain port the EXTEST pin selects and
scan-compact a plain port at its tail (faultflow.wrap.serial.plain_extest_manifest).
The run grades the wrapper chains as it does without either -- every fault gets the
same verdict, fault for fault -- and its patterns, which carry no channel words, replay
on the composed chip's cells, alone and overlapped, as STIL and on FaultFlow's own
simulator; every credit is reproduced in the full protocol, whatever the core holds."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from scan_credit import core_dependent, credit_not_reproduced
from scan_replay import replay_on_cells
from wrap_flow import faults, scanned

SCAN = "chains = 1\nwrapper_chains = 2\n"
COMPRESSION = "\n[compression]\nenabled = true\nchannels = 4\n"
COMPACTION = "\n[compaction]\nenabled = true\nchannels = 2\n"
SHAPES = {
    "compressed": (COMPRESSION, ["scan-compress"]),
    "compacted": (COMPACTION, ["scan-compact"]),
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
    work: Path,
    sections: str,
    steps: list[str],
    patch: pytest.MonkeyPatch,
    wrap: str = "",
) -> tuple[Any, Path]:
    """init, scan and scan-check, then `steps`, then EXTEST with exported patterns,
    run in `work` (the working directory): the config and the patterns' path."""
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
    """The latest EXTEST campaign's faults: (site key, type) -> (status, exclusion,
    blackbox_unresolved)."""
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
def test_extest_of_a_compressed_block_is_the_uncompressed_blocks_extest(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    from faultflow.runner.runner import _load_core
    from faultflow.scan.cell_map import resolve_scan_cell_map
    from faultflow.scan.chip_replay import replay_patterns

    sections, steps = SHAPES[shape]
    monkeypatch.chdir(tmp_path)
    plain_cfg, _ = _extest(tmp_path / "plain", "", [], monkeypatch)
    monkeypatch.chdir(tmp_path)
    work = tmp_path / shape
    cfg, patterns = _extest(work, sections, steps, monkeypatch)
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    exported = json.loads(patterns.read_text(encoding="utf-8"))
    wrapper = {int(c["index"]) for c in manifest["chains"] if c["kind"] == "wrapper"}
    assert len(wrapper) == 2 and exported
    for pattern in exported:
        values = pattern["capture_pi_values"]
        assert (values["wbr_intest"], values["wbr_extest"]) == (False, True)
        assert pattern["access"] == "extest_plain"
        # Plain words on the wrapper chains alone: no channel words, no core chain.
        assert not pattern.get("channel_seqs") and pattern.get("load_care") is None
        assert {int(chain) for chain in pattern["load_seqs"]} == wrapper
        assert pattern["shift_length"] == max(
            int(c["length"]) for c in manifest["chains"] if c["kind"] == "wrapper"
        )
    # The chip has the plain ports EXTEST uses.
    if "compression" in manifest:
        extest = manifest["compression"]["extest"]
        assert extest["select"] == "wbr_extest"
        assert len(extest["heads"]) == len(wrapper)
    if "compaction" in manifest:
        assert len(manifest["compaction"]["extest_tails"]) == len(wrapper)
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
    assert core_dependent(cfg, patterns) == []
    # Every fault the same verdict as without it.
    assert _statuses(cfg) == _statuses(plain_cfg)
    assert any(status == "detected" for status, _, _ in _statuses(cfg).values())


@pytest.mark.integration
def test_a_compressed_block_still_runs_intest_through_the_decompressor(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The heads' mux passes the decompressor's bits while the EXTEST pin is 0: INTEST
    patterns are channel words as before, and replay on the composed chip."""
    from faultflow.cli import main
    from faultflow.config import load_config

    monkeypatch.chdir(tmp_path)
    ofs = scanned(tmp_path, COMPRESSION, scan=SCAN)
    patterns = tmp_path / "intest_patterns.json"
    for step in (["scan-compress"], ["intest", "--export-patterns", str(patterns)]):
        assert main([*step, "--top", "chip", "-c", str(ofs)]) == 0, step
    cfg = load_config(ofs, "chip")
    exported = json.loads(patterns.read_text(encoding="utf-8"))
    assert exported and all(p["channel_seqs"] for p in exported)
    assert (
        replay_on_cells(cfg, patterns, tmp_path / "replay", unknown_inputs=["d0", "d1"])
        == []
    )


@pytest.mark.integration
def test_the_plain_ports_do_not_exist_without_a_wrapper(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A block with no wrapper composes as it always has: no head, no tail."""
    from faultflow.cli import main
    from faultflow.config import load_config

    monkeypatch.chdir(tmp_path)
    ofs = tmp_path / "plain.ofs"
    from wrap_flow import CELL_MAP_PATH, LIBERTY, ring

    netlist = tmp_path / "chip.json"
    netlist.write_text(json.dumps(ring()), encoding="utf-8")
    ofs.write_text(
        f"[design]\nnetlist = {netlist}\ncell_lib = {CELL_MAP_PATH}\n"
        f"liberty = {LIBERTY}\n\n[scan]\nchains = 2\n{COMPRESSION}{COMPACTION}",
        encoding="utf-8",
    )
    for step in ("init", "scan", "scan-check", "scan-compress", "scan-compact"):
        assert main([step, "--top", "chip", "-c", str(ofs)]) == 0, step
    manifest = json.loads(
        load_config(ofs, "chip").scan_manifest_path.read_text(encoding="utf-8")
    )
    assert "extest" not in manifest["compression"]
    assert "extest_tails" not in manifest["compaction"]
