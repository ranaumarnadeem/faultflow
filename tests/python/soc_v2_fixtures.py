"""A faultflow_project_v2 SoC for the project tests: two blocks Yosys synthesizes (an
accumulator and a counter), each wrapped with the IEEE 1500 wrapper ff.py wrap puts
on and scanned on its own, and glue that strings their wrapper chains into one,
brings their core chains and mode pins to SoC pins, and routes the interconnect
through inverters (or, GLUE_WIRE_RTL, through bare wires, one reset for both).

The blocks' workspaces go under the working directory (``[design] output_root``'s
default): change into the test's directory first."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from faultflow.config import load_config

ROOT = Path(__file__).resolve().parents[2]
CELL_MAP_PATH = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
LIBERTY = ROOT / "cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib"

ALU_RTL = """
module alu_acc(input clk, input rst, input add_sub, input [3:0] b,
               output [3:0] acc, output carry);
  reg [3:0] acc_r; reg carry_r;
  wire [4:0] sum = add_sub ? ({1'b0,acc_r}-{1'b0,b}) : ({1'b0,acc_r}+{1'b0,b});
  always @(posedge clk) begin
    if (rst) begin acc_r<=4'b0; carry_r<=1'b0; end
    else begin acc_r<=sum[3:0]; carry_r<=sum[4]; end
  end
  assign acc=acc_r; assign carry=carry_r;
