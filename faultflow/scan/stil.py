"""Exported scan patterns as STIL (IEEE 1450): the cycles a tester applies
(``faultflow.scan.tester_program``), each pattern alone or each load overlapping the
unload of the pattern before, written with STIL's scan constructs. Each load and
unload is a call of one ``load_unload`` procedure whose Shift takes every chain's
bits; a preamble is a Loop; a launch and a capture are one vector each. The test
setup program (``[scan] test_setup``) is the ``test_setup`` macro, every vector of
it setting every signal, where each pulsed clock pulses and the others stay low.

One WaveformTable: inputs change at the start of the period, outputs are strobed
before the scan clocks rise, and the clocks pulse after the strobe. In STIL every
signal keeps its last waveform character. Readers differ on whether a procedure
starts from its caller's characters and leaves its own, or starts afresh and gives
its caller's back, so the STIL relies on neither: the procedure sets every signal
itself, a call passing the inputs' values, and after a call the writer sets again
every group the next cycle needs. Otherwise a condition statement sets only what
changes. A Pattern block counts on nothing the block before left, so each can be
run alone. The procedure leaves every output but the scan outputs uncompared (X),
and only the capture vectors and the shifts' scan outputs compare anything.

With scan compression, the scan inputs are the compression channels: a call passes
a character per shift for each channel, as for a chain's scan input, and one for
each scan output. With compaction, the scan outputs are the compactor's channels.

ScanStructures, describing each chain by its pins and cells (named as in the chip's
netlist), are written for the chains the tester reaches by pins of their own: a
chip without compression or compaction, or one taken through plain pins (the
compression bypass, EXTEST of a compressed block). They leave
out ScanEnable, which is optional, and which the one independent parser this is
checked with (Semi-ATE-STIL) doesn't take in its standard form."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import groupby
from typing import Any, Mapping, Sequence

from faultflow.scan.errors import ScanError
from faultflow.scan.tester_program import ONE_BLOCK, ONE_CLOCK, TWO_CLOCK, Chip, Cycle

WAVEFORM_TABLE = "_wft_"
PROCEDURE = "load_unload"
SETUP_MACRO = "test_setup"
BURST = "_burst_"
# What the header says of a run for both fault models' Pattern blocks.
BLOCK_NOTES = {
    TWO_CLOCK: "a launch and a capture pulse after each load, for transition and "
    "stuck-at faults.",
    ONE_CLOCK: "one capture pulse after each load, for the stuck-at faults the "
    f"{TWO_CLOCK} patterns don't show: stuck-at coverage needs both.",
}


@dataclass(frozen=True)
class Timing:
    """The WaveformTable's period and edges, in ns."""

    period: int = 100
    strobe: int = 40
    clock_rise: int = 50
    clock_fall: int = 80

    def __post_init__(self) -> None:
        if not 0 < self.strobe < self.clock_rise < self.clock_fall < self.period:
            raise ScanError(
                "STIL timing: the strobe, then the clock's rise and fall, must "
                "come in that order within the period"
            )


def _quoted(name: str) -> str:
    return f'"{name}"'


@dataclass(frozen=True)
class _Groups:
    pi: list[str]
    po: list[str]
    si: list[str]
    so: list[str]
    clk: list[str]
    se: str
    # Each clock's off level, in clk's order ([clocks] off): 0 idles low and
    # pulses high (waveform characters 0, P), 1 idles high and pulses low (1, N).
    clk_off: list[int]

    def idle(self) -> str:
        return "".join("1" if off else "0" for off in self.clk_off)

    def pulse(self) -> str:
        return "".join("N" if off else "P" for off in self.clk_off)


def _groups(chip: Chip) -> _Groups:
    si = [pin for pin in chip.scan_ins if pin] or list(chip.channel_ins)
    so = [pin for pin in chip.scan_outs if pin] or list(chip.channel_bits)
    clk = list(chip.clocks)
    taken = set(si) | set(clk) | {chip.scan_enable}
    return _Groups(
        pi=[name for name in chip.inputs if name not in taken],
        po=[name for name in chip.outputs if name not in set(so)],
        si=si,
        so=so,
        clk=clk,
        se=chip.scan_enable,
        clk_off=[int(chip.clock_off.get(clock, 0)) for clock in clk],
    )


