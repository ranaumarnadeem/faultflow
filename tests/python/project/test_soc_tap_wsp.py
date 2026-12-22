"""A SoC of blocks an IEEE 1500 WSP controls, behind the TAP of ``soc.test_access``.

The commercial way (IEEE 1687 over 1149.1): the blocks' WSP chain -- WSI through each
WSP to WSO, the other WSP inputs shared -- becomes a segment of the TAP's IJTAG network
behind a SIB (warptap.wsp_tap). The SoC's WSP pins leave the chip: the network drives
them, WRCK from TCK, and each mode's setup program writes each block's WIR through the
TAP (``iWrite u_a.WIR WP_EXTEST``). Scan data stays on the wrapper chains' own pins.

- The chip: the WSP pins are gone and the TAP's are there; the WSPs' instructions are
  PDL retargeted through the TAP, the mode's parallel instruction in every block.
- EXTEST grades as on the WSP pins: the same verdict for every fault both SoCs have,
  its patterns replay on the cells with the TAP program first, every credit reproduced.
- The TAP's program tests the WIRs and WBYs, and runs the blocks' IEEE 1500 test
  through the TAP (every WIR code, a serial one's boundary register on the path), which
  sees the decode; their faults are the TAP's to grade, and the chip number counts them
  once. The program replays on the chip's cells.
- WS_EXTEST (the boundary register on WSO) and ``ff.py wsp`` (no WSP pins) are refused.
"""

from __future__ import annotations

import dataclasses
import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from faultflow.config import load_config
from faultflow.project.manifest import load_soc_project
from faultflow.project.soc_flow import project_output, soc_scope
from soc_v2_fixtures import write_soc_v2
from warptap_helpers import skip_unless_warptap
from wrap_flow import manifest_validator

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("yosys") is None, reason="needs Yosys on PATH"),
]

WSP_PINS = (
    "wrck",
    "wrst",
    "selectwir",
    "shiftwr",
    "capturewr",
    "updatewr",
    "wsi",
    "wso",
)


def _access(*controls: str) -> dict[str, Any]:
    return {
        "controls": list(controls),
        "reset": {"port": "rst_a", "active": "high"},
        "jtag": {"tck_max_mhz": 10},
    }


def _tools() -> None:
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    skip_unless_warptap("warptap.wsp_tap")


class Soc:
    """``ff.py project`` run on the WSP SoC under `root`: its scope and output."""

    def __init__(self, root: Path, **soc: Any) -> None:
        from faultflow.cli import main

        self.root = root
        self.patterns = root / "soc_extest.json"
        with pytest.MonkeyPatch.context() as patch:
            patch.chdir(root)
            path = write_soc_v2(root, wsp=True, wir_reset=True, **soc)
            flags = ["--export-patterns", str(self.patterns)]
            assert main(["project", "-p", str(path), *flags]) == 0
            project = load_soc_project(path)
            self.out = project_output(project)
            scope = soc_scope(
                project, load_config(project.base_config, project.soc.top), self.out
            )
        self.cfg = dataclasses.replace(scope, test_mode="extest")

    @property
    def manifest(self) -> dict[str, Any]:
        return dict(json.loads(self.cfg.scan_manifest_path.read_text("utf-8")))

    @property
    def report(self) -> dict[str, Any]:
        return dict(json.loads((self.out / "soc_coverage.json").read_text("utf-8")))

    def faults(self) -> dict[tuple[str, str], sqlite3.Row]:
        """The EXTEST campaign's uncollapsed faults by (site, type), each with whether
        the TAP's program detects it."""
        with sqlite3.connect(self.cfg.db_path) as conn:
            conn.row_factory = sqlite3.Row
            graded = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'jtag_detections'"
            ).fetchone()
            jtag = (
                "EXISTS(SELECT 1 FROM jtag_detections j WHERE j.fault_id = f.id AND "
                "j.run_id = (SELECT MAX(id) FROM jtag_runs WHERE campaign_id = "
                "f.campaign_id))"
                if graded
                else "0"
            )
            rows = conn.execute(
                "SELECT f.fault_site_key AS site, lower(f.fault_type) AS type, "
                f"f.status AS status, f.exclusion AS exclusion, {jtag} AS jtag "
                "FROM faults f WHERE f.collapsed_into IS NULL "
                "AND f.campaign_id = (SELECT MAX(id) FROM campaigns WHERE "
                "campaign_type = 'scan_extest')"
            ).fetchall()
        return {(str(r["site"]), str(r["type"])): r for r in rows}


