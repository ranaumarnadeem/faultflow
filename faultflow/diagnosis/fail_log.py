"""What a tester saw fail, as a file.

The CSV has a line for each wrong bit, ``pattern,where,seen``. ``where`` is an output
(a compare at the capture), a scan output and the shift of the unload it came out in
(``scan_out_1:12``, the first is 0), or a chain and the flop's place in it
(``chain1:5``, as ``show-chain`` counts). ``seen`` is 0, 1 or x, and may be left out.
The chain test's bits have ``chain_test`` for a pattern. ``#`` starts a comment, and a
last line ``stopped`` says the tester gave up there: later bits may have failed too.

The output of FaultFlow's own testbench (:mod:`faultflow.scan.testbench`) is read as it
is. It prints a limited number of mismatches and then their count, which tells a log
that was cut."""

from __future__ import annotations

import csv
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from faultflow.scan.chain_test import CHAIN_TEST
from faultflow.scan.errors import ScanError
from faultflow.scan.tester_program import Chip, for_both_models

HEADER = ("pattern", "where", "seen")
STOPPED = "stopped"
CAPTURE = -1  # the shift of a compare at the capture


class FailLogError(ScanError):
    """A fail log that can't be read, or isn't of these patterns."""


class Bit(NamedTuple):
    """A compared bit: ``output`` at pattern ``pattern``'s capture, or in shift
    ``shift`` of its unload."""

    pattern: int
    output: str
    shift: int = CAPTURE


@dataclass(frozen=True)
class FailLog:
    bits: frozenset[Bit]
    chain_test: tuple[tuple[str, int], ...] = ()  # scan outputs and shifts
    # The tester stopped at its last failure, or listed no more.
    cut: bool = False


@dataclass
class Compares:
    """What the patterns compare: the bits a log may name."""

    chip: Chip
    patterns: Sequence[Mapping[str, Any]]
    chains: Mapping[str, Sequence[str]]  # chain name -> its flops, from the scan input
    applied: Collection[int] | None = None  # None: every pattern
    _rank: dict[int, int] = field(init=False)

    def __post_init__(self) -> None:
        # A run for both fault models is applied two-clock patterns first.
        order = list(range(len(self.patterns)))
        if for_both_models(self.patterns):
            order.sort(key=lambda n: not self.patterns[n].get("launch"))
        self._rank = {number: at for at, number in enumerate(order)}

    def expected(self, bit: Bit) -> int | None:
        """The good chip's value, None where nothing is compared."""
        pattern = self.patterns[bit.pattern]
        if bit.shift == CAPTURE:
            if bit.output in self.chip.scan_outs:
                return None
            value = pattern["capture_pi_values"].get(bit.output)
            compared = value is not None and bit.output in self.chip.outputs
            return int(value) if compared else None
        if bit.output not in self.chip.scan_outs or bit.shift < 0:
            return None
        chain = str(self.chip.scan_outs.index(bit.output))
        bits = pattern["expected_unload"].get(chain, [])
        mask = (pattern.get("unload_mask") or {}).get(chain)
        if bit.shift >= len(bits):
            return None
        if mask is not None and bit.shift < len(mask) and not mask[bit.shift]:
            return None
        return int(bits[bit.shift])

    def when(self, bit: Bit) -> tuple[int, int, int]:
        """Its place in the order a tester compares in. Bits of one strobe tie."""
        return self._rank[bit.pattern], int(bit.shift != CAPTURE), bit.shift

    def check(self, bit: Bit, seen: str, where: str) -> None:
        if not 0 <= bit.pattern < len(self.patterns):
            raise FailLogError(
                f"{where}: no pattern {bit.pattern}: they are 0 to "
                f"{len(self.patterns) - 1}"
            )
        if self.applied is not None and bit.pattern not in self.applied:
            raise FailLogError(f"{where}: pattern {bit.pattern} wasn't applied")
        expected = self.expected(bit)
        at = bit.output if bit.shift == CAPTURE else f"{bit.output}:{bit.shift}"
        if expected is None:
            raise FailLogError(f"{where}: pattern {bit.pattern} doesn't compare {at}")
        if seen == str(expected):
            raise FailLogError(
                f"{where}: pattern {bit.pattern} expects {expected} at {at}, so that "
                "is no failure: is the log of other patterns?"
            )

    def place(self, text: str) -> tuple[str, int]:
        """The output and shift a log's ``where`` names."""
        if text in self.chip.outputs:
            return text, CAPTURE
        name, colon, number = text.rpartition(":")
        if colon and number.isdigit():
            if name in self.chip.scan_outs:
                return name, int(number)
            if name in self.chains:
                index = list(self.chains).index(name)
                length = len(self.chains[name])
                if int(number) >= length:
                    raise FailLogError(
                        f"{name} has {length} flops, 0 to {length - 1}: no {text}"
                    )
                # The flop nearest the scan output comes out first.
                return self.chip.scan_outs[index], length - 1 - int(number)
        raise FailLogError(
            f"{text} is no output, no scan output with a shift (scan_out_0:12) and no "
            "flop of a chain (chain0:5)"
        )


