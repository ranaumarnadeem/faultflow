"""A resumed scan campaign's --export-patterns: the file holds every run's patterns,
so it reproduces the campaign's coverage, or the run is refused. It used to hold
only the last run's patterns, or, when that run accepted none, whatever file an
earlier run had left there."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from scan_credit import credit_not_reproduced

from faultflow.cli import main
from faultflow.config import load_config
from faultflow.runner.runner import _load_core

ROOT = Path(__file__).resolve().parents[3]


def _configure(ofs: Path, netlist: Path, *, random_only: bool) -> None:
    """s298's config. ``random_only`` (not part of the campaign's fingerprint) stops a
    run after its random patterns, leaving faults for a resumed run."""
    ofs.write_text(
        f"""
[design]
netlist = {netlist}
cell_lib = {ROOT / "cells/sky130/sky130_fd_sc_hd.json"}
liberty = {ROOT / "cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib"}

[fault_model]
collapsing = false

[simulation]
verify = false

[atpg]
random_vectors = 4
random_only = {"true" if random_only else "false"}
""".strip() + "\n",
        encoding="utf-8",
    )


@pytest.fixture
def s298(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """s298 scanned into two chains and scan-checked; the config's path."""
    if shutil.which("yosys") is None or _load_core() is None:
        pytest.skip("needs Yosys and the C++ core")
    monkeypatch.chdir(tmp_path)
    netlist = tmp_path / "s298.v"
    netlist.write_bytes((ROOT / "tests/benchmarks/iscas89/s298.v").read_bytes())
    ofs = tmp_path / "s298.ofs"
    _configure(ofs, netlist, random_only=True)
    top = ["--top", "s298_bench", "-c", str(ofs)]
    assert main(["init", *top]) == 0
    assert main(["scan", *top, "--scan-chains", "2", "--techmap"]) == 0
    assert main(["scan-check", *top]) == 0
    return ofs


def _patterns(path: Path) -> list[object]:
    patterns = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(patterns, list)
    return patterns


@pytest.mark.integration
def test_a_resumed_campaigns_export_holds_every_runs_patterns(
    s298: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    top = ["--top", "s298_bench", "-c", str(s298)]
    export = tmp_path / "patterns.json"
    sim = ["sim", "--scan", "--export-patterns", str(export), *top]
    cfg = load_config(s298, "s298_bench")

    # Random patterns only: faults left for the resumed run to detect.
    assert main(sim) == 0
    first = _patterns(export)
    assert first
    assert credit_not_reproduced(cfg, export) == []

    # Resumed: the earlier run's patterns kept, this run's after them.
    _configure(s298, tmp_path / "s298.v", random_only=False)
    assert main(sim) == 0
    both = _patterns(export)
    assert len(both) > len(first), "the first run left nothing: the test proves less"
    assert both[: len(first)] == first
    assert credit_not_reproduced(cfg, export) == []

    # The campaign complete, a run accepts nothing: the export still holds them all.
    assert main(sim) == 0
    assert _patterns(export) == both
    assert credit_not_reproduced(cfg, export) == []

    # To another file: the earlier runs' patterns carried over from the first one.
    other = tmp_path / "other.json"
    assert main(["sim", "--scan", "--export-patterns", str(other), *top]) == 0
    assert _patterns(other) == both


def _refused(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    capsys.readouterr()
    with pytest.raises(SystemExit) as refused:
        main(argv)
    assert refused.value.code == 2
    assert "re-run with --clean" in capsys.readouterr().err


@pytest.mark.integration
def test_a_changed_export_is_refused_not_extended(
    s298: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    top = ["--top", "s298_bench", "-c", str(s298)]
    export = tmp_path / "patterns.json"
    sim = ["sim", "--scan", "--export-patterns", str(export), *top]
    assert main(sim) == 0
    export.write_text("[]\n", encoding="utf-8")  # not what the run wrote
    _configure(s298, tmp_path / "s298.v", random_only=False)
    _refused(sim, capsys)


@pytest.mark.integration
def test_a_campaign_never_exported_is_refused_an_export(
    s298: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    top = ["--top", "s298_bench", "-c", str(s298)]
    assert main(["sim", "--scan", *top]) == 0
    export = tmp_path / "patterns.json"
    _refused(["sim", "--scan", "--export-patterns", str(export), *top], capsys)
    assert not export.exists()
