"""Which cells of a library get a table, and each one's correct function: from the cell
map, evaluated by the core as everywhere else in FaultFlow."""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from faultflow.celldefects.errors import CellDefectError, Skipped
from faultflow.celldefects.netlist import RAILS, Subckt, read_subckt

_SKIPPED = {
    "FF": "a flip-flop: a later release",
    "LATCH": "a latch: a later release",
    "ICG": "a clock gate: a later release",
    "TBUF": "a tristate cell: a later release",
    "CONST": "has no inputs",
}
# Cell-map gate types with two outputs: the core's names for the sum and the carry.
_ADDERS = {"ADDF": ("ADDF", "ADDF_CO"), "ADDH": ("ADDH", "AND2")}
_DRIVE = re.compile(r"_(\d+|lp\d*|m)$")


@dataclass(frozen=True)
class LibraryCell:
    netlist: Subckt
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]
    truth: tuple[tuple[int, ...], ...]  # by pattern (input i is bit i), each output


def entry_for(cell_map: Mapping[str, Any], name: str) -> Mapping[str, Any] | None:
    for key, entry in cell_map.items():
        if not isinstance(entry, Mapping):
            continue
        variants = entry.get("variants")
        if name in variants if isinstance(variants, list) else name == key:
            return entry
    for key, entry in cell_map.items():
        if isinstance(entry, Mapping) and fnmatch.fnmatchcase(name, key):
            return entry
    return None


def read_cell(
    cell_map: Mapping[str, Any], netlist: Path, name: str, core: Any
) -> LibraryCell:
    """A combinational cell; Skipped, with the reason, for any other."""
    entry = entry_for(cell_map, name)
    if entry is None:
        raise Skipped("not in the library's cell map")
    if entry.get("unsupported"):
        raise Skipped("has no logic function (a physical cell)")
    kind = str(entry.get("node_type"))
    if kind != "GATE":
        raise Skipped(_SKIPPED.get(kind, f"a {kind} cell"))
    cell = read_subckt(netlist, name)
    pins = [str(pin) for pin in entry["inputs"]]
    # The map names each output by what it is (an adder's S and CO), then its pin.
    logical = {str(pin): str(what) for what, pin in entry["outputs"].items()}
    inputs = tuple(p for p in cell.ports if p in pins)
    outputs = tuple(p for p in cell.ports if p in logical)
    unknown = set(cell.ports) - set(inputs) - set(outputs) - set(RAILS)
    if unknown or set(pins) - set(inputs) or set(logical) - set(outputs):
        odd = unknown | set(pins) - set(inputs) | set(logical) - set(outputs)
        raise Skipped(f"its netlist and cell map differ on {', '.join(sorted(odd))}")
    gate = str(entry["gate_type"])

    def gate_of(pin: str) -> str:
        if gate not in _ADDERS:
            return gate
        total, carry = _ADDERS[gate]
        return total if logical[pin] in ("S", "YS") else carry

    truth = []
    for pattern in range(1 << len(inputs)):
        at = {pin: bool(pattern >> i & 1) for i, pin in enumerate(inputs)}
        values = [at[pin] for pin in pins]
        truth.append(tuple(int(core.eval_gate(gate_of(o), values)) for o in outputs))
    return LibraryCell(cell, inputs, outputs, tuple(truth))


def pick(names: Sequence[str], patterns: Sequence[str], smallest: bool) -> list[str]:
    """The cells asked for: by glob, on the whole name or on what follows ``__``; with
    ``smallest``, only the smallest drive strength of each function."""
    found = [
        name
        for name in names
        if not patterns
        or any(
            fnmatch.fnmatchcase(name, p)
            or fnmatch.fnmatchcase(name.rsplit("__", 1)[-1], p)
            for p in patterns
        )
    ]
    if not found:
        raise CellDefectError(f"no cell of the library matches {', '.join(patterns)}")
    if not smallest:
        return sorted(found)

    def size(name: str) -> tuple[int, int, str]:
        m = _DRIVE.search(name)
        drive = m[1] if m else ""
        return (0, int(drive), name) if drive.isdigit() else (1, 0, name)

    kept: dict[str, str] = {}
    for name in sorted(found, key=size):
        kept.setdefault(_DRIVE.sub("", name), name)
    return sorted(kept.values())