endmodule
"""

CTR_RTL = """
module ctr_fsm(input clk, input rst, input en, input up_down,
               input [3:0] load_val_n, input load_n, output [3:0] count, output done);
  reg [3:0] cnt_r; reg done_r;
  wire [3:0] load_val = ~load_val_n; wire load = ~load_n;
  wire [3:0] nxt = load ? load_val : (up_down ? cnt_r+4'b1 : cnt_r-4'b1);
  always @(posedge clk) begin
    if (rst) begin cnt_r<=4'b0; done_r<=1'b0; end
    else if (en) begin cnt_r<=nxt; done_r<=(nxt==4'hF); end
  end
  assign count=cnt_r; assign done=done_r;
endmodule
"""

GLUE_RTL = """
module soc_top(input clk, input rst_a, input rst_b, input add_sub, input [3:0] b,
               input up_down, input en, input scan_en, input si_a, input si_b,
               input wsi, input t_intest, input t_extest,
               output so_a, output so_b, output wso, output chip_out);
  wire [3:0] acc_o; wire carry_o; wire [3:0] count_o; wire done_o; wire w_mid;
  wire [3:0] load_val_n; wire load_n;
  assign load_val_n = ~acc_o;
  assign load_n = ~carry_o;
  alu_acc u_a(.clk(clk), .rst(rst_a), .add_sub(add_sub), .b(b),
              .acc(acc_o), .carry(carry_o),
              .scan_en(scan_en), .scan_in(si_a), .scan_out(so_a),
              .wbr_si(wsi), .wbr_so(w_mid),
              .wbr_intest(t_intest), .wbr_extest(t_extest));
  ctr_fsm u_b(.clk(clk), .rst(rst_b), .en(en), .up_down(up_down),
              .load_val_n(load_val_n), .load_n(load_n),
              .count(count_o), .done(done_o),
              .scan_en(scan_en), .scan_in(si_b), .scan_out(so_b),
              .wbr_si(w_mid), .wbr_so(wso),
              .wbr_intest(t_intest), .wbr_extest(t_extest));
  assign chip_out = carry_o ^ done_o;
endmodule
"""

# The same SoC with bare wires between the blocks and one reset for both: u_a's
# outputs drive u_b's inputs directly (carry also the glue's XOR), so a net from one
# block's boundary cell to the other's is one SoC fault site with two identities,
# and the reset net reaches both blocks' cells.
GLUE_WIRE_RTL = """
module soc_top(input clk, input rst, input add_sub, input [3:0] b,
               input up_down, input en, input scan_en, input si_a, input si_b,
               input wsi, input t_intest, input t_extest,
               output so_a, output so_b, output wso, output chip_out);
  wire [3:0] acc_o; wire carry_o; wire [3:0] count_o; wire done_o; wire w_mid;
  alu_acc u_a(.clk(clk), .rst(rst), .add_sub(add_sub), .b(b),
              .acc(acc_o), .carry(carry_o),
              .scan_en(scan_en), .scan_in(si_a), .scan_out(so_a),
              .wbr_si(wsi), .wbr_so(w_mid),
              .wbr_intest(t_intest), .wbr_extest(t_extest));
  ctr_fsm u_b(.clk(clk), .rst(rst), .en(en), .up_down(up_down),
              .load_val_n(acc_o), .load_n(carry_o),
              .count(count_o), .done(done_o),
              .scan_en(scan_en), .scan_in(si_b), .scan_out(so_b),
              .wbr_si(w_mid), .wbr_so(wso),
              .wbr_intest(t_intest), .wbr_extest(t_extest));
  assign chip_out = carry_o ^ done_o;
endmodule
"""

# The same SoC of blocks an IEEE 1500 WSP controls ([wrap] control = wsp): their
# WSPs share the SoC's WRCK and controls -- WRSTN through an inverter from an
# active-high wrst -- and chain WSI -> u_a -> u_b -> WSO; their wrapper chains are
# one, between wbr_si and wbr_so.
GLUE_WSP_RTL = """
module soc_top(input clk, input rst_a, input rst_b, input add_sub, input [3:0] b,
               input up_down, input en, input scan_en, input si_a, input si_b,
               input wbr_si, input wrck, input wrst, input selectwir,
               input shiftwr, input capturewr, input updatewr, input wsi,
               output so_a, output so_b, output wbr_so, output wso,
               output chip_out);
  wire [3:0] acc_o; wire carry_o; wire [3:0] count_o; wire done_o; wire w_mid;
  wire [3:0] load_val_n; wire load_n; wire wso_a;
  wire wrstn = ~wrst;
  assign load_val_n = ~acc_o;
  assign load_n = ~carry_o;
  alu_acc u_a(.clk(clk), .rst(rst_a), .add_sub(add_sub), .b(b),
              .acc(acc_o), .carry(carry_o),
              .scan_en(scan_en), .scan_in(si_a), .scan_out(so_a),
              .wbr_si(wbr_si), .wbr_so(w_mid),
              .wrck(wrck), .wrstn(wrstn), .selectwir(selectwir),
              .shiftwr(shiftwr), .capturewr(capturewr), .updatewr(updatewr),
              .wsi(wsi), .wso(wso_a));
  ctr_fsm u_b(.clk(clk), .rst(rst_b), .en(en), .up_down(up_down),
              .load_val_n(load_val_n), .load_n(load_n),
              .count(count_o), .done(done_o),
              .scan_en(scan_en), .scan_in(si_b), .scan_out(so_b),
              .wbr_si(w_mid), .wbr_so(wbr_so),
              .wrck(wrck), .wrstn(wrstn), .selectwir(selectwir),
              .shiftwr(shiftwr), .capturewr(capturewr), .updatewr(updatewr),
              .wsi(wso_a), .wso(wso));
  assign chip_out = carry_o ^ done_o;
endmodule
"""


def glue_compressed(compact: bool = False, network: bool = False) -> str:
    """GLUE_RTL for blocks with scan compression (and with `compact`, compaction): each
    block's channel pins of their own on the SoC (``tdi_a``, ``tdi_b``; ``tdo_a``,
    ``tdo_b`` with compaction), the first block's wrapper chain loaded through its plain
    head port, its tail on the second's, whose tail is the SoC's: with compaction the
    core chains have no scan-out pins, with compression alone they keep theirs.
    With `network` the glue leaves the channel ports unconnected: the project's
    ``soc.dft`` has FaultFlow generate the network to the SoC's pins."""
    if compact:
        out_a = ".wbr_so_ext(w_mid)" if network else ".tdo(tdo_a), .wbr_so_ext(w_mid)"
        out_b = ".wbr_so_ext(wso)" if network else ".tdo(tdo_b), .wbr_so_ext(wso)"
        ports = "" if network else "output [1:0] tdo_a, output [1:0] tdo_b,"
    else:
        out_a = ".scan_out(so_a), .wbr_so(w_mid)"
        out_b = ".scan_out(so_b), .wbr_so(wso)"
        ports = "output so_a, output so_b,"
    tdis = "" if network else "input [1:0] tdi_a, input [1:0] tdi_b, "
    tdi_a = "" if network else ".tdi(tdi_a), "
    tdi_b = "" if network else ".tdi(tdi_b), "
    return f"""
module soc_top(input clk, input rst_a, input rst_b, input add_sub, input [3:0] b,
               input up_down, input en, input scan_en, {tdis}input wsi,
               input t_intest, input t_extest,
               {ports} output wso, output chip_out);
  wire [3:0] acc_o; wire carry_o; wire [3:0] count_o; wire done_o; wire w_mid;
  wire [3:0] load_val_n; wire load_n;
  assign load_val_n = ~acc_o;
  assign load_n = ~carry_o;
  alu_acc u_a(.clk(clk), .rst(rst_a), .add_sub(add_sub), .b(b),
              .acc(acc_o), .carry(carry_o),
              .scan_en(scan_en), {tdi_a}{out_a},
              .wbr_si_ext(wsi),
              .wbr_intest(t_intest), .wbr_extest(t_extest));
  ctr_fsm u_b(.clk(clk), .rst(rst_b), .en(en), .up_down(up_down),
              .load_val_n(load_val_n), .load_n(load_n),
              .count(count_o), .done(done_o),
              .scan_en(scan_en), {tdi_b}{out_b},
              .wbr_si_ext(w_mid),
              .wbr_intest(t_intest), .wbr_extest(t_extest));
  assign chip_out = carry_o ^ done_o;
endmodule
"""


