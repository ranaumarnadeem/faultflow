"""A tester program replayed on the chip a tester connects to, on FaultFlow's own
simulator.

``scan.tester_program.cycles`` gives the cycles a tester applies to a chip -- the
composed netlist once scan compression or compaction is inserted, its decompressor
and compactor included, which the scan grade never simulates (it grades the core).
This runs those cycles on that netlist, fault-free, and compares every output a cycle
compares with what the pattern says: the product-level check that the cycles a tester
gets are the cycles FaultFlow graded. The same cycles replay on sky130 cells with
iverilog in the tests; this needs only the C++ core.

A cycle is two rows of the sequence simulator: its inputs with every scan clock at
its off level (outputs are compared here), then, if it pulses, the pulsed clocks at
the other level -- the iverilog bench's cycle, a falling-edge flop taking the cycle's
inputs.

Two-valued: every flop starts at 0 and then at 1, and a compared output has to match
in both -- as on the cells, where an unknown power-up value that reaches a compared
output is a mismatch."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from faultflow.scan.errors import ScanError
from faultflow.scan.tester_program import Chip, Cycle, chip_of, cycles


def sim_rows(
    chip: Chip, program: Sequence[Cycle]
) -> tuple[list[list[bool]], list[bool], list[str], list[int]]:
    """`program` as the sequence simulator takes it: (rows, sample flags, the outputs
    observed, the program index of each sampled cycle). An input a cycle doesn't set
    keeps its value, as on the bench."""
    order = chip.inputs
    values = dict.fromkeys(order, False)
    off = {clock: bool(chip.clock_off.get(clock, 0)) for clock in chip.clocks}
    unknown = [name for name in chip.clocks if name not in values]
    if unknown:
        raise ScanError(f"the chip has no scan clock input {', '.join(unknown)}")
    observed = sorted(
        {port for c in program for port, v in c.expect.items() if v is not None}
    )
    rows: list[list[bool]] = []
    sample: list[bool] = []
    sampled: list[int] = []

    def row(clocks: Mapping[str, bool]) -> list[bool]:
        return [bool(clocks[n]) if n in clocks else values[n] for n in order]

    for number, cycle in enumerate(program):
        for name, value in cycle.inputs.items():
            if name in values:
                values[name] = bool(value)
        compared = any(v is not None for v in cycle.expect.values())
        rows.append(row(off))
        sample.append(compared)
        if compared:
            sampled.append(number)
        if cycle.pulse:
            pulsed = chip.clocks if cycle.clocks is None else cycle.clocks
            on = {c: (not off[c] if c in pulsed else off[c]) for c in chip.clocks}
            rows.append(row(on))
            sample.append(False)
    return rows, sample, observed, sampled


def replay_program(
    core: Any,
    chip: Chip,
    program: Sequence[Cycle],
    cell_map: str | Path,
    *,
    unsupported: str = "fail",
    blackbox_instances: Sequence[str] = (),
) -> list[str]:
    """What differs between `program`'s expectations and the chip (its netlist,
    `chip.json_path`) simulated fault-free from all-0 and from all-1 flops: one line per
    compared output, "pattern 3 unload, cycle 41, scan_out_1: expected 1, chip 0".
    `blackbox_instances` are the design's, named as in the scanned design; the chip's
    instance prefix is added. Empty when every one matches."""
    if chip.json_path is None:
        raise ScanError("the chip's netlist wasn't written: nothing to replay on")
    rows, sample, observed, sampled = sim_rows(chip, program)
    if not observed:
        return []
    prefixed = [f"{chip.instance_prefix}{name}" for name in blackbox_instances]
    golden: list[list[list[bool]]] = []
    for initial in (False, True):
        result = core.simulate_sequence_faults(
            str(chip.json_path),
            str(cell_map),
            list(chip.inputs),
            rows,
            sample,
            observed,
            [],
            unsupported,
            prefixed,
            1,
            False,
            initial,
        )
        golden.append([list(r) for r in result["golden"]])
    problems: list[str] = []
    column = {port: k for k, port in enumerate(observed)}
    for at, number in enumerate(sampled):
        cycle = program[number]
        for port, wanted in cycle.expect.items():
            if wanted is None:
                continue
            got = {int(g[at][column[port]]) for g in golden}
            if got == {int(wanted)}:
                continue
            seen = (
                str(next(iter(got)))
                if len(got) == 1
                else "0 or 1 (it depends on the flops' power-up state)"
            )
            problems.append(
                f"pattern {cycle.pattern} {cycle.phase}, cycle {number}, {port}: "
                f"expected {wanted}, chip {seen}"
            )
    return problems


def replay_patterns(
    core: Any,
    manifest: Mapping[str, Any],
    patterns: Sequence[Mapping[str, Any]],
    cell_map: str | Path,
    *,
    unsupported: str = "fail",
    blackbox_instances: Sequence[str] = (),
    overlap: bool = False,
) -> list[str]:
    """Every exported pattern, one after another from power-up, on the chip the scan
    manifest describes (:func:`replay_program` on tester_program.cycles): each
    pattern alone as FaultFlow grades it, or `overlap`ped, each load unloading the
    pattern before, as a tester applies them. A WS_EXTEST pattern shifts the chip's
    serial chain (wrap.serial.for_patterns)."""
    from faultflow.wrap.serial import for_patterns

    cells = json.loads(Path(cell_map).read_text(encoding="utf-8"))
    chip = chip_of(for_patterns(dict(manifest), list(patterns), cells))
    program = cycles(chip, patterns, overlap=overlap)
    return replay_program(
        core,
        chip,
        program,
        cell_map,
        unsupported=unsupported,
        blackbox_instances=blackbox_instances,
    )
