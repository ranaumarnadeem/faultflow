"""Replay exported scan patterns on the chip's sky130 netlist with the PDK's own cell
models (iverilog): the cycles a tester applies (faultflow.scan.tester_program), every
output a cycle compares checked at its strobe. The chip is the scanned netlist, or with
scan compression or compaction the one scan-compress or scan-compact wrote -- each
pattern's seed on the compression channels and the decompressor's own cells loading
the chains, the unload read on the compactor's channels. A blackbox is a port-only
stub, its outputs unknown on the cells.

FaultFlow's own simulators are the reference everywhere else; this asks whether a real
chip -- whose scan flops' clear and preset act during shift too -- does what the
pattern expects."""

from __future__ import annotations

import json
import subprocess
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from itertools import chain
from pathlib import Path
from typing import Any
from unittest import mock

from faultflow.jtag.verify import port_stubs
from faultflow.scan.stil import write_stil
from faultflow.scan.tester_program import Chip, Cycle, chip_of, pattern_blocks
from stil_expand import expand, model

ROOT = Path(__file__).resolve().parents[2]
MODELS = ROOT / "cells/sky130/sky130_fd_sc_hd.v"


def _escaped(name: str) -> str:
    return f"\\{name} "


def _refs(ports: dict[str, Any]) -> dict[str, str]:
    """Each port bit, by the name a pattern gives it, to its Verilog reference."""
    refs: dict[str, str] = {}
    for name, port in ports.items():
        width = len(port["bits"])
        if width == 1:
            refs[name] = _escaped(name)
        else:
            for index in range(width):
                refs[f"{name}[{index}]"] = f"{_escaped(name)}[{index}]"
    return refs


def bench(
    chip: Chip,
    program: list[Cycle],
    unknown_inputs: Collection[str] = (),
    before: Mapping[int, str] | None = None,
) -> str:
    """A testbench applying `program` to `chip`: per cycle its inputs with the
    clocks at their off levels (chip.clock_off, low by default), each compared
    output displayed at the strobe ("E <cycle> <output> <value>"), then the clocks
    it pulses to the other level and back again, within the cycle (the STIL's
    waveform: a falling-edge flop takes the cycle's inputs).
    `unknown_inputs` (bit names) are X throughout, whatever the program gives
    them. `before`: a statement run before a cycle (its number in the program)."""
    ports = chip.module["ports"]
    refs = _refs(ports)
    lines = ["`timescale 1ns/1ps", "module tb;"]
    for name, port in ports.items():
        width = len(port["bits"])
        vector = f"[{width - 1}:0] " if width > 1 else ""
        if port["direction"] == "input":
            # A clock idling high starts high: no edge before the first cycle.
            start = chip.clock_off.get(name, 0)
            lines.append(f"  reg {vector}{_escaped(name)}= {start};")
        else:
            lines.append(f"  wire {vector}{_escaped(name)};")
    conns = ", ".join(f".{_escaped(n)}({_escaped(n)})" for n in ports)
    lines += [f"  {chip.top} dut({conns});", "  initial begin"]
    lines += [f"    {refs[name]}= 1'bx;" for name in unknown_inputs]
    applied: dict[str, int] = {}
    for number, cycle in enumerate(program):
        if before and number in before:
            lines.append(f"    {before[number]}")
        for name, value in cycle.inputs.items():
            if name in unknown_inputs:
                continue
            if applied.get(name) != value:
                lines.append(f"    {refs[name]}= {value};")
                applied[name] = value
        for clock in chip.clocks:
            lines.append(f"    {refs[clock]}= {chip.clock_off.get(clock, 0)};")
        lines.append("    #5;")
        for name, want in cycle.expect.items():
            if want is not None:
                lines.append(f'    $display("E {number} {name} %b", {refs[name]});')
        pulsed = chip.clocks if cycle.clocks is None else cycle.clocks
        if cycle.pulse:
            for clock in pulsed:
                lines.append(f"    {refs[clock]}= {1 - chip.clock_off.get(clock, 0)};")
            lines.append("    #3;")
            for clock in pulsed:
                lines.append(f"    {refs[clock]}= {chip.clock_off.get(clock, 0)};")
            lines.append("    #2;")
        else:
            lines.append("    #5;")
    lines += ["    $finish;", "  end", "endmodule"]
    return "\n".join(lines) + "\n"


