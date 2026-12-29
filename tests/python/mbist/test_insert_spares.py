"""mbist-insert on a memory that is wider than the words the chip uses, as OpenRAM
compiles one with a spare row and a spare column (tests/fixtures/spare_chip).

- In simulation (Icarus Verilog), a memory with a bad row or a bad column fails its BIST
  and the chip reads it wrong; with the repair on the test inputs the BIST passes and
  the chip reads back what it wrote. A repair of another row or column doesn't help.
- A collar without repair leaves the spares alone.
- A design that uses the extra bits is refused, and a memory too narrow for its spares.
- The chip goes through scan: no credit the full protocol doesn't reproduce, and the
  patterns unload on real cells."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Callable

import pytest

from faultflow.config import load_config
from faultflow.mbist.insert import mbist_insert
from faultflow.mbist.netlist import InsertError
from mbist_chip import LIBERTY, ROOT, chip_copy
from scan_credit import credit_not_reproduced
from scan_replay import replay_on_cells

CHIP = ROOT / "tests/fixtures/spare_chip"
CELL_MAP = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
TOP = "spare_top"
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("yosys") is None, reason="needs Yosys on PATH"),
]
Edit = Callable[[Path], None]


def _chip(tmp: Path, config: str = "spare", edit: Edit | None = None) -> Path:
    return chip_copy(
        tmp,
        lambda t: t.replace("mbist/spare.yml", f"mbist/{config}.yml"),
        edit,
        chip=CHIP,
    )


# --- in simulation --------------------------------------------------------------------

_TB = """\
`timescale 1ns/1ps
module tb;
    reg clk = 0, rst_n = 0, en = 0, we = 0, test_mode = 0, bist_start = 0;
    reg [3:0] addr = 0;
    reg [7:0] wdata = 0;
    wire [7:0] rdata;
    wire done, fail;
    integer i, cycles = 0, wrong = 0;
    always #5 clk = ~clk;
    spare_top dut (.clk(clk), .rst_n(rst_n), .en(en), .we(we), .addr(addr),
        .wdata(wdata), .rdata_q(rdata), .ram_test_mode(test_mode),
        .ram_bist_start(bist_start), .ram_bist_done(done), .ram_bist_fail(fail)
        @REPAIR@);
    defparam dut.u_mem.u_collar.u_sram.BAD_ROW = @ROW@;
    defparam dut.u_mem.u_collar.u_sram.BAD_BIT = @BIT@;
    initial begin
        #22 rst_n = 1;
        repeat (8) @(negedge clk);
        test_mode = 1;
        repeat (4) @(negedge clk);
        bist_start = 1;
        while (done !== 1 && cycles < 5000) begin
            @(negedge clk);
            cycles = cycles + 1;
        end
        $display("BIST done=%b fail=%b", done, fail);
        test_mode = 0;
        bist_start = 0;
        repeat (8) @(negedge clk);
        en = 1;
        we = 1;
        for (i = 0; i < 16; i = i + 1) begin
            addr = i;
            wdata = ~(8'd17 * i);
            @(negedge clk);
        end
        we = 0;
        for (i = 0; i < 16; i = i + 1) begin
            addr = i;
            repeat (2) @(negedge clk);
            if (rdata !== (8'hff & ~(8'd17 * i))) wrong = wrong + 1;
        end
        $display("CHIP wrong=%0d SPARE=%b", wrong, dut.u_mem.u_collar.u_sram.mem[16]);
        $finish;
    end
endmodule
"""


def _simulate(
    rtl: Path, work: Path, row: int, bit: int, repair: str | None
) -> tuple[str, int, str]:
    """The BIST's done and fail, the addresses the chip reads wrong after it, and what
    the spare row holds."""
    work.mkdir()
    text = _TB.replace("@ROW@", str(row)).replace("@BIT@", str(bit))
    (work / "tb.v").write_text(text.replace("@REPAIR@", repair or ""), "utf-8")
    model = CHIP / "sim/spare_8x16_model.v"
    compiled = subprocess.run(
        ["iverilog", "-g2012", "-s", "tb", "-o", str(work / "sim"), str(work / "tb.v")]
        + [str(rtl), str(model)],
        capture_output=True,
        text=True,
    )
    assert compiled.returncode == 0, compiled.stderr
    out = subprocess.run(
        ["vvp", "-n", str(work / "sim")], check=True, capture_output=True, text=True
    ).stdout
    found = re.search(r"BIST done=(.) fail=(.)\nCHIP wrong=(\d+) SPARE=(\w+)", out)
    assert found, out
    return found[1] + found[2], int(found[3]), found[4]


def _repair(row: int | None, bit: int | None) -> str:
    return (
        f", .ram_row_repair_en(1'b{int(row is not None)})"
        f", .ram_faulty_row_addr(4'd{row or 0})"
        f", .ram_col_repair_en(1'b{int(bit is not None)})"
        f", .ram_faulty_bit(3'd{bit or 0})"
    )


needs_iverilog = pytest.mark.skipif(
    shutil.which("iverilog") is None, reason="needs Icarus Verilog"
)


@needs_iverilog
def test_a_repair_makes_a_bad_memory_good(tmp_path: Path) -> None:
    rtl = mbist_insert(_chip(tmp_path), TOP, out=tmp_path / "out").rtl
    good, passes, fails = (32, 9), "10", "11"
    for number, ((row, bit), repair, bist, wrong) in enumerate(
        (
            (good, _repair(None, None), passes, 0),
            ((5, 9), _repair(None, None), fails, 1),
            ((5, 9), _repair(5, None), passes, 0),
            ((5, 9), _repair(6, None), fails, 1),
            ((32, 3), _repair(None, None), fails, 16),
            ((32, 3), _repair(None, 3), passes, 0),
            ((32, 3), _repair(None, 4), fails, 16),
            ((5, 3), _repair(5, None), fails, 16),
            ((5, 3), _repair(5, 3), passes, 0),
            (good, _repair(9, 6), passes, 0),
        )
    ):
        seen = _simulate(rtl, tmp_path / f"sim{number}", row, bit, repair)
        assert seen[0] == bist, (row, bit, repair)
        # A column that reads 0 is right where a 0 was written: at half the addresses.
        assert (seen[1] == 0) == (wrong == 0), (row, bit, repair, seen)
        if wrong == 1:
            assert seen[1] == 1


@needs_iverilog
def test_without_repair_the_spares_are_left_alone(tmp_path: Path) -> None:
    result = mbist_insert(_chip(tmp_path, "plain"), TOP, out=tmp_path / "out")
    assert set(result.memories[0].top_ports) == {
        "test_mode",
        "bist_start",
        "bist_done",
        "bist_fail",
    }
    bist, wrong, spare = _simulate(result.rtl, tmp_path / "run", 32, 9, None)
    assert (bist, wrong) == ("10", 0)
    assert set(spare) == {"x"}  # never written


# --- what is refused ------------------------------------------------------------------


def _rtl(old: str, new: str, rel: str = "rtl/chip.v") -> Edit:
    def edit(tmp: Path) -> None:
        path = tmp / rel
        text = path.read_text(encoding="utf-8")
        assert old in text
        path.write_text(text.replace(old, new), encoding="utf-8")

    return edit


@pytest.mark.parametrize("config", ["spare", "plain"])
@pytest.mark.parametrize(
    ("edit", "says"),
    [
        (_rtl("{1'b0, addr}", "{we, addr}"), "must tie addr0's bits from 4 up to 0"),
        (_rtl("{1'b0, addr}", "{1'b1, addr}"), "must tie addr0's bits from 4 up to 0"),
        (_rtl("{1'b0, wdata}", "{en, wdata}"), "drives din0's bits from 8 up"),
        (_rtl("<= dout[7:0]", "<= dout[8:1]"), "reads dout0's bits from 8 up"),
        (_rtl(".spare_wen0(1'b0)", ".spare_wen0(we)"), "must tie it to 0"),
        (
            _rtl("ADDR_WIDTH = 5", "ADDR_WIDTH = 3", "macros/spare_8x16.v"),
            "addr0 is 3 bits",
        ),
    ],
    ids=["address", "address-1", "data in", "data out", "spare_wen", "narrow"],
)
def test_a_design_that_uses_the_extra_bits_is_refused(
    tmp_path: Path, config: str, edit: Edit, says: str
) -> None:
    with pytest.raises(InsertError, match=re.escape(says)):
        mbist_insert(_chip(tmp_path, config, edit), TOP, out=tmp_path / "out")
    assert not (tmp_path / "out/work/gen0").exists()


@pytest.mark.parametrize(
    ("name", "says"),
    [
        (
            "ADDR_WIDTH = 5",
            "addr0 is 4 bits, but a memory of 16 words of 8 bits with 1",
        ),
        ("DATA_WIDTH = 9", "din0 is 8 bits, but a memory of 16 words of 8 bits with 1"),
    ],
)
def test_a_memory_too_narrow_for_its_spares_is_refused(
    tmp_path: Path, name: str, says: str
) -> None:
    less = name[:-1] + str(int(name[-1]) - 1)
    edit = _rtl(name, less, "macros/spare_8x16.v")
    with pytest.raises(InsertError, match=re.escape(says)):
        mbist_insert(_chip(tmp_path, edit=edit), TOP, out=tmp_path / "out")


# --- through scan ---------------------------------------------------------------------


def test_it_goes_through_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from faultflow.cli import main
    from faultflow.mbist.insert import insert_command
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    base = tmp_path / "chip.ofs"
    base.write_text(
        f"[design]\ncell_lib = {CELL_MAP}\nliberty = {LIBERTY}\n\n[scan]\nchains = 8\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    insert_command(_chip(tmp_path), TOP, out, base)
    ofs = out / f"{TOP}_mbist.ofs"
    monkeypatch.chdir(out)
    export = ["--export-patterns", str(out / "p.json")]
    for step in (["init"], ["scan"], ["scan-check"], ["sim", "--scan", *export]):
        assert main([*step, "--top", TOP, "-c", str(ofs)]) == 0, step
    cfg = load_config(ofs, TOP)
    assert credit_not_reproduced(cfg, out / "p.json") == []
    if shutil.which("iverilog") is not None:
        assert replay_on_cells(cfg, out / "p.json", out / "replay") == []
    for path in (out / f"{TOP}_mbist.sdc", cfg.output_dir / f"{TOP}_scan.sdc"):
        text = path.read_text(encoding="utf-8")
        assert "faulty_row_addr, into clk (4 bits): no constraint written." in text