def _drive(cycle: Cycle, names: Sequence[str]) -> str:
    return "".join(str(int(cycle.inputs[name])) for name in names)


def _compare(cycle: Cycle, names: Sequence[str]) -> str:
    def wfc(name: str) -> str:
        value = cycle.expect.get(name)
        return "X" if value is None else "H" if value else "L"

    return "".join(wfc(name) for name in names)


def _assign(pairs: Sequence[tuple[str, str]]) -> str:
    return " ".join(f"{_quoted(group)} = {data};" for group, data in pairs if data)


def write_stil(
    chip: Chip,
    program: Sequence[Cycle] | Mapping[str, Sequence[Cycle]],
    *,
    chains: Sequence[Mapping[str, Any]] = (),
    title: str = "",
    timing: Timing = Timing(),
) -> str:
    """`program` (tester_program.cycles on `chip`, or its pattern_blocks: a Pattern
    block each, in one burst) as STIL. `chains` are the scan manifest's chains, for
    ScanStructures."""
    blocks = program if isinstance(program, Mapping) else {ONE_BLOCK: program}
    applied_cycles = [cycle for block in blocks.values() for cycle in block]
    groups = _groups(chip)
    lines = ["STIL 1.0;", "", "Header {"]
    lines.append(
        f"    Title {_quoted(title or f'FaultFlow scan patterns: {chip.top}')};"
    )
    overlapped = any(
        cycle.unloading not in (None, cycle.pattern) for cycle in applied_cycles
    )
    setup = _setup_run(applied_cycles)
    applied = (
        "Each load also unloads the pattern before; the "
        + ("test_setup macro and the " if setup else "")
        + "preamble are given once, first, and a last unload ends the patterns"
        + (" of each Pattern block." if len(blocks) > 1 else ".")
        if overlapped
        else "Each pattern alone: its "
        + ("test_setup macro, " if setup else "")
        + "preamble, load, launch, capture and unload, as FaultFlow grades it."
    )
    lines += [
        '    Source "FaultFlow";',
        f"    Ann {{* {applied} *}}",
        *(
            f"    Ann {{* {name}: {BLOCK_NOTES[name]} *}}"
            for name in blocks
            if name in BLOCK_NOTES
        ),
        "}",
        "",
        "Signals {",
    ]
    lines += [f"    {_quoted(name)} In;" for name in chip.inputs]
    lines += [f"    {_quoted(name)} Out;" for name in chip.outputs]
    lines += ["}", "", "SignalGroups {"]
    named = (
        ("_pi", groups.pi),
        ("_po", groups.po),
        ("_si", groups.si),
        ("_so", groups.so),
        ("_clk", groups.clk),
        ("_se", [groups.se]),
    )
    present = {group: members for group, members in named if members}
    for group, members in present.items():
        expression = " + ".join(_quoted(member) for member in members)
        lines.append(f"    {_quoted(group)} = '{expression}';")
    lines += ["}", "", "Timing {", f"    WaveformTable {_quoted(WAVEFORM_TABLE)} {{"]
    lines += [f"        Period '{timing.period}ns';", "        Waveforms {"]
    for group in ("_pi", "_si", "_se"):
        if group in present:
            lines.append(f"            {_quoted(group)} {{ 01 {{ '0ns' D/U; }} }}")
    if any(groups.clk_off):
        # A clock that idles high (1) pulses low at the rise time and back high at
        # the fall time (N): its flops capture on the rise that ends the pulse.
        lines.append(
            f"            {_quoted('_clk')} {{ 0P1N {{ '0ns' D/D/U/U; "
            f"'{timing.clock_rise}ns' D/U/U/D; '{timing.clock_fall}ns' D/D/U/U; }} }}"
        )
    else:
        lines.append(
            f"            {_quoted('_clk')} {{ 0P {{ '0ns' D; "
            f"'{timing.clock_rise}ns' D/U; '{timing.clock_fall}ns' D; }} }}"
        )
    for group in ("_po", "_so"):
        if group in present:
            lines.append(
                f"            {_quoted(group)} {{ LHX {{ '0ns' X; "
                f"'{timing.strobe}ns' L/H/X; }} }}"
            )
    lines += ["        }", "    }", "}", ""]
    if chip.scan_ins and chip.scan_outs and chains:
        lines += _scan_structures(chip, chains)
    held = [("_pi", "#" * len(groups.pi))]
    held += [("_se", "1"), ("_po", "X" * len(groups.po))]
    lines += [
        f"PatternBurst {_quoted(BURST)} {{",
        f"    PatList {{ {' '.join(f'{_quoted(name)};' for name in blocks)} }}",
        "}",
        "",
        "PatternExec {",
        f"    PatternBurst {_quoted(BURST)};",
        "}",
        "",
        "Procedures {",
        f"    {_quoted(PROCEDURE)} {{",
        f"        W {_quoted(WAVEFORM_TABLE)};",
        f"        C {{ {_assign(held)} }}",
    ]
    shifted = [("_si", "#" * len(groups.si))] if groups.si else []
    shifted += [("_so", "#" * len(groups.so)), ("_clk", groups.pulse())]
    lines += [f"        Shift {{ V {{ {_assign(shifted)} }} }}", "    }", "}", ""]
    if setup:
        lines += [
            "MacroDefs {",
            f"    {_quoted(SETUP_MACRO)} {{",
            f"        W {_quoted(WAVEFORM_TABLE)};",
        ]
        lines += [
            f"        V {{ {_assign(_full_vector(cycle, groups))} }}" for cycle in setup
        ]
        lines += ["    }", "}", ""]
    for name, block in blocks.items():
        lines += [f"Pattern {_quoted(name)} {{", f"    W {_quoted(WAVEFORM_TABLE)};"]
        lines += _Patterns(chip, groups, setup).write(block)
        lines += ["}", ""]
    return "\n".join(lines)