_MISMATCH = re.compile(
    r"MISMATCH pattern (\d+) (?:unload, in pattern \d+'s )?(\w+), cycle \d+, "
    r"(?:shift (\d+), )?(.+): expected ([01]), got ([01xzXZ])\s*$"
)
_VERDICT = re.compile(r"(PASS|FAIL): (\d+) ")


def read(text: str, compares: Compares, max_fails: int | None = None) -> FailLog:
    """The log, checked against the patterns. ``max_fails``: the tester stops after so
    many failures."""
    if max_fails is not None and max_fails < 1:
        raise FailLogError("-max_fails is 1 or more")
    lines = text.splitlines()
    ours = any(ln.startswith("MISMATCH ") or _VERDICT.match(ln) for ln in lines)
    bits, chain_test, cut = (_testbench if ours else _csv)(lines, compares)
    if not bits and not chain_test:
        raise FailLogError("the log has no failures")
    if max_fails is not None and len(bits) + len(chain_test) >= max_fails:
        cut = True
    return FailLog(frozenset(bits), tuple(sorted(chain_test)), cut)


_Read = tuple[set[Bit], set[tuple[str, int]], bool]


def _testbench(lines: Sequence[str], compares: Compares) -> _Read:
    bits: set[Bit] = set()
    chain_test: set[tuple[str, int]] = set()
    total = None
    for number, line in enumerate(lines, 1):
        verdict = _VERDICT.match(line)
        if verdict:
            total = int(verdict[2]) if verdict[1] == "FAIL" else 0
        found = _MISMATCH.match(line)
        if found is None:
            if line.startswith("MISMATCH"):
                raise FailLogError(
                    f"line {number}: no mismatch as this version's testbench prints "
                    "it: write the testbench again"
                )
            continue
        pattern, phase, shift, output, _, seen = found.groups()
        if phase != "capture" and shift is None:
            raise FailLogError(
                f"line {number} names no shift, as an older testbench: write the "
                "testbench again"
            )
        if phase == CHAIN_TEST:
            chain_test.add((output, int(shift)))
            continue
        bit = Bit(int(pattern), output, CAPTURE if phase == "capture" else int(shift))
        compares.check(bit, seen.lower(), f"line {number}")
        bits.add(bit)
    # No verdict: the simulation didn't end.
    return bits, chain_test, total is None or total > len(bits) + len(chain_test)


def _csv(lines: Sequence[str], compares: Compares) -> _Read:
    bits: set[Bit] = set()
    chain_test: set[tuple[str, int]] = set()
    cut = False
    for number, line in enumerate(lines, 1):
        row = [cell.strip() for cell in next(csv.reader([line.partition("#")[0]]), [])]
        if not any(row) or tuple(r.lower() for r in row) in (HEADER, HEADER[:2]):
            continue
        where = f"line {number}"
        if cut:
            raise FailLogError(f"{where} comes after the line that says {STOPPED}")
        if row[0].lower() == STOPPED:
            cut = True
            continue
        if len(row) not in (2, 3):
            raise FailLogError(f"{where} isn't pattern,where,seen: {line.strip()}")
        seen = row[2].lower() if len(row) == 3 else ""
        if seen not in ("", "0", "1", "x", "z"):
            raise FailLogError(f"{where}: seen is 0, 1 or x, not {row[2]}")
        try:
            output, shift = compares.place(row[1])
        except FailLogError as exc:
            raise FailLogError(f"{where}: {exc}") from None
        if row[0].lower() == CHAIN_TEST:
            if shift == CAPTURE:
                raise FailLogError(f"{where}: the chain test compares scan outputs")
            chain_test.add((output, shift))
            continue
        if not row[0].isdigit():
            raise FailLogError(f"{where}: no pattern number: {row[0]}")
        bit = Bit(int(row[0]), output, shift)
        compares.check(bit, seen, where)
        bits.add(bit)
    return bits, chain_test, cut


def write(
    compares: Compares,
    bits: Collection[Bit],
    chain_test: Sequence[tuple[str, int, int]] = (),
    *,
    max_fails: int | None = None,
    note: str = "",
) -> tuple[str, int]:
    """The CSV of the failures in the order a tester meets them, and how many it holds.
    ``chain_test``: each one's scan output, shift and value seen."""
    if max_fails is not None and max_fails < 1:
        raise FailLogError("-max_fails is 1 or more")
    rows = [f"{CHAIN_TEST},{out}:{shift},{seen}" for out, shift, seen in chain_test]
    for bit in sorted(bits, key=lambda b: (compares.when(b), b.output)):
        expected = compares.expected(bit)
        assert expected is not None, bit
        at = bit.output if bit.shift == CAPTURE else f"{bit.output}:{bit.shift}"
        rows.append(f"{bit.pattern},{at},{1 - expected}")
    cut = max_fails is not None and len(rows) > max_fails
    if cut:
        rows = rows[:max_fails]
    head = [f"# {note}"] if note else []
    text = "\n".join([*head, ",".join(HEADER), *rows, *([STOPPED] if cut else [])])
    return text + "\n", len(rows)
