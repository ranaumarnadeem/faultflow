"""What a waveform shows, from a program's simulated steps: the groups ``info``,
``pins``, ``good``, ``faulty``, ``diff`` and ``expected``."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from faultflow.scan.chain_test import CHAIN_TEST
from faultflow.scan.tester_program import Chip, Cycle
from faultflow.wave.trace import Seen, Steps
from faultflow.wave.vcd import Signal

POWER_UPS = 4
SHIFTS = ("load", "unload", CHAIN_TEST)
_BIT = re.compile(r"(.*)\[(\d+)\]")


@dataclass(frozen=True)
class Shown:
    """A net to show in ``good``, ``faulty`` and ``diff``, or several as one vector,
    leftmost first. ``nets``: compiled nets."""

    group: str
    name: str
    nets: tuple[int, ...]
    bits: str = ""
    label: str = ""


@dataclass
class Wave:
    """A waveform's signals. ``marker``: where to look first, in ps."""

    signals: list[Signal]
    end: int
    marker: int
    spans: list[tuple[str, int, int]] = field(default_factory=list)  # phase, from, to


def buses(names: Sequence[str]) -> list[tuple[str, str, list[str]]]:
    """Port bits as their buses: (name, range, bits leftmost first)."""
    found: dict[str, list[tuple[int, str]]] = {}
    for name in names:
        bit = _BIT.fullmatch(name)
        port, index = (bit[1], int(bit[2])) if bit else (name, -1)
        found.setdefault(port, []).append((index, name))
    out = []
    for port, bits in found.items():
        bits.sort(reverse=True)
        single = len(bits) == 1
        out.append(
            (
                bits[0][1] if single else port,
                "" if single else f"[{bits[0][0]}:{bits[-1][0]}]",
                [name for _, name in bits],
            )
        )
    return out


# A net's byte (trace_sequence) as each group shows it: x where it depends on how the
# flops powered up: where the POWER_UPS states tried don't agree.
def _table(value: Callable[[int, int], int]) -> list[str]:
    out = []
    for byte in range(256):
        states = (byte >> 2 * k & 3 for k in range(POWER_UPS))
        found = {value(state & 1, state >> 1) for state in states}
        out.append(str(found.pop()) if len(found) == 1 else "x")
    return out


_VIEWS = {
    "good": _table(lambda good, faulty: good),
    "faulty": _table(lambda good, faulty: faulty),
    "diff": _table(lambda good, faulty: good ^ faulty),
}


def build(
    chip: Chip,
    program: Sequence[Cycle],
    steps: Steps,
    values: Sequence[bytes],
    place: Mapping[int, int],
    shown: Sequence[Shown],
    failed: Sequence[Seen],
    *,
    faulty: bool,
) -> Wave:
    """``place``: each compiled net's column in ``values``."""
    top = chip.top
    info = {
        name: Signal((top, "info"), name, kind=kind)
        for name, kind in (
            ("phase", "string"),
            ("pattern", "integer"),
            ("unloading", "integer"),
            ("chain_test", "wire"),
            ("scan_test", "wire"),
            ("shift_count", "integer"),
            ("fault_active", "wire"),
            ("fail", "wire"),
        )
    }
    if all(c.unloading in (None, c.pattern) for c in program):
        del info["unloading"]
    if not any(c.phase in SHIFTS for c in program):
        del info["shift_count"]
    if not any(c.phase == CHAIN_TEST for c in program):
        del info["chain_test"], info["scan_test"]
    if not faulty:
        del info["fault_active"]
    pins = []
    order = {name: i for i, name in enumerate(chip.inputs)}
    for name, bits, members in buses(chip.inputs):
        signal = Signal((top, "pins"), name, len(members), bits)
        columns = [order[member] for member in members]
        for time, row in zip(steps.time, steps.rows):
            signal.at(time, "".join("01"[row[c]] for c in columns))
        pins.append(signal)

    views = []
    for view in ("good", "faulty", "diff") if faulty else ("good",):
        table = _VIEWS[view]
        for item in shown:
            signal = Signal(
                (top, view, item.group),
                item.name,
                len(item.nets),
                item.bits,
                label=item.label,
            )
            columns = [place[net] for net in item.nets]
            for time, values_then in zip(steps.time, values):
                signal.at(time, "".join(table[values_then[c]] for c in columns))
            views.append(signal)

    expected = []
    compared = sorted(
        {p for c in program for p, v in c.expect.items() if v is not None}
    )
    for name, bits, members in buses(compared):
        signal = Signal((top, "expected"), name, len(members), bits)
        for time, cycle in zip(steps.start, program):
            wanted = [cycle.expect.get(member) for member in members]
            signal.at(time, "".join("x" if w is None else str(int(w)) for w in wanted))
        expected.append(signal)

    spans: list[tuple[str, int, int]] = []
    failing = {seen.cycle for seen in failed}
    marker: int | None = None
    count = 0
    ends = [*steps.start[1:], steps.end]
    info["fail"].at(0, "0")
    for number, (cycle, start, end) in enumerate(zip(program, steps.start, ends)):
        if spans and spans[-1][0] == cycle.phase:
            spans[-1] = (cycle.phase, spans[-1][1], end)
            count += 1
        else:
            spans.append((cycle.phase, start, end))
            count = 0
        info["phase"].at(start, cycle.phase)
        info["pattern"].at(start, str(cycle.pattern))
        if "unloading" in info:
            source = cycle.pattern if cycle.unloading is None else cycle.unloading
            info["unloading"].at(start, str(source))
        if "shift_count" in info:
            shifting = cycle.phase in SHIFTS
            info["shift_count"].at(start, str(count if shifting else 0))
        if "chain_test" in info:
            info["chain_test"].at(start, str(int(cycle.phase == CHAIN_TEST)))
            scan = cycle.phase not in (CHAIN_TEST, "setup", "preamble")
            info["scan_test"].at(start, str(int(scan)))
        if faulty:
            info["fault_active"].at(start, str(int(steps.active[steps.first[number]])))
        if number in failing:
            strobe = start + steps.timing[number].strobe
            info["fail"].at(strobe, "1")
            info["fail"].at(end, "0")
            marker = strobe if marker is None else marker
    if marker is None:
        marker = next((s for p, s, _ in spans if p in ("launch", "capture")), 0)
    signals = [*info.values(), *pins, *views, *expected]
    return Wave(signals, steps.end, marker, spans)
