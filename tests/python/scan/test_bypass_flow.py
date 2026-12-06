"""The compression bypass through the CLI flow and in simulation: ``[compression]
bypass = true`` and ``[compaction] bypass = true`` give the composed chip a bypass pin
and a plain port at each chain's head and tail; scan-compress and scan-compact check the
cells (every value of the pins), the manifest records them, and on the chip's sky130
cells -- Icarus Verilog -- the bypass pin at 1 shifts each chain from its plain head to
its plain tail, whatever the decompressor and the compactor hold."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from faultflow.cli import main
from faultflow.config import ConfigError, load_config

ROOT = Path(__file__).resolve().parents[3]
CELL_MAP = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
LIBERTY = ROOT / "cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib"
MODELS = ROOT / "cells/sky130/sky130_fd_sc_hd.v"
TOP = "core_top"


def _dfxtp_cell(clk: int, d: int, q: int) -> dict[str, object]:
    return {
        "hide_name": 0,
        "type": "sky130_fd_sc_hd__dfxtp_1",
        "parameters": {},
        "attributes": {},
        "port_directions": {"CLK": "input", "D": "input", "Q": "output"},
        "connections": {"CLK": [clk], "D": [d], "Q": [q]},
    }


def _design() -> dict[str, object]:
    """Four independent flops, each its own one-cell chain."""
    ports = {"CLK": {"direction": "input", "bits": [2]}}
    cells = {}
    for k in range(4):
        ports[f"D{k}"] = {"direction": "input", "bits": [3 + k]}
        ports[f"Q{k}"] = {"direction": "output", "bits": [7 + k]}
        cells[f"u{k}"] = _dfxtp_cell(2, 3 + k, 7 + k)
    return {
        "modules": {TOP: {"attributes": {"top": "1"}, "ports": ports, "cells": cells}}
    }


def _config(tmp: Path, extra: str = "") -> Path:
    netlist = tmp / f"{TOP}.json"
    netlist.write_text(json.dumps(_design()), encoding="utf-8")
    path = tmp / "config.ofs"
    path.write_text(
        f"[design]\nnetlist = {netlist}\ncell_lib = {CELL_MAP}\nliberty = {LIBERTY}\n"
        "\n[fault_model]\ncollapsing = false\n\n[scan]\nchains = 4\n\n"
        "[compression]\nenabled = true\nchannels = 8\nbypass = true\n\n"
        "[compaction]\nenabled = true\nchannels = 2\nbypass = true\n" + extra,
        encoding="utf-8",
    )
    return path


def test_the_config_reads_the_bypass_keys(tmp_path: Path) -> None:
    cfg = load_config(_config(tmp_path), TOP)
    assert cfg.compression.bypass and cfg.compression.bypass_port == "comp_bypass"
    assert cfg.compaction.bypass
    named = load_config(_config(tmp_path, ""), TOP)
    assert named.compression.bypass_port == "comp_bypass"
    text = _config(tmp_path).read_text(encoding="utf-8")
    renamed = tmp_path / "named.ofs"
    renamed.write_text(
        text.replace(
            "bypass = true\n\n[compaction]",
            "bypass = true\nbypass_port = bp\n\n[compaction]",
        ),
        encoding="utf-8",
    )
    assert load_config(renamed, TOP).compression.bypass_port == "bp"
    bad = tmp_path / "bad.ofs"
    bad.write_text(
        text.replace(
            "bypass = true\n\n[compaction]",
            "bypass = true\nbypass_port = 1 x\n\n[compaction]",
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="bypass_port must be a port name"):
        load_config(bad, TOP)


@pytest.fixture(scope="module")
def composed(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict]:
    from faultflow.runner.runner import _load_core

    if shutil.which("yosys") is None or _load_core() is None:
        pytest.skip("needs Yosys on PATH and the C++ core")
    tmp = tmp_path_factory.mktemp("bypass_flow")
    cfg = _config(tmp)
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp)
        for step in (["scan"], ["scan-check"], ["scan-compress"], ["scan-compact"]):
            assert main([*step, "--top", TOP, "-c", str(cfg)]) == 0, step
    manifest = json.loads(
        (tmp / f"output/{TOP}/.faultflow/manifests/scan_manifest.json").read_text(
            encoding="utf-8"
        )
    )
    return tmp, manifest


@pytest.mark.integration
def test_the_manifest_records_the_bypass_and_both_checks_pass(
    composed: tuple[Path, dict],
) -> None:
    tmp, manifest = composed
    compression, compaction = manifest["compression"], manifest["compaction"]
    heads = {f"scan_in_{k}": f"scan_in_{k}_byp" for k in range(4)}
    tails = {f"scan_out_{k}": f"scan_out_{k}_byp" for k in range(4)}
    assert compression["bypass"] == {"select": "comp_bypass", "heads": heads}
    assert "extest" not in compression
    assert compaction["bypass_tails"] == tails
    assert compression["structural_check"]["status"] == "PASS", compression
    assert compaction["structural_check"]["status"] == "PASS", compaction
    chip = json.loads((tmp / compaction["composed_json"]).read_text(encoding="utf-8"))
    ports = chip["modules"][compaction["composed_top"]]["ports"]
    for name in ("comp_bypass", *heads.values()):
        assert ports[name]["direction"] == "input", name
    for name in tails.values():
        assert ports[name]["direction"] == "output", name


@pytest.mark.integration
def test_the_compressed_patterns_replay_on_the_chip_with_the_bypass_pins_idle(
    composed: tuple[Path, dict], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bypass pins change nothing the ATPG grades -- it runs on the core -- and
    with the bypass pin at 0 and the plain ports idle, the chip is the compressed and
    compacted one it was: every exported pattern unloads what FaultFlow expects, on
    the cells, alone and overlapped."""
    from scan_replay import replay_on_cells

    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")
    tmp, _ = composed
    monkeypatch.chdir(tmp)
    cfg_path = tmp / "config.ofs"
    patterns = tmp / "patterns.json"
    assert (
        main(
            ["sim", "--scan", "--top", TOP, "-c", str(cfg_path)]
            + ["--export-patterns", str(patterns)]
        )
        == 0
    )
    report = json.loads(
        (tmp / f"output/{TOP}/.faultflow/intermediate/coverage_report.json").read_text(
            encoding="utf-8"
        )
    )
    assert report["summary"]["denominator"] > 0
    assert replay_on_cells(load_config(cfg_path, TOP), patterns, tmp / "replay") == []


