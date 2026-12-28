"""A tester program played on FaultFlow's own simulator: the nets asked for, in every
step: the good chip, and the chip with one fault.

A cycle (:mod:`faultflow.scan.tester_program`) is its inputs with every clock at its off
level, then a step for each clock edge, at the times :mod:`faultflow.scan.timing` gives.
The outputs a cycle compares are those of its first step.

The fault acts when it acts in the grade that credits it (scan_pattern_sim.hpp,
ScanProtocolFaultRequest): not in the setup, the preamble or the load, which FaultFlow
takes as fault-free. A stuck-at acts from the launch or the capture through the unload,
a transition only in the capture. Of a launch-on-capture pattern, a stuck-at on a scan
flop's data, clear or preset pin leaves the unload alone. A load that also unloads the
pattern before runs with the fault, as on the chip, and so does a chain test: a
transition fault's net, which it shifts slowly, is taken as stuck."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from faultflow.scan.chain_test import CHAIN_TEST
from faultflow.scan.errors import ScanError
from faultflow.scan.tester_program import Chip, Cycle
from faultflow.scan.timing import CycleTiming, Timing

STUCK_AT = {"sa0": 0, "sa1": 1}
TRANSITION = {"str": 0, "stf": 1}  # late to rise: still 0 at the capture


@dataclass(frozen=True)
class Fault:
    """``net``: its site's compiled net. ``at_flop_data``: on a scan flop's data, clear
    or preset pin."""

    net: int
    kind: str
    at_flop_data: bool = False

    @property
    def stuck(self) -> int:
        return {**STUCK_AT, **TRANSITION}[self.kind]


@dataclass
class Steps:
    """The program as the simulator takes it. ``time`` of each step, in ps; ``first``
    step of each cycle; ``active``: whether the fault acts in it."""

    rows: list[list[bool]] = field(default_factory=list)
    time: list[int] = field(default_factory=list)
    active: list[bool] = field(default_factory=list)
    first: list[int] = field(default_factory=list)
    start: list[int] = field(default_factory=list)  # each cycle's start, in ps
    timing: list[CycleTiming] = field(default_factory=list)
    end: int = 0


def _acts(cycle: Cycle, fault: Fault | None, launched: bool) -> bool:
    if fault is None:
        return False
    if cycle.phase == CHAIN_TEST:
        return True
    if fault.kind in TRANSITION:
        return cycle.phase == "capture"
    if cycle.phase in ("launch", "capture"):
        return True
    # An unload, or a load that is one too.
    return cycle.unloading is not None and not (launched and fault.at_flop_data)


def steps_of(
    chip: Chip, program: Sequence[Cycle], timing: Timing, fault: Fault | None
) -> Steps:
    order = chip.inputs
    values = dict.fromkeys(order, False)
    missing = [clock for clock in chip.clocks if clock not in values]
    if missing:
        raise ScanError(f"the chip has no scan clock input {', '.join(missing)}")
    off = {clock: bool(chip.clock_off.get(clock, 0)) for clock in chip.clocks}
    launched = {c.pattern for c in program if c.phase == "launch"}
    out = Steps(timing=timing.of_cycles(program))
    for cycle, at in zip(program, out.timing):
        out.first.append(len(out.rows))
        out.start.append(out.end)
        values.update(
            {
                n: bool(v)
                for n, v in cycle.inputs.items()
                if n in values and n not in off
            }
        )
        values.update(off)
        # In an overlapped load, `unloading` is the pattern whose fault effect shifts.
        source = cycle.pattern if cycle.unloading is None else cycle.unloading
        active = _acts(cycle, fault, source in launched)
        edges: dict[int, dict[str, bool]] = {0: {}}
        if cycle.pulse:
            for clock in chip.clocks if cycle.clocks is None else cycle.clocks:
                rise, fall = at.of(clock)
                edges.setdefault(rise, {})[clock] = not off[clock]
                edges.setdefault(fall, {})[clock] = off[clock]
        for time in sorted(edges):
            values.update(edges[time])
            out.rows.append([values[name] for name in order])
            out.time.append(out.end + time)
            out.active.append(active)
        out.end += at.period
    return out


def simulate(
    core: Any,
    chip: Chip,
    cell_map: str | Path,
    steps: Steps,
    nets: Sequence[int],
    fault: Fault | None,
    unsupported: str,
    power_ups: int = 2,
    sample: Sequence[bool] = (),
) -> list[bytes]:
    """Each step's values, a byte a net (the core's trace_sequence), from so many
    power-up states of the flops. ``sample``: the steps wanted; the others are empty."""
    if chip.json_path is None:
        raise ScanError("the chip's netlist wasn't written: nothing to simulate")
    return list(
        core.trace_sequence(
            str(chip.json_path),
            str(cell_map),
            chip.inputs,
            steps.rows,
            list(nets),
            [] if fault is None else [(fault.net, fault.stuck)],
            steps.active,
            unsupported,
            power_ups=power_ups,
            sample=list(sample),
        )
    )


@dataclass(frozen=True)
class Seen:
    """A compare that fails: the program's cycle and the output."""

    cycle: int
    output: str


def failures(
    program: Sequence[Cycle],
    steps: Steps,
    values: Sequence[bytes],
    column: Mapping[str, int],
    fault: Fault | None,
    site: int = 0,
    power_ups: int = 2,
) -> list[Seen]:
    """What the tester sees fail on the faulty chip (without a fault, the good one),
    from every power-up state alike. ``column``: an output's place in ``values``, and
    ``site`` the fault's. A transition fault fails only the patterns that make the good
    chip switch its net between launch and capture.

    A fault may leave a chain test's bits to how the flops powered up (a flop that no
    longer shifts, but counts): if every power-up state fails somewhere, all the
    compares any of them fails are given."""
    found: list[Seen] = []
    loose: list[tuple[Seen, set[int]]] = []  # a chain test's, and the states failing
    switched: dict[int, bool] = {}
    if fault is not None and fault.kind in TRANSITION:
        before: dict[int, int] = {}
        for number, cycle in enumerate(program):
            if cycle.phase not in ("launch", "capture"):
                continue
            good = values[steps.first[number]][site] & 1
            if cycle.phase == "launch":
                before[cycle.pattern] = good
            else:
                want = 1 - fault.stuck
                switched[cycle.pattern] = (
                    good == want and before.get(cycle.pattern) == 1 - want
                )
    # A faulty bit in the good chip's place where there is no fault.
    masks = [(1 if fault is None else 2) << 2 * k for k in range(power_ups)]
    for number, cycle in enumerate(program):
        source = cycle.pattern if cycle.unloading is None else cycle.unloading
        if switched and cycle.phase != CHAIN_TEST and not switched.get(source):
            continue
        row = values[steps.first[number]]
        for output, wanted in cycle.expect.items():
            if wanted is None:
                continue
            bits = [int(bool(row[column[output]] & mask)) for mask in masks]
            failing = {k for k, bit in enumerate(bits) if bit != int(wanted)}
            if cycle.phase == CHAIN_TEST and failing:
                loose.append((Seen(number, output), failing))
            elif len(failing) == power_ups:
                found.append(Seen(number, output))
    if len(set().union(*(states for _, states in loose))) == power_ups:
        found = [seen for seen, _ in loose] + found
    return found