def run(
    chip: Chip,
    testbench: str,
    work: Path,
    blackboxes: set[str],
    models: Path = MODELS,
) -> list[str]:
    """Compile `testbench` with the chip's netlist, the cell models (`models`: the
    design library's, Sky130 HD's by default) and a stub per blackbox; run it; its
    output lines. A flop's output changes a time unit after its clock edge
    (UNIT_DELAY, the Sky130 models' flop and latch delay), every gate's at once:
    the ideal clock FaultFlow grades on -- a flop deeper in an unbalanced clock
    tree (buffers, a clock gate) still takes what its inputs held before the
    edge, as it will once clock-tree synthesis balances it."""
    if chip.netlist is None:
        raise ValueError(
            "the chip's sky130 netlist wasn't written ([scan] run_techmap)"
        )
    work.mkdir(parents=True, exist_ok=True)
    tb = work / "replay_tb.v"
    tb.write_text(testbench, encoding="utf-8")
    stub_file = work / "replay_stubs.v"
    stub_file.write_text(
        port_stubs(chip.module, {chip.instance_prefix + name for name in blackboxes}),
        encoding="utf-8",
    )
    sim = work / "replay.vvp"
    subprocess.run(
        [
            "iverilog",
            "-g2012",
            "-DFUNCTIONAL",
            "-DUNIT_DELAY=#1",
            "-o",
            str(sim),
            str(tb),
            str(chip.netlist.resolve()),
            str(stub_file),
            str(models),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    result = subprocess.run(
        ["vvp", "-n", str(sim)], check=True, capture_output=True, text=True
    )
    return result.stdout.splitlines()


def differences(program: list[Cycle], lines: list[str]) -> list[str]:
    """Each compared output whose value on the cells differs from the cycle's, as
    "pattern P <phase>, cycle C, <output>: expected V, cells W" -- P the pattern
    whose response it is."""
    got: dict[tuple[int, str], str] = {}
    for line in lines:
        if line.startswith("E "):
            _, shown, name, value = line.split()
            got[(int(shown), name)] = value
    differ: list[str] = []
    for number, cycle in enumerate(program):
        owner, what = cycle.pattern, cycle.phase
        if cycle.unloading is not None and cycle.unloading != cycle.pattern:
            owner, what = cycle.unloading, f"unload (pattern {cycle.pattern}'s load)"
        for name, want in cycle.expect.items():
            if want is None:
                continue
            have = got.get((number, name), "")
            if have != str(want):
                differ.append(
                    f"pattern {owner} {what}, cycle {number}, {name}: "
                    f"expected {want}, cells {have}"
                )
    return differ


def _models(cfg: Any) -> Path:
    """The cell models of the design's library (its [simulation] verilog_models)."""
    models = Path(getattr(cfg, "verilog_models", None) or MODELS)
    return models if models.is_absolute() else ROOT / models


def replay_on_cells(
    cfg: Any,
    patterns_path: Path,
    work: Path,
    *,
    unknown_inputs: Collection[str] = (),
) -> list[str]:
    """Every exported pattern, one after another from power-up, on the chip's
    cells, a run for both fault models' two-clock ones first (pattern_blocks), both
    ways a tester applies them: each pattern alone, as FaultFlow
    grades it, and each load overlapping the unload before. Each compared output
    that differs (differences) -- an X one included; empty when every one
    matches. `unknown_inputs` are X all along: a wrapped block's INTEST
    environment. The STIL write-patterns makes of each must be those cycles too
    (stil_problems)."""
    from faultflow.scan.cell_map import resolve_scan_cell_map
    from faultflow.wrap.serial import for_patterns

    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    patterns = json.loads(patterns_path.read_text(encoding="utf-8"))
    # WS_EXTEST's patterns shift the chip's serial chain, WSI to WSO.
    cell_map = json.loads(resolve_scan_cell_map(cfg).read_text(encoding="utf-8"))
    manifest = for_patterns(manifest, patterns, cell_map)
    chip = chip_of(manifest)
    problems: list[str] = []
    for overlap in (False, True):
        blocks = pattern_blocks(chip, patterns, overlap=overlap)
        program = list(chain.from_iterable(blocks.values()))
        where = work / ("overlapped" if overlap else "alone")
        testbench = bench(chip, program, unknown_inputs)
        lines = run(chip, testbench, where, set(cfg.blackbox_instances), _models(cfg))
        mode = "overlapped: " if overlap else ""
        problems += [mode + p for p in differences(program, lines)]
        problems += [mode + p for p in stil_problems(manifest, chip, blocks, where)]
    return problems


def stil_problems(
    manifest: dict[str, Any],
    chip: Chip,
    blocks: Mapping[str, Sequence[Cycle]],
    work: Path,
) -> list[str]:
    """What is wrong with the STIL of the pattern `blocks`: expanded by STIL's rules
    it must give exactly the cycles replayed on the cells, whichever signal states a
    reader gives a procedure (stil_expand.expand), and an independent parser
    (Semi-ATE-STIL) must take it."""
    text = write_stil(chip, blocks, chains=manifest.get("chains", []))
    work.mkdir(parents=True, exist_ok=True)
    path = work / "patterns.stil"
    path.write_text(text, encoding="utf-8")
    problems: list[str] = []
    wanted = model(list(chain.from_iterable(blocks.values())))
    for inherit in (False, True):
        expanded = expand(text, inherit=inherit)
        if expanded == wanted:
            continue
        first = next(
            (n for n, (a, b) in enumerate(zip(expanded, wanted)) if a != b),
            min(len(expanded), len(wanted)),
        )
        reading = "inheriting" if inherit else "own"
        problems.append(
            f"STIL ({reading} procedure states) cycle {first} of {len(expanded)} "
            f"(the model has {len(wanted)}): "
            f"{expanded[first] if first < len(expanded) else None} != "
            f"{wanted[first] if first < len(wanted) else None}"
        )
    parsed = parser_verdict(path)
    if parsed:
        problems.append(f"Semi-ATE-STIL: {parsed}")
    return problems


def parser_verdict(path: Path) -> str:
    """Semi-ATE-STIL's error for the STIL at `path`, empty when it takes it. The
    parser is a test dependency (requirements-dev.txt; the Nix check packages
    it), so without it a replay fails rather than skip the check."""
    try:
        from Semi_ATE.STIL.parsers.STILParser import (  # type: ignore[import-untyped]
            STILParser,
        )
        from Semi_ATE.STIL.parsers.WFCUtils import (  # type: ignore[import-untyped]
            WFCUtils,
        )
    except ImportError as error:
        raise RuntimeError(
            f"the STIL check needs Semi-ATE-STIL and lark ({error}): "
            "pip install -r requirements-dev.txt"
        ) from error
    parser = STILParser(str(path))
    parser.parse_syntax()
    if parser.err_msg == "":
        # Semi-ATE-STIL 0.3.2 crashes on a `#` for one signal (a one-signal "_pi") in
        # a condition before a procedure's first vector: it looks the signal up among
        # last waveform characters it wasn't given. A wider group's `##` skips that
        # lookup, so give it unknown ones and it takes the one signal the same way.
        collect = WFCUtils.collect_sig2wfc

        def collect_sig2wfc(*arguments: Any) -> Any:
            return collect(*arguments, defaultdict(lambda: ["?"]), {})

        with mock.patch.object(WFCUtils, "collect_sig2wfc", collect_sig2wfc):
            parser.parse_semantic()  # always returns None: the verdict is err_msg
    if parser.is_parsing_done and parser.err_msg == "":
        return ""
    return str(parser.err_msg).strip() or "not parsed"
