"""Scan compression, compaction and their bypass on functional pins
(tests/fixtures/share_chip).

With [scan] share_scan_in and compression, the listed pins are the decompressor's
channels (channel k on pin k); with share_scan_out and compaction they show the
compactor's channels. With the compression bypass they are also the chains' plain
heads and ends, chain i on pin i.

- No chip pin is added: the composed chip has the design's own ports.
- Both structural checks pass, every credit reproduces on the composed chip, every
  pattern replays on the cells.
- With the bypass pin at 1 each chain shifts from its pin to its pin."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest

from faultflow.config import load_config
from mbist_chip import LIBERTY, ROOT
from scan_credit import compressed_credit_not_reproduced, credit_not_reproduced
from scan_replay import replay_on_cells

CELL_MAP = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
MODELS = ROOT / "cells/sky130/sky130_fd_sc_hd.v"
CHIP = ROOT / "tests/fixtures/share_chip"
TOP = "share_top"
#: The design's pins and the test mode the shared scan enable is gated with.
OWN_PORTS = {"clk", "rst_n", "test_mode", "ctl", "d", "q", "p", "scan_test_mode"}
SHARING = (
    "share_scan_in = ctl[0], ctl[1]\n"
    "share_scan_out = q[0], q[1]\n"
    "share_scan_enable = ctl[2]\n"
)
COMPRESSION = "\n[compression]\nenabled = true\nchannels = 1\n"
COMPACTION = "\n[compaction]\nenabled = true\nchannels = 1\n"
BYPASS = "bypass = true\nbypass_port = d[3]\n"

SHAPES = {
    "compressed": (("scan-compress",), COMPRESSION),
    "compacted": (("scan-compact",), COMPACTION),
    "both": (("scan-compress", "scan-compact"), COMPRESSION + COMPACTION),
    "bypass": (
        ("scan-compress", "scan-compact"),
        COMPRESSION + BYPASS + COMPACTION,
    ),
}

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("yosys") is None, reason="needs Yosys on PATH"),
]


def _needs_core() -> None:
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")


def _needs_iverilog() -> None:
    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")


def _main(directory: Path, ofs: Path, step: list[str]) -> int:
    from faultflow.cli import main

    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(directory)
        try:
            return main([*step, "--top", TOP, "-c", str(ofs)])
        except SystemExit as exit_:  # an error argparse reports
            return int(exit_.code or 0)


def _ofs(tmp: Path, extra: str, sharing: str = SHARING) -> Path:
    shutil.copy(CHIP / "rtl/share_top.v", tmp / "share_top.v")
    ofs = tmp / "share.ofs"
    ofs.write_text(
        f"[design]\nnetlist = {tmp / 'share_top.v'}\ncell_lib = {CELL_MAP}\n"
        f"liberty = {LIBERTY}\n\n[scan]\nchains = 2\nhold = rst_n:1\n"
        f"{sharing}{extra}",
        encoding="utf-8",
    )
    return ofs


class Flow:
    def __init__(self, tmp: Path, shape: str) -> None:
        compose, extra = SHAPES[shape]
        self.out = tmp
        self.shape = shape
        self.ofs = _ofs(tmp, extra)
        self.patterns = tmp / "patterns.json"
        steps = [["init"], ["scan"], ["scan-check"], *[[s] for s in compose]]
        steps.append(["sim", "--scan", "--export-patterns", str(self.patterns)])
        for step in steps:
            assert _main(tmp, self.ofs, step) == 0, step
        with pytest.MonkeyPatch.context() as patch:
            patch.chdir(tmp)
            self.cfg = load_config(self.ofs, TOP)

    def path(self, given: Any) -> Path:
        path = Path(str(given))
        return path if path.is_absolute() else self.out / path

    @property
    def manifest(self) -> dict[str, Any]:
        path = self.path(self.cfg.scan_manifest_path)
        return dict(json.loads(path.read_text(encoding="utf-8")))

    def composed(self) -> dict[str, Any]:
        """The chip a tester connects to: its manifest entry."""
        manifest = self.manifest
        return dict(manifest.get("compaction") or manifest["compression"])

    def module(self) -> dict[str, Any]:
        entry = self.composed()
        data = json.loads(self.path(entry["composed_json"]).read_text("utf-8"))
        return dict(data["modules"][entry["composed_top"]])


@pytest.fixture(scope="module", params=list(SHAPES))
def flow(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Flow:
    _needs_core()
    shape = str(request.param)
    return Flow(tmp_path_factory.mktemp(f"shared_{shape}"), shape)


def test_compression_and_compaction_add_no_pin(flow: Flow) -> None:
    assert set(flow.module()["ports"]) == OWN_PORTS


def test_the_composed_chip_checks(flow: Flow) -> None:
    for key in ("compression", "compaction"):
        entry = flow.manifest.get(key)
        if entry:
            assert entry["structural_check"]["status"] == "PASS", entry


def test_every_credit_reproduces(flow: Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(flow.out)
    assert credit_not_reproduced(flow.cfg, flow.patterns) == []
    if flow.manifest.get("compression"):
        assert compressed_credit_not_reproduced(flow.cfg, flow.patterns) == {
            "not_reproduced": [],
            "golden": [],
        }


def test_every_pattern_replays_on_the_cells(
    flow: Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    _needs_iverilog()
    monkeypatch.chdir(flow.out)
    assert json.loads(flow.patterns.read_text(encoding="utf-8"))
    assert replay_on_cells(flow.cfg, flow.patterns, flow.out / "replay") == []


def _rows(flow: Flow) -> list[tuple[str, str, str]]:
    with sqlite3.connect(flow.path(flow.cfg.db_path)) as conn:
        (campaign,) = conn.execute(
            "SELECT MAX(id) FROM campaigns WHERE campaign_type = 'scan'"
        ).fetchone()
        return [
            (str(k), str(s).lower(), str(e))
            for k, s, e in conn.execute(
                "SELECT fault_site_key, status, exclusion FROM faults "
                "WHERE campaign_id = ? AND collapsed_into IS NULL",
                (campaign,),
            )
        ]


def _core(flow: Flow) -> dict[str, Any]:
    path = flow.path(flow.manifest["generic_json"])
    return dict(json.loads(path.read_text(encoding="utf-8"))["modules"][TOP])


def test_the_logic_on_the_pins_is_still_tested(flow: Flow) -> None:
    """A channel pin's own net is the chain test's, as a shared scan input's is; the
    wires from it into the logic are graded. What a compactor drives a mux through
    is scan path; the pin's logic beside it is graded."""
    core, rows = _core(flow), _rows(flow)
    ctl0 = core["ports"]["ctl"]["bits"][0]
    stem = {e for k, _s, e in rows if k == f"net:{ctl0}:stem"}
    assert stem == {"scan_chain"}, stem
    branches = [r for r in rows if r[0].startswith(f"net:{ctl0}:branch:")]
    assert any(s == "detected" for _k, s, e in branches if e == "none"), branches
    for record in flow.manifest["shared"].get("channel_outputs", []):
        driven = core["ports"][record["input"]]["bits"][0]
        sites = {e for k, _s, e in rows if k.startswith(f"net:{driven}:")}
        assert sites == {"scan_chain"}, (record, sites)
        logic = core["cells"][record["mux"]]["connections"]["A0"][0]
        beside = [r for r in rows if r[0].startswith(f"net:{logic}:")]
        assert any(s == "detected" for _k, s, e in beside if e == "none"), beside


