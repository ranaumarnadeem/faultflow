"""``ff.py jtag`` on a chip with a boundary-scan register: warptap's version 2
integrity program drives the chip's input pins and checks its output pins as well as
TDO, the golden gate and the gate-level replay agree with it, and the register's faults
are graded."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from boundary_chip import MODE_MUX, Sites, fault_rows, flow, shared_flow

pytestmark = pytest.mark.integration


@pytest.fixture(
    scope="module",
    params=["boundary.yml", "boundary_controls.yml"],
    ids=["bsr", "both"],
)
def flowed(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> tuple[Path, Any, str]:
    out, cfg = shared_flow(tmp_path_factory, request.param)
    return out, cfg, request.param


def _report(cfg: Any, out: Path) -> dict[str, Any]:
    path = cfg.coverage_json_path
    path = path if path.is_absolute() else out / path
    return dict(json.loads(path.read_text(encoding="utf-8")))


def _detections(cfg: Any, out: Path) -> set[tuple[str, str]]:
    db = cfg.db_path if cfg.db_path.is_absolute() else out / cfg.db_path
    with sqlite3.connect(db) as conn:
        (run,) = conn.execute("SELECT MAX(id) FROM jtag_runs").fetchone()
        return {
            (str(k), str(t).lower())
            for k, t in conn.execute(
                "SELECT f.fault_site_key, f.fault_type FROM jtag_detections d "
                "JOIN faults f ON f.id = d.fault_id WHERE d.run_id = ?",
                (run,),
            )
        }


def test_the_program_is_version_2_and_the_bsdl_lists_the_register(
    flowed: tuple[Path, Any, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from faultflow.cli import main

    out, cfg, insertion = flowed
    monkeypatch.chdir(out)
    export = out / "program.json"
    ofs = out / "access_top_mbist.ofs"
    assert (
        main(
            [
                "jtag",
                "--force",
                "--export",
                str(export),
                "--top",
                "access_top",
                "-c",
                str(ofs),
            ]
        )
        == 0
    )
    program = json.loads(export.read_text(encoding="utf-8"))
    assert program["version"] == 2 and program["tap"]["has_boundary"] is True
    outputs = [p for p in program["pins"] if p["direction"] == "output"]
    assert {p["port"] for p in outputs} == {"y", "z", "q"}
    assert any(t["name"] == "boundary_extest" for t in program["tests"])
    network = any(t["name"].startswith("write_readback") for t in program["tests"])
    assert network == (insertion == "boundary_controls.yml")

    bsdl = (out / "access_top_mbist.bsd").read_text(encoding="utf-8")
    length = int(
        bsdl.split("BOUNDARY_LENGTH of access_top : entity is ")[1].split(";")[0]
    )
    inputs = 1 + 1 + 4 if network else 1 + 2 + 1 + 1 + 4  # a, b, d (+ test_mode, sel)
    assert length == 2 + inputs + 6  # clk and rst_n too
    assert bsdl.count("(BC_2,") == 6 and bsdl.count(", output2, X)") == 6
    assert ("IJTAG_ACCESS (1100)" in bsdl) == network


def test_jtag_grades_the_register(flowed: tuple[Path, Any, str]) -> None:
    out, cfg, _ = flowed
    report = _report(cfg, out)
    summary, graded = report["summary"], report["graded_by"]
    assert (
        graded["jtag"]["graded"]
        and graded["jtag"]["faults"] == summary["excluded_jtag"]
    )
    sites = Sites(cfg)
    detected = _detections(cfg, out)
    register = [
        r
        for r in fault_rows(cfg, out)
        if (sites.owner(r[0]) or "").startswith("warptap_bsr_")
        and not MODE_MUX.match(sites.owner(r[0]) or "")
        and r[3] == "jtag"
    ]
    caught = [r for r in register if (r[0], r[1]) in detected]
    # Most of the register's own faults: what the program can't see is the shift stage
    # under other instructions and capture strobes the gating never fires.
    assert len(register) > 50 and len(caught) > 0.8 * len(register), (
        len(caught),
        len(register),
    )
    assert report["combined"]["detected"] > summary["detected"]


def test_the_pins_are_graded_against_the_pins(flowed: tuple[Path, Any, str]) -> None:
    """A stuck-at on a mode mux's mode input only shows at the pins and through the
    register's capture of them: JTAG detects it."""
    out, cfg, _ = flowed
    sites = Sites(cfg)
    detected = _detections(cfg, out)
    on_mux = [
        r
        for r in fault_rows(cfg, out)
        if MODE_MUX.match(sites.owner(r[0]) or "") and r[3] == "jtag"
    ]
    assert on_mux and any((r[0], r[1]) in detected for r in on_mux)


