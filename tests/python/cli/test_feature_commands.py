"""Features set up with flags alone, on the command line and in the Tcl shell: each
gives what its config.ofs, insertion file or project manifest gives."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

import pytest

from faultflow.cli import main
from faultflow.config import ConfigError, load_config
from faultflow.project.manifest import load_soc_project
from faultflow.shell.errors import ShellError
from faultflow.shell.session import ProjectSession
from faultflow.shell.tcl_bridge import TclBridge

ROOT = Path(__file__).resolve().parents[3]
CELLS = ROOT / "cells/sky130"
RTL = """module acc (input clk, input [3:0] a, output reg [7:0] q);
  always @(posedge clk) q <= {q[3:0] ^ a, q[7:4] + a};
endmodule
"""
needs_yosys = pytest.mark.skipif(
    shutil.which("yosys") is None, reason="needs Yosys on PATH"
)


def ofs_text(netlist: Path, extra: str = "") -> str:
    return (
        f"[design]\ntop = acc\nnetlist = {netlist}\n"
        f"cell_lib = {CELLS / 'sky130_fd_sc_hd.json'}\n"
        f"liberty = {CELLS / 'sky130_fd_sc_hd__tt_025C_1v80.lib'}\n\n"
        f"[scan]\nchains = 4\n{extra}"
    )


def scanned(work: Path, extra: str = "") -> Path:
    """The accumulator scanned in four chains under `work`, checked: its .ofs."""
    work.mkdir()
    (work / "acc.v").write_text(RTL, encoding="utf-8")
    ofs = work / "acc.ofs"
    ofs.write_text(ofs_text(work / "acc.v", extra), encoding="utf-8")
    for step in ("init", "scan", "scan-check"):
        assert main([step, "--top", "acc", "-c", str(ofs)]) == 0, step
    return ofs


def composed(work: Path, kind: str) -> Any:
    """The netlist scan-compress or scan-compact composed, without source paths."""
    text = (work / f"output/acc/acc_{kind}.json").read_text(encoding="utf-8")
    return json.loads(re.sub(r'"src": "[^"]*"', '"src": ""', text))


@needs_yosys
@pytest.mark.integration
def test_compression_flags_give_what_the_file_gives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    written, by_flags = tmp_path / "file", tmp_path / "flags"

    def run(work: Path, extra: str) -> Path:
        work.mkdir()
        monkeypatch.chdir(work)
        return scanned(work / "d", extra)

    ofs = run(
        written,
        "\n[compression]\nenabled = true\nchannels = 2\nbypass = true\n"
        "\n[compaction]\nenabled = true\nchannels = 2\n",
    )
    for step in ("scan-compress", "scan-compact"):
        assert main([step, "--top", "acc", "-c", str(ofs)]) == 0

    ofs = run(by_flags, "")
    capsys.readouterr()
    command = ["--top", "acc", "-c", str(ofs)]
    flags = ["--channels", "2", "--bypass", "on"]
    assert main(["scan-compress", *command, *flags]) == 0
    assert "[compression] enabled = true, channels = 2, bypass = on" in (
        capsys.readouterr().out
    )
    assert main(["scan-compact", *command, "--channels", "2"]) == 0
    for kind in ("compressed", "compacted"):
        assert composed(by_flags, kind) == composed(written, kind)
    # Kept in the .ofs, so the next command (sim --scan) sees the same chip.
    a, b = (load_config(w / "d/acc.ofs", "acc") for w in (written, by_flags))
    assert (a.compression, a.compaction) == (b.compression, b.compaction)


@needs_yosys
@pytest.mark.integration
def test_a_refused_flag_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    ofs = scanned(tmp_path / "d")
    before = ofs.read_text(encoding="utf-8")
    command = ["scan-compress", "--top", "acc", "-c", str(ofs)]
    for flags in (["--channels", "99"], ["--channels", "2", "--channel-port", "clk"]):
        with pytest.raises(SystemExit) as stop:
            main([*command, *flags])
        assert stop.value.code == 2
        assert ofs.read_text(encoding="utf-8") == before
    assert "clk" in capsys.readouterr().err


@needs_yosys
@pytest.mark.integration
def test_the_shell_compresses_and_compacts(tmp_path: Path) -> None:
    (tmp_path / "acc.v").write_text(RTL, encoding="utf-8")
    bridge = TclBridge(ProjectSession(output_root=tmp_path / "output"))
    for command in (
        f"read_netlist {tmp_path / 'acc.v'} -top acc",
        "use_lib_cells sky130",
        "synth",
        "add_scan -chains 4",
    ):
        bridge.eval(command)
    with pytest.raises(Exception, match="check_scan"):
        bridge.eval("scan_compress -channels 2")
    bridge.eval("check_scan")
    bridge.eval("scan_compress -channels 2 -ring_width 8")
    bridge.eval("scan_compact -channels 2")
    session = bridge.session
    manifest = json.loads(
        session.materialize_config().scan_manifest_path.read_text(encoding="utf-8")
    )
    assert manifest["compression"]["num_channels"] == 2
    assert manifest["compaction"]["num_outputs"] == 2
    assert session.options["compression.ring_width"] == "8"
    exported, report = tmp_path / "p.json", tmp_path / "shell.json"
    bridge.eval(f"run_atpg -scan -export-patterns {exported}")
    patterns = json.loads(exported.read_text(encoding="utf-8"))
    assert patterns and all("channel_seqs" in p for p in patterns)
    bridge.eval(f"shell_coverage -patterns {exported} -o {report}")
    assert report.is_file()


def test_the_shell_sets_every_flow_section(tmp_path: Path) -> None:
    session = ProjectSession(output_root=tmp_path)
    session.read_netlist(ROOT / "tests/cpp/fixtures/tiny_dff.json", "tiny_dff")
    session.use_lib_cells("sky130")
    session.set_option("scan.hold", "D:1")
    session.set_option("wrap.control", "wsp")
    cfg = session.materialize_config()
    assert cfg.scan.hold == (("D", 1),) and cfg.wrap.control == "wsp"
    assert not cfg.scan.run_techmap  # the shell's own, kept
    for key, value in (("scan.hold", "D"), ("scan.holds", "D:1"), ("design.pdk", "x")):
        with pytest.raises(ShellError):
            session.set_option(key, value)


@needs_yosys
@pytest.mark.integration
def test_insert_tap_is_mbist_insert_without_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from boundary_chip import skip_unless_boundary_warptap

    skip_unless_boundary_warptap()
    monkeypatch.chdir(tmp_path)
    chip = tmp_path / "chip"
    shutil.copytree(ROOT / "tests/fixtures/access_chip", chip)
    spec = ["--top", "access_top", "--spec", str(chip / "boundary_controls.yml")]
    assert main(["mbist-insert", *spec, "--out", "by_file"]) == 0
    rtl = [chip / "rtl/access_core.v", chip / "rtl/access_top.v"]
    flags = [
        *(f"--source={path}" for path in rtl),
        *("--reset", "rst_n", "--tck-max-mhz", "10"),
        *("--control", "test_mode=1", "--control", "sel=0b10"),
        *("--boundary-scan", "--boundary-clock", "clk"),
    ]
    assert main(["insert-tap", "--top", "access_top", *flags, "--out", "by_flag"]) == 0
    tcl = " ".join(
        [
            "insert_tap -top access_top -out by_tcl",
            *(f"-source {path}" for path in rtl),
            "-reset rst_n -tck_max_mhz 10 -control test_mode=1 -control sel=2",
            "-boundary_scan -boundary_clock clk",
        ]
    )
    TclBridge(ProjectSession(output_root=tmp_path / "output")).eval(tcl)
    for name in (
        "access_top_mbist.bsd",
        "access_top_mbist.icl",
        "access_top_access.pdl",
    ):
        text = (tmp_path / "by_file" / name).read_text(encoding="utf-8")
        assert (tmp_path / "by_flag" / name).read_text(encoding="utf-8") == text
        assert (tmp_path / "by_tcl" / name).read_text(encoding="utf-8") == text
    # The insertion file it stands for, to edit and run again with mbist-insert.
    assert (tmp_path / "by_flag/access_top_tap.json").is_file()


@pytest.mark.parametrize(
    "flags, message",
    [
        (["--source", "a.v"], "tck-max-mhz"),
        (["--source", "a.v", "--reset", "r", "--tck-max-mhz", "9"], "--boundary-scan"),
        (
            ["--reset", "r", "--tck-max-mhz", "9", "--boundary-scan"],
            "--source",
        ),
        (
            ["--source", "a.v", "--reset", "r", "--tck-max-mhz", "9"]
            + ["--control", "mode"],
            "PORT=VALUE",
        ),
    ],
)
def test_insert_tap_says_what_is_missing(
    flags: list[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stop:
        main(["insert-tap", "--top", "t", *flags])
    assert stop.value.code == 2
    assert message in capsys.readouterr().err


def _files(root: Path) -> None:
    for top in ("alu", "ctr"):
        out = root / f"output/{top}"
        (out / ".faultflow/manifests").mkdir(parents=True)
        (out / f"{top}_scan.json").write_text("{}", encoding="utf-8")
        (out / ".faultflow/manifests/scan_manifest.json").write_text("{}", "utf-8")
    (root / "glue.v").write_text("", encoding="utf-8")
    (root / "config.ofs").write_text("[design]\nnetlist = glue.v\n", encoding="utf-8")


@pytest.mark.parametrize("surface", ["cli", "tcl"])
def test_a_project_built_by_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, surface: str
) -> None:
    monkeypatch.chdir(tmp_path)
    _files(tmp_path)
    bridge = TclBridge(ProjectSession(output_root=tmp_path / "output"))

    def run(command: str, *flags: str) -> None:
        if surface == "cli":
            assert main([command, "-p", "soc.json", *flags]) == 0
            return
        words = [
            "-" + f[2:].replace("-", "_") if f.startswith("--") else f for f in flags
        ]
        bridge.eval(" ".join([command.replace("-", "_"), "-project soc.json", *words]))

    run("project-create", "--top", "soc_top", "--rtl", "glue.v", "--hold", "test_en=1")
    run("project-add-block", "--block", "alu", "--instance", "u_a")
    run("project-add-block", "--block", "blkB", "--top", "ctr", "--instance", "u_b")
    run("project-channels", "--in", "2", "--out", "3")
    access = ["--control", "wbr_intest", "--control", "wbr_extest", "--reset", "rst"]
    run(
        "project-test-access",
        *(*access, "--reset-active", "high", "--tck-max-mhz", "20"),
    )
    project = load_soc_project(tmp_path / "soc.json")
    assert (project.name, project.soc.top) == ("soc", "soc_top")
    assert project.soc.hold == (("test_en", 1),)
    assert [(b.name, b.top, b.soc_instance) for b in project.blocks] == [
        ("alu", "alu", "u_a"),
        ("blkB", "ctr", "u_b"),
    ]
    assert all(
        b.generic_json.is_file() and b.scan_manifest.is_file() for b in project.blocks
    )
    assert project.soc.dft is not None and project.soc.dft.channels_out == 3
    assert not project.soc.dft.broadcast
    run("project-channels", "--in", "2", "--out", "4", "--broadcast")
    dft = load_soc_project(tmp_path / "soc.json").soc.dft
    assert dft is not None and dft.broadcast and dft.channels_out == 4
    assert project.soc.test_access is not None
    assert project.soc.test_access.controls == ("wbr_intest", "wbr_extest")
    assert not project.soc.test_access.reset.active_low
    # A block added again replaces itself; the network and the TAP come off again.
    run("project-add-block", "--block", "alu", "--instance", "u_a2")
    run("project-channels", "--remove")
    run("project-test-access", "--remove")
    project = load_soc_project(tmp_path / "soc.json")
    assert [b.soc_instance for b in project.blocks] == ["u_a2", "u_b"]
    assert project.soc.dft is None and project.soc.test_access is None


def test_a_refused_project_edit_leaves_the_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    _files(tmp_path)
    create = ["project-create", "-p", "soc.json", "--top", "soc_top", "--rtl", "glue.v"]
    assert main(create) == 0
    block = ["project-add-block", "-p", "soc.json", "--block"]
    assert main([*block, "alu", "--instance", "u_a"]) == 0
    before = (tmp_path / "soc.json").read_text(encoding="utf-8")
    for command, message in (
        (create, "already exists"),
        ([*block, "ctr", "--instance", "u_a"], "duplicate soc_instance"),
        ([*block, "nope", "--instance", "u_n"], "ff.py scan"),
        (["project-channels", "-p", "soc.json", "--in", "0", "--out", "1"], "positive"),
    ):
        with pytest.raises(SystemExit):
            main(command)
        assert message in capsys.readouterr().err
        assert (tmp_path / "soc.json").read_text(encoding="utf-8") == before


def test_one_run_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []

    class Runner:
        def __init__(self, cfg: Any) -> None:
            seen.append(cfg)

        def sim(self, **_: object) -> str:
            return "done"

    monkeypatch.setattr("faultflow.cli.Runner", Runner)
    ofs = tmp_path / "acc.ofs"
    ofs.write_text(ofs_text(tmp_path / "acc.v"), encoding="utf-8")
    command = ["sim", "--scan", "--top", "acc", "-c", str(ofs)]
    options = ["--set", "atpg.workers=3", "--set", "fault_model.collapsing=false"]
    flags = ["--model", "transition", "--launch", "los", "--engine", "x"]
    assert main([*command, *options, *flags]) == 0
    cfg = seen[0]
    assert cfg.simulation.engine == "x"
    assert (cfg.atpg.workers, cfg.fault_model.model) == (3, "transition")
    assert cfg.fault_model.launch == "los"


def test_set_design_top_is_refused_for_top(tmp_path: Path) -> None:
    ofs = tmp_path / "acc.ofs"
    ofs.write_text(ofs_text(tmp_path / "acc.v"), encoding="utf-8")
    with pytest.raises(ConfigError, match="by --top"):
        load_config(ofs, "acc", {"design.top": "other"})


def test_files_and_cells_by_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    netlist = ROOT / "tests/cpp/fixtures/tiny_dff.json"
    ofs = tmp_path / "t.ofs"
    ofs.write_text(ofs_text(netlist), encoding="utf-8")
    common = ["--top", "tiny_dff", "-c", str(ofs)]
    assert main(["check-cells", *common]) == 0
    assert "every cell is in the cell map" in capsys.readouterr().out
    assert main(["add-blackbox", "u_sram", "-c", str(ofs)]) == 0
    assert main(["add-blackbox", "u_pll", "-c", str(ofs)]) == 0
    assert load_config(ofs, "t").blackbox_instances == ("u_sram", "u_pll")
    with pytest.raises(SystemExit):
        main(["add-tp", *common])
    assert "baseline" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(["reject-tp", *common])
    assert "no test-point iteration" in capsys.readouterr().err
