"""Grading stuck-at faults with a TCK program played through the TAP, compared at TDO.

Each TCK period is two simulator cycles: TCK low (TMS/TDI/TRST_N applied, TDO sampled
on a shift period -- before the rising edge, as a tester strobes it), then TCK high (the
rising edge). Every other input is held (:mod:`faultflow.jtag.xcheck` settles the holds
and proves TDO X-free), except a chip reset the setup pulses: active through the
program's TRST lead-in, inactive after it.

Everything runs on the X engine with every flop and clock-gate latch powered up unknown
(X), so a result holds whatever they power up to. The golden gate comes first: the
netlist's own fault-free TDO must be known at every shift and match the program on
every care bit. Faults are then graded on every shifted bit, don't-care or not, against
the netlist's own fault-free TDO -- as a scan unload is -- and credited at their first
definite difference (a 0 against a 1). A faulty TDO that is unknown where the good one
is known contradicts the X-isolation proof, and refuses the grade.

A version 2 program (a boundary-scan register) drives the chip's input pins too, and
checks output pins: each in the periods it cares about, sampled like TDO before the
rising edge. The golden gate holds the netlist to the expected pins there (known, and
as expected), and a fault that definitely differs from the fault-free machine on a
checked pin is detected there as well -- only where the program checks the pin, as a
tester would.

An inout pad is driven by the tester through a driver of its own where the program's
``drive`` column is 1 (the graph with it, policy ``+io``, has the campaign's fault
sites; a fault is found there by its site key) and read like an output where ``care``
is 1.

A program with clock runs (the BIST run) pulses another clock between TCK periods,
TCK stopped. A care bit it marks as coming from a memory's contents may be unknown
here: nothing is credited at it.

With ``unknowns`` ([simulation] engine = x), a value of the chip may be unknown: a
flop nothing resets, an unknown blackbox's outputs. The golden gate then requires a
known TDO only at a care bit, no fault is credited where the fault-free machine is
unknown, and a fault that only possibly differs is decided over multiple observation
times (every completion of the unknowns differs at some compared bit: detected);
what stays possible is reported as possible.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple, Sequence

from faultflow.jtag.program import TckProgram
from faultflow.jtag.xcheck import JtagSetup


class JtagGradeError(RuntimeError):
    """The golden gate failed, or grading contradicted the X-isolation proof."""


class FaultRow(NamedTuple):
    id: int
    site_key: str
    fault_type: str  # "sa0" | "sa1"
    compiled_net_index: int


@dataclass(frozen=True)
class JtagGrade:
    graded: int
    detected: dict[
        int, tuple[str, int]
    ]  # fault id -> (test, TCK period) first detecting
    reset_path: tuple[int, ...]  # fault ids left ungraded: they can keep a flop unreset
    possible: tuple[int, ...] = ()  # fault ids only possibly detected (unknowns)


def merge_grades(first: JtagGrade, second: JtagGrade, faults: int) -> JtagGrade:
    """Two programs' grades of ``faults`` faults, ``second`` of those ``first``
    didn't detect: a fault is detected if either detects it, possible if neither
    does and one possibly does, ungraded only if neither could grade it."""
    detected = {**first.detected, **second.detected}
    possible = dict.fromkeys((*first.possible, *second.possible))
    skipped = set(second.reset_path)
    reset_path = tuple(i for i in first.reset_path if i in skipped)
    return JtagGrade(
        graded=faults - len(reset_path),
        detected=detected,
        reset_path=reset_path,
        possible=tuple(i for i in possible if i not in detected),
    )


def trst_lead_in(program: TckProgram) -> int:
    """The program's TRST lead-in: how many TCK periods it starts with TRST_N low."""
    return len(program.trst_n) - len(program.trst_n.lstrip("0"))


def pin_bits(setup: JtagSetup, direction: str) -> dict[str, str]:
    """The program's pin name -> netlist port bit, of its pins of ``direction``: an
    inout pad is also an output, read at its pad."""
    if direction == "input":
        return dict(setup.drive)
    return {**dict(setup.observe), **{pin: pad for pin, pad, _, _ in setup.inouts}}