def _setup_run(program: Sequence[Cycle]) -> list[Cycle]:
    """The first run of setup cycles in `program`: the test_setup macro's."""
    for (_, phase), run in groupby(program, key=lambda c: (c.pattern, c.phase)):
        if phase == "setup":
            return list(run)
    return []


def _clock_data(cycle: Cycle, groups: _Groups) -> str:
    """Each scan clock's waveform character in `cycle`: P (N for a clock idling
    high) where it pulses, 0 (1) where it idles."""
    return "".join(
        (
            pulse
            if cycle.pulse and (cycle.clocks is None or clock in cycle.clocks)
            else idle
        )
        for clock, pulse, idle in zip(groups.clk, groups.pulse(), groups.idle())
    )


def _full_vector(cycle: Cycle, groups: _Groups) -> list[tuple[str, str]]:
    """A vector setting every group: `cycle`'s inputs and clocks, and what it
    compares (X where nothing)."""
    return [
        ("_pi", _drive(cycle, groups.pi)),
        ("_si", _drive(cycle, groups.si)),
        ("_se", _drive(cycle, [groups.se])),
        ("_po", _compare(cycle, groups.po)),
        ("_so", _compare(cycle, groups.so)),
        ("_clk", _clock_data(cycle, groups)),
    ]


def _scan_structures(chip: Chip, chains: Sequence[Mapping[str, Any]]) -> list[str]:
    lines = ["ScanStructures {"]
    for chain in sorted(chains, key=lambda c: int(c["index"])):
        index = int(chain["index"])
        if not (chip.scan_ins[index] and chip.scan_outs[index]):
            continue  # a chain the tester has no pin for (EXTEST's core chains)
        # The manifest names the scanned design's cells; the chip's netlist has
        # them under its prefix (the composed chip's core instance).
        cells = " ".join(
            _quoted(f"{chip.instance_prefix}{cell}") for cell in chain.get("cells", [])
        )
        lines += [
            f"    ScanChain {_quoted(f'chain_{index}')} {{",
            f"        ScanLength {int(chain['length'])};",
            f"        ScanIn {_quoted(chip.scan_ins[index])};",
            f"        ScanOut {_quoted(chip.scan_outs[index])};",
            "        ScanMasterClock "
            + " ".join(_quoted(clock) for clock in chip.clocks)
            + ";",
        ]
        if cells:
            lines.append(f"        ScanCells {cells};")
        lines.append("    }")
    return lines + ["}", ""]


