"""Falling-edge flops in scan (multi-clock stage 3): test-mode clock inversion.

A flop that captures on its clock's falling edge -- a negedge cell, or a
rising-edge cell behind an inverted clock -- is scanned by the library's
rising-edge scan cell, its clock pin read through an XOR with a test-mode input
([scan] test_mode_port, added when needed): `pin XNOR test_mode` for a negedge
cell, `pin XOR test_mode` behind an inversion. With test mode at 0 the flop
still captures on the falling edge (scan-check's normal-mode check compares
it); every scan test holds it at 1, where the flop captures on the rising edge
like every other scan flop -- chains mix freely and the one-frame ATPG view stays
exact. A design without such flops is unchanged."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from clock_designs import TOP, inverted_mix, negedge_mix, ring, run_steps
from clock_designs import write_design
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


def _scanned(
    tmp_path: Path, design: dict[str, Any], scan: str = ""
) -> tuple[Any, dict[str, Any], dict[str, Any]]:
    ofs = write_design(tmp_path, design, f"[scan]\nchains = 1\n{scan}")
    assert run_steps(ofs, ["init"], ["scan"], ["scan-check"]) == [0, 0, 0]
    cfg = load_config(ofs, TOP)
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    generic = json.loads(Path(manifest["generic_json"]).read_text(encoding="utf-8"))
    return cfg, manifest, generic["modules"][TOP]


@pytest.mark.integration
@pytest.mark.parametrize("design", [negedge_mix, inverted_mix])
def test_a_falling_edge_flop_is_scanned_on_test_mode(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch, design: Any
) -> None:
    """Scanned with the rest, scan-check passes -- the scanned design captures
    as the original did with test mode at 0 -- and the test-mode input is
    held at 1 in the scan test."""
    monkeypatch.chdir(tmp_path)
    _, manifest, module = _scanned(tmp_path, design())
    assert manifest["ineligible_ffs"] == []
    assert {row["instance"] for row in manifest["cells"]} == {"r0", "n1", "r2"}
    assert manifest["test_mode_port"] == "scan_test_mode"
    assert module["ports"]["scan_test_mode"]["direction"] == "input"
    assert manifest["clock_ports"] == ["clk"]


@pytest.mark.integration
def test_a_design_with_rising_edge_flops_alone_is_unchanged(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _, manifest, module = _scanned(tmp_path, ring())
    assert "test_mode_port" not in manifest
    assert "scan_test_mode" not in module["ports"]


@pytest.mark.integration
def test_the_test_mode_port_may_be_an_input_the_design_has(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    design = negedge_mix()
    module = design["modules"][TOP]
    module["ports"]["tm"] = {"direction": "input", "bits": [40]}
    _, manifest, scanned = _scanned(tmp_path, design, "test_mode_port = tm\n")
    assert manifest["test_mode_port"] == "tm"
    assert scanned["ports"]["tm"]["bits"] == [40]


@pytest.mark.integration
@pytest.mark.parametrize(
    "design,model", [(negedge_mix, "stuck_at"), (negedge_mix, "loc"),
                     (negedge_mix, "los"), (inverted_mix, "stuck_at")],
)  # fmt: skip
def test_falling_edge_flops_patterns_hold_on_the_cells(
    tmp_path: Path,
    flow_tools: None,
    monkeypatch: pytest.MonkeyPatch,
    design: Any,
    model: str,
) -> None:
    """Every credit is reproduced by the full protocol (test mode held at 1, the
    converted flops capturing on the rising edge), and every pattern replays on
    the sky130 cells, the XOR in their clock path included."""
    from scan_credit import credit_not_reproduced
    from scan_replay import replay_on_cells

    monkeypatch.chdir(tmp_path)
    fault_model = "stuck_at" if model == "stuck_at" else "transition"
    launch = "los" if model == "los" else "loc"
    ofs = write_design(
        tmp_path,
        design(),
        f"[fault_model]\nmodel = {fault_model}\nlaunch = {launch}\n"
        "collapsing = false\n\n[scan]\nchains = 1\n",
    )
    patterns = tmp_path / "patterns.json"
    steps = (
        ["init"],
        ["scan"],
        ["scan-check"],
        ["sim", "--scan", "--export-patterns", str(patterns)],
    )
    assert run_steps(ofs, *steps) == [0] * len(steps)
    cfg = load_config(ofs, TOP)
    exported = json.loads(patterns.read_text(encoding="utf-8"))
    assert exported
    assert all(p["capture_pi_values"]["scan_test_mode"] is True for p in exported)
    if model != "los":
        assert credit_not_reproduced(cfg, patterns, loc=model == "loc") == []
    assert replay_on_cells(cfg, patterns, tmp_path / "replay") == []


@pytest.mark.integration
def test_the_test_mode_logic_is_never_credited_by_scan(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The test-mode input and its inverter steer the converted flops' clocks:
    stuck the other way, a flop is back on its falling edge, and the load the
    protocol takes as fault-free would shift wrong too -- the shift isn't the same
    for these faults, so no grade of the scan test can credit them. Every one
    stays hold_unresolved, as a held clock-mux select does."""
    import sqlite3

    monkeypatch.chdir(tmp_path)
    ofs = write_design(
        tmp_path,
        negedge_mix(),
        "[fault_model]\ncollapsing = false\n\n[scan]\nchains = 1\n",
    )
    steps = (["init"], ["scan"], ["scan-check"], ["sim", "--scan"])
    assert run_steps(ofs, *steps) == [0] * len(steps)
    cfg = load_config(ofs, TOP)
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    module = json.loads(Path(manifest["generic_json"]).read_text(encoding="utf-8"))[
        "modules"
    ][TOP]
    (tm,) = module["ports"]["scan_test_mode"]["bits"]
    (inverted,) = module["cells"]["$tmclk_n_primary"]["connections"]["Y"]
    conn = sqlite3.connect(cfg.db_path)
    rows = conn.execute(
        "SELECT fault_site_key, fault_type, status, hold_unresolved FROM faults "
        "WHERE campaign_id = (SELECT MAX(id) FROM campaigns) "
        "AND fault_site_key IN (?, ?)",
        (f"net:{tm}:stem", f"net:{inverted}:stem"),
    ).fetchall()
    conn.close()
    assert len(rows) == 4
    assert {(str(s), int(h)) for _, _, s, h in rows} == {("undetected", 1)}
