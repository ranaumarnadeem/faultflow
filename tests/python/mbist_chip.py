"""The MBIST-insertion fixture chip (tests/fixtures/mbist_chip), copied for a
test with a stand-in for autoMBIST's spec flow (collar_autombist): `convert`
writes a one-controller spec from a collar config, and `generate` copies the
collar autoMBIST generated for the spec's test, from tests/fixtures/autombist/
collar_spec: march_x (from mbist/sram_demo_x.yml), march_c (from
mbist/sram_demo.yml), march_c_prog (programmable, from
mbist/sram_demo_prog.yml), or of the spare chip (tests/fixtures/spare_chip)
march_c_spare and march_c_fixed (mbist/spare.yml, mbist/plain.yml)."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from faultflow.yosys import run_yosys

ROOT = Path(__file__).resolve().parents[2]
CHIP = ROOT / "tests/fixtures/mbist_chip"
COLLARS = ROOT / "tests/fixtures/autombist/collar_spec"
MODEL = CHIP / "sim/input_demo_8x16_scn4m_model.v"
LIBERTY = ROOT / "cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib"
SKY130_MODELS = ROOT / "cells/sky130/sky130_fd_sc_hd.v"

_COLLAR_STUB = """\
import json, shutil, sys
from pathlib import Path

import yaml

collars = Path({collars!r})
args = sys.argv[1:]
with open({log!r}, "a", encoding="utf-8") as log:
    log.write(" ".join(args) + "\\n")
command, target, opts, flags = args[0], Path(args[1]), {{}}, set()
rest = args[2:]
while rest:
    if rest[0] == "--force":
        flags.add(rest.pop(0))
    else:
        opts[rest[0]] = rest[1]
        del rest[:2]
if command == "convert":
    # As autoMBIST's convert: one memory, one controller named mbist.
    config = yaml.safe_load(target.read_text(encoding="utf-8"))
    out = Path(opts["--out"])
    if out.exists() and "--force" not in flags:
        sys.exit(f"{{out}} exists; pass --force")
    memory = config["memory_name"]
    test = opts.get("--algo") or config.get("algo") or "march-c"
    spec = {{
        "name": opts.get("--name", "mbist_top"),
        "memories": {{memory: {{"module": memory, "ports": config["ports"]}}}},
        "controllers": {{"mbist": {{"memories": [memory], "test": test}}}},
    }}
    if "programmable" in config:
        spec["controllers"]["mbist"]["programmable"] = config["programmable"]
    if "redundancy" in config:
        spec["controllers"]["mbist"]["repair"] = config["redundancy"]
    if config.get("memory_has_fixed_geometry"):
        spec["memories"][memory]["memory_has_fixed_geometry"] = True
    out.write_text(yaml.safe_dump(spec, sort_keys=False), encoding="utf-8")
elif command == "generate":
    spec = yaml.safe_load(target.read_text(encoding="utf-8"))
    ((name, controller),) = spec["controllers"].items()
    fixed = any("memory_has_fixed_geometry" in m for m in spec["memories"].values())
    suffix = "_prog" if "programmable" in controller else ""
    suffix = "_spare" if "repair" in controller else "_fixed" if fixed else suffix
    collar = collars / (controller["test"].replace("-", "_") + suffix)
    if not collar.is_dir():
        sys.exit("no collar fixture for test " + controller["test"])
    built = json.loads((collar / "build.json").read_text(encoding="utf-8"))
    want = (built["name"], built["controllers"][0]["name"])
    got = (spec["name"], name)
    if got != want:
        sys.exit(f"the {{collar.name}} fixture is spec {{want}}, not {{got}}")
    shutil.copytree(collar, Path(opts["--out"]), dirs_exist_ok=True)
else:
    sys.exit("autombist: no such command: " + " ".join(args))