@pytest.fixture(scope="module")
def tap(tmp_path_factory: pytest.TempPathFactory) -> Soc:
    _tools()
    return Soc(tmp_path_factory.mktemp("tap"), test_access=_access())


@pytest.fixture(scope="module")
def pins(tmp_path_factory: pytest.TempPathFactory) -> Soc:
    _tools()
    return Soc(tmp_path_factory.mktemp("pins"))


def test_the_wsp_pins_leave_the_chip_for_the_tap(tap: Soc) -> None:
    from faultflow.scan.setup import setup_to_list
    from faultflow.wrap.record import mode_setup

    manifest = tap.manifest
    manifest_validator().validate(manifest)
    wrapper = manifest["wrapper"]
    assert wrapper["control"] == "wsp"
    data = json.loads(Path(manifest["generic_json"]).read_text("utf-8"))
    ports = data["modules"][manifest["top"]]["ports"]
    assert not set(WSP_PINS) & set(ports)
    assert {"tck", "tms", "tdi", "trst_n", "tdo"} <= set(ports)
    access = wrapper["access"]
    assert access["wsp"]["chain"] == ["u_a", "u_b"]
    assert access["wsp"]["instructions"] == {
        "functional": 0b000,
        "intest": 0b010,
        "extest": 0b011,
    }
    # The mode's program goes through the TAP: TCK, TMS, TDI and TRST, no WSP pin.
    extest = setup_to_list(mode_setup(manifest, "extest"))
    assert extest and extest != setup_to_list(mode_setup(manifest, "intest"))
    driven = {name for cycle in extest for name in cycle["inputs"]}
    assert not driven & set(WSP_PINS)


def test_extest_grades_as_on_the_wsp_pins(tap: Soc, pins: Soc) -> None:
    """Every fault both SoCs have gets the same EXTEST verdict; the TAP's own faults
    and the WSP pins' paths are each SoC's alone."""
    ours, theirs = tap.faults(), pins.faults()
    shared = set(ours) & set(theirs)
    assert len(shared) > 0.8 * len(theirs)
    differ = [
        key
        for key in sorted(shared)
        if theirs[key]["exclusion"] == "none"
        and (ours[key]["exclusion"], ours[key]["status"])
        != (theirs[key]["exclusion"], theirs[key]["status"])
    ]
    assert differ == []


def test_extest_patterns_replay_on_the_cells(tap: Soc, tmp_path: Path) -> None:
    from scan_credit import credit_not_reproduced
    from scan_replay import replay_on_cells

    exported = json.loads(tap.patterns.read_text("utf-8"))
    assert exported
    assert replay_on_cells(tap.cfg, tap.patterns, tmp_path / "replay") == []
    assert (
        credit_not_reproduced(tap.cfg, tap.patterns, campaign_type="scan_extest") == []
    )


def test_the_tap_tests_the_wsps_and_owns_their_faults(tap: Soc) -> None:
    from faultflow.jtag.program import load_program

    access = tap.manifest["wrapper"]["access"]
    program = load_program(Path(access["program"]))
    tests = [name for name, _, _ in program.tests]
    for instance in ("u_a", "u_b"):
        assert f"write_readback_{instance}_WIR" in tests, tests
    faults = tap.faults().values()
    assert not [f for f in faults if f["exclusion"] == "wsp"]
    # The blocks' WSP cells (u_a____wsp_*) are the TAP's, which its program sees at
    # TDO (the decode too: test_the_tap_runs_the_blocks_1500_test_and_sees_the_decode).
    # (Their clock, reset and scan-path sites keep those exclusions.)
    wsp = [f for f in faults if "____wsp_" in f["site"] and f["exclusion"] == "jtag"]
    assert len(wsp) > 100
    wso = [f for f in wsp if "____wsp_wso" in f["site"]]
    wir = [f for f in wsp if "____wsp_wir_" in f["site"]]
    assert wso and all(f["jtag"] for f in wso)
    assert sum(1 for f in wir if f["jtag"]) > 0.5 * len(wir)
    report = tap.report
    combined, chip, jtag = report["combined"], report["chip"], report["jtag"]
    assert combined["denominator"] == chip["denominator"] + jtag["owned"]
    assert combined["coverage_percent"] > 80.0


