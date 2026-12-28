"""The chain test: what a tester shifts through the scan chains before any pattern, to
tell a broken chain from broken logic.

``00110011...`` goes in at every chain at once, scan enable on, no capture, and comes
out at the other end a chain's length later. It takes every flop through both values and
both changes, so a scan path stuck anywhere, or too slow to rise or to fall at the shift
speed, spoils it. It runs under the patterns' own test setup program and shift values.

What comes out is simulated on the chip's netlist, not assumed: a chain that inverts is
compared inverted. A bit is compared once the sequence has reached the chain's end. A
chain that doesn't pass the sequence on, as it is or inverted, is an error.

It tests the scan path, whose faults a campaign leaves out (``excluded_scan``): it adds
no coverage. A decompressor can't make the sequence and a compactor mixes the chains'
ends, so a chip taken through either has none (:class:`NoChainTest`)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from faultflow.scan.errors import ScanError
from faultflow.scan.tester_program import Chip, Cycle, cycles

CHAIN_TEST = "chain_test"
SEQUENCE = (0, 0, 1, 1)
# Bits compared at the longest chain's end: the sequence twice.
COMPARED = 2 * len(SEQUENCE)
POWER_UPS = 4


class NoChainTest(ScanError):
    """A chip this chain test doesn't fit; the message says why."""


def sequence_bit(t: int) -> int:
    return SEQUENCE[t % len(SEQUENCE)]


def _template(chip: Chip, pattern: Mapping[str, Any]) -> list[Cycle]:
    """The pattern's setup and preamble cycles, then one of its load."""
    own = cycles(chip, [pattern])
    before = [c for c in own if c.phase in ("setup", "preamble")]
    return [*before, next(c for c in own if c.phase == "load")]


def chain_test(
    core: Any,
    chip: Chip,
    pattern: Mapping[str, Any],
    cell_map: str | Path,
    *,
    unsupported: str = "fail",
    blackbox_instances: Sequence[str] = (),
) -> list[Cycle]:
    """The chain test's cycles on `chip`, as pattern 0's (the block's own numbers):
    `pattern`, one it is applied with, gives the setup and the values the inputs hold
    while the chains shift."""
    if chip.channel_ins:
        raise NoChainTest("a decompressor can't make the chain test's sequence")
    if chip.channel_bits:
        raise NoChainTest("a compactor mixes the chains' ends")
    chains = {
        chain: (pin, chip.scan_outs[chain], chip.chain_lengths[chain])
        for chain, pin in enumerate(chip.scan_ins)
        if pin and chip.scan_outs[chain] and chip.chain_lengths.get(chain)
    }
    if not chains:
        raise NoChainTest("the chip has no chain with a pin at both ends")
    if chip.json_path is None:
        raise NoChainTest("the chip's netlist wasn't written")
    *before, load = _template(chip, pattern)
    shifts = max(length for _, _, length in chains.values()) + COMPARED
    program = [replace(cycle, pattern=0) for cycle in before]
    first = len(program)
    for t in range(shifts):
        values = dict(load.inputs)
        values.update({pin: sequence_bit(t) for pin, _, _ in chains.values()})
        program.append(Cycle(0, CHAIN_TEST, values, {}))
    streams = _simulated(
        core,
        chip,
        program,
        [out for _, out, _ in chains.values()],
        cell_map,
        unsupported,
        [f"{chip.instance_prefix}{name}" for name in blackbox_instances],
    )
    for (chain, (_, out, length)), stream in zip(chains.items(), streams):
        got = stream[first + length :]
        sent = [sequence_bit(t) for t in range(len(got))]
        if got != sent and got != [1 - bit for bit in sent]:
            seen = "".join("x" if bit is None else str(bit) for bit in got)
            raise ScanError(
                f"chain {chain} doesn't pass the chain test on: {out} gives {seen} "
                f"for {''.join(map(str, sent))}"
            )
        for t, bit in enumerate(got):
            expect = program[first + length + t].expect
            assert isinstance(expect, dict)
            expect[out] = bit
    return program


def _simulated(
    core: Any,
    chip: Chip,
    program: Sequence[Cycle],
    outputs: Sequence[str],
    cell_map: str | Path,
    unsupported: str,
    blackboxes: list[str],
) -> list[list[int | None]]:
    """Each output's fault-free value at every cycle's strobe; None where it depends on
    how the flops powered up."""
    # Imported here: faultflow.wave imports this package's modules.
    from faultflow.scan.timing import Timing
    from faultflow.wave.trace import steps_of

    steps = steps_of(chip, program, Timing(), None)
    nets = {
        int(row["yosys_net_id"]): int(row["compiled_net_index"])
        for row in core.list_site_keys(
            str(chip.json_path), str(cell_map), unsupported, blackboxes
        )
        if row["kind"] == "stem"
    }
    bits: dict[str, int] = {}
    for name, port in chip.module["ports"].items():
        if port.get("direction") == "output":
            single = len(port["bits"]) == 1
            for i, bit in enumerate(port["bits"]):
                bits[name if single else f"{name}[{i}]"] = bit
    try:
        wanted = [nets[bits[out]] for out in outputs]
    except KeyError as exc:
        raise ScanError(f"a chain's scan output has no net: {exc}") from exc
    strobes = set(steps.first)
    rows = core.trace_sequence(
        str(chip.json_path),
        str(cell_map),
        chip.inputs,
        steps.rows,
        wanted,
        unsupported_policy=unsupported,
        blackbox_instances=blackboxes,
        power_ups=POWER_UPS,
        sample=[row in strobes for row in range(len(steps.rows))],
    )
    streams: list[list[int | None]] = []
    for column in range(len(wanted)):
        stream: list[int | None] = []
        for step in steps.first:
            seen = {rows[step][column] >> 2 * k & 1 for k in range(POWER_UPS)}
            stream.append(seen.pop() if len(seen) == 1 else None)
        streams.append(stream)
    return streams