def driven_columns(program: TckProgram, setup: JtagSetup) -> dict[str, str]:
    """Each input the program drives, by port bit, with its value in every TCK period
    (``0``/``1``): TMS, TDI, TRST_N, the program's input pins, and the chip reset if
    the setup pulses it."""
    ports = setup.ports
    columns = {
        ports.tms: program.tms,
        ports.tdi: program.tdi,
        ports.trst_n: program.trst_n,
    }
    bits = pin_bits(setup, "input")
    for pin in program.pins:
        if pin.direction != "input":
            continue
        if pin.name not in bits:
            raise JtagGradeError(
                f"the TCK program drives pin {pin.name}, which the setup doesn't map"
            )
        columns[bits[pin.name]] = pin.value
    # An inout pad: the tester's driver gets the value where the program drives, and
    # is enabled there -- released elsewhere, where the chip's own driver may drive it.
    testers = {pin: (value, enable) for pin, _pad, value, enable in setup.inouts}
    for pin in program.pins:
        if pin.direction != "inout":
            continue
        if pin.name not in testers:
            raise JtagGradeError(
                f"the TCK program drives pad {pin.name}, which the setup doesn't map"
            )
        value_input, enable_input = testers[pin.name]
        columns[value_input] = "".join(
            v if d == "1" else "0" for v, d in zip(pin.value, pin.drive)
        )
        columns[enable_input] = pin.drive
    pulse = setup.pulse
    if pulse is not None:
        lead = trst_lead_in(program)
        if lead == 0:
            raise JtagGradeError(
                f"the TCK program doesn't start with TRST_N low: the chip reset "
                f"{pulse.port} is pulsed during that lead-in"
            )
        active, inactive = str(pulse.active), str(1 - pulse.active)
        if pulse.port not in columns:
            columns[pulse.port] = active * lead + inactive * (len(program) - lead)
        elif any(
            columns[pulse.port][k] != active
            for k in range(len(program))
            if program.trst_n[k] == "0"
        ):
            # The program drives the chip reset itself: a boundary cell observes it.
            raise JtagGradeError(
                f"the TCK program drives the chip reset {pulse.port} but doesn't "
                "assert it through its TRST"
            )
    _check_still_clocks(columns, setup, len(program))
    return columns


def _check_still_clocks(columns: dict[str, str], setup: JtagSetup, length: int) -> None:
    """A driven clock may differ from 0 only while the chip reset is asserted, from
    the period before to the period after: no edge reaches a flop the reset isn't
    holding (:mod:`faultflow.jtag.xcheck`)."""
    pulse = setup.pulse
    for clock in setup.still_clocks:
        for k in range(length):
            if columns[clock][k] == "0":
                continue
            around = range(max(k - 1, 0), min(k + 2, length))
            if pulse is None or any(
                columns[pulse.port][i] != str(pulse.active) for i in around
            ):
                raise JtagGradeError(
                    f"the TCK program moves the clock {clock} in period {k} without "
                    "holding the chip reset asserted around it"
                )


def check_run_clocks(program: TckProgram, setup: JtagSetup) -> None:
    """A run pulses an input of its own, held low everywhere else: not a TAP port,
    not a pin the program drives, not the chip reset it pulses."""
    driven = {setup.ports.tck, *driven_columns(program, setup)}
    for run in program.runs:
        if run.clock in driven or setup.holds.get(run.clock) != 0:
            raise JtagGradeError(
                f"the TCK program pulses the clock {run.clock}, which must be an "
                "input it doesn't drive otherwise, held at 0"
            )