def test_ws_extest_and_ff_py_wsp_are_refused(tap: Soc, tmp_path: Path) -> None:
    from faultflow.project.soc_flow import run_soc_project
    from faultflow.project.manifest import ProjectError
    from faultflow.service.flow import FlowService
    from faultflow.wrap.wsp_grade import WspGradeError, run_wsp

    with pytest.raises(WspGradeError, match="behind its TAP"):
        run_wsp(tap.cfg)
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        path = write_soc_v2(
            tmp_path,
            wsp=True,
            wir_reset=True,
            base="[wrap]\nextest_instruction = WS_EXTEST\n",
            test_access=_access(),
        )
        project = load_soc_project(path)
        base = load_config(project.base_config, project.soc.top)
        service = FlowService()
        with pytest.raises(ProjectError, match="WS_EXTEST"):
            run_soc_project(
                project,
                base,
                run_atpg=service.run_atpg,
                check_scan=service.check_scan,
                out=tmp_path / "out",
            )


def test_a_wir_without_reset_is_refused(tmp_path: Path) -> None:
    """Behind the TAP the WIR is read through TDO: its shift stage needs WRSTN."""
    from faultflow.project.manifest import ProjectError
    from faultflow.project.soc_flow import build_soc

    _tools()
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        project = load_soc_project(
            write_soc_v2(tmp_path, wsp=True, test_access=_access())
        )
        base = load_config(project.base_config, project.soc.top)
        with pytest.raises(ProjectError, match="wir_reset = true"):
            build_soc(project, base, tmp_path / "out")


def _wsp_part(site: str) -> str:
    """What a block's WSP site belongs to: its WIR, WBY or WSO, or the decode (and the
    serial paths link_wsp adds) that steers the boundary cells."""
    cell = site.split("____wsp_", 1)[1]
    for part in ("wir", "wby", "wso"):
        if cell.startswith(part):
            return part
    return "decode"


def test_the_tap_runs_the_blocks_1500_test_and_sees_the_decode(tap: Soc) -> None:
    """The TAP's program also runs the blocks' IEEE 1500 integrity test through the TAP
    (warptap.wsp_tap_integrity): every WIR code, the serial ones too, which puts each
    block's boundary register on the path. It passed the golden gate on the chip, and it
    sees the decode that steers the boundary cells, which the network's tests alone
    can't."""
    from faultflow.jtag.program import load_program

    program = load_program(Path(tap.manifest["wrapper"]["access"]["program"]))
    tests = [name for name, _, _ in program.tests]
    for instance in ("u_a", "u_b"):
        for code in ("000", "001", "100"):
            assert f"wsp_faultflow_wsp_{instance}_code_{code}" in tests, tests
    wsp = [
        f
        for f in tap.faults().values()
        if "____wsp_" in f["site"] and f["exclusion"] == "jtag"
    ]
    split: dict[str, list[int]] = {}
    for f in wsp:
        counts = split.setdefault(_wsp_part(str(f["site"])), [0, 0])
        counts[0] += bool(f["jtag"])
        counts[1] += 1
    # Measured 2026-12-21: WIR 72/72, WSO 8/8, WBY 9/16, decode 62/98 (0 without the
    # 1500 test). What stays: a cell that holds where it should capture (its functional
    # input unknown to the program) and WBY's hold, which every read's capture hides.
    for part in ("wir", "wso"):
        assert split[part][0] == split[part][1], (part, split[part])
    assert split["wby"][0] >= 9, split["wby"]
    assert split["decode"][0] >= 0.6 * split["decode"][1], split["decode"]


def test_the_tap_program_replays_on_the_cells(tap: Soc) -> None:
    """The TAP's program, the 1500 test included, replayed on the chip's sky130 cells
    with iverilog (ff.py jtag --verify): every compared TDO bit as the program says."""
    from faultflow.jtag.command import run_jtag

    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tap.root)
        outcome = run_jtag(tap.cfg, verify=True, force=True)
    assert outcome.verified
