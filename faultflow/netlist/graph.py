"""A netlist to look around in: what drives a signal, what it drives, where it starts.

:class:`NetlistGraph` indexes a Yosys JSON module of mapped cells once. A command names
a place in it (:meth:`NetlistGraph.place`) by a cell, a pin (``C12/Y``), a net, a port
bit or a fault site key, with a cell's short name (:mod:`faultflow.netlist.cell_names`)
or its own.

A trace (:meth:`fan_in`, :meth:`fan_out`) goes cell by cell and stops at what starts or
ends a signal: a port, a flop, a latch, a constant, a blackbox. With ``through_ffs`` it
goes on through a flop by its data, enable, clear and preset pins, never its clock or
scan pins, which would lead to the whole clock tree and scan chain. An added test block
(TAP, decompressor) is one box it stops at, unless ``expand`` names it; memory BIST,
which scan ATPG tests as it does the design, and the wrapper's cells are always open. A
boundary cell's mux, gate and flop show as one."""

from __future__ import annotations

import heapq
import itertools
from collections import deque
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from faultflow.control_trace import port_bits
from faultflow.netlist.cell_names import (
    BLACKBOX,
    BLOCKS,
    FLOP,
    LATCH,
    MBIST,
    WRAPPER,
    CellName,
    CellNames,
)
from faultflow.scan.stitch import _lookup_cell

OPEN_BLOCKS = frozenset({MBIST, WRAPPER})
# A boundary cell's pins, as IEEE 1500 calls them.
_BOUNDARY_PINS = ("CFI", "CFO", "CTI", "CTO")
# Its cells, as a place names them (WI5/FF), and their roles.
_PARTS = {"FF": "flop", "mux": "mux", "gate": "gate"}


class NetlistLookupError(RuntimeError):
    """A name the netlist doesn't have, or that fits two things."""


@dataclass(frozen=True)
class Place:
    """What a command's argument names: ``cells``, one cell (a boundary cell's three),
    or one net, as the ``pin`` (instance, pin) or name given."""

    text: str
    cells: tuple[str, ...] = ()
    net: int | str | None = None
    pin: tuple[str, str] | None = None


@dataclass(frozen=True)
class Step:
    """One thing a trace reached, ``depth`` cells away: what (``cell``, ``port``,
    ``const``, ``block`` or ``undriven``), its short name, the netlist's own, its
    library cell, the net it was reached by and its pin on that net. ``end``: the trace
    stops there. ``loop``: it leads back to where the trace started."""

    depth: int
    what: str
    name: str
    instance: str
    cell_type: str
    net: str
    pin: str
    end: bool
    loop: bool = False


@dataclass(frozen=True)
class Hop:
    """A cell on a path: in by one pin, out by another, onto ``net``."""

    name: str
    instance: str
    cell_type: str
    in_pin: str
    out_pin: str
    net: str


def _pretty(cell_type: str) -> str:
    return cell_type.lstrip("\\")