def base_ofs(path: Path, netlist: Path, extra: str = "") -> Path:
    path.write_text(
        f"[design]\nnetlist = {netlist}\ncell_lib = {CELL_MAP_PATH}\n"
        f"liberty = {LIBERTY}\n\n{extra}",
        encoding="utf-8",
    )
    return path


def scanned_block(
    work: Path, rtl: str, top: str, control: str = "pins", wir_reset: bool = False
) -> tuple[Path, Path]:
    """`top` synthesized, wrapped (its mode set by `control`: mode pins or a WSP)
    and scanned on its own (one core chain, one wrapper chain), its scan-check
    passed: its scan JSON and scan manifest."""
    from faultflow.cli import main

    work.mkdir(parents=True, exist_ok=True)
    source = work / f"{top}.v"
    source.write_text(rtl, encoding="utf-8")
    ofs = base_ofs(
        work / f"{top}.ofs",
        source,
        f"[wrap]\nenabled = true\ncontrol = {control}\n"
        + ("wir_reset = true\n" if wir_reset else "")
        + "\n[scan]\nchains = 1\nwrapper_chains = 1\n",
    )
    for step in ("init", "scan", "scan-check"):
        assert main([step, "--top", top, "-c", str(ofs)]) == 0, step
    cfg = load_config(ofs, top)
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    return Path(manifest["generic_json"]).resolve(), cfg.scan_manifest_path.resolve()


def compressed_block(
    work: Path,
    rtl: str,
    top: str,
    control: str = "pins",
    *,
    channels: int = 2,
    compact: bool = False,
) -> tuple[Path, Path]:
    """scanned_block(), then scan-compress with `channels` and, with `compact`,
    scan-compact (2 channels): the block's scan JSON -- what every campaign grades --
    and its scan manifest, whose ``compression`` and ``compaction`` entries name the
    composed chip."""
    from faultflow.cli import main

    work.mkdir(parents=True, exist_ok=True)
    source = work / f"{top}.v"
    source.write_text(rtl, encoding="utf-8")
    extra = (
        f"[wrap]\nenabled = true\ncontrol = {control}\n\n"
        "[scan]\nchains = 1\nwrapper_chains = 1\n\n"
        f"[compression]\nenabled = true\nchannels = {channels}\nclock = clk\n"
    )
    steps = ["init", "scan", "scan-check", "scan-compress"]
    if compact:
        extra += "\n[compaction]\nenabled = true\nchannels = 2\n"
        steps.append("scan-compact")
    ofs = base_ofs(work / f"{top}.ofs", source, extra)
    for step in steps:
        assert main([step, "--top", top, "-c", str(ofs)]) == 0, step
    cfg = load_config(ofs, top)
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    return Path(manifest["generic_json"]).resolve(), cfg.scan_manifest_path.resolve()