class _Patterns:
    """The Pattern block's statements for a program: a run of one pattern's one
    phase at a time -- a Loop for a preamble, a load_unload call for a load or an
    unload, a vector for a launch or a capture. STIL keeps every signal's last
    waveform character, so the writer keeps what each group holds and a condition
    statement sets only what a run needs changed; after a call, which readers end
    differently, it counts on nothing."""

    def __init__(
        self, chip: Chip, groups: _Groups, setup: Sequence[Cycle] = ()
    ) -> None:
        self.chip = chip
        self.groups = groups
        self.setup = list(setup)  # the test_setup macro's cycles
        self.held: dict[str, str] = {}
        self.lines: list[str] = []

    def write(self, program: Sequence[Cycle]) -> list[str]:
        labelled: int | None = None
        for (pattern, phase), run in groupby(
            program, key=lambda cycle: (cycle.pattern, cycle.phase)
        ):
            cycles = list(run)
            if phase != "setup" and any(not cycle.pulse for cycle in cycles):
                raise ScanError(f"STIL: pattern {pattern} has a cycle with no pulse")
            if pattern != labelled:
                self.lines.append(f'    "pattern {pattern}":')
                labelled = pattern
            if phase == "setup":
                self._setup(pattern, cycles)
            elif phase == "preamble":
                self._preamble(pattern, cycles)
            elif phase in ("load", "unload"):
                self._shifts(pattern, cycles)
            elif phase in ("launch", "capture"):
                for cycle in cycles:
                    self._vector(cycle)
            else:
                raise ScanError(f"STIL: pattern {pattern} has a {phase} phase")
        return self.lines

    def _condition(self, wanted: Sequence[tuple[str, str]]) -> None:
        changes = [(g, data) for g, data in wanted if data and self.held.get(g) != data]
        if changes:
            self.lines.append(f"    C {{ {_assign(changes)} }}")
            self.held.update(changes)

    def _same(self, cycles: Sequence[Cycle], names: Sequence[str]) -> str:
        values = {_drive(cycle, names) for cycle in cycles}
        if len(values) != 1:
            raise ScanError(f"STIL: pattern {cycles[0].pattern}'s inputs change")
        return values.pop()

    def _preamble(self, pattern: int, cycles: list[Cycle]) -> None:
        groups = self.groups
        if any(v is not None for c in cycles for v in c.expect.values()):
            raise ScanError(f"STIL: pattern {pattern}'s preamble compares")
        if self._same(cycles, [groups.se]) != "0":
            raise ScanError(f"STIL: pattern {pattern}'s preamble shifts")
        self._condition(
            [
                ("_pi", self._same(cycles, groups.pi)),
                ("_si", self._same(cycles, groups.si)),
                ("_se", "0"),
                ("_po", "X" * len(groups.po)),
                ("_so", "X" * len(groups.so)),
            ]
        )
        pulse = groups.pulse()
        self.lines.append(
            f"    Loop {len(cycles)} {{ V {{ {_assign([('_clk', pulse)])} }} }}"
        )
        self.held["_clk"] = pulse

    def _shifts(self, pattern: int, cycles: list[Cycle]) -> None:
        """A call of the load_unload procedure: the inputs' values, and a character
        per shift for each scan input (the load's bits, or a channel's) and each
        scan output (compared, or X)."""
        groups = self.groups
        if self._same(cycles, [groups.se]) != "1":
            raise ScanError(f"STIL: pattern {pattern} shifts with scan enable off")
        data = [("_pi", self._same(cycles, groups.pi))]
        for pin in groups.si:
            data.append((pin, "".join(str(int(c.inputs[pin])) for c in cycles)))
        for pin in groups.so:
            data.append((pin, "".join(_compare(c, [pin]) for c in cycles)))
        self.lines.append(f"    Call {_quoted(PROCEDURE)} {{ {_assign(data)} }}")
        self.held = {}

    def _setup(self, pattern: int, cycles: list[Cycle]) -> None:
        """A call of the test_setup macro, whose vectors set every signal; after
        it the writer counts on nothing."""
        want = [_full_vector(cycle, self.groups) for cycle in self.setup]
        if [_full_vector(cycle, self.groups) for cycle in cycles] != want:
            raise ScanError(
                f"STIL: pattern {pattern}'s test setup program differs from the "
                "first pattern's, the test_setup macro"
            )
        self.lines.append(f"    Macro {_quoted(SETUP_MACRO)};")
        self.held = {}

    def _vector(self, cycle: Cycle) -> None:
        vector = _full_vector(cycle, self.groups)
        self.lines.append(f"    V {{ {_assign(vector)} }}")
        self.held.update((group, data) for group, data in vector if data)
