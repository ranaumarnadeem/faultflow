"""``ff.py project`` grades the TAP it puts into a SoC (``soc.test_access``).

Scan leaves the TAP's faults to JTAG (``excluded_jtag``). After the SoC's EXTEST the
project plays warptap's integrity program for that TAP through the composed SoC, as
``ff.py jtag`` does for a flat chip, credits the EXTEST campaign's faults, and the chip
report gains a ``jtag`` block and a ``combined`` number: every fault of the chip once,
scan's and the TAP's.

- The program is the build's own, for the very network it inserted: every control's
  register is written, read back and its write gate tested.
- The SoC's gates show what the simulator says the program shows.
- The combined number recounts from the campaigns, and a fault another scope grades
  isn't added again."""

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

MODE_PINS = ("t_intest", "t_extest")
COMPRESSION = (
    "[compression]\nenabled = true\nchannels = 2\nclock = clk\nbypass = true\n"
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("yosys") is None, reason="needs Yosys on PATH"),
]


def _access(*controls: str) -> dict[str, Any]:
    return {
        "controls": list(controls),
        "reset": {"port": "rst_a", "active": "high"},
        "jtag": {"tck_max_mhz": 10},
    }


class Soc:
    """The project built under `root` and run with `flags`: its scope, its output
    and its chip report."""

    def __init__(self, root: Path, flags: list[str], base: str = "", **soc: Any):
        from faultflow.cli import main

        self.root = root
        with pytest.MonkeyPatch.context() as patch:
            patch.chdir(root)
            path = write_soc_v2(root, base=base, compressed=True, **soc)
            assert main(["project", "-p", str(path), *flags]) == 0
            project = load_soc_project(path)
            self.out = project_output(project)
            scope = soc_scope(
                project, load_config(project.base_config, project.soc.top), self.out
            )
        self.cfg = dataclasses.replace(
            scope, test_mode="extest", scan_bypass="--bypass" in flags
        )
        self.campaign = "scan_bypass" if "--bypass" in flags else "scan_extest"

    @property
    def report(self) -> dict[str, Any]:
        path = self.out / "soc_coverage.json"
        return dict(json.loads(path.read_text(encoding="utf-8")))

    @property
    def manifest(self) -> dict[str, Any]:
        return dict(json.loads(self.cfg.scan_manifest_path.read_text("utf-8")))

    def faults(self) -> list[sqlite3.Row]:
        """The campaign's uncollapsed faults, each with whether JTAG detects it."""
        with sqlite3.connect(self.cfg.db_path) as conn:
            conn.row_factory = sqlite3.Row
            return conn.execute(
                "SELECT f.fault_site_key AS site, lower(f.fault_type) AS type, "
                "f.status AS status, f.exclusion AS exclusion, "
                "EXISTS(SELECT 1 FROM jtag_detections j WHERE j.fault_id = f.id AND "
                "j.run_id = (SELECT MAX(id) FROM jtag_runs WHERE campaign_id = "
                "f.campaign_id)) AS jtag FROM faults f WHERE f.collapsed_into IS NULL "
                "AND f.campaign_id = (SELECT MAX(id) FROM campaigns WHERE "
                "campaign_type = ?)",
                (self.campaign,),
            ).fetchall()


def _tools() -> None:
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    skip_unless_warptap("warptap.tap_integrity")


@pytest.fixture(scope="module")
def network(tmp_path_factory: pytest.TempPathFactory) -> Soc:
    """The blocks' channels on shared pins, the mode pins and the select behind the
    TAP."""
    _tools()
    access = _access(*MODE_PINS, "dft_sel")
    root = tmp_path_factory.mktemp("network")
    return Soc(root, [], compact=True, dft=(2, 2), test_access=access)


@pytest.fixture(scope="module")
def bypassed(tmp_path_factory: pytest.TempPathFactory) -> Soc:
    """The SoC's own compression, its bypass behind the TAP and its EXTEST through
    it."""
    _tools()
    access = _access(*MODE_PINS, "comp_bypass")
    root = tmp_path_factory.mktemp("bypassed")
    return Soc(root, ["--bypass"], COMPRESSION, test_access=access)