def add_alu_copy(root: Path, path: Path) -> Path:
    """Add to write_soc_v2()'s SoC of compressed, compacted blocks (its glue
    leaving the channels to the generated network) a third block: the first one
    again, ``alu_acc u_c`` (blkC, the same scan JSON and manifest), its wrapper chain
    the last of the SoC's one chain. Returns the project manifest's path."""
    glue = root / "soc_glue.v"
    text = glue.read_text(encoding="utf-8")
    for old, new in (
        ("output chip_out);", "output chip_out, output [3:0] acc_c, output carry_c);"),
        ("wire w_mid;", "wire w_mid; wire w_c;"),
        (".wbr_so_ext(wso)", ".wbr_so_ext(w_c)"),
        (
            "  assign chip_out",
            "  alu_acc u_c(.clk(clk), .rst(rst_b), .add_sub(add_sub), .b(count_o),\n"
            "              .acc(acc_c), .carry(carry_c), .scan_en(scan_en),\n"
            "              .wbr_si_ext(w_c), .wbr_so_ext(wso),\n"
            "              .wbr_intest(t_intest), .wbr_extest(t_extest));\n"
            "  assign chip_out",
        ),
    ):
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    glue.write_text(text, encoding="utf-8")
    data = json.loads(path.read_text(encoding="utf-8"))
    first = data["blocks"][0]
    data["blocks"].append({**first, "name": "blkC", "soc_instance": "u_c"})
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def write_soc_v2(
    root: Path,
    name: str = "soc2",
    hold: dict[str, int] | None = None,
    base: str = "",
    wsp: bool = False,
    wires: bool = False,
    compressed: bool = False,
    compact: bool = False,
    dft: tuple[int, int] | None = None,
    test_access: dict[str, Any] | None = None,
    wir_reset: bool = False,
) -> Path:
    """The two blocks built under `root`, the glue and the base config written
    there (`base`: its sections beyond [design]), and the project manifest naming
    them (the SoC inputs `hold` names held in the SoC's tests): its path. `wsp`:
    the blocks' wrappers an IEEE 1500 WSP controls, the glue GLUE_WSP_RTL; `wires`:
    the glue GLUE_WIRE_RTL; `compressed`: each block with scan compression (and,
    with `compact`, compaction), its own channel pins on the SoC, the glue
    glue_compressed()."""
    if wsp and wires:
        raise ValueError("no glue has both a WSP and bare wires")
    if (wsp or wires) and (compressed or compact):
        raise ValueError("a compressed SoC has pins and the glue of its own")
    control = "wsp" if wsp else "pins"
    if compressed or compact:
        a_json, a_manifest = compressed_block(
            root / "blkA", ALU_RTL, "alu_acc", compact=compact
        )
        b_json, b_manifest = compressed_block(
            root / "blkB", CTR_RTL, "ctr_fsm", compact=compact
        )
    else:
        a_json, a_manifest = scanned_block(
            root / "blkA", ALU_RTL, "alu_acc", control, wir_reset
        )
        b_json, b_manifest = scanned_block(
            root / "blkB", CTR_RTL, "ctr_fsm", control, wir_reset
        )
    glue = root / "soc_glue.v"
    rtl = (
        glue_compressed(compact, dft is not None)
        if compressed or compact
        else GLUE_WSP_RTL if wsp else GLUE_WIRE_RTL if wires else GLUE_RTL
    )
    glue.write_text(rtl, encoding="utf-8")
    base_ofs(root / "config.ofs", glue, base)
    project: dict[str, Any] = {
        "schema": "faultflow_project_v2",
        "name": name,
        "blocks": [
            {
                "name": "blkA",
                "top": "alu_acc",
                "soc_instance": "u_a",
                "generic_json": str(a_json),
                "scan_manifest": str(a_manifest),
            },
            {
                "name": "blkB",
                "top": "ctr_fsm",
                "soc_instance": "u_b",
                "generic_json": str(b_json),
                "scan_manifest": str(b_manifest),
            },
        ],
        "soc": {"top": "soc_top", "rtl": "soc_glue.v", "hold": hold or {}},
    }
    if dft is not None:
        project["soc"]["dft"] = {"channels_in": dft[0], "channels_out": dft[1]}
    if test_access is not None:
        project["soc"]["test_access"] = test_access
    path = root / "project.json"
    path.write_text(json.dumps(project), encoding="utf-8")
    return path