"""


def collar_autombist(tmp: Path) -> tuple[str, Path]:
    """A stand-in for autoMBIST's spec flow as mbist-insert runs it, in `tmp`: (its
    command, the log each call is appended to). `convert <config> [--algo A] --out
    S [--name N] [--force]` writes the one-controller spec autoMBIST's convert
    would; `generate S --out OUT` copies the collar_spec fixture of the spec's test
    into OUT, and fails unless the spec's name and controller are the fixture's
    (its wrapper the config's wrapper_module_name). Anything else fails."""
    stub = tmp / "fake_autombist.py"
    log = tmp / "autombist_calls.txt"
    stub.write_text(
        _COLLAR_STUB.format(collars=str(COLLARS), log=str(log)), encoding="utf-8"
    )
    return f"{shlex.quote(sys.executable)} {shlex.quote(str(stub))}", log


def chip_copy(
    tmp: Path,
    spec_edit: Callable[[str], str] = lambda text: text,
    rtl_edit: Callable[[Path], None] | None = None,
    insertion: str = "mbist.yml",
    chip: Path = CHIP,
) -> Path:
    """The fixture chip (`chip`) in `tmp`, its insertion file (`insertion`) running the
    stand-in for autoMBIST (collar_autombist); `spec_edit` and `rtl_edit` change
    the copy. Returns the insertion file."""
    for rel in ("rtl", "macros", "mbist", "sim"):
        shutil.copytree(chip / rel, tmp / rel)
    cmd, _ = collar_autombist(tmp)
    text = (chip / insertion).read_text(encoding="utf-8")
    text = f"autombist_cmd: {json.dumps(cmd)}\n{text}"
    spec = tmp / insertion
    spec.write_text(spec_edit(text), encoding="utf-8")
    if rtl_edit is not None:
        rtl_edit(tmp)
    return spec


# --- playing a BIST program's vectors -------------------------------------------------

# TCK half period in ns against clk's 10 ns period, by TCK:clk speed ratio. With the
# resets released at 25.3 ns, no rising TCK edge of these falls on a clk edge, where
# a synchronizer's sampling would be a race in simulation.
TCK_HALF = {"1:8": 40.0, "1:1": 5.0, "8:1": 0.625, "135:1": 0.037}

# The chip under a program: its functional signals and its instance `dut`, wired to
# clk, rst_n and the TAP's pins.
CHIP_TOP_DUT = """\
    reg [4:0] en = 5'b0;
    reg we = 1'b0;
    reg [3:0] addr = 4'b0;
    reg [7:0] wdata = 8'b0;
    wire [7:0] rdata_core0, rdata_core1, rdata_bank0, rdata_bank1, rdata_top_q;
    chip_top dut (
        .clk(clk), .rst_n(rst_n), .en(en), .we(we), .addr(addr), .wdata(wdata),
        .tck(tck), .tms(tms), .tdi(tdi), .trst_n(trst_n), .tdo(tdo),
        .rdata_core0(rdata_core0), .rdata_core1(rdata_core1),
        .rdata_bank0(rdata_bank0), .rdata_bank1(rdata_bank1),
        .rdata_top_q(rdata_top_q)
    );
"""

_PROGRAM_TB = """\
`timescale 1ns/1ps
module tb;
    reg clk = 1'b0;
    always #5 clk = ~clk;
    // TRST and the chip reset asserted by an edge just after time 0, then held.
    reg rst_n = 1'b1;
    reg trst_n = 1'b1;
    initial begin #1 rst_n = 1'b0; trst_n = 1'b0; end
    reg tck = 1'b0;
    reg tms = 1'b1;
    reg tdi = 1'b0;
    wire tdo;
@DUT@
@DEFPARAMS@
@PROBES@
    integer fd, code, kind, a, b, c, d;
    integer failures = 0;
    initial begin
        fd = $fopen("program.vec", "r");
        #25.3;
        // Both resets released together, just after a clk edge; one TCK edge (TMS
        // low) into Run-Test/Idle.
        trst_n = 1'b1;
        rst_n = 1'b1;
        tms = 1'b0;
        #(`TCK_HALF) tck = 1'b1;
        #(`TCK_HALF) tck = 1'b0;
        while (!$feof(fd)) begin
            code = $fscanf(fd, "%d %d %d %d %d\\n", kind, a, b, c, d);
            if (code == 5 && kind == 0) begin
                tms = a;
                tdi = b;
                #(`TCK_HALF);
                if (d != 0 && tdo !== c) begin
                    failures = failures + 1;
                    $display("MISMATCH read=%0d expected=%0d got=%b", d, c, tdo);
                end
                tck = 1'b1;
                #(`TCK_HALF) tck = 1'b0;
            end else if (code == 5) begin
                repeat (a) @(posedge clk);
                #1;
            end
        end
        $display("RESULT failures=%0d", failures);
@REPORT@
        $finish;
    end
endmodule
"""


@dataclass
class Played:
    failures: int
    mismatches: list[int]  # the reads that failed, 1-based
    lengths: dict[str, int]  # each probed controller's BIST length, in clk cycles
    out: str


def play_jtag_program(
    sources: list[Path],
    vectors: str,
    work: Path,
    *,
    ratio: str = "1:1",
    defparams: str = "",
    probes: dict[str, str] | None = None,
    defines: tuple[str, ...] = (),
    dut: str = CHIP_TOP_DUT,
) -> Played:
    """Play a BIST program's vectors (one line each, as mbist-insert writes them)
    against the fixture chip in `sources`: TRST and the chip reset first, then
    every TCK period and clock run, TDO checked where a read says. `probes` maps
    a memory to its collar's instance (RTL only): each controller's BIST length
    is measured, in clk edges started and not done. `dut` instantiates the chip
    (CHIP_TOP_DUT's form)."""
    lengths = "\n".join(
        f"    integer len_{m} = 0;\n    always @(posedge clk)\n"
        f"        if ({c}.bist_start === 1'b1 && {c}.bist_done === 1'b0)\n"
        f"            len_{m} = len_{m} + 1;"
        for m, c in (probes or {}).items()
    )
    report = (
        '        $display("LENGTH {}", {});'.format(
            " ".join(f"{m}=%0d" for m in probes),
            ", ".join(f"len_{m}" for m in probes),
        )
        if probes
        else ""
    )
    work.mkdir(parents=True, exist_ok=True)
    (work / "program.vec").write_text(vectors, encoding="utf-8")
    tb = (
        _PROGRAM_TB.replace("@DUT@", dut)
        .replace("@DEFPARAMS@", defparams)
        .replace("@PROBES@", lengths)
        .replace("@REPORT@", report)
    )
    (work / "tb.v").write_text(tb, encoding="utf-8")
    binary = work / "sim.vvp"
    compiled = subprocess.run(
        ["iverilog", "-g2012", f"-DTCK_HALF={TCK_HALF[ratio]}", *defines]
        + ["-o", str(binary), "-s", "tb", str(work / "tb.v"), *map(str, sources)],
        capture_output=True,
        text=True,
    )
    assert compiled.returncode == 0, compiled.stderr
    out = subprocess.run(
        ["vvp", "-n", str(binary)], check=True, capture_output=True, text=True, cwd=work
    ).stdout
    result = re.search(r"RESULT failures=(\d+)", out)
    assert result, out
    found = re.search(r"LENGTH (.*)", out)
    return Played(
        int(result.group(1)),
        [int(r) for r in re.findall(r"MISMATCH read=(\d+)", out)],
        (
            {k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", found.group(1))}
            if found
            else {}
        ),
        out,
    )


def gate_verilog(composed_json: Path, work: Path) -> Path:
    """A synthesized (composed) chip netlist as gate-level Verilog, in `work`."""
    gate = work / "gate.v"
    work.mkdir(parents=True, exist_ok=True)
    run_yosys(
        [
            "yosys",
            "-q",
            "-p",
            f"read_liberty -lib {LIBERTY}; read_json {composed_json}; "
            f"write_verilog -noattr {gate}",
        ]
    ).check_returncode()
    return gate