@pytest.mark.parametrize("which", ["network", "bypassed"])
def test_the_program_is_the_builds_own(
    request: pytest.FixtureRequest, which: str
) -> None:
    from faultflow.jtag.program import load_program

    soc: Soc = request.getfixturevalue(which)
    manifest = soc.manifest
    manifest_validator().validate(manifest)
    access = manifest["wrapper"]["access"]
    program = load_program(Path(access["program"]))
    tests = [name for name, _, _ in program.tests]
    for control in access["controls"]:
        assert f"write_gate_{control}" in tests, tests
    # The SoC's own coverage report says what the program found.
    report = json.loads(soc.cfg.coverage_json_path.read_text(encoding="utf-8"))
    assert report["jtag"]["program_digest"] == program.digest()
    assert report["jtag"]["detected"] > 0


@pytest.mark.parametrize("which", ["network", "bypassed"])
def test_the_tap_is_graded_into_the_chip_number(
    request: pytest.FixtureRequest, which: str
) -> None:
    """Every fault of a control's register is detected but one, as is what a flat
    chip's TAP shows (some of the controller's own logic has no test), and the report's
    numbers are the campaigns' own recounted. The one: the chip's reset stuck inactive
    where it joins the register's own, since no test resets a written register."""
    soc: Soc = request.getfixturevalue(which)
    faults = soc.faults()
    controls = soc.manifest["wrapper"]["access"]["controls"]
    stems = {f"net:{net}:stem" for c in controls.values() for net in c["nets"]}
    of_stems = [f for f in faults if f["site"] in stems]
    assert len(of_stems) == 2 * len(stems)
    assert all(f["exclusion"] == "jtag" and f["jtag"] for f in of_stems)
    tap = [f for f in faults if f["exclusion"] == "jtag"]
    detected = [f for f in tap if f["jtag"]]
    registers = [f for f in tap if "_inst_" in f["site"]]
    assert len(registers) > 10 * len(controls)
    missed = [f for f in registers if not f["jtag"]]
    assert [f["type"] for f in missed] == ["sa1"] * len(controls), [*map(dict, missed)]
    resets = {f["site"].split(":")[1] for f in missed}
    assert len(resets) == 1  # one net, the chip's reset, at each register
    assert len(detected) > 0.88 * len(tap), (len(detected), len(tap))

    report = soc.report
    jtag, chip, combined = report["jtag"], report["chip"], report["combined"]
    assert (jtag["owned"], jtag["owned_detected"]) == (len(tap), len(detected))
    also = [
        f
        for f in faults
        if f["exclusion"] == "none" and f["jtag"] and f["status"] == "undetected"
    ]
    assert jtag["also_detected"] == len(also)
    assert combined["denominator"] == chip["denominator"] + len(tap)
    assert combined["detected"] == chip["detected"] + len(detected) + len(also)
    assert combined["coverage_percent"] == pytest.approx(
        100.0 * combined["detected"] / combined["denominator"]
    )
    text = (soc.out / "soc_coverage.rpt").read_text(encoding="utf-8")
    assert "with the TAP" in text


@pytest.mark.parametrize("which", ["network", "bypassed"])
def test_the_gates_agree(
    request: pytest.FixtureRequest, which: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from faultflow.jtag.command import run_jtag

    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")
    soc: Soc = request.getfixturevalue(which)
    monkeypatch.chdir(soc.root)
    # The project's own run graded it already.
    outcome = run_jtag(soc.cfg, verify=True)
    assert outcome.verified and outcome.up_to_date and outcome.detected > 0


def test_a_transition_project_leaves_the_tap_ungraded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The program tests stuck-ats: a transition campaign's chip number is scan's."""
    from faultflow.cli import main

    _tools()
    monkeypatch.chdir(tmp_path)
    base = "[fault_model]\nmodel = transition\nlaunch = los\ncollapsing = false\n"
    path = write_soc_v2(
        tmp_path, base=base, compressed=True, test_access=_access(*MODE_PINS)
    )
    capsys.readouterr()
    assert main(["project", "-p", str(path)]) == 0
    assert "tap=not_graded" in capsys.readouterr().out
    out = project_output(load_soc_project(path))
    report = json.loads((out / "soc_coverage.json").read_text(encoding="utf-8"))
    assert "jtag" not in report and "combined" not in report
