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


def trst_lead_in(program: TckProgram) -> int:
    """The program's TRST lead-in: how many TCK periods it starts with TRST_N low."""
    return len(program.trst_n) - len(program.trst_n.lstrip("0"))


def pin_bits(setup: JtagSetup, direction: str) -> dict[str, str]:
    """The program's pin name -> netlist port bit, of its pins of ``direction``."""
    return dict(setup.drive if direction == "input" else setup.observe)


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


def sim_cycles(
    program: TckProgram, setup: JtagSetup, strobe: str | None = None
) -> tuple[list[list[bool]], list[bool]]:
    """The simulator's input rows (``setup.input_order``) and sample flags: in each
    period ``strobe`` marks (default: the program's shift periods), before the edge."""
    strobe = program.shift if strobe is None else strobe
    index = {name: i for i, name in enumerate(setup.input_order)}
    base = [False] * len(setup.input_order)
    for name, value in setup.holds.items():
        base[index[name]] = bool(value)
    columns = [
        (index[name], bits) for name, bits in driven_columns(program, setup).items()
    ]
    tck = index[setup.ports.tck]
    cycles: list[list[bool]] = []
    sample: list[bool] = []
    for period in range(len(program)):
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
        if pin.direction != "output" or "1" not in pin.care:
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
) -> dict[str, Any]:
    """The X engine's grade, every flop and clock-gate latch powered up X, comparing
    ``outputs`` (default TDO) in the periods ``strobe`` marks (default: the shift
    periods): the good value of each at each sample (0, 1 or None), and per fault its
    first definite and first possible detection (-1: none)."""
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
    )
    return result


def golden_gate(
    core: Any,
    netlist: str | Path,
    cell_map: str | Path,
    program: TckProgram,
    setup: JtagSetup,
    *,
    unsupported: str,
    blackbox: Sequence[str] = (),
) -> list[int]:
    """The netlist's fault-free TDO at each shift. Raises :class:`JtagGradeError` if it
    depends on the initial flop state (is unknown with the flops powered up X) or
    disagrees with the program on a care bit, or if a checked output pin does."""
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
        )["golden"]
        periods = [p for p, c in enumerate(care) if c == "1"]
        for sample, period in enumerate(periods):
            for column, name in enumerate(names):
                seen = golden[sample][column]
                where = f"pin {name} at TCK period {period} (test "
                where += f"{program.test_of(period)})"
                if seen is None:
                    raise JtagGradeError(f"{where} depends on the flops' initial state")
                if int(seen) != int(expected[name][period]):
                    raise JtagGradeError(
                        f"the netlist's {where} is {int(seen)}; the TCK program "
                        f"expects {expected[name][period]}"
                    )
    run = _simulate(
        core, netlist, cell_map, program, setup, [], unsupported, blackbox, 1, False
    )
    periods = program.shift_periods()
    tdo: list[int] = []
    for sample, row in enumerate(run["golden"]):
        if row[0] is None:
            period = periods[sample]
            raise JtagGradeError(
                f"TDO at TCK period {period} (test {program.test_of(period)}) "
                "depends on the flops' initial state"
            )
        tdo.append(int(row[0]))
    for sample, period in enumerate(periods):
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
) -> JtagGrade:
    """Grade ``faults`` (after :func:`golden_gate` passed): the first TDO sample, or
    checked pin, at which each differs from the fault-free machine. ``reference``
    grades each with the scalar simulator instead (slow; for checking)."""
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
        )
        unknown = next(
            (f for f, possible in zip(graded, run["first_possible"]) if possible >= 0),
            None,
        )
        if unknown is not None:
            raise JtagGradeError(
                f"fault {unknown.site_key} {unknown.fault_type}'s detection depends on "
                "the flops' initial state (an output unknown where the good one is "
                "known), which the X-isolation proof rules out"
            )
        column = program.shift if strobe is None else strobe
        periods = [p for p, bit in enumerate(column) if bit == "1"]
        for index, first in enumerate(run["first_definite"]):
            if first < 0:
                continue
            period = periods[first]
            if first_period[index] < 0 or period < first_period[index]:
                first_period[index] = period
    detected: dict[int, tuple[str, int]] = {
        fault.id: (program.test_of(period), period)
        for fault, period in zip(graded, first_period)
        if period >= 0
    }
    return JtagGrade(graded=len(graded), detected=detected, reset_path=skipped)
