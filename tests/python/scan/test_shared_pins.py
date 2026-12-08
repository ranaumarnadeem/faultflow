"""Scan chains on functional pins ([scan] share_scan_in, share_scan_out,
share_scan_enable; tests/fixtures/share_chip).

- Stitching adds no scan port: the chains load through two pins the chip's logic
  reads, unload through two of its outputs (through a mux the scan enable steers), and
  the scan enable is a pin gated with the test mode.
- scan-check passes, the normal-mode check among it: with the test mode off the chip
  is the chip it was.
- Every credit the full protocol reproduces, every pattern replays on the cells.
- The shared pins' logic is tested: only the pins' own nets and the wires into the
  scan path are left to the chain test."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from faultflow.config import load_config
from mbist_chip import LIBERTY, ROOT
from scan_credit import credit_not_reproduced
from scan_replay import replay_on_cells

CELL_MAP = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
CHIP = ROOT / "tests/fixtures/share_chip"
TOP = "share_top"
SHARED_IN = ["ctl[0]", "ctl[1]"]
SHARED_OUT = ["q[0]", "q[1]"]
ENABLE = "ctl[2]"
SHARING = (
    "share_scan_in = ctl[0], ctl[1]\n"
    "share_scan_out = q[0], q[1]\n"
    f"share_scan_enable = {ENABLE}\n"
)
STEPS = (
    ["init"],
    ["scan"],
    ["scan-check"],
    ["sim", "--scan", "--export-patterns", "patterns.json"],
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("yosys") is None, reason="needs Yosys on PATH"),
]


def _main(directory: Path, ofs: Path, step: list[str]) -> int:
    from faultflow.cli import main

    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(directory)
        try:
            return main([*step, "--top", TOP, "-c", str(ofs)])
        except SystemExit as exit_:  # an error argparse reports
            return int(exit_.code or 0)


def _plain(tmp: Path, extra: str = "", sharing: str = SHARING) -> Path:
    shutil.copy(CHIP / "rtl/share_top.v", tmp / "share_top.v")
    ofs = tmp / "share.ofs"
    ofs.write_text(
        f"[design]\nnetlist = {tmp / 'share_top.v'}\ncell_lib = {CELL_MAP}\n"
        f"liberty = {LIBERTY}\n\n[scan]\nchains = 2\nhold = rst_n:1\n"
        f"{sharing}{extra}",
        encoding="utf-8",
    )
    return ofs


@pytest.fixture(scope="module")
def flowed(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Any]:
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    tmp = tmp_path_factory.mktemp("shared_pins")
    ofs = _plain(tmp)
    for step in STEPS:
        assert _main(tmp, ofs, list(step)) == 0, step
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp)
        return tmp, load_config(ofs, TOP)


def _manifest(cfg: Any, out: Path) -> dict[str, Any]:
    path = cfg.scan_manifest_path
    path = path if path.is_absolute() else out / path
    return dict(json.loads(path.read_text(encoding="utf-8")))


def _module(cfg: Any, out: Path) -> dict[str, Any]:
    path = Path(_manifest(cfg, out)["generic_json"])
    path = path if path.is_absolute() else out / path
    return dict(json.loads(path.read_text(encoding="utf-8"))["modules"][TOP])


def _net(module: dict[str, Any], pin: str) -> int:
    name, index = pin.rstrip("]").split("[")
    return int(module["ports"][name]["bits"][int(index)])


def _rows(cfg: Any, out: Path) -> list[tuple[str, str, str, str]]:
    db = cfg.db_path if cfg.db_path.is_absolute() else out / cfg.db_path
    with sqlite3.connect(db) as conn:
        (campaign,) = conn.execute(
            "SELECT MAX(id) FROM campaigns WHERE campaign_type = 'scan'"
        ).fetchone()
        return [
            (str(k), str(t).lower(), str(s).lower(), str(e))
            for k, t, s, e in conn.execute(
                "SELECT fault_site_key, fault_type, status, exclusion FROM faults "
                "WHERE campaign_id = ? AND collapsed_into IS NULL",
                (campaign,),
            )
        ]


def test_no_scan_port_is_added(flowed: tuple[Path, Any]) -> None:
    out, cfg = flowed
    manifest = _manifest(cfg, out)
    assert manifest["scan_inputs"] == SHARED_IN
    assert manifest["scan_outputs"] == SHARED_OUT
    assert manifest["scan_enable"] == ENABLE
    ports = set(_module(cfg, out)["ports"])
    assert ports == {
        "clk",
        "rst_n",
        "test_mode",
        "ctl",
        "d",
        "q",
        "p",
        "scan_test_mode",
    }


def test_the_structure_checks_without_held_values_too(
    flowed: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """rule_check's scan rules trace nothing through held values."""
    from faultflow.scan.checks import check_scan_structure

    out, cfg = flowed
    monkeypatch.chdir(out)
    result = check_scan_structure(_manifest(cfg, out))
    assert result.errors == []


