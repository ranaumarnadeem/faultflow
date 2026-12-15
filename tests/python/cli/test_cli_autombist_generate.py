"""CLI-level tests for `ff.py autombist-generate --config` on autoMBIST's spec
flow: `autombist generate mbist.yml --out OUT`, then with --test-access `autombist
add_jtag OUT/jtag.yml`. The autoMBIST runs are a stand-in (autombist_fake) that
copies one real spec's captured output -- two controllers, four memories -- so
this exercises the CLI wiring, the autoMBIST subprocess contract and the full
synthesis pipeline together without a live autoMBIST.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from autombist_fake import calls, fake_autombist

from faultflow.cli import main
from faultflow.config import load_config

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


def _generate(tmp_path: Path, *flags: str) -> tuple[int, Path, Path, list[str]]:
    """autombist-generate --config (and `flags`) against the stand-in: the exit
    code, the output directory, the .ofs and the autoMBIST commands run."""
    cmd, log = fake_autombist(tmp_path)
    spec = tmp_path / "mbist.yml"
    spec.write_text(f"name: {TOP}\n", encoding="utf-8")
    out = tmp_path / "out"
    rc = main(
        [
            "autombist-generate",
            "--config",
            str(spec),
            "--out",
            str(out),
            "--autombist-cmd",
            cmd,
            "--liberty",
            str(SKY130_LIBERTY),
            "--cell-lib",
            str(SKY130_CELL_MAP),
            *flags,
        ]
    )
    return rc, out, out / f"{TOP}.ofs", calls(log)


@pytest.mark.integration
def test_autombist_generate_cli_writes_a_usable_ofs(
    tmp_path: Path, require_cpp_core: None
) -> None:
    """Without --test-access: only `generate` runs, and the MBIST top it wrote is
    synthesized, every memory a blackbox, recorded in [autombist]."""
    if shutil.which("yosys") is None:
        pytest.skip("yosys is not available")

    rc, out, ofs, ran = _generate(tmp_path)

    assert rc == 0
    assert ran == [f"generate {tmp_path / 'mbist.yml'} --out {out}"]
    cfg = load_config(ofs, TOP)
    assert sorted(cfg.blackbox_instances) == MEMORIES
    assert cfg.netlist.exists()
    assert cfg.autombist_manifest is not None
    assert cfg.autombist_manifest.parent.parent == out.resolve()
    assert cfg.scan.nonscan_cells == ()


def test_autombist_generate_rejects_missing_config(tmp_path: Path) -> None:
    missing = tmp_path / "nope.yml"
    with pytest.raises(SystemExit) as exc:
        main(
            [
                "autombist-generate",
                "--config",
                str(missing),
                "--out",
                str(tmp_path / "out"),
                "--liberty",
                str(SKY130_LIBERTY),
                "--cell-lib",
                str(SKY130_CELL_MAP),
            ]
        )
    assert exc.value.code == 2


@pytest.mark.integration
def test_autombist_generate_cli_test_access_runs_the_tap_non_scan_by_default(
    tmp_path: Path, require_cpp_core: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """--test-access runs add_jtag on the jtag.yml generate wrote and builds the
    chip it records. The TAP and the IJTAG network are test instruments, tested
    through TCK by ff.py jtag, not by scan ATPG: left out of scan, held in reset.
    tck clocks no scan flop, so one clock and one chain are left."""
    from faultflow.integrations.autombist import (
        access_nonscan_settings,
        load_autombist_manifest,
    )

    if shutil.which("yosys") is None:
        pytest.skip("yosys is not available")

    rc, out, ofs, ran = _generate(tmp_path, "--test-access")

    assert rc == 0
    assert ran == [
        f"generate {tmp_path / 'mbist.yml'} --out {out}",
        f"add_jtag {out / 'jtag.yml'}",
    ]
    cfg = load_config(ofs, TOP)
    assert cfg.autombist_manifest == (out / "jtag" / "chip.json").resolve()
    assert sorted(cfg.blackbox_instances) == MEMORIES
    assert [c.port for c in cfg.clocks] == ["clk"]
    assert cfg.scan.chains == 1
    assert not cfg.scan.scan_test_access
    globs, holds = access_nonscan_settings(
        load_autombist_manifest(out / "jtag" / "chip.json")
    )
    assert globs and all(glob.endswith("__*") for glob in globs)
    assert (cfg.scan.nonscan_cells, cfg.scan.hold) == (globs, holds)
    assert holds == (("trst_n", 0), ("tck", 0))
    captured = capsys.readouterr()
    assert "non-scan:" in captured.out
    assert "deprecated" not in captured.err


@pytest.mark.integration
def test_autombist_generate_cli_scan_tap_grades_the_tap_with_scan_and_says_so(
    tmp_path: Path, require_cpp_core: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """--scan-tap is the opt-in to the old behaviour: the TAP and the network are
    scan flops on a clock domain of their own (tck), two clocks, two chains,
    and the .ofs records [scan] scan_test_access for the checks that refuse
    instruments on a chain without it."""
    if shutil.which("yosys") is None:
        pytest.skip("yosys is not available")

    rc, _, ofs, _ = _generate(tmp_path, "--test-access", "--scan-tap")

    assert rc == 0
    cfg = load_config(ofs, TOP)
    assert [c.port for c in cfg.clocks] == ["clk", "tck"]
    assert cfg.scan.chains == 2
    assert cfg.scan.scan_test_access
    assert cfg.scan.nonscan_cells == () and cfg.scan.hold == ()
    captured = capsys.readouterr()
    assert "clocks: clk, tck  (scan chains: 2" in captured.out
    assert "--scan-tap" in captured.err and "ff.py jtag" in captured.err


@pytest.mark.integration
def test_autombist_generate_cli_tap_nonscan_is_a_deprecated_no_op(
    tmp_path: Path, require_cpp_core: None, capsys: pytest.CaptureFixture[str]
) -> None:
    if shutil.which("yosys") is None:
        pytest.skip("yosys is not available")

    rc, _, ofs, _ = _generate(tmp_path, "--test-access", "--tap-nonscan")

    assert rc == 0
    cfg = load_config(ofs, TOP)
    assert (cfg.scan.chains, cfg.scan.scan_test_access) == (1, False)
    assert "--tap-nonscan is deprecated" in capsys.readouterr().err


def _refused(tmp_path: Path, capsys: pytest.CaptureFixture[str], *flags: str) -> str:
    config_path = tmp_path / "unused.yml"
    config_path.write_text("memory_name: unused\n", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main(
            [
                "autombist-generate",
                "--config",
                str(config_path),
                "--out",
                str(tmp_path / "out"),
                "--liberty",
                str(SKY130_LIBERTY),
                "--cell-lib",
                str(SKY130_CELL_MAP),
                *flags,
            ]
        )
    assert exc.value.code == 2
    return capsys.readouterr().err


def test_autombist_generate_scan_tap_needs_test_access(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "--scan-tap needs --test-access" in _refused(tmp_path, capsys, "--scan-tap")


def test_autombist_generate_tap_nonscan_and_scan_tap_contradict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    error = _refused(tmp_path, capsys, "--test-access", "--tap-nonscan", "--scan-tap")
    assert "--tap-nonscan and --scan-tap contradict" in error


def test_autombist_generate_algo_is_refused_the_spec_picks_each_test(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """autoMBIST's spec flow has no --algo: mbist.yml picks each controller's
    test."""
    error = _refused(tmp_path, capsys, "--algo", "march-raw")
    assert "--algo" in error and "mbist.yml" in error