def sim_cycles(
    program: TckProgram, setup: JtagSetup, strobe: str | None = None
) -> tuple[list[list[bool]], list[bool]]:
    """The simulator's input rows (``setup.input_order``) and sample flags: in each
    period ``strobe`` marks (default: the program's shift periods), before the edge.
    A clock run before a period adds two rows a pulse, TCK low, nothing sampled."""
    strobe = program.shift if strobe is None else strobe
    index = {name: i for i, name in enumerate(setup.input_order)}
    base = [False] * len(setup.input_order)
    for name, value in setup.holds.items():
        base[index[name]] = bool(value)
    columns = [
        (index[name], bits) for name, bits in driven_columns(program, setup).items()
    ]
    tck = index[setup.ports.tck]
    check_run_clocks(program, setup)
    cycles: list[list[bool]] = []
    sample: list[bool] = []
    runs = list(program.runs)
    for period in range(len(program)):
        while runs and runs[0].before == period:
            run = runs.pop(0)
            low = list(cycles[-1] if cycles else base)
            low[tck] = False
            high = list(low)
            high[index[run.clock]] = True
            cycles += [low, high] * run.count
            sample += [False, False] * run.count
        row = list(base)
        for position, bits in columns:
            row[position] = bits[period] == "1"
        high = list(row)
        high[tck] = True
        cycles += [row, high]
        sample += [strobe[period] == "1", False]
    return cycles, sample


def pin_groups(
    program: TckProgram, setup: JtagSetup
) -> list[tuple[str, list[str], list[str]]]:
    """The checked output pins, grouped by the periods the program cares about:
    (care column, the pins' names, their netlist port bits)."""
    bits = pin_bits(setup, "output")
    groups: dict[str, list[str]] = {}
    for pin in program.pins:
        if pin.direction == "input" or "1" not in pin.care:
            continue
        if pin.name not in bits:
            raise JtagGradeError(
                f"the TCK program checks pin {pin.name}, which the setup doesn't map"
            )
        groups.setdefault(pin.care, []).append(pin.name)
    return [(care, names, [bits[n] for n in names]) for care, names in groups.items()]


def _simulate(
    core: Any,
    netlist: str | Path,
    cell_map: str | Path,
    program: TckProgram,
    setup: JtagSetup,
    faults: list[tuple[int, int]],
    unsupported: str,
    blackbox: Sequence[str],
    sim_threads: int,
    reference: bool,
    strobe: str | None = None,
    outputs: Sequence[str] = (),
    unknown_nets: Sequence[int] = (),
) -> dict[str, Any]:
    """The X engine's grade, every flop and clock-gate latch powered up X and the
    ``unknown_nets`` unknown in every cycle, comparing ``outputs`` (default TDO) in
    the periods ``strobe`` marks (default: the shift periods): the good value of each
    at each sample (0, 1 or None), and per fault its first definite and first
    possible detection (-1: none)."""
    cycles, sample = sim_cycles(program, setup, strobe)
    result: dict[str, Any] = core.simulate_sequence_faults_x(
        str(netlist),
        str(cell_map),
        list(setup.input_order),
        cycles,
        sample,
        list(outputs) or [setup.ports.tdo],
        faults,
        initial_unknown=True,
        unsupported_policy=unsupported,
        blackbox_instances=list(blackbox),
        sim_threads=sim_threads,
        reference=reference,
        unknown_nets=list(unknown_nets),
    )
    return result


def _multiple_observation(
    core: Any,
    netlist: str | Path,
    cell_map: str | Path,
    program: TckProgram,
    setup: JtagSetup,
    faults: list[tuple[int, int]],
    unsupported: str,
    blackbox: Sequence[str],
    sim_threads: int,
    unknown_nets: Sequence[int],
) -> list[int]:
    """Per fault, the TCK period by which every completion of the unknowns has made
    some compared bit differ -- a different one for each, perhaps -- else -1: some
    completion escapes, or deciding ran out of budget. One run over TDO (compared at
    the shifts) and every checked pin (where the program cares about it)."""
    groups = pin_groups(program, setup)
    columns = [program.shift] + [care for care, _, _ in groups]
    outputs = [[setup.ports.tdo]] + [bits for _, _, bits in groups]
    union = "".join(
        "1" if any(column[p] == "1" for column in columns) else "0"
        for p in range(len(program))
    )
    periods = [p for p, bit in enumerate(union) if bit == "1"]
    cycles, sample = sim_cycles(program, setup, union)
    result: dict[str, Any] = core.simulate_sequence_faults_mot_x(
        str(netlist),
        str(cell_map),
        list(setup.input_order),
        cycles,
        sample,
        [bit for bits in outputs for bit in bits],
        [
            [column[p] == "1" for column, bits in zip(columns, outputs) for _ in bits]
            for p in periods
        ],
        faults,
        initial_unknown=True,
        unsupported_policy=unsupported,
        blackbox_instances=list(blackbox),
        sim_threads=sim_threads,
        unknown_nets=list(unknown_nets),
    )
    return [
        periods[by] if str(outcome) == "detected" else -1
        for outcome, by in zip(result["outcome"], result["detected_by"])
    ]