def test_every_credit_reproduces_in_the_full_protocol(
    flowed: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    out, cfg = flowed
    monkeypatch.chdir(out)
    assert credit_not_reproduced(cfg, out / "patterns.json") == []


def test_its_patterns_replay_on_the_cells(
    flowed: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")
    out, cfg = flowed
    monkeypatch.chdir(out)
    assert replay_on_cells(cfg, out / "patterns.json", out / "replay") == []


@pytest.mark.parametrize(
    ("pin", "excluded"),
    [("ctl[0]", "scan_chain"), ("ctl[1]", "scan_chain"), (ENABLE, "scan_internal")],
)
def test_the_logic_on_a_shared_input_is_tested(
    flowed: tuple[Path, Any], pin: str, excluded: str
) -> None:
    """The pin's own net is the chain test's, as a scan port's is; the wires from it
    into the logic are graded, and some are detected."""
    out, cfg = flowed
    net = _net(_module(cfg, out), pin)
    rows = _rows(cfg, out)
    stem = [r for r in rows if r[0] == f"net:{net}:stem"]
    assert stem and {r[3] for r in stem} == {excluded}, stem
    branches = [r for r in rows if r[0].startswith(f"net:{net}:branch:")]
    graded = [r for r in branches if r[3] == "none"]
    assert graded and any(r[2] == "detected" for r in graded), branches


def _transition(launch: str) -> str:
    return (
        f"\n[fault_model]\nmodel = transition\nlaunch = {launch}\ncollapsing = false\n"
    )


OUTPUTS = "share_scan_out = q[0], q[1]\n"


@pytest.mark.parametrize(
    ("launch", "sharing"),
    [
        ("", OUTPUTS),
        ("", "share_scan_in = ctl[0], ctl[1]\n"),
        ("loc", SHARING),
        ("los", OUTPUTS),
    ],
    ids=["outputs-only", "inputs-only", "loc", "los-shared-outputs"],
)
def test_every_other_mix_holds_up(
    tmp_path: Path, launch: str, sharing: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the scan outputs or only the inputs shared, and transition faults
    (launch on capture with every scan pin shared, on shift with the outputs): every
    credit reproduces, every pattern replays."""
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    model = _transition(launch) if launch else ""
    ofs = _plain(tmp_path, model, sharing=sharing)
    for step in STEPS:
        assert _main(tmp_path, ofs, list(step)) == 0, step
    monkeypatch.chdir(tmp_path)
    cfg = load_config(ofs, TOP)
    patterns = tmp_path / "patterns.json"
    assert json.loads(patterns.read_text(encoding="utf-8"))
    assert credit_not_reproduced(cfg, patterns, loc=launch == "loc") == []
    if shutil.which("iverilog") is not None and shutil.which("vvp") is not None:
        assert replay_on_cells(cfg, patterns, tmp_path / "replay") == []


@pytest.mark.parametrize(
    "sharing",
    ["share_scan_in = ctl[0], ctl[1]\n", "share_scan_enable = ctl[2]\n"],
    ids=["inputs", "enable"],
)
def test_launch_on_shift_is_refused_with_a_shared_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], sharing: str
) -> None:
    """The launch shift drives such a pin otherwise than the capture does, which the
    two-frame view doesn't model: a credit would not be real."""
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    ofs = _plain(tmp_path, _transition("los"), sharing=sharing)
    for step in STEPS[:-1]:
        assert _main(tmp_path, ofs, list(step)) == 0, step
    assert _main(tmp_path, ofs, ["sim", "--scan"]) != 0
    assert "launch = los doesn't combine" in capsys.readouterr().err


def test_more_chains_than_shared_pins_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ofs = _plain(
        tmp_path,
        sharing="share_scan_in = ctl[0]\nshare_scan_out = q[0], q[1]\n",
    )
    assert _main(tmp_path, ofs, ["init"]) == 0
    assert _main(tmp_path, ofs, ["scan"]) != 0
    assert "share_scan_in" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("sharing", "message"),
    [
        ("share_scan_in = q[0], q[1]\n", "input"),
        ("share_scan_out = ctl[0], ctl[1]\n", "output"),
        ("share_scan_enable = clk\n", "clock"),
        ("share_scan_in = ctl[0], ctl[0]\n", "twice"),
        ("share_scan_in = ctl[0], nope\n", "nope"),
    ],
)
def test_a_pin_that_cant_be_shared_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], sharing: str, message: str
) -> None:
    ofs = _plain(tmp_path, sharing=sharing)
    assert _main(tmp_path, ofs, ["init"]) == 0
    assert _main(tmp_path, ofs, ["scan"]) != 0
    assert message in capsys.readouterr().err


