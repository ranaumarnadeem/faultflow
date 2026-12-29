"""The tester cycles as a Verilog testbench: the patterns the STIL holds, for a
simulator.

Three files. ``tb.v`` drives the chip's pins, compares every bit a cycle compares at
its strobe, prints each mismatch by pattern, phase, cycle, shift and pin, and ends in a
line PASS or FAIL. ``tb.dat`` holds the cycles, a word each, which it reads with
``$readmemh``. ``tb.sh`` compiles and runs them in Icarus Verilog with the chip's
netlist and its library's cell models; the testbench itself is plain Verilog, for any
simulator.

Times are the STIL's (:mod:`faultflow.scan.timing`). Gates take no time: this checks the
patterns, not the chip's speed. A flop's output changes :data:`FLOP_DELAY_NS` after its
clock edge, so that one it feeds still takes the old value."""

from __future__ import annotations

import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from faultflow.scan.errors import ScanError
from faultflow.scan.tester_program import Chip, Cycle, compared_shifts
from faultflow.scan.timing import CycleTiming, Timing

FLOP_DELAY_NS = "0.01"
# Mismatches printed; all are counted.
PRINTED = 100
_PHASES = ("setup", "preamble", "chain_test", "load", "launch", "capture", "unload")


@dataclass(frozen=True)
class Testbench:
    verilog: str
    data: str
    cycles: int
    compares: int

    # pytest collects classes named Test*.
    __test__ = False


def _name(name: str) -> str:
    """A Verilog escaped identifier: it ends at the space."""
    return f"\\{name} "


def _wire(name: str) -> str:
    """The testbench's wire on a pin: no name of the testbench's own has a dot."""
    return _name(f"pin.{name}")


def bench_module(chip: Chip) -> str:
    """The testbench's module, not the chip's name."""
    return "tb" if chip.top != "tb" else "faultflow_tb"


def _refs(chip: Chip) -> dict[str, str]:
    """Each port bit, as patterns name it, to its Verilog reference."""
    refs: dict[str, str] = {}
    for name, port in chip.module["ports"].items():
        width = len(port["bits"])
        if width == 1:
            refs[name] = _wire(name)
        else:
            for i in range(width):
                refs[f"{name}[{i}]"] = f"{_wire(name)}[{i}]"
    return refs


def _pulses(at: CycleTiming, clocks: Sequence[str]) -> list[str]:
    """What follows the strobe: each pulsed clock's two edges, then the cycle's end."""
    edges: dict[int, list[str]] = {}
    for i, clock in enumerate(clocks):
        rise, fall = at.of(clock)
        for time in (rise, fall):
            edges.setdefault(time, []).append(f"clk[{i}] = clk[{i}] ^ pulse[{i}];")
    lines, now = [], at.strobe
    for time in sorted(edges):
        lines.append(f"#{time - now};")
        lines += edges[time]
        now = time
    return [*lines, f"#{at.period - now};"]


