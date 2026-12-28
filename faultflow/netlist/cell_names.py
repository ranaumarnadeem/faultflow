"""Short names for a netlist's cells: ``C12``, ``FF7``, ``TAP_FF3``, ``WI5``.

A synthesized netlist calls its cells ``_1234_``. :func:`name_cells` gives each a name
saying what it is (:data:`KINDS`), beside its own, which stays good everywhere:

- The design's own cells are numbered from 1 per kind, in the order of their instance
  names, a number in a name counting as a number (``_9_`` before ``_10_``). The cells
  the synthesized netlist has come first, so what scan insertion or a decompressor adds
  later changes no name.
- A block FaultFlow or autoMBIST added has its tag in front (:data:`BLOCKS`), and
  numbers of its own.
- An IEEE 1500 boundary cell has one name for its mux, gate and flop: ``WI`` for an
  input port bit's, ``WO`` for an output one's, in the wrapper ring's order.

Which block a cell is in comes from what its insertion recorded, never from a guess: the
wrapper's cell attributes, the autoMBIST manifest's instances, and on a chip scan
compression or compaction composed, the prefix of the scanned design's cells.

:func:`store` keeps the names in the campaign database's ``cell_names`` table, one row a
cell, by the netlist file's hash."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Collection, Iterable, Mapping
from dataclasses import astuple, dataclass
from typing import Any

from faultflow.scan.stitch import _lookup_cell
from faultflow.wrap.cell import CELL_ATTR, INDEX_ATTR, INPUT, ROLE_ATTR, SIDE_ATTR
from faultflow.wrap.wsp import WSP_ATTR

# Raised when a cell's name could come out different for the same netlist: the rows an
# older version stored are then written again.
VERSION = 1

COMBINATIONAL, FLOP, LATCH, CLOCK_GATE, BLACKBOX = "C", "FF", "L", "CG", "BB"
KINDS = (COMBINATIONAL, FLOP, LATCH, CLOCK_GATE, BLACKBOX)
_KIND_OF = {"FF": FLOP, "LATCH": LATCH, "ICG": CLOCK_GATE}

DECOMPRESSOR, COMPACTOR, TAP, NETWORK, BOUNDARY = "DEC", "CMP", "TAP", "IJ", "BS"
WSP, MBIST, WRAPPER = "WSP", "MB", "WR"
# What each block is, and what grades its faults.
BLOCKS = {
    DECOMPRESSOR: ("scan decompressor", "ff.py shell-coverage"),
    COMPACTOR: ("scan compactor", "ff.py shell-coverage"),
    TAP: ("JTAG TAP controller", "ff.py jtag"),
    NETWORK: ("IJTAG network", "ff.py jtag"),
    BOUNDARY: ("boundary-scan register", "ff.py jtag"),
    WSP: ("IEEE 1500 serial port", "ff.py wsp"),
    MBIST: ("memory BIST", "scan ATPG"),
    WRAPPER: ("IEEE 1500 wrapper", "ff.py intest and ff.py extest"),
}
# autoMBIST's instance categories (integrations.autombist_coverage). The memories are
# the design's own blackboxes.
_BLOCK_OF_CATEGORY = {
    "jtag_tap": TAP,
    "ijtag_sib": NETWORK,
    "ijtag_tdr": NETWORK,
    "ijtag_scan_mux": NETWORK,
    "bscan_cell": BOUNDARY,
    "bscan_mux": BOUNDARY,
    "mbist_controller": MBIST,
    "mbist_shell": MBIST,
    "self_repair": MBIST,
    "diagnosis": MBIST,
    "repair_remap": MBIST,
}
_ROLES = {"mux": "mux", "gate": "gate", "ff": "flop"}


@dataclass(frozen=True)
class CellName:
    """A cell's row: its instance, its short name, its kind (:data:`KINDS`), its library
    cell, the block it is in ("" for the design's own) and, in a boundary cell, its
    role: mux, gate or flop."""

    instance: str
    name: str
    kind: str
    cell_type: str
    block: str = ""
    role: str = ""


def _natural(name: str) -> tuple[Any, ...]:
    """Sorts ``_9_`` before ``_10_``; the name itself last, so no two are equal."""
    parts = re.split(r"(\d+)", name)
    return [(p, 0) if i % 2 == 0 else ("", int(p)) for i, p in enumerate(parts)], name


def _nets(cell: Mapping[str, Any]) -> set[int]:
    return {
        bit
        for bits in cell.get("connections", {}).values()
        for bit in bits
        if isinstance(bit, int)
    }


def _shell_blocks(
    module: Mapping[str, Any],
    cell_map: Mapping[str, Any],
    core_prefix: str,
    scan_outs: Collection[int],
) -> dict[str, str]:
    """The decompressor's and the compactor's cells of a composed chip, every cell not
    under ``core_prefix``: the compactor's are those a chain's scan output
    (``scan_outs``, nets) reaches, the rest are the decompressor's."""
    shell = {
        str(name): cell
        for name, cell in module.get("cells", {}).items()
        if not str(name).startswith(core_prefix)
    }
    readers: dict[int, list[str]] = {}
    drives: dict[str, set[int]] = {}
    for name, cell in shell.items():
        found = _lookup_cell(cell_map, str(cell.get("type", "")))
        outputs = set((found[1].get("outputs") or {}).values()) if found else set()
        connections = cell.get("connections", {})
        drives[name] = _nets(
            {"connections": {p: b for p, b in connections.items() if p in outputs}}
        )
        for net in _nets(cell) - drives[name]:
            readers.setdefault(net, []).append(name)
    reached: set[str] = set()
    front = list(scan_outs)
    while front:
        for name in readers.get(front.pop(), ()):
            if name not in reached:
                reached.add(name)
                front.extend(drives[name])
    return {name: COMPACTOR if name in reached else DECOMPRESSOR for name in shell}


def block_of_instances(categories: Mapping[str, str]) -> dict[str, str]:
    """Instance path -> block, of an autoMBIST manifest's instance categories. One this
    doesn't know is memory BIST's: what else autoMBIST adds."""
    return {
        path: _BLOCK_OF_CATEGORY.get(category, MBIST)
        for path, category in categories.items()
        if category != "memory"
    }


def _owner(name: str, paths: Mapping[str, str]) -> str:
    """The block of the instance whose logic the cell is: its path before a ``__`` of
    the cell's name, the longest one ("" with none)."""
    end = len(name)
    while end > 0:
        if name[:end] in paths:
            return paths[name[:end]]
        # Overlapping: "a___1_" is a cell "_1_" of "a".
        end = name.rfind("__", 0, end + 1)
    return ""


def name_cells(
    module: Mapping[str, Any],
    cell_map: Mapping[str, Any],
    *,
    base: Collection[str] = (),
    blackboxes: Collection[str] = (),
    instances: Mapping[str, str] | None = None,
    core_prefix: str = "",
    scan_outs: Collection[int] = (),
) -> list[CellName]:
    """Every cell of ``module`` (Yosys JSON), named.

    ``base``: the synthesized netlist's cells, numbered first; every cell with none.
    ``blackboxes``: the instances ``[blackbox]`` names. ``instances``:
    :func:`block_of_instances`. ``core_prefix``: on a composed chip, what the scanned
    design's cells are prefixed with -- they keep the names they have without it --
    and ``scan_outs``, the nets of the chains' scan outputs there."""
    cells: Mapping[str, Any] = module.get("cells", {})
    paths = instances or {}
    shell = (
        _shell_blocks(module, cell_map, core_prefix, scan_outs) if core_prefix else {}
    )
    kinds: dict[str, str] = {}

    def kind_of(name: str, cell_type: str) -> str:
        if name in blackboxes:
            return BLACKBOX
        if cell_type not in kinds:
            found = _lookup_cell(cell_map, cell_type)
            if found is None:
                # Yosys's own cells and the scan flow's helpers are gates.
                kinds[cell_type] = (
                    COMBINATIONAL if cell_type.startswith(("$", "\\$")) else BLACKBOX
                )
            elif found[1].get("unsupported"):
                kinds[cell_type] = BLACKBOX
            else:
                kinds[cell_type] = _KIND_OF.get(
                    str(found[1].get("node_type")), COMBINATIONAL
                )
        return kinds[cell_type]

    def own(name: str) -> str:
        return name[len(core_prefix) :] if name.startswith(core_prefix) else name

    known = set(base)
    prefixes = changed_prefixes(module, core_prefix)
    counts: dict[str, int] = {}

    def number(prefix: str) -> str:
        counts[prefix] = counts.get(prefix, 0) + 1
        return f"{prefixes.get(prefix, prefix)}{counts[prefix]}"

    # The design's own first, those the synthesized netlist has before the others.
    order = sorted(
        (str(name) for name in cells),
        key=lambda n: (
            n in shell,
            bool(known) and own(n) not in known,
            _natural(own(n)),
        ),
    )
    rows: dict[str, CellName] = {}
    boundary: list[tuple[int, str, str, str]] = []
    for name in order:
        cell = cells[name]
        attributes = cell.get("attributes", {})
        cell_type = str(cell.get("type", ""))
        kind = kind_of(own(name), cell_type)
        if CELL_ATTR in attributes:
            role = _ROLES[str(attributes[ROLE_ATTR])]
            index = int(str(attributes[INDEX_ATTR]))
            boundary.append((index, str(attributes[SIDE_ATTR]), name, role))
            continue
        if name in shell:
            block = shell[name]
        elif WSP_ATTR in attributes:
            block = WSP
        else:
            block = "" if kind == BLACKBOX else _owner(own(name), paths)
        prefix = f"{block}_{kind}" if block else kind
        rows[name] = CellName(name, number(prefix), kind, cell_type, block)
    names: dict[tuple[str, int], str] = {}
    for index, side, name, role in sorted(boundary):
        if (side, index) not in names:
            names[side, index] = number("WI" if side == INPUT else "WO")
        cell_type = str(cells[name].get("type", ""))
        kind = kind_of(name, cell_type)
        rows[name] = CellName(name, names[side, index], kind, cell_type, WRAPPER, role)
    return [rows[str(name)] for name in cells]


def changed_prefixes(
    module: Mapping[str, Any], core_prefix: str = ""
) -> dict[str, str]:
    """The prefixes the netlist's own names took, and what they become: a cell, wire or
    port already called like ``C12`` makes ``C`` into ``C_``."""
    prefixes = [
        *KINDS,
        "WI",
        "WO",
        *(f"{block}_{kind}" for block in BLOCKS for kind in KINDS),
    ]
    taken: dict[str, set[str]] = {}
    for group in ("cells", "netnames", "ports"):
        for name in module.get(group, {}):
            found = re.fullmatch(r"(.*?)\d+", str(name).removeprefix(core_prefix))
            if found:
                taken.setdefault(found[1], set()).add(str(name))
    free: dict[str, str] = {}
    for prefix in prefixes:
        new = prefix
        while new in taken:
            new += "_"
        if new != prefix:
            free[prefix] = new
    return free


def basis_of(*parts: Any) -> str:
    """A digest of what the names depend on beside the netlist itself."""
    text = json.dumps([VERSION, *parts], sort_keys=True, default=sorted)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def store(
    conn: sqlite3.Connection, netlist_hash: str, basis: str, rows: Iterable[CellName]
) -> None:
    """Replace the netlist's names, in one transaction."""
    with conn:
        conn.execute("DELETE FROM cell_names WHERE netlist_hash = ?", (netlist_hash,))
        conn.executemany(
            "INSERT INTO cell_names(netlist_hash, basis, instance, name, kind, "
            "cell_type, block, role) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ((netlist_hash, basis, *astuple(row)) for row in rows),
        )


def load(
    conn: sqlite3.Connection, netlist_hash: str, basis: str
) -> list[CellName] | None:
    """The names stored for the netlist, in its own order; None without any, or when
    they were made from something else than ``basis``."""
    found = conn.execute(
        "SELECT basis, instance, name, kind, cell_type, block, role FROM cell_names "
        "WHERE netlist_hash = ? ORDER BY rowid",
        (netlist_hash,),
    ).fetchall()
    if not found or str(found[0][0]) != basis:
        return None
    return [CellName(*(str(value) for value in row[1:])) for row in found]


class CellNames:
    """A netlist's names, looked up both ways."""

    def __init__(self, rows: Iterable[CellName]) -> None:
        self.rows = list(rows)
        self._by_instance = {row.instance: row for row in self.rows}
        self._by_name: dict[str, list[CellName]] = {}
        for row in self.rows:
            self._by_name.setdefault(row.name, []).append(row)

    def of(self, instance: str) -> CellName | None:
        """The row of a cell, by the netlist's name for it."""
        return self._by_instance.get(instance)

    def find(self, name: str) -> list[CellName]:
        """The cells ``name`` means: one instance, the cell with that short name, or a
        boundary cell's three. The netlist's own names come first."""
        row = self._by_instance.get(name)
        return [row] if row is not None else list(self._by_name.get(name, ()))