def _unknown_source(
    core: Any,
    netlist: str | Path,
    cell_map: str | Path,
    program: TckProgram,
    setup: JtagSetup,
    unsupported: str,
    blackbox: Sequence[str],
    unknown_nets: Sequence[int],
    at: tuple[int, int],
    strobe: str | None = None,
    outputs: Sequence[str] = (),
) -> str:
    """What makes the fault-free value at ``at`` (sample, column) of a golden run
    unknown: an unknown blackbox's output if it is known without them, else the
    flops' initial state."""
    if unknown_nets:
        golden = _simulate(
            core,
            netlist,
            cell_map,
            program,
            setup,
            [],
            unsupported,
            blackbox,
            1,
            False,
            strobe,
            outputs,
        )["golden"]
        if golden[at[0]][at[1]] is not None:
            return "an unknown blackbox output"
    return "the flops' initial state"


def golden_gate(
    core: Any,
    netlist: str | Path,
    cell_map: str | Path,
    program: TckProgram,
    setup: JtagSetup,
    *,
    unsupported: str,
    blackbox: Sequence[str] = (),
    unknowns: bool = False,
    unknown_nets: Sequence[int] = (),
) -> list[int | None]:
    """The netlist's fault-free TDO at each shift (None: unknown, with ``unknowns``).
    Raises :class:`JtagGradeError` if it is unknown -- with the flops powered up X
    and ``unknown_nets`` unknown; with ``unknowns``, at a care bit the program doesn't
    mark as a memory's -- naming which of the two makes it so, or disagrees with the
    program on a care bit, or if a checked output pin does."""
    expected = {p.name: p.value for p in program.pins}
    for care, names, bits in pin_groups(program, setup):
        golden = _simulate(
            core,
            netlist,
            cell_map,
            program,
            setup,
            [],
            unsupported,
            blackbox,
            1,
            False,
            care,
            bits,
            unknown_nets,
        )["golden"]
        periods = [p for p, c in enumerate(care) if c == "1"]
        for sample, period in enumerate(periods):
            for column, name in enumerate(names):
                seen = golden[sample][column]
                where = f"pin {name} at TCK period {period} (test "
                where += f"{program.test_of(period)})"
                if seen is None:
                    source = _unknown_source(
                        core,
                        netlist,
                        cell_map,
                        program,
                        setup,
                        unsupported,
                        blackbox,
                        unknown_nets,
                        (sample, column),
                        care,
                        bits,
                    )
                    raise JtagGradeError(f"{where} depends on {source}")
                if int(seen) != int(expected[name][period]):
                    raise JtagGradeError(
                        f"the netlist's {where} is {int(seen)}; the TCK program "
                        f"expects {expected[name][period]}"
                    )
    run = _simulate(
        core,
        netlist,
        cell_map,
        program,
        setup,
        [],
        unsupported,
        blackbox,
        1,
        False,
        unknown_nets=unknown_nets,
    )
    periods = program.shift_periods()
    tdo: list[int | None] = []
    for sample, row in enumerate(run["golden"]):
        if row[0] is None:
            period = periods[sample]
            from_memory = program.memory[period : period + 1] == "1"
            if unknowns and (program.care[period] != "1" or from_memory):
                tdo.append(None)
                continue
            source = _unknown_source(
                core,
                netlist,
                cell_map,
                program,
                setup,
                unsupported,
                blackbox,
                unknown_nets,
                (sample, 0),
            )
            raise JtagGradeError(
                f"TDO at TCK period {period} (test {program.test_of(period)}) "
                f"depends on {source}"
            )
        tdo.append(int(row[0]))
    for sample, period in enumerate(periods):
        if tdo[sample] is None:
            continue  # unknown: allowed above, compared nowhere
        if program.care[period] == "1" and tdo[sample] != int(program.tdo[period]):
            raise JtagGradeError(
                f"the netlist's TDO disagrees with the TCK program in test "
                f"{program.test_of(period)} at TCK period {period}: the program "
                f"expects {program.tdo[period]}, the netlist gives {tdo[sample]}"
            )
    return tdo


