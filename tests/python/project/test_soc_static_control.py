"""A SoC whose static test inputs sit behind a TAP (``soc.test_access``): the glue's
mode pins become WRITE TDRs of a TAP FaultFlow puts into the composed SoC, a setup
program per test mode loads them, and the SoC is graded as with the inputs held as
pins -- bar the faults on the TDRs' own nets, which are JTAG's."""

from __future__ import annotations

import dataclasses
import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from faultflow.config import load_config
from faultflow.control_trace import port_bits
from faultflow.db import connect, latest_campaign_id
from faultflow.project.manifest import ProjectError, load_soc_project
from faultflow.project.soc_flow import build_soc, run_soc_project, soc_chip_coverage
from soc_v2_fixtures import write_soc_v2
from wrap_flow import manifest_validator

ACCESS = {
    "controls": ["t_intest", "t_extest"],
    "reset": {"port": "rst", "active": "high"},
    "jtag": {"tck_max_mhz": 10},
}


@pytest.fixture
def flow_tools() -> None:
    from faultflow.runner.runner import _load_core

    if shutil.which("yosys") is None or _load_core() is None:
        pytest.skip("needs Yosys on PATH and the C++ core")
    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")
    pytest.importorskip("warptap")


def _module(path: Path, top: str) -> dict[str, Any]:
    return json.loads(path.read_text("utf-8"))["modules"][top]


@pytest.mark.integration
def test_the_tap_goes_into_the_composed_soc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flow_tools: None
) -> None:
    """The controls leave the chip, the TAP's pins join it, the SoC's scan test
    holds TRST and TCK and the chip reset, and each mode has a program of its own
    that loads the mode's values."""
    from faultflow.service.flow import FlowService
    from faultflow.wrap.record import mode_holds, mode_setup

    monkeypatch.chdir(tmp_path)
    project = load_soc_project(write_soc_v2(tmp_path, wires=True, test_access=ACCESS))
    base = load_config(project.base_config, project.soc.top)
    build = build_soc(project, base, tmp_path / "out")
    module = _module(build.composed, project.soc.top)
    inputs = {name for name, _ in port_bits(module, "input")}
    outputs = {name for name, _ in port_bits(module, "output")}
    assert not {"t_intest", "t_extest"} & inputs
    assert {"tck", "tms", "tdi", "trst_n", "rst"} <= inputs
    assert "tdo" in outputs
    assert {("trst_n", 1), ("tck", 0), ("rst", 0)} <= set(build.cfg.scan.hold)
    manifest = json.loads(build.cfg.scan_manifest_path.read_text("utf-8"))
    manifest_validator().validate(manifest)
    for mode in ("functional", "intest", "extest"):
        assert not {"t_intest", "t_extest"} & set(mode_holds(manifest, mode))
    access = manifest["wrapper"]["access"]
    values = {port: c["values"] for port, c in access["controls"].items()}
    assert values == {
        "t_intest": {"functional": 0, "intest": 1, "extest": 0},
        "t_extest": {"functional": 0, "intest": 0, "extest": 1},
    }
    intest, extest = mode_setup(manifest, "intest"), mode_setup(manifest, "extest")
    assert intest and extest and intest != extest
    FlowService().check_scan(build.cfg)


@pytest.mark.integration
@pytest.mark.parametrize(
    ("access", "message", "wsp"),
    [
        ({**ACCESS, "controls": ["nope"]}, "nope isn't an input of the SoC", False),
        ({**ACCESS, "controls": ["en"]}, "en has no value in the SoC's tests", False),
        (
            {**ACCESS, "reset": {"port": "nope", "active": "high"}},
            "reset nope isn't an input",
            False,
        ),
        # Blocks a WSP controls go behind the TAP (test_soc_tap_wsp.py); without
        # them and without controls it has nothing to set.
        ({**ACCESS, "controls": []}, "names no control", False),
    ],
    ids=["unknown-control", "unheld-control", "unknown-reset", "no-control"],
)
def test_a_soc_that_cannot_take_the_tap_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flow_tools: None,
    access: dict[str, Any],
    message: str,
    wsp: bool,
) -> None:
    monkeypatch.chdir(tmp_path)
    path = write_soc_v2(tmp_path, wsp=wsp, wires=not wsp, test_access=access)
    project = load_soc_project(path)
    base = load_config(project.base_config, project.soc.top)
    with pytest.raises(ProjectError, match=message):
        build_soc(project, base, tmp_path / "out")