class NetlistGraph:
    def __init__(
        self,
        module: Mapping[str, Any],
        cell_map: Mapping[str, Any],
        names: CellNames,
        *,
        chains: Sequence[Mapping[str, Any]] = (),
        core_prefix: str = "",
    ) -> None:
        self.names = names
        self.cells: Mapping[str, Any] = module.get("cells", {})
        self._map = cell_map
        self._entries: dict[str, dict[str, Any]] = {}
        self._outputs: dict[str, frozenset[str]] = {}  # by cell type
        self._pins: dict[tuple[str, bool], list[str]] = {}
        self.inputs = {net: name for name, net in port_bits(module, "input")}
        self.outputs: dict[int, list[str]] = {}
        for direction in ("output", "inout"):
            for name, net in port_bits(module, direction):
                self.outputs.setdefault(net, []).append(name)
        for name, net in port_bits(module, "inout"):
            self.inputs.setdefault(net, name)
        # A net has one driver, but a tristate bus.
        self.drivers: dict[int, list[tuple[str, str]]] = {}
        self.readers: dict[int, list[tuple[str, str]]] = {}
        for instance, cell in self.cells.items():
            for pin, bits in cell.get("connections", {}).items():
                into = self.drivers if self.is_output(instance, pin) else self.readers
                for bit in bits:
                    if isinstance(bit, int):
                        into.setdefault(bit, []).append((instance, pin))
        self._net_of: dict[str, int | str] = {}
        self._buses: dict[str, list[str]] = {}
        self._name_of: dict[int, str] = {}
        self._name_nets(module)
        # Scan flop -> (chain name, place), and chain name -> its flops.
        self.chains: dict[str, list[str]] = {}
        self.place_in_chain: dict[str, tuple[str, int]] = {}
        counts: dict[str, int] = {}
        for chain in chains:
            flops = [f"{core_prefix}{cell}" for cell in chain.get("cells", [])]
            row = names.of(flops[0]) if flops else None
            prefix = "wchain" if row is not None and row.block == WRAPPER else "chain"
            label = f"{prefix}{counts.get(prefix, 0)}"
            counts[prefix] = counts.get(prefix, 0) + 1
            self.chains[label] = flops
            for at, flop in enumerate(flops):
                self.place_in_chain[flop] = (label, at)

    # --- what is what ---------------------------------------------------------------

    def _name_nets(self, module: Mapping[str, Any]) -> None:
        """Every net name and port bit, and for each net the one shown: a port's, else
        a name of the source's, else Yosys's own."""
        ranked: dict[int, tuple[int, int, str]] = {}

        def add(name: str, entry: Mapping[str, Any], rank: int) -> None:
            bits = entry.get("bits", [])
            offset = int(entry.get("offset", 0))
            down = bool(entry.get("upto", 0))
            labels = [name]
            if len(bits) != 1 or offset:
                last = len(bits) - 1
                labels = [
                    f"{name}[{offset + (last - i if down else i)}]"
                    for i in range(len(bits))
                ]
                self._buses.setdefault(name, labels)
            for label, bit in zip(labels, bits):
                self._net_of.setdefault(label, bit)
                if isinstance(bit, int):
                    key = (rank, len(label), label)
                    if bit not in ranked or key < ranked[bit]:
                        ranked[bit] = key

        for name, port in module.get("ports", {}).items():
            add(str(name), port, 0)
        for name, entry in module.get("netnames", {}).items():
            add(str(name), entry, 2 if entry.get("hide_name") else 1)
        self._name_of = {net: key[2] for net, key in ranked.items()}

    def net_name(self, net: int | str) -> str:
        if isinstance(net, str):
            return f"constant {net}"
        return self._name_of.get(net, f"net:{net}")

    def net_names(self) -> Mapping[int, str]:
        """Every named net's shown name."""
        return self._name_of

    def entry(self, instance: str) -> dict[str, Any]:
        """The cell's cell-map entry, {} without one."""
        cell_type = str(self.cells[instance].get("type", ""))
        if cell_type not in self._entries:
            found = _lookup_cell(self._map, cell_type)
            self._entries[cell_type] = found[1] if found is not None else {}
        return self._entries[cell_type]

    def is_output(self, instance: str, pin: str) -> bool:
        cell = self.cells[instance]
        direction = cell.get("port_directions", {}).get(pin)
        if direction is not None:
            return bool(direction != "input")
        cell_type = str(cell.get("type", ""))
        if cell_type not in self._outputs:
            outputs = self.entry(instance).get("outputs") or {}
            self._outputs[cell_type] = frozenset(str(p) for p in outputs.values())
        return pin in self._outputs[cell_type]

    def role(self, instance: str, pin: str) -> str:
        """What the pin is for, the same word in every library: data, select, clock,
        enable, clear, preset, scan in, scan enable, or output."""
        if self.is_output(instance, pin):
            return "output"
        entry = self.entry(instance)
        ff = entry.get("ff") or {}
        gate = entry.get("icg") or {}
        buffer = entry.get("tbuf") or {}
        scan = ff.get("scan") or {}
        for role, wanted in (
            ("clock", ff.get("clock")),
            ("clock", gate.get("clock")),
            ("clear", (ff.get("clear") or {}).get("pin")),
            ("preset", (ff.get("preset") or {}).get("pin")),
            ("enable", (ff.get("enable") or {}).get("pin")),
            ("enable", gate.get("enable")),
            ("enable", buffer.get("enable")),
            ("scan in", scan.get("in")),
            ("scan enable", scan.get("enable")),
        ):
            if pin == wanted:
                return (
                    "enable"
                    if role == "clock" and self.kind(instance) == LATCH
                    else role
                )
        kind = str(entry.get("gate_type", ""))
        inputs = [str(p) for p in entry.get("inputs", [])]
        selects = 2 if kind == "MUX4" else 1 if kind.startswith("MUX2") else 0
        if selects and pin in inputs[-selects:]:
            return "select"
        if entry.get("node_type") == "ICG":
            return "test enable"
        return "data" if entry else ""

    def row(self, instance: str) -> CellName:
        row = self.names.of(instance)
        assert row is not None, instance
        return row

    def kind(self, instance: str) -> str:
        return self.row(instance).kind

    def pins(self, instance: str, *, outputs: bool) -> list[str]:
        """The cell's pins one way, in the cell map's order."""
        known = self._pins.get((instance, outputs))
        if known is not None:
            return known
        connections = self.cells[instance].get("connections", {})
        order = [str(p) for p in self.entry(instance).get("inputs", [])]
        found = [p for p in connections if self.is_output(instance, p) == outputs]
        found.sort(key=lambda p: (order.index(p) if p in order else len(order), p))
        self._pins[instance, outputs] = found
        return found

    def nets_at(self, instance: str, pin: str) -> list[int | str]:
        return list(self.cells[instance].get("connections", {}).get(pin, []))

    # --- naming a place -------------------------------------------------------------

    def place(self, text: str) -> Place:
        """The place ``text`` names. The netlist's own names come before short ones."""
        if text.startswith("net:"):
            return self._site(text)
        found: list[Place] = []
        if text in self._net_of:
            found.append(Place(text, net=self._net_of[text]))
        elif text in self._buses:
            bits = self._buses[text]
            shown = ", ".join(bits[:4]) + (", ..." if len(bits) > 4 else "")
            raise NetlistLookupError(
                f"{text} is a bus: name one bit of it ({shown}), in the shell in "
                f"braces, {{{bits[0]}}}"
            )
        if text in self.cells:
            found.append(Place(text, cells=(text,)))
        if not found:
            cells = tuple(row.instance for row in self.names.find(text))
            if cells:
                return Place(text, cells=cells)
            pin = self._pin(text)
            if pin is not None:
                return pin
        if not found:
            raise NetlistLookupError(
                f"the netlist has no cell, pin, net or port called {text}"
            )
        if len(found) > 1:
            raise NetlistLookupError(
                f"{text} is both a net and a cell of the netlist: name a pin of the "
                f"cell ({text}/<pin>), or the net by its key, net:{found[0].net}:stem"
            )
        return found[0]

    def _site(self, key: str) -> Place:
        parts = key.split(":", 3)
        constant = {"-1": "0", "-2": "1"}.get(parts[1])
        if len(parts) >= 3 and constant is not None:
            if parts[2] == "stem":
                return Place(key, net=constant)
            instance, _, pin = parts[-1].rpartition(":")
            if instance in self.cells and self.nets_at(instance, pin):
                return Place(key, net=constant, pin=(instance, pin))
        if len(parts) >= 3 and parts[1].isdigit():
            net = int(parts[1])
            if net in self.drivers or net in self.inputs or net in self.readers:
                if parts[2] == "stem":
                    return Place(key, net=net)
                instance, _, pin = parts[-1].rpartition(":")
                if parts[2] == "branch" and instance in self.cells:
                    if net in self.nets_at(instance, pin):
                        return Place(key, net=net, pin=(instance, pin))
        raise NetlistLookupError(f"the netlist has no fault site {key}")

    def _pin(self, text: str) -> Place | None:
        name, slash, pin = text.rpartition("/")
        if not slash:
            return None
        rows = self.names.find(name)
        if len(rows) > 1:  # a boundary cell: its flop, or one of its four pins
            by_role = {row.role: row.instance for row in rows}
            if pin in _PARTS:
                return Place(text, cells=(by_role[_PARTS[pin]],))
            at = self.boundary_pins(rows).get(pin)
            if at is None:
                raise NetlistLookupError(
                    f"{name} is a boundary cell: its pins are "
                    f"{', '.join(_BOUNDARY_PINS)}, and its cells {name}/mux, "
                    f"{name}/gate and {name}/FF"
                )
            return Place(text, net=self.nets_at(*at)[0], pin=at)
        if not rows:
            inner = self._pin(name)  # WI5/FF/Q
            if inner is None or not inner.cells:
                return None
            instance = inner.cells[0]
        else:
            instance = rows[0].instance
        nets = self.nets_at(instance, pin)
        if not nets:
            pins = ", ".join(self.cells[instance].get("connections", {}))
            raise NetlistLookupError(f"{name} has no pin {pin}: its pins are {pins}")
        if len(nets) > 1:
            raise NetlistLookupError(
                f"{text} is {len(nets)} bits wide: name one of its nets"
            )
        return Place(text, net=nets[0], pin=(instance, pin))

    def boundary_pins(self, rows: Sequence[CellName]) -> dict[str, tuple[str, str]]:
        """A boundary cell's pins as IEEE 1500 calls them, each as (cell, pin): its
        functional input and output, its scan input (once scanned) and output."""
        cell = {row.role: row.instance for row in rows}
        mux_inputs = self.entry(cell["mux"]).get("inputs", [])
        flop_ff = self.entry(cell["flop"]).get("ff") or {}
        pins = {
            "CFI": (cell["mux"], str(mux_inputs[0])),
            "CFO": (cell["gate"], self.pins(cell["gate"], outputs=True)[0]),
            "CTO": (cell["flop"], str(flop_ff["output"])),
        }
        scan_in = (flop_ff.get("scan") or {}).get("in")
        if scan_in:
            pins["CTI"] = (cell["flop"], str(scan_in))
        return pins

    def pin_name(self, instance: str, pin: str) -> str:
        """The pin as :meth:`place` takes it: C12/Y, WI5/CFI, WI5/FF/D."""
        row = self.row(instance)
        if row.block != WRAPPER:
            return f"{row.name}/{pin}"
        for known, at in self.boundary_pins(self.names.find(row.name)).items():
            if at == (instance, pin):
                return f"{row.name}/{known}"
        part = next(part for part, role in _PARTS.items() if role == row.role)
        return f"{row.name}/{part}/{pin}"

    def driver_name(self, net: int | str) -> str:
        """What drives the net, as a place: ``C12/Y``, a port, a constant."""
        if isinstance(net, str):
            return f"constant {net}"
        if net in self.drivers:
            return self.pin_name(*self.drivers[net][0])
        return self.inputs.get(net, "nothing")

    # --- tracing --------------------------------------------------------------------

    def _passes(self, instance: str, through_ffs: bool, outward: bool) -> list[str]:
        """The pins a trace goes on by, from the cell: none where it stops."""
        kind = self.kind(instance)
        if kind == BLACKBOX:
            return []
        pins = self.pins(instance, outputs=outward)
        if kind not in (FLOP, LATCH):
            return pins
        if not through_ffs:
            return []
        if outward:
            return pins
        return [p for p in pins if self._carries(instance, p)]

    def _carries(self, instance: str, pin: str) -> bool:
        """Whether a value at a flop's input pin goes on to its output, past the clock
        and the scan path."""
        return self.role(instance, pin) not in ("clock", "scan in", "scan enable")

    def _goes_on(self, step: Step, instance: str, outward: bool) -> bool:
        """Whether a value goes on through the cell from the pin it was reached by."""
        if not outward or self.kind(instance) not in (FLOP, LATCH):
            return True
        return self._carries(instance, step.pin)

    def fan_in(self, place: Place, **options: Any) -> list[Step]:
        """What drives the place (of a cell: its inputs), nearest first."""
        return self._trace(place, outward=False, **options)

    def fan_out(self, place: Place, **options: Any) -> list[Step]:
        """What the place (of a cell: its outputs) drives, nearest first."""
        return self._trace(place, outward=True, **options)

    def _start(self, place: Place, outward: bool) -> list[int | str]:
        if place.cells:
            return [
                net
                for instance in place.cells
                for pin in self.pins(instance, outputs=outward)
                for net in self.nets_at(instance, pin)
            ]
        assert place.net is not None
        return [place.net]

    def _trace(
        self,
        place: Place,
        *,
        outward: bool,
        depth: int | None = 1,
        through_ffs: bool = False,
        expand: Collection[str] = (),
    ) -> list[Step]:
        """``depth`` None: to the ends. Every cell, port and box comes once, at its
        nearest."""
        own = set(place.cells)
        if place.pin is not None:
            own.add(place.pin[0])
        opened = {*OPEN_BLOCKS, *expand, *(self.row(i).block for i in own)}
        # Inside one short name (a boundary cell) nothing is a step further.
        started = {self.row(i).name for i in place.cells}
        steps: list[Step] = []
        shown: set[tuple[str, str]] = set()
        gone: set[str] = set()
        seen: set[int | str] = set()
        front: deque[tuple[int, Any, list[tuple[str, str]] | None]]
        if outward and place.pin is not None and not self.is_output(*place.pin):
            # A pin that reads: a branch, which only its own cell sees.
            front = deque([(1, place.net, [place.pin])])
        else:
            front = deque((1, net, None) for net in self._start(place, outward))
        while front:
            level, net, only = front.popleft()
            if depth is not None and level > depth:
                continue
            if only is None:
                if net in seen:
                    continue
                seen.add(net)
            for step, instance in self._at(net, outward, level, only, opened):
                key = (step.what, step.name)
                loop = len(place.cells) == 1 and instance in place.cells
                inside = step.name in started and not loop
                if (key not in shown or loop) and not inside:
                    onward = instance and self._passes(instance, through_ffs, outward)
                    shown.add(key)
                    steps.append(
                        Step(
                            level,
                            step.what,
                            step.name,
                            step.instance,
                            step.cell_type,
                            step.net,
                            step.pin,
                            end=not onward
                            or not self._goes_on(step, instance, outward),
                            loop=loop,
                        )
                    )
                if not instance or instance in gone or step.what == "block":
                    continue
                if not self._goes_on(step, instance, outward):
                    continue  # not gone: its data may be reached yet
                gone.add(instance)
                if loop:
                    continue
                for pin in self._passes(instance, through_ffs, outward):
                    for onto in self.nets_at(instance, pin):
                        if step.name == self._shared_name(onto, outward, step.name):
                            front.appendleft((level, onto, None))
                        else:
                            front.append((level + 1, onto, None))
        return sorted(steps, key=lambda s: s.depth)

    def _shared_name(self, net: int | str, outward: bool, name: str) -> str:
        """``name`` when a boundary cell's other part is on the net, else ""."""
        if isinstance(net, str) or not name.startswith(("WI", "WO")):
            return ""
        ends = (self.readers if outward else self.drivers).get(net, [])
        rows = [self.row(instance) for instance, _ in ends]
        return name if any(r.block == WRAPPER and r.name == name for r in rows) else ""

    def _at(
        self,
        net: int | str | None,
        outward: bool,
        level: int,
        only: list[tuple[str, str]] | None,
        opened: Collection[str],
    ) -> Iterator[tuple[Step, str]]:
        """What is at the net's other side, each with its instance ("" for none)."""
        if net is None:
            return
        if isinstance(net, str) and not only:
            if not outward:
                name = f"constant {net}"
                yield Step(level, "const", name, "", "", name, "", True), ""
            return
        label = self.net_name(net)
        ends = only or (
            (self.readers if outward else self.drivers).get(net, [])
            if isinstance(net, int)
            else []
        )
        for instance, pin in ends:
            row = self.row(instance)
            if row.block and row.block not in opened:
                what = BLOCKS[row.block][0]
                yield Step(level, "block", row.block, "", what, label, "", True), ""
                continue
            if row.cell_type and self.entry(instance).get("node_type") == "CONST":
                yield Step(
                    level,
                    "const",
                    row.name,
                    instance,
                    _pretty(row.cell_type),
                    label,
                    pin,
                    True,
                ), ""
                continue
            yield Step(
                level,
                "cell",
                row.name,
                instance,
                _pretty(row.cell_type),
                label,
                pin,
                False,
            ), instance
        if only or isinstance(net, str):
            return
        if outward:
            for port in self.outputs.get(net, []):
                yield Step(
                    level, "port", port, port, "output port", label, "", True
                ), ""
        elif net in self.inputs:
            port = self.inputs[net]
            yield Step(level, "port", port, port, "input port", label, "", True), ""
        elif not ends:
            yield Step(
                level, "undriven", label, "", "nothing drives it", label, "", True
            ), ""

    def paths(
        self, start: Place, to: Place, *, most: int = 1, through_ffs: bool = False
    ) -> list[list[Hop]]:
        """Up to ``most`` paths from ``start`` forward to ``to``, the shortest first,
        none through a cell twice. A path doesn't stop at a test block."""
        targets = set(self._start(to, False)) if to.cells else {to.net}
        goal_cells = set(to.cells)
        goal_pin = to.pin if to.pin and not self.is_output(*to.pin) else None
        first = self._start(start, True)
        begin = [start.pin] if start.pin and not self.is_output(*start.pin) else None

        # How many cells each net is from the target, backwards.
        distance: dict[int | str, int] = {n: 0 for n in targets if n is not None}
        queue = deque(distance)
        while queue:
            net = queue.popleft()
            for instance, _ in self.drivers.get(net, []) if type(net) is int else []:
                for pin in self._passes(instance, through_ffs, False):
                    for source in self.nets_at(instance, pin):
                        if source not in distance:
                            distance[source] = distance[net] + 1
                            queue.append(source)

        order = itertools.count()
        heap: list[Any] = []

        def push(net: int | str, hops: tuple[Hop, ...], used: frozenset[str]) -> None:
            if net in distance:
                heapq.heappush(
                    heap, (len(hops) + distance[net], next(order), net, hops, used)
                )

        def cross(
            ends: Sequence[tuple[str, str]],
            hops: tuple[Hop, ...],
            used: frozenset[str],
        ) -> None:
            for instance, pin in ends:
                if instance in used or (
                    self.kind(instance) in (FLOP, LATCH)
                    and not self._carries(instance, pin)
                ):
                    continue
                row = self.row(instance)
                for out in self._passes(instance, through_ffs, True):
                    for onto in self.nets_at(instance, out):
                        hop = Hop(
                            row.name,
                            instance,
                            _pretty(row.cell_type),
                            pin,
                            out,
                            self.net_name(onto),
                        )
                        push(onto, (*hops, hop), used | {instance})

        if begin:
            if goal_pin == start.pin:
                return [[]]
            cross(begin, (), frozenset())
        else:
            for net in first:
                push(net, (), frozenset(start.cells))
        found: list[list[Hop]] = []
        seen: set[tuple[Any, ...]] = set()
        while heap and len(found) < most:
            _, _, net, hops, used = heapq.heappop(heap)
            if net in targets and not (goal_cells & used - set(start.cells)):
                key = tuple((h.instance, h.in_pin, h.out_pin) for h in hops)
                if key not in seen:
                    seen.add(key)
                    found.append(list(hops))
                    if len(found) == most:
                        break
            if type(net) is int:
                cross(self.readers.get(net, []), hops, used)
        return found
