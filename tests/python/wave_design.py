"""A small scan design with a campaign and exported patterns, for the waveform tests."""

from __future__ import annotations

from pathlib import Path

from faultflow.cli import main

CELLS = Path(__file__).resolve().parents[2] / "cells/sky130"
RTL = """\
module acc(input clk, input rst_n, input en, input [3:0] d, output reg [3:0] q,
           output any, output high);
  assign any = ^(q & d);
  assign high = 1'b1;
  always @(posedge clk or negedge rst_n)
    if (!rst_n) q <= 4'd0; else if (en) q <= q + d;
endmodule
"""


def campaign_of(
    work: Path, model: str, *more: str, extra: str = "", resets: bool = True
) -> tuple[Path, list[str]]:
    """init, scan, scan-check and a scan campaign of `model` under `work`: the config,
    and the arguments that name it. The patterns are in p.json. `more`: arguments of
    the campaign's; `extra`: lines of the config; `resets`:
    whether it grades the reset's faults."""
    work.mkdir(parents=True, exist_ok=True)
    (work / "acc.v").write_text(RTL, encoding="utf-8")
    ofs = work / "acc.ofs"
    ofs.write_text(
        f"[design]\ntop = acc\nnetlist = {work / 'acc.v'}\n"
        f"output_root = {work / 'output'}\n"
        f"cell_lib = {CELLS / 'sky130_fd_sc_hd.json'}\n"
        f"liberty = {CELLS / 'sky130_fd_sc_hd__tt_025C_1v80.lib'}\n\n"
        f"[fault_model]\nmodel = {model}\ncollapsing = false\n"
        f"include_reset_faults = {str(resets).lower()}\n[scan]\nchains = 2\n" + extra,
        encoding="utf-8",
    )
    where = ["--top", "acc", "-c", str(ofs)]
    for step in (["init"], ["scan"], ["scan-check"]):
        assert main([*step, *where]) == 0
    export = ["--export-patterns", str(work / "p.json")]
    assert main(["sim", "--scan", *export, *more, *where]) == 0
    return ofs, where