# --- with a boundary register, the test mode a TDR ---------------------------------


@pytest.fixture(scope="module")
def inserted(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Any]:
    from boundary_chip import skip_unless_tools
    from faultflow.mbist.insert import insert_command

    skip_unless_tools()
    tmp = tmp_path_factory.mktemp("shared_boundary")
    shutil.copytree(CHIP, tmp / "chip")
    base = tmp / "chip.ofs"
    base.write_text(
        f"[design]\ncell_lib = {CELL_MAP}\nliberty = {LIBERTY}\n\n"
        f"[scan]\nchains = 2\n{SHARING}test_mode_port = test_mode\n",
        encoding="utf-8",
    )
    out = tmp / "out"
    insert_command(tmp / "chip/boundary.yml", TOP, out, base)
    ofs = out / f"{TOP}_mbist.ofs"
    for step in (*STEPS, ["jtag"]):
        assert _main(out, ofs, list(step)) == 0, step
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(out)
        return out, load_config(ofs, TOP)


def test_the_chip_has_its_own_pins_and_the_taps(
    inserted: tuple[Path, Any],
) -> None:
    out, cfg = inserted
    taps = {"tck", "tms", "tdi", "tdo", "trst_n"}
    chip = {"clk", "rst_n", "ctl", "d", "q", "p"}
    assert set(_module(cfg, out)["ports"]) == chip | taps
    bsdl = (out / f"{TOP}_mbist.bsd").read_text(encoding="utf-8")
    ports = bsdl.split("port (", 1)[1].split("\n  );", 1)[0]
    declared = {s.split(":")[0].strip() for s in ports.splitlines() if ":" in s}
    assert declared == chip | taps


def test_with_the_register_every_credit_reproduces(
    inserted: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    out, cfg = inserted
    monkeypatch.chdir(out)
    assert credit_not_reproduced(cfg, out / "patterns.json") == []


def test_with_the_register_the_patterns_replay_on_the_cells(
    inserted: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")
    out, cfg = inserted
    monkeypatch.chdir(out)
    assert replay_on_cells(cfg, out / "patterns.json", out / "replay") == []


def test_jtag_still_grades_the_register(inserted: tuple[Path, Any]) -> None:
    out, cfg = inserted
    path = cfg.coverage_json_path
    report = json.loads(
        (path if path.is_absolute() else out / path).read_text(encoding="utf-8")
    )
    graded = report["graded_by"]["jtag"]
    assert graded["graded"] and graded["detected"] > 0.8 * graded["faults"]
