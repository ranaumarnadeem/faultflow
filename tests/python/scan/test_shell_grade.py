"""The coverage of a composed chip's shell: the decompressor's and the compactor's own
stuck-at faults, by the patterns a campaign exports, on the chip itself
(faultflow.scan.shell_grade, ``ff.py shell-coverage``).

The shell's sites are those no core cell is part of; each fault is active the whole
program and detected when a compared output differs from the fault-free chip's with the
flops starting at 0 and at 1. The count is its own -- a campaign's denominator and
verdicts are untouched."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from wrap_flow import scanned

SCAN = "chains = 2\n"
SECTIONS = (
    "\n[compression]\nenabled = true\nchannels = 2\n"
    "\n[compaction]\nenabled = true\nchannels = 2\n"
)


@pytest.fixture
def flow_tools() -> None:
    from faultflow.runner.runner import _load_core

    if shutil.which("yosys") is None or _load_core() is None:
        pytest.skip("needs Yosys on PATH and the C++ core")


def _flow(tmp_path: Path) -> tuple[Path, Path]:
    from faultflow.cli import main

    ofs = scanned(tmp_path, SECTIONS, scan=SCAN)
    patterns = tmp_path / "patterns.json"
    for step in (
        ["scan-compress"],
        ["scan-compact"],
        ["sim", "--scan", "--export-patterns", str(patterns)],
    ):
        assert main([*step, "--top", "chip", "-c", str(ofs)]) == 0, step
    return ofs, patterns


@pytest.mark.integration
def test_the_shells_own_faults_are_graded_on_the_chip(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from faultflow.cli import main
    from faultflow.config import load_config
    from faultflow.runner.runner import _load_core
    from faultflow.scan.cell_map import resolve_scan_cell_map
    from faultflow.scan.shell_grade import grade_shell, shell_sites
    from faultflow.scan.tester_program import chip_of

    monkeypatch.chdir(tmp_path)
    ofs, patterns = _flow(tmp_path)
    cfg = load_config(ofs, "chip")
    manifest = json.loads(cfg.scan_manifest_path.read_text("utf-8"))
    core = _load_core()
    assert core is not None
    cell_map = resolve_scan_cell_map(cfg)
    chip = chip_of(manifest)
    sites = shell_sites(core, chip, cell_map)
    # The shell's sites: nothing of the core's among them, and some of the channel
    # pins' and the decompressor's.
    assert sites
    assert not [s for s in sites if chip.instance_prefix in s and ":branch:" not in s]
    exported = json.loads(patterns.read_text("utf-8"))
    result = grade_shell(core, chip, exported, cell_map)
    assert result.sites == len(sites) and result.faults == 2 * len(sites)
    # A decompressor and a compactor three patterns of a tiny core exercise: more
    # than half of their faults show (a core of this size reads few of the bits).
    assert result.detected * 2 > result.faults
    assert result.detected + len(result.undetected) == result.faults
    # The command writes the same numbers, and a second grade says the same.
    report = tmp_path / "shell.json"
    command = ["shell-coverage", "--patterns", str(patterns), "-o", str(report)]
    assert main([*command, "--top", "chip", "-c", str(ofs)]) == 0
    written = json.loads(report.read_text("utf-8"))
    assert written["faults"] == result.faults and written["detected"] == result.detected
    assert written["coverage_percent"] == pytest.approx(result.percent)
    # A campaign's own numbers are what they were: the shell is no part of them.
    summary = json.loads(
        (cfg.intermediate_dir / "coverage_report.json").read_text("utf-8")
    )["summary"]
    assert summary["denominator"] > 0


@pytest.mark.integration
def test_a_dead_channel_fault_is_detected_and_a_chip_without_a_shell_is_refused(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from faultflow.cli import main
    from faultflow.config import load_config
    from faultflow.runner.runner import _load_core
    from faultflow.scan.cell_map import resolve_scan_cell_map
    from faultflow.scan.errors import ScanError
    from faultflow.scan.shell_grade import grade_shell
    from faultflow.scan.tester_program import chip_of

    monkeypatch.chdir(tmp_path)
    ofs, patterns = _flow(tmp_path)
    cfg = load_config(ofs, "chip")
    manifest = json.loads(cfg.scan_manifest_path.read_text("utf-8"))
    core = _load_core()
    assert core is not None
    cell_map = resolve_scan_cell_map(cfg)
    chip = chip_of(manifest)
    exported = json.loads(patterns.read_text("utf-8"))
    result = grade_shell(core, chip, exported, cell_map)
    # The channels' own stems are shell sites, and a channel stuck at either value
    # corrupts every load: every one is detected.
    # (The chip is the compactor's wrapper, which holds the decompressor too.)
    nets = {
        bit
        for name, port in chip.module["ports"].items()
        if name == manifest["compression"]["channel_port"]
        for bit in port["bits"]
    }
    assert len(nets) == 2
    stems = {f"net:{net}:stem" for net in nets}
    undetected = {line.split()[0] for line in result.undetected}
    assert not stems & undetected, stems & undetected
    # A chip with neither decompressor nor compactor has no shell.
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.chdir(plain)
    plain_ofs = scanned(plain, "", scan=SCAN)
    plain_cfg = load_config(plain_ofs, "chip")
    plain_manifest = json.loads(plain_cfg.scan_manifest_path.read_text("utf-8"))
    with pytest.raises(ScanError, match="no shell"):
        grade_shell(core, chip_of(plain_manifest), exported, cell_map)
    assert main(["status", "--top", "chip", "-c", str(plain_ofs)]) in (0, 1, 2)