def write_testbench(
    chip: Chip,
    blocks: Mapping[str, Sequence[Cycle]],
    timing: Timing,
    *,
    data_name: str,
    dump_name: str,
    stubs: str = "",
    note: str = "",
) -> Testbench:
    """`blocks`: the pattern blocks (tester_program.pattern_blocks, a chain test
    first), applied one after another. `note`: a line for its head. `stubs`: modules the
    netlist needs and nothing gives, a blackbox's."""
    program = [cycle for block in blocks.values() for cycle in block]
    timings = [at for block in blocks.values() for at in timing.of_cycles(block)]
    if not program:
        raise ScanError("no cycles to write a testbench of")
    refs = _refs(chip)
    top = bench_module(chip)
    clocks = list(chip.clocks)
    inputs = [name for name in chip.inputs if name not in clocks]
    outputs = chip.outputs
    tables = {at: i for i, at in enumerate(dict.fromkeys(timings))}

    values = dict.fromkeys(inputs, 0)
    words = []
    compares = 0
    # Fields from the word's low end, with their widths.
    fields = [
        ("pattern", 32),
        ("owner", 32),
        ("shift", 32),
        ("phase", 4),
        ("timing", 8),
        ("pulse", len(clocks) or 1),
        ("mask", len(outputs) or 1),
        ("wanted", len(outputs) or 1),
        ("drive", len(inputs) or 1),
    ]
    if len(tables) > 256:
        raise ScanError("more than 256 cycle timings")
    for cycle, at, shift in zip(program, timings, compared_shifts(program)):
        values.update({n: int(v) for n, v in cycle.inputs.items() if n in values})
        pulsed = clocks if cycle.clocks is None else cycle.clocks
        given = {
            "pattern": cycle.pattern,
            # Whose response it compares: in a load, the pattern before's.
            "owner": cycle.pattern if cycle.unloading is None else cycle.unloading,
            "shift": shift or 0,
            "phase": _PHASES.index(cycle.phase),
            "timing": tables[at],
            "pulse": sum(
                1 << i for i, c in enumerate(clocks) if cycle.pulse and c in pulsed
            ),
            "mask": 0,
            "wanted": 0,
            "drive": sum(values[name] << i for i, name in enumerate(inputs)),
        }
        for i, name in enumerate(outputs):
            wanted = cycle.expect.get(name)
            if wanted is not None:
                given["mask"] |= 1 << i
                given["wanted"] |= int(wanted) << i
                compares += 1
        word = at_bit = 0
        for field, width in fields:
            word |= given[field] << at_bit
            at_bit += width
        words.append(word)
    width = sum(w for _, w in fields)
    data = "".join(f"{word:0{(width + 3) // 4}x}\n" for word in words)

    def vector(names: Sequence[str]) -> str:
        """The bits, the first the lowest."""
        return ", ".join(refs[name] for name in reversed(names))

    at_ = 0
    slices = []
    for field, w in fields:
        slices.append(f"      {field} = word[{at_ + w - 1}:{at_}];")
        at_ += w
    idle = "".join(str(int(chip.clock_off.get(c, 0))) for c in reversed(clocks))
    lines = [
        f"// FaultFlow: {chip.top}, the tester cycles of its scan patterns.",
        f"// Run it with +dump to write {dump_name}; the cycles are in {data_name}.",
        *([f"// {note}"] if note else []),
        "`timescale 1ps/1ps",
        f"module {top};",
    ]
    for name, port in chip.module["ports"].items():
        bits = len(port["bits"])
        size = f"[{bits - 1}:0] " if bits > 1 else ""
        lines.append(f"  wire {size}{_wire(name)};")
    lines += [
        f"  localparam CYCLES = {len(program)};",
        f"  reg [{width - 1}:0] cycles [0:CYCLES - 1];",
        f"  reg [{width - 1}:0] word;",
        *(
            f"  reg [{w - 1}:0] {field}{' = 0' if field == 'drive' else ''};"
            for field, w in fields
        ),
        f"  reg [{max(len(outputs), 1) - 1}:0] wrong;",
        "  reg [8*10:1] phase_name;",
        "  reg fail = 0;",
        "  integer cycle, i, compares, mismatches;",
    ]
    if clocks:
        lines += [
            f"  reg [{len(clocks) - 1}:0] clk = {len(clocks)}'b{idle};",
            f"  assign {{{vector(clocks)}}} = clk;",
        ]
    if inputs:
        lines.append(f"  assign {{{vector(inputs)}}} = drive;")
    if outputs:
        lines.append(f"  wire [{len(outputs) - 1}:0] seen = {{{vector(outputs)}}};")
    else:
        lines.append("  wire [0:0] seen = 0;")
    conns = ", ".join(f".{_name(n)}({_wire(n)})" for n in chip.module["ports"])
    lines += [
        f"  {_name(chip.top)}dut ({conns});",
        "",
        "  task pin;  // print an output's name",
        "    input integer index;",
        "    case (index)",
        *(f'      {i}: $write("{name}");' for i, name in enumerate(outputs)),
        '      default: $write("?");',
        "    endcase",
        "  endtask",
        "",
        "  task compare;",
        "    begin",
        "      wrong = (seen ^ wanted) & mask;",
        f"      for (i = 0; i < {len(outputs)}; i = i + 1) begin",
        "        if (mask[i]) compares = compares + 1;",
        "        if (wrong[i] !== 1'b0) begin",
        "          mismatches = mismatches + 1;",
        "          fail = 1;",
        f"          if (mismatches <= {PRINTED}) begin",
        '            $write("MISMATCH pattern %0d ", owner);',
        "            if (owner != pattern)",
        '              $write("unload, in pattern %0d\'s ", pattern);',
        '            $write("%0s, cycle %0d, ", phase_name, cycle);',
        f"            if (phase != {_PHASES.index('capture')})",
        '              $write("shift %0d, ", shift);',
        "            pin(i);",
        '            $display(": expected %b, got %b", wanted[i], seen[i]);',
        "          end",
        "        end",
        "      end",
        "    end",
        "  endtask",
        "",
        "  initial begin",
        '    if ($test$plusargs("dump")) begin',
        f'      $dumpfile("{dump_name}");',
        f"      $dumpvars(0, {top});",
        "    end",
        f'    $readmemh("{data_name}", cycles);',
        "    compares = 0;",
        "    mismatches = 0;",
        "    for (cycle = 0; cycle < CYCLES; cycle = cycle + 1) begin",
        "      word = cycles[cycle];",
        *slices,
        "      case (phase)",
        *(f'        {i}: phase_name = "{p}";' for i, p in enumerate(_PHASES)),
        "      endcase",
        "      case (timing)",
    ]
    for at, i in tables.items():
        lines.append(f"        {i}: begin")
        body = [f"#{at.strobe} compare;", *_pulses(at, clocks)]
        lines += [f"          {statement}" for statement in body]
        lines.append("        end")
    lines += [
        "      endcase",
        "      fail = 0;",
        "    end",
        f"    if (mismatches == 0 && compares == {compares})",
        '      $display("PASS: %0d compares in %0d cycles", compares, CYCLES);',
        "    else",
        '      $display("FAIL: %0d of %0d compares wrong", mismatches, compares);',
        "    $finish;",
        "  end",
        "endmodule",
    ]
    if stubs:
        lines += ["", "// The blackboxes: their outputs are unknown.", stubs.rstrip()]
    text = "\n".join(lines) + "\n"
    return Testbench(text, data, len(program), compares)


def iverilog_script(
    testbench: Path, netlist: Path, models: Path | None, *, top: str = "tb"
) -> str:
    """A shell script that compiles and runs the testbench beside it; its status is the
    testbench's verdict. Its arguments go to the simulation: ``+dump``."""
    files = [testbench.name, str(netlist.resolve())]
    if models is not None:
        files.append(str(models.resolve()))
    out = f"{testbench.stem}.vvp"
    command = [
        "iverilog",
        "-g2005",
        "-DFUNCTIONAL",
        # The Sky130 models' flop delay, in their ns; another library's have their own.
        f"-DUNIT_DELAY=#{FLOP_DELAY_NS}",
        "-s",
        top,
        "-o",
        out,
        *files,
    ]
    quoted = " ".join(shlex.quote(word) for word in command)
    log = shlex.quote(f"{testbench.stem}.log")
    return (
        "#!/bin/sh\n"
        f"# Run {testbench.name} in Icarus Verilog. +dump writes a waveform.\n"
        'cd "$(dirname "$0")" || exit 2\n'
        f"{quoted} || exit 2\n"
        f'vvp -n {shlex.quote(out)} "$@" > {log}\n'
        f"cat {log}\n"
        f"grep -q '^PASS' {log}\n"
    )
