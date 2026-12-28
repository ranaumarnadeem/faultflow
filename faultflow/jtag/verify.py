"""``ff.py jtag --verify``: replay the TCK program on the techmapped gate-level netlist
in Icarus Verilog -- four-state, with the PDK's cell models -- and require TDO to be the
golden value, never X or Z, at every shift, and every output pin a version 2 program
checks to read what it expects.

An independent check of both the X-isolation proof and the two-valued golden run: every
flop starts at X here, and each blackboxed cell is a port-only stub whose outputs float.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

from faultflow.config import FaultflowConfig
from faultflow.jtag.grade import driven_columns
from faultflow.jtag.program import TckProgram
from faultflow.jtag.xcheck import JtagSetup


class JtagVerifyError(RuntimeError):
    """The gate-level replay disagrees with the golden TDO, or can't run."""


def _escaped(name: str) -> str:
    return name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", name) else f"\\{name} "


def _bit_ref(port: str, index: int, width: int, offset: int) -> str:
    return _escaped(port) if width == 1 else f"{_escaped(port)}[{index + offset}]"


def _port_ref(module: Mapping[str, Any], bit: str) -> str:
    """The Verilog reference of port bit ``bit`` ("name" or "name[i]", i its position
    in the port)."""
    ports = module.get("ports", {})
    if bit in ports:
        return _escaped(bit)
    name, index = bit[:-1].rsplit("[", 1)
    port = ports[name]
    return _bit_ref(
        name, int(index), len(port["bits"]), int(port.get("offset", 0) or 0)
    )


def port_stubs(module: Mapping[str, Any], blackbox: set[str]) -> str:
    """A port-only module for each blackboxed cell type: its outputs float (Z). It has
    every pin and parameter any instance of the type connects or overrides."""
    ports: dict[str, dict[str, str]] = {}
    params: dict[str, dict[str, None]] = {}
    for instance, cell in module.get("cells", {}).items():
        if instance not in blackbox:
            continue
        cell_type = str(cell["type"]).lstrip("\\")
        for pin, bits in cell.get("connections", {}).items():
            direction = cell.get("port_directions", {}).get(pin, "input")
            width = f"[{len(bits) - 1}:0] " if len(bits) > 1 else ""
            ports.setdefault(cell_type, {}).setdefault(
                pin, f"    {direction} wire {width}{_escaped(pin)}"
            )
        # The values don't matter to a stub.
        params.setdefault(cell_type, {}).update(
            dict.fromkeys(cell.get("parameters", {}))
        )
    stubs = []
    for cell_type, pins in ports.items():
        declared = ", ".join(f"parameter {_escaped(p)} = 0" for p in params[cell_type])
        header = f"module {_escaped(cell_type)}" + (
            f" #({declared})" if declared else ""
        )
        stubs.append(header + " (\n" + ",\n".join(pins.values()) + "\n);\nendmodule\n")
    return "\n".join(stubs)


def _rows(program: TckProgram, setup: JtagSetup) -> list[str]:
    """One row per TCK period: each driven input's value, then whether it shifts."""
    columns = list(driven_columns(program, setup).values())
    return [
        "".join(column[i] for column in columns) + program.shift[i]
        for i in range(len(program))
    ]


