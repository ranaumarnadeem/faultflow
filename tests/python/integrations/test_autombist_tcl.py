"""Tests for the `autombist_generate` Tcl shell command.

Mirrors `tests/python/scan/test_retarget_cmd.py`'s Tcl-level testing shape
(`TclBridge(session).call(...)`/`.eval(...)`); the CLI surface for the same
feature is covered separately in `tests/python/cli/test_cli_autombist_generate.py`.
The autoMBIST runs are a stand-in for its spec flow (autombist_fake): `generate`
copies one real spec's captured output, `add_jtag` the chip it records.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from autombist_fake import calls, fake_autombist

from faultflow.config import load_config
from faultflow.shell.errors import ShellError
from faultflow.shell.session import ProjectSession
from faultflow.shell.tcl_bridge import TclBridge

ROOT = Path(__file__).resolve().parents[3]
SKY130_LIBERTY = ROOT / "cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib"
SKY130_CELL_MAP = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
TOP = "chip_mbist"
MEMORIES = [
    "u_mbist1.u_mem_ram0",
    "u_mbist1.u_mem_ram1",
    "u_mbist1.u_mem_ram2",
    "u_mbist2.u_sram",
]


@pytest.mark.integration
def test_tcl_autombist_generate_loads_composed_netlist_and_blackboxes_memory(
    tmp_path: Path, require_cpp_core: None
) -> None:
    if shutil.which("yosys") is None:
        pytest.skip("yosys is not available")

    spec = tmp_path / "mbist.yml"
    spec.write_text(f"name: {TOP}\n", encoding="utf-8")
    out_dir = tmp_path / "out"
    cmd, log = fake_autombist(tmp_path)

    session = ProjectSession(output_root=tmp_path / "output")
    bridge = TclBridge(session)

    out = bridge.eval(
        f"autombist_generate -config {spec} -out {out_dir} "
        f"-autombist_cmd {{{cmd}}} "
        f"-liberty {SKY130_LIBERTY} -cell_lib {SKY130_CELL_MAP}"
    )
    assert out is not None
    assert TOP in str(out)
    assert calls(log) == [f"generate {spec} --out {out_dir}"]

    # load_json + add_blackbox were both applied to the session in the SAME
    # shell session (run_atpg would work afterward without further setup).
    assert session.top == TOP
    assert session.synthesized is True
    assert sorted(session.declared_blackbox) == MEMORIES

    cfg = load_config(out_dir / f"{TOP}.ofs", TOP)
    assert sorted(cfg.blackbox_instances) == MEMORIES


def test_tcl_autombist_generate_missing_required_flag_errors(tmp_path: Path) -> None:
    session = ProjectSession(output_root=tmp_path / "output")
    bridge = TclBridge(session)
    with pytest.raises(ShellError) as exc:
        bridge.call(
            "autombist_generate",
            "-config",
            "cfg.yml",
            "-out",
            str(tmp_path / "out"),
            # -liberty and -cell_lib both deliberately omitted.
        )
    assert "MISSING_ARG" in str(exc.value) or "required" in str(exc.value)


def test_tcl_autombist_generate_refuses_algo_the_spec_picks_each_test(
    tmp_path: Path,
) -> None:
    bridge = TclBridge(ProjectSession(output_root=tmp_path / "output"))
    with pytest.raises(ShellError, match="-algo.*mbist.yml"):
        bridge.call(
            "autombist_generate",
            *("-config", "cfg.yml", "-out", str(tmp_path / "out")),
            *("-algo", "march-x", "-liberty", "lib.lib", "-cell_lib", "cells.json"),
        )


def test_tcl_autombist_generate_unknown_option_errors(tmp_path: Path) -> None:
    session = ProjectSession(output_root=tmp_path / "output")
    bridge = TclBridge(session)
    with pytest.raises(ShellError) as exc:
        bridge.call("autombist_generate", "-bogus", "x")
    assert "INVALID_OPTION" in str(exc.value) or "unknown option" in str(exc.value)


@pytest.mark.integration
@pytest.mark.parametrize("scan_tap", [False, True])
def test_tcl_autombist_generate_test_access_declares_its_clocks(
    tmp_path: Path, require_cpp_core: None, scan_tap: bool
) -> None:
    """-test_access runs add_jtag on the jtag.yml generate wrote and loads the chip
    it records: its clocks are declared in the session, and the result says how
    many scan chains insertion needs. The TAP and its IJTAG network are test
    instruments: left out of scan by default, held in reset (tck clocks no scan
    flop, and the session's scan config carries the policy), unless -scan_tap
    grades them with scan, which the session records."""
    if shutil.which("yosys") is None:
        pytest.skip("yosys is not available")
    spec = tmp_path / "mbist.yml"
    spec.write_text(f"name: {TOP}\n", encoding="utf-8")
    cmd, log = fake_autombist(tmp_path)

    session = ProjectSession(output_root=tmp_path / "output")
    bridge = TclBridge(session)
    out = bridge.eval(
        f"autombist_generate -config {spec} -out {tmp_path / 'out'} "
        f"-autombist_cmd {{{cmd}}} -test_access "
        f"-liberty {SKY130_LIBERTY} -cell_lib {SKY130_CELL_MAP}"
        + (" -scan_tap" if scan_tap else "")
    )

    assert [line.split()[0] for line in calls(log)] == ["generate", "add_jtag"]
    chains, clocks = (2, ["clk", "tck"]) if scan_tap else (1, ["clk"])
    assert f"add_scan -chains {chains}" in str(out)
    assert session.top == TOP
    assert sorted(session.declared_blackbox) == MEMORIES
    assert [c.port for c in session.declared_clocks] == clocks
    assert bool(session.scan_nonscan_cells) != scan_tap
    assert session.scan_holds == (() if scan_tap else (("trst_n", 0), ("tck", 0)))
    assert session.scan_test_access == scan_tap
    assert scan_tap == ("-scan_tap" in str(out))


def test_tcl_autombist_generate_scan_tap_needs_test_access(tmp_path: Path) -> None:
    session = ProjectSession(output_root=tmp_path / "output")
    with pytest.raises(ShellError, match="-scan_tap needs -test_access"):
        TclBridge(session).call(
            "autombist_generate",
            *("-config", "c.yml", "-out", "out", "-liberty", "x.lib"),
            *("-cell_lib", "x.json", "-scan_tap"),
        )


def test_tcl_autombist_generate_tap_nonscan_and_scan_tap_contradict(
    tmp_path: Path,
) -> None:
    session = ProjectSession(output_root=tmp_path / "output")
    with pytest.raises(ShellError, match="-tap_nonscan and -scan_tap contradict"):
        TclBridge(session).call(
            "autombist_generate",
            *("-config", "c.yml", "-out", "out", "-liberty", "x.lib"),
            *("-cell_lib", "x.json", "-test_access", "-tap_nonscan", "-scan_tap"),
        )