def test_the_checks_see_a_wrapper_that_is_not_the_manifests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The structural checks read the pins from the manifest: with two of them
    swapped there, the composed netlist no longer matches."""
    from faultflow.scan.compaction_checks import check_compaction_structure
    from faultflow.scan.decompressor_check import check_composed_decompressor

    _needs_core()
    flow = Flow(tmp_path, "bypass")
    monkeypatch.chdir(tmp_path)
    manifest = flow.manifest
    assert check_composed_decompressor(manifest, CELL_MAP).errors == []
    assert check_compaction_structure(manifest, CELL_MAP).errors == []
    swapped = json.loads(json.dumps(manifest))
    swapped["compression"]["channel_pins"].reverse()
    assert check_composed_decompressor(swapped, CELL_MAP).errors
    swapped = json.loads(json.dumps(manifest))
    swapped["compaction"]["mux_inputs"].reverse()
    assert check_compaction_structure(swapped, CELL_MAP).errors


LOC = "\n[fault_model]\nmodel = transition\nlaunch = loc\ncollapsing = false\n"


def test_transition_patterns_hold_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _needs_core()
    monkeypatch.setitem(SHAPES, "loc", (SHAPES["both"][0], SHAPES["both"][1] + LOC))
    flow = Flow(tmp_path, "loc")
    monkeypatch.chdir(tmp_path)
    assert json.loads(flow.patterns.read_text(encoding="utf-8"))
    assert credit_not_reproduced(flow.cfg, flow.patterns, loc=True) == []
    if shutil.which("iverilog") is not None and shutil.which("vvp") is not None:
        assert replay_on_cells(flow.cfg, flow.patterns, tmp_path / "replay") == []


def test_launch_on_shift_is_refused_with_shared_channels(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _needs_core()
    los = LOC.replace("loc", "los")
    ofs = _ofs(tmp_path, COMPRESSION + los, sharing="share_scan_in = ctl[0]\n")
    for step in (["init"], ["scan"], ["scan-check"]):
        assert _main(tmp_path, ofs, step) == 0, step
    assert _main(tmp_path, ofs, ["sim", "--scan"]) != 0
    assert "launch = los doesn't combine" in capsys.readouterr().err


# The chip with its bypass pin (d[3]) at 1: chain i takes ctl[i] and ends on q[i].
BENCH = """\
`timescale 1ns/1ps
module tb;
    reg clk = 0, rst_n = 1, test_mode = 1;
    reg [2:0] ctl = 0;
    reg [3:0] d = 4'b1000;
    wire [3:0] q;
    wire p;
    {top} dut (.clk(clk), .rst_n(rst_n), .test_mode(test_mode), .ctl(ctl),
               .d(d), .q(q), .p(p), .scan_test_mode(1'b1));
    integer k;
    initial begin
        for (k = 0; k < 24; k = k + 1) begin
            ctl[0] = k[0] ^ k[2];
            ctl[1] = k[1];
            ctl[2] = 1;
            #5 $display("%0d %b%b %b%b", k, ctl[1], ctl[0], q[1], q[0]);
            clk = 1; #5 clk = 0; #1;
        end
        $finish;
    end
endmodule
"""


def test_the_bypass_shifts_each_chain_from_its_pin_to_its_pin(
    tmp_path: Path,
) -> None:
    _needs_core()
    _needs_iverilog()
    flow = Flow(tmp_path, "bypass")
    lengths = [int(c["length"]) for c in flow.manifest["chains"]]
    verilog = flow.path(flow.composed()["sky130_verilog"])
    bench = tmp_path / "tb.v"
    bench.write_text(
        BENCH.replace("{top}", str(flow.composed()["composed_top"])), encoding="utf-8"
    )
    binary = tmp_path / "tb.vvp"
    compiled = subprocess.run(
        ["iverilog", "-g2012", "-DFUNCTIONAL", "-DUNIT_DELAY=#1", "-o", str(binary)]
        + ["-s", "tb", str(bench), str(verilog), str(MODELS)],
        capture_output=True,
        text=True,
    )
    assert compiled.returncode == 0, compiled.stderr
    lines = subprocess.run(
        ["vvp", "-n", str(binary)], check=True, capture_output=True, text=True
    ).stdout.split("\n")
    rows = [line.split() for line in lines if line[:1].isdigit()]
    heads = [[int(row[1][1 - i]) for row in rows] for i in range(2)]
    tails = [[row[2][1 - i] for row in rows] for i in range(2)]
    for chain, length in enumerate(lengths):
        # What went in comes out a chain's length of shifts later.
        assert [int(v) for v in tails[chain][length:]] == heads[chain][:-length]


@pytest.mark.parametrize(
    ("sharing", "extra", "message"),
    [
        (
            "share_scan_in = ctl[0]\n",
            COMPRESSION + BYPASS,
            "share_scan_in",
        ),
        (
            "share_scan_out = q[0], q[1]\nshare_scan_enable = ctl[2]\n",
            COMPACTION + "bypass = true\n",
            "bypass",
        ),
    ],
    ids=["too-few-pins-for-the-bypass", "compaction-bypass-alone"],
)
def test_what_the_pins_cant_carry_is_refused(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    sharing: str,
    extra: str,
    message: str,
) -> None:
    _needs_core()
    ofs = _ofs(tmp_path, extra, sharing=sharing)
    assert _main(tmp_path, ofs, ["init"]) == 0
    assert _main(tmp_path, ofs, ["scan"]) != 0
    assert message in capsys.readouterr().err