def _testbench(
    module: Mapping[str, Any], top: str, program: TckProgram, setup: JtagSetup
) -> str:
    ports = setup.ports
    columns = driven_columns(program, setup)
    decls: list[str] = []
    conns: list[str] = []
    holds: list[str] = []
    for name, port in module.get("ports", {}).items():
        width = len(port.get("bits", []))
        offset = int(port.get("offset", 0) or 0)
        kind = "reg" if port.get("direction") == "input" else "wire"
        rng = f"[{width - 1 + offset}:{offset}] " if width > 1 else ""
        decls.append(f"    {kind} {rng}{_escaped(name)};")
        conns.append(f"        .{_escaped(name)}({_escaped(name)})")
        if port.get("direction") != "input":
            continue
        for index in range(width):
            bit = name if width == 1 else f"{name}[{index}]"
            if bit in setup.holds:
                holds.append(
                    f"        {_bit_ref(name, index, width, offset)} = "
                    f"1'b{setup.holds[bit]};"
                )
    # An inout pad: a tri-state buffer of the testbench's own drives it, the tester's
    # value where its enable is 1 -- the same two columns the simulator's tester driver
    # takes (faultflow.jtag.grade.driven_columns).
    testers: dict[str, str] = {}
    for k, (_pin, pad, value, enable) in enumerate(setup.inouts):
        decls.append(f"    reg tester_value_{k}, tester_enable_{k};")
        decls.append(
            f"    assign {_port_ref(module, pad)} = tester_enable_{k} ? "
            f"tester_value_{k} : 1'bz;"
        )
        testers[value], testers[enable] = f"tester_value_{k}", f"tester_enable_{k}"
    decl_text = "\n".join(decls)
    conn_text = ",\n".join(conns)
    hold_text = "\n".join(holds)
    driven = ", ".join(testers.get(name) or _port_ref(module, name) for name in columns)
    last = len(columns)
    tck = _escaped(ports.tck)
    pins = [bit for _, bit in setup.observe] + [pad for _, pad, _, _ in setup.inouts]
    show = ""
    if pins:
        values = ", ".join(_port_ref(module, bit) for bit in pins)
        formats = "%b" * len(pins)
        show = f'\n            $display("PINS %0d {formats}", i, {values});'
    # A clock run comes with TCK low, before the period's inputs change.
    pulses: dict[int, list[str]] = {}
    for run in program.runs:
        clock = _port_ref(module, run.clock)
        pulses.setdefault(run.before, []).append(
            f"                    repeat ({run.count}) begin\n"
            f"                        {clock} = 1'b1;\n"
            f"                        #5 {clock} = 1'b0;\n"
            f"                        #5;\n"
            f"                    end\n"
        )
    run_text = ""
    if pulses:
        items = "".join(
            f"                {period}: begin\n{''.join(loops)}                end\n"
            for period, loops in pulses.items()
        )
        run_text = f"\n            case (i)\n{items}            endcase"
    # Each row: TMS, TDI, TRST_N, the program's input pins (and a pulsed chip reset)
    # for the period, then whether it's a shift (sampled).
    return f"""`timescale 1ns/1ps
module faultflow_jtag_tb;
{decl_text}
    {_escaped(top)} dut (
{conn_text}
    );
    reg [{last}:0] jtag_rows [0:{len(program) - 1}];
    integer i;
    initial begin
        $readmemb("jtag_program.mem", jtag_rows);
{hold_text}
        for (i = 0; i < {len(program)}; i = i + 1) begin
            // TCK falls, and a falling-edge flop takes what settled before.
            {tck} = 1'b0;
            #1;{run_text}
            {{{driven}}} = jtag_rows[i][{last}:1];
            #9;
            if (jtag_rows[i][0]) $display("TDO %0d %b", i, {_escaped(ports.tdo)});{show}
            {tck} = 1'b1;
            #10;
        end
        $finish;
    end
endmodule
"""


def verify_on_gate_level(
    cfg: FaultflowConfig,
    manifest: Mapping[str, Any],
    program: TckProgram,
    setup: JtagSetup,
    golden: Sequence[int | None],
) -> None:
    sky = manifest.get("sky130_verilog")
    if not isinstance(sky, str) or not Path(sky).exists():
        raise JtagVerifyError(
            "--verify needs the techmapped gate-level netlist: run 'ff.py scan-techmap'"
        )
    models = cfg.verilog_models
    if models is not None and not models.is_absolute() and not models.exists():
        models = Path(__file__).resolve().parents[2] / models  # repo-relative default
    if models is None or not models.exists():
        raise JtagVerifyError(
            "--verify needs [simulation] verilog_models (the PDK models)"
        )
    top = str(manifest["top"])
    data = json.loads(Path(str(manifest["generic_json"])).read_text(encoding="utf-8"))
    replay_on_gate_level(
        Path(sky),
        data["modules"][top],
        top,
        program,
        setup,
        golden,
        models=models,
        blackbox=set(cfg.blackbox_instances),
    )