def test_the_gate_level_replay_agrees(
    flowed: tuple[Path, Any, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from faultflow.cli import main

    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")
    out, cfg, _ = flowed
    monkeypatch.chdir(out)
    ofs = out / "access_top_mbist.ofs"
    for step in (["scan-techmap"], ["jtag", "--force", "--verify"]):
        assert main([*step, "--top", "access_top", "-c", str(ofs)]) == 0, step


def test_the_bit_parallel_grade_is_the_scalar_one(
    flowed: tuple[Path, Any, str],
) -> None:
    """Every 79th fault (the scalar simulator is slow) graded both ways, pins and
    all."""
    from faultflow.jtag.command import _build_setup, _program, _test_access
    from faultflow.jtag.grade import FaultRow, grade_faults
    from faultflow.runner.runner import _load_core
    from faultflow.scan.cell_map import resolve_scan_cell_map

    out, cfg, _ = flowed
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    netlist = Path(manifest["generic_json"])
    access = _test_access(cfg)
    program = _program(cfg, None, access)
    core = _load_core()
    setup = _build_setup(core, cfg, netlist, access, program)
    db = cfg.db_path if cfg.db_path.is_absolute() else out / cfg.db_path
    with sqlite3.connect(db) as conn:
        faults = [
            FaultRow(int(i), str(k), str(t).lower(), int(n))
            for i, k, t, n in conn.execute(
                "SELECT id, fault_site_key, fault_type, compiled_net_index "
                "FROM faults WHERE exclusion IN ('none', 'jtag') "
                "AND collapsed_into IS NULL AND campaign_id = "
                "(SELECT MAX(id) FROM campaigns WHERE campaign_type = 'scan') "
                "ORDER BY id"
            )
        ][::79]
    args = (core, netlist, resolve_scan_cell_map(cfg), program, setup, faults)
    kwargs = dict(
        unsupported=cfg.simulation.unsupported_cells,
        blackbox=list(cfg.blackbox_instances),
    )
    fast = grade_faults(*args, sim_threads=2, **kwargs)
    slow = grade_faults(*args, reference=True, sim_threads=4, **kwargs)
    assert fast.detected == slow.detected and fast.detected


def test_an_output_from_an_unreset_flop_is_refused(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The register captures the chip's outputs: one from a flop nothing resets is
    unknown during the program, which the two-valued grade can't hold."""
    from faultflow.jtag.command import run_jtag
    from faultflow.jtag.xcheck import JtagSetupError

    steps = (["init"], ["scan"], ["scan-check"], ["sim", "--scan"])
    out, cfg = flow(tmp_path_factory, "boundary_unreset.yml", steps)
    monkeypatch.chdir(out)
    with pytest.raises(JtagSetupError, match="an unknown value can reach"):
        run_jtag(cfg)


def test_a_register_broken_on_the_chip_fails_the_golden_gate(
    flowed: tuple[Path, Any, str], tmp_path: Path
) -> None:
    """The pins are part of the gate: swap what two mode muxes pass to their pins and
    the fault-free netlist no longer matches the program."""
    from faultflow.jtag.command import _build_setup, _test_access, _program
    from faultflow.jtag.grade import JtagGradeError, golden_gate
    from faultflow.runner.runner import _load_core
    from faultflow.scan.cell_map import resolve_scan_cell_map

    out, cfg, _ = flowed
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    netlist = Path(manifest["generic_json"])
    data = json.loads(netlist.read_text(encoding="utf-8"))
    module = data["modules"]["access_top"]
    q = module["ports"]["q"]["bits"]
    q[0], q[1] = q[1], q[0]
    broken = tmp_path / "broken.json"
    broken.write_text(json.dumps(data), encoding="utf-8")
    access = _test_access(cfg)
    program = _program(cfg, None, access)
    core = _load_core()
    setup = _build_setup(core, cfg, netlist, access, program)
    cell_map = resolve_scan_cell_map(cfg)
    kwargs = dict(
        unsupported=cfg.simulation.unsupported_cells,
        blackbox=list(cfg.blackbox_instances),
    )
    golden_gate(core, netlist, cell_map, program, setup, **kwargs)
    with pytest.raises(JtagGradeError, match="pin q"):
        golden_gate(core, broken, cell_map, program, setup, **kwargs)