@pytest.mark.integration
def test_a_soc_project_refuses_scan_on_functional_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flow_tools: None
) -> None:
    monkeypatch.chdir(tmp_path)
    project = load_soc_project(write_soc_v2(tmp_path, wires=True))
    base = load_config(project.base_config, project.soc.top)
    shared = dataclasses.replace(base.scan, share_scan_enable="se")
    with pytest.raises(ProjectError, match="pin sharing"):
        build_soc(project, dataclasses.replace(base, scan=shared), tmp_path / "out")


def _faults(db: Path) -> dict[tuple[str, str], tuple[str, str]]:
    """Each fault's (status, exclusion) in the SoC's EXTEST; a collapsed fault's
    is ("collapsed", ...): its representative stands for it."""
    with connect(db) as conn:
        conn.row_factory = sqlite3.Row
        campaign = latest_campaign_id(conn, "scan_extest")
        rows = conn.execute(
            "SELECT fault_site_key, lower(fault_type) AS t, status, exclusion, "
            "collapsed_into FROM faults WHERE campaign_id = ?",
            (campaign,),
        ).fetchall()
    return {
        (r["fault_site_key"], r["t"]): (
            r["status"] if r["collapsed_into"] is None else "collapsed",
            r["exclusion"],
        )
        for r in rows
    }


def _run(root: Path, patterns: Path, **soc: Any) -> Any:
    from faultflow.service.flow import FlowService

    with pytest.MonkeyPatch.context() as patch:
        root.mkdir(parents=True, exist_ok=True)
        patch.chdir(root)
        project = load_soc_project(write_soc_v2(root, wires=True, **soc))
        service = FlowService()
        scopes = run_soc_project(
            project,
            load_config(project.base_config, project.soc.top),
            run_atpg=service.run_atpg,
            check_scan=service.check_scan,
            out=root / "out",
            soc_patterns=patterns,
        )
        return project, scopes


@pytest.mark.integration
def test_the_socs_logic_is_graded_as_with_pins(
    tmp_path: Path, flow_tools: None
) -> None:
    """EXTEST with the mode pins behind the TAP against EXTEST with them held as
    pins: every fault both have is graded alike -- the controls' branches into the
    boundary cells too -- bar the controls' own stems, which are JTAG's; the TAP's
    faults are JTAG's or proven redundant. The patterns, each after its program,
    replay on the SoC's cells and reproduce every credit."""
    from faultflow.wrap.record import mode_setup
    from faultflow.scan.setup import setup_to_list
    from scan_credit import credit_not_reproduced
    from scan_replay import replay_on_cells

    _, pins = _run(tmp_path / "pins", tmp_path / "pins.json", hold={"rst": 0})
    patterns = tmp_path / "tap.json"
    project, tap = _run(tmp_path / "tap", patterns, test_access=ACCESS)

    reference = _faults(pins.soc.db_path)
    graded = _faults(tap.soc.db_path)
    manifest = json.loads(tap.soc.scan_manifest_path.read_text("utf-8"))
    stems = {
        f"net:{bit}:stem"
        for control in manifest["wrapper"]["access"]["controls"].values()
        for bit in control["nets"]
    }
    assert set(reference) <= set(graded), sorted(set(reference) - set(graded))[:5]
    moved = {key for key in reference if graded[key] != reference[key]}
    assert moved, "the controls' own faults"
    assert all(graded[key][1] == "jtag" for key in moved), sorted(moved)[:5]
    assert {site for site, _ in moved} <= stems, sorted(moved)[:5]
    branches = [k for k in reference if ":branch:" in k[0] and "__wbr_" in k[0]]
    assert any(graded[k] == ("detected", "none") for k in branches)
    added = {key: graded[key] for key in set(graded) - set(reference)}
    left = sorted(
        (key, found)
        for key, found in added.items()
        if found[1] not in ("jtag", "clock", "reset")
        and found[0] not in ("redundant", "collapsed")
    )
    assert not left, "\n" + "\n".join(f"{k} {v}" for k, v in left)
    assert any(status == "detected" for status, _ in graded.values())

    program = setup_to_list(mode_setup(manifest, "extest"))
    exported = json.loads(patterns.read_text("utf-8"))
    assert exported and all(p["setup"] == program for p in exported)
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path / "tap")
        assert replay_on_cells(tap.soc, patterns, tmp_path / "replay") == []
        reproduced = credit_not_reproduced(
            tap.soc, patterns, campaign_type="scan_extest"
        )
        chip = soc_chip_coverage(project, tap)
    assert reproduced == []
    assert chip.guards["handoffs_owned"] and chip.guards["no_fault_counted_twice"]