def replay_on_gate_level(
    netlist: Path,
    module: Mapping[str, Any],
    top: str,
    program: TckProgram,
    setup: JtagSetup,
    golden: Sequence[int | None],
    *,
    models: Path,
    blackbox: set[str],
) -> None:
    """Play ``program`` on the gate-level Verilog ``netlist`` (``module``: its top, from
    the netlist's JSON) with the PDK ``models`` and each ``blackbox`` instance a
    port-only stub, and require TDO to be ``golden`` at every shift."""
    stdout = play_on_gate_level(
        netlist, module, top, program, setup, models=models, blackbox=blackbox
    )
    seen = tdo_samples(stdout)
    periods = program.shift_periods()
    if [p for p, _ in seen] != periods:
        raise JtagVerifyError(
            f"the gate-level replay sampled {len(seen)} shifts, the program has "
            f"{len(periods)}:\n{stdout[-2000:]}"
        )
    for (period, value), expected in zip(seen, golden):
        if expected is None:
            continue  # unknown (the X engine): compared nowhere
        if value not in ("0", "1") or int(value) != expected:
            raise JtagVerifyError(
                f"gate-level TDO is {value} at TCK period {period} (test "
                f"{program.test_of(period)}); the two-valued golden run says {expected}"
            )
    _check_pins(stdout, program, setup)


def tdo_samples(stdout: str) -> list[tuple[int, str]]:
    """The (TCK period, TDO) the testbench printed, one a shift."""
    return [
        (int(m.group(1)), m.group(2))
        for m in re.finditer(r"^TDO (\d+) (\S+)$", stdout, flags=re.MULTILINE)
    ]


def play_on_gate_level(
    netlist: Path,
    module: Mapping[str, Any],
    top: str,
    program: TckProgram,
    setup: JtagSetup,
    *,
    models: Path,
    blackbox: set[str],
    sources: Sequence[Path] = (),
) -> str:
    """The testbench's output for ``program`` on ``netlist``; ``sources`` are further
    Verilog files (a memory's model, in place of its stub)."""
    for tool in ("iverilog", "vvp"):
        if shutil.which(tool) is None:
            raise JtagVerifyError(f"--verify needs {tool} on PATH")
    rows = _rows(program, setup)
    with tempfile.TemporaryDirectory(prefix="faultflow-jtag-verify-") as tmp:
        work = Path(tmp)
        (work / "jtag_program.mem").write_text("\n".join(rows) + "\n", encoding="utf-8")
        tb = work / "tb.v"
        tb.write_text(_testbench(module, top, program, setup), encoding="utf-8")
        stubs = work / "stubs.v"
        stubs.write_text(port_stubs(module, blackbox), encoding="utf-8")
        sim = work / "sim.vvp"
        compiled = subprocess.run(
            [
                "iverilog",
                "-g2012",
                "-DFUNCTIONAL",
                # A flop's output changes a time unit after its clock edge, so a flop
                # deeper in a clock tree takes what its inputs held before the edge:
                # the ideal clock the golden run is on.
                "-DUNIT_DELAY=#1",
                "-o",
                str(sim),
                str(tb),
                str(netlist),
                str(stubs),
                str(models),
                *map(str, sources),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if compiled.returncode != 0:
            errors = [
                line
                for line in compiled.stderr.splitlines()
                if "error" in line.lower() or "syntax" in line.lower()
            ]
            raise JtagVerifyError(
                "iverilog failed:\n"
                + "\n".join(errors[:20] or [compiled.stderr[-2000:]])
            )
        run = subprocess.run(
            ["vvp", "-n", str(sim)],
            capture_output=True,
            text=True,
            check=False,
            cwd=work,
        )
    if run.returncode != 0:
        raise JtagVerifyError(f"vvp failed:\n{run.stdout[-1000:]}{run.stderr[-1000:]}")
    return run.stdout


def _check_pins(stdout: str, program: TckProgram, setup: JtagSetup) -> None:
    """Every output pin and inout pad the program checks reads what it expects where it
    cares."""
    names = [name for name, _ in setup.observe] + [pin for pin, *_ in setup.inouts]
    if not names:
        return
    rows = {
        int(m.group(1)): m.group(2)
        for m in re.finditer(r"^PINS (\d+) (\S+)$", stdout, flags=re.MULTILINE)
    }
    if len(rows) != len(program):
        raise JtagVerifyError(
            f"the gate-level replay sampled the pins in {len(rows)} of "
            f"{len(program)} periods"
        )
    pins = {p.name: p for p in program.pins if p.direction != "input"}
    for period, values in rows.items():
        for name, value in zip(names, values):
            pin = pins[name]
            if pin.care[period] == "1" and value != pin.value[period]:
                raise JtagVerifyError(
                    f"gate-level pin {name} is {value} at TCK period {period} (test "
                    f"{program.test_of(period)}); the program expects "
                    f"{pin.value[period]}"
                )