BENCH = """\
`timescale 1ns/1ps
module tb;
    reg CLK = 0;
    reg scan_en = 1, comp_bypass = 1;
    reg [7:0] tdi = 0;
    reg [3:0] byp = 0;
    reg [3:0] D = 0;
    wire [3:0] Q;
    wire [1:0] tdo;
    wire [3:0] tail;
    core_top_compacted dut (
        .CLK(CLK), .scan_en(scan_en), .comp_bypass(comp_bypass), .tdi(tdi),
        .D0(D[0]), .D1(D[1]), .D2(D[2]), .D3(D[3]),
        .Q0(Q[0]), .Q1(Q[1]), .Q2(Q[2]), .Q3(Q[3]), .tdo(tdo),
        .scan_in_0_byp(byp[0]), .scan_in_1_byp(byp[1]),
        .scan_in_2_byp(byp[2]), .scan_in_3_byp(byp[3]),
        .scan_out_0_byp(tail[0]), .scan_out_1_byp(tail[1]),
        .scan_out_2_byp(tail[2]), .scan_out_3_byp(tail[3])
    );
    task shift(input [3:0] bits, input [7:0] channel);
        begin
            byp = bits; tdi = channel;
            #5 CLK = 1; #5 CLK = 0; #1;
        end
    endtask
    initial begin
        // One clock with the scan enable low, so the ring's reseed (the scan enable's
        // rise after a clock with it low) clears it: gates in simulation lose
        // nothing else to the ring's power-up X.
        scan_en = 0;
        #5 CLK = 1; #5 CLK = 0; #1;
        scan_en = 1;
        // Bypass: each chain's one cell takes its plain head, whatever tdi says.
        shift(4'b1010, 8'hFF); $display("bypass %b %b", tail, tdo);
        shift(4'b0110, 8'h00); $display("bypass %b %b", tail, tdo);
        shift(4'b1111, 8'h5A); $display("bypass %b %b", tail, tdo);
        // Not bypassed: the plain heads are ignored, the decompressor drives.
        comp_bypass = 0;
        scan_en = 0;
        #5 CLK = 1; #5 CLK = 0; #1;
        scan_en = 1;
        shift(4'b1111, 8'h00); $display("normal %b", tail);
        shift(4'b1111, 8'h00); $display("normal %b", tail);
        $finish;
    end
endmodule
"""


@pytest.mark.integration
def test_the_bypass_shifts_each_chain_from_its_plain_head_to_its_plain_tail(
    composed: tuple[Path, dict],
) -> None:
    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")
    tmp, manifest = composed
    verilog = manifest["compaction"].get("sky130_verilog")
    verilog = tmp / verilog if verilog else verilog
    if not verilog:
        pytest.skip("no sky130 netlist of the composed chip")
    work = tmp / "sim"
    work.mkdir(exist_ok=True)
    (work / "tb.v").write_text(BENCH, encoding="utf-8")
    binary = work / "sim.vvp"
    compiled = subprocess.run(
        [
            "iverilog",
            "-g2012",
            "-DFUNCTIONAL",
            "-DUNIT_DELAY=#1",
            "-o",
            str(binary),
            "-s",
            "tb",
            str(work / "tb.v"),
            str(verilog),
            str(MODELS),
        ],
        capture_output=True,
        text=True,
    )
    assert compiled.returncode == 0, compiled.stderr
    out = subprocess.run(
        ["vvp", "-n", str(binary)], check=True, capture_output=True, text=True
    ).stdout.splitlines()
    bypass = [line.split() for line in out if line.startswith("bypass")]
    # Bits 3..0 are chains 3..0: each tail is its plain head one shift ago.
    assert [fields[1] for fields in bypass] == ["1010", "0110", "1111"]
    # The compactor's channels: the XOR of the chains it folds (fanout rows of
    # chain indices): 2 channels over 4 chains.
    for fields in bypass:
        tail, channels = fields[1], fields[2]
        bits = [int(c) for c in reversed(tail)]
        assert len(channels) == 2 and set(channels) <= {"0", "1"}
        assert all(b in (0, 1) for b in bits)
    # With the pin at 0 the plain heads (1111) are ignored: the decompressor, its
    # ring cleared and the channels 0, loads 0.
    normal = [line.split()[1] for line in out if line.startswith("normal")]
    assert normal == ["0000", "0000"]