def grade_faults(
    core: Any,
    netlist: str | Path,
    cell_map: str | Path,
    program: TckProgram,
    setup: JtagSetup,
    faults: Sequence[FaultRow],
    *,
    unsupported: str,
    blackbox: Sequence[str] = (),
    sim_threads: int = 1,
    reference: bool = False,
    unknowns: bool = False,
    unknown_nets: Sequence[int] = (),
) -> JtagGrade:
    """Grade ``faults`` (after :func:`golden_gate` passed): the first TDO sample, or
    checked pin, at which each differs from the fault-free machine. ``reference``
    grades each with the scalar simulator instead (slow; for checking). A fault that
    definitely differs somewhere is detected there. With ``unknowns``, one that only
    possibly differs is decided over multiple observation times, else reported
    possible; without, it contradicts the X-isolation proof and refuses the grade."""
    graded = [
        f for f in faults if (f.site_key, f.fault_type) not in setup.reset_path_faults
    ]
    skipped = tuple(
        f.id for f in faults if (f.site_key, f.fault_type) in setup.reset_path_faults
    )
    specs = [(f.compiled_net_index, 0 if f.fault_type == "sa0" else 1) for f in graded]
    # TDO at the shifts, then each group of checked pins where the program cares.
    observations: list[tuple[str | None, list[str]]] = [(None, [])]
    observations += [(care, bits) for care, _, bits in pin_groups(program, setup)]
    first_period: list[int] = [-1] * len(graded)
    maybe = [False] * len(graded)
    for strobe, outputs in observations:
        run = _simulate(
            core,
            netlist,
            cell_map,
            program,
            setup,
            specs,
            unsupported,
            blackbox,
            sim_threads,
            reference,
            strobe,
            outputs,
            unknown_nets,
        )
        maybe = [m or p >= 0 for m, p in zip(maybe, run["first_possible"])]
        column = program.shift if strobe is None else strobe
        periods = [p for p, bit in enumerate(column) if bit == "1"]
        for index, first in enumerate(run["first_definite"]):
            if first < 0:
                continue
            period = periods[first]
            if first_period[index] < 0 or period < first_period[index]:
                first_period[index] = period
    # Only possibly different somewhere: decided over multiple observation times.
    # (A fault that differs definitely somewhere is detected there, whatever the
    # flops power up to, an unknown output elsewhere or not.)
    open_ = [k for k in range(len(graded)) if maybe[k] and first_period[k] < 0]
    if open_ and not unknowns:
        unknown = graded[open_[0]]
        raise JtagGradeError(
            f"fault {unknown.site_key} {unknown.fault_type}'s detection depends on "
            "the flops' initial state (an output unknown where the good one is "
            "known, and nowhere a definite difference), which the X-isolation proof "
            "rules out"
        )
    if open_:
        decided = _multiple_observation(
            core,
            netlist,
            cell_map,
            program,
            setup,
            [specs[k] for k in open_],
            unsupported,
            blackbox,
            sim_threads,
            unknown_nets,
        )
        for k, period in zip(open_, decided):
            first_period[k] = period
    detected: dict[int, tuple[str, int]] = {
        fault.id: (program.test_of(period), period)
        for fault, period in zip(graded, first_period)
        if period >= 0
    }
    return JtagGrade(
        graded=len(graded),
        detected=detected,
        reset_path=skipped,
        possible=tuple(graded[k].id for k in open_ if first_period[k] < 0),
    )
