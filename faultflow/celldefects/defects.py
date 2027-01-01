"""A cell's defects, and which patterns each leaves a net floating at.

A floating net keeps the value an earlier pattern left, so what such a pattern shows
depends on what came before it. Which nets float follows from the connections alone,
never from a simulated voltage: a net can look driven in every run and still not be."""

from __future__ import annotations

import collections
import itertools
from typing import Iterator

from faultflow.celldefects.netlist import RAILS, Subckt
from faultflow.celldefects.spice import Defect

# A net's state at one pattern: a driven level; FIGHT, driven to a level in between;
# MAYBE, reached only through half-on transistors, or by an NMOS passing 1 or a PMOS
# passing 0; FLOATS, not driven, or controlled by a net that floats.
FIGHT, MAYBE, FLOATS = "A", "M", "U"
State = object  # 0, 1 or one of the above
# Each net's neighbours: through what kind of channel, and a PMOS's (None: a wire).
Links = dict[str, list[tuple[str, str, bool | None]]]


def list_defects(cell: Subckt, inputs: tuple[str, ...]) -> list[Defect]:
    """Shorts between nets that share a transistor and between inputs, every transistor
    always off and always on, every input cut. Each net pair once."""
    found: list[Defect] = []
    pairs: set[tuple[str, str]] = set()

    def short(a: str, b: str) -> None:
        x, y = sorted((a, b))
        if x != y and (x, y) not in pairs and not (x in RAILS and y in RAILS):
            pairs.add((x, y))
            found.append(Defect("short", x, y))

    for t in cell.transistors:
        short(t.gate, t.drain)
        short(t.gate, t.source)
        short(t.drain, t.source)
    for a, b in itertools.combinations(inputs, 2):
        short(a, b)
    for t in cell.transistors:
        found += [Defect("off", t.name), Defect("on", t.name)]
    return found + [Defect("open", pin) for pin in inputs]


def undriven(
    cell: Subckt, inputs: tuple[str, ...], outputs: tuple[str, ...], defect: Defect
) -> list[str]:
    """Per pattern: FLOATS if a net that decides an output floats, MAYBE if one may,
    else an empty string."""
    patterns = range(1 << len(inputs))
    if defect.kind == "open":
        return [FLOATS for _ in patterns]
    cone = _cone(cell, outputs, defect)
    found = []
    for pattern in patterns:
        states = _states(cell, inputs, defect, pattern)
        at = {states.get(net) for net in cone}
        found.append(FLOATS if FLOATS in at else MAYBE if MAYBE in at else "")
    return found


def _states(
    cell: Subckt, inputs: tuple[str, ...], defect: Defect, pattern: int
) -> dict[str, State]:
    # A short between two signals can close a loop: its value is guessed as 0 and as 1,
    # and known only if both guesses lead to the same level.
    if defect.kind != "short" or defect.a in RAILS or defect.b in RAILS:
        return _settle(cell, inputs, defect, pattern)[0]
    low, high = (_settle(cell, inputs, defect, pattern, guess)[1] for guess in (0, 1))
    known = low if low == high and low in (0, 1, FLOATS) else MAYBE
    return _settle(cell, inputs, defect, pattern, known)[0]


def _settle(
    cell: Subckt,
    inputs: tuple[str, ...],
    defect: Defect,
    pattern: int,
    guess: State = None,
) -> tuple[dict[str, State], State]:
    """Every net's state, with the shorted nets held at ``guess``; and the state their
    drivers would give them."""
    channels = []  # drain, source, what the gate is, PMOS
    nets: set[str] = set()
    for t in cell.transistors:
        gate = (
            defect.kind if defect.kind in ("on", "off") and defect.a == t.name else ""
        )
        channels.append((t.drain, t.source, gate or t.gate, bool(gate), t.p_type))
        nets |= {t.drain, t.source}
        if not gate:
            nets.add(t.gate)
    nets |= set(inputs)
    source: dict[str, State] = dict(RAILS)
    source.update({pin: pattern >> i & 1 for i, pin in enumerate(inputs)})
    wires: list[tuple[str, str]] = []
    if defect.kind == "short":
        a, b = defect.a, defect.b
        if a in RAILS or b in RAILS:
            source[a] = source[b] = RAILS[a if a in RAILS else b]
        else:
            # Another gate drives an input, so a short on it is a fight, not a win.
            for net in (a, b):
                if net in inputs:
                    source[f"@{net}"] = source.pop(net)
                    wires.append((net, f"@{net}"))
            wires.append((a, b))
    value: dict[str, State] = {net: FLOATS for net in nets}
    value.update(source)
    if guess is not None:
        value[defect.a] = value[defect.b] = guess
    natural: State = None
    for _ in range(4 * len(nets) + 4):
        links: Links = collections.defaultdict(list)
        for drain, src, gate, fixed, p_type in channels:
            level = gate if fixed else value[gate]
            if level in (0, 1):
                kind = "on" if (level == 0) == p_type else "off"
            else:
                kind = FIGHT if level == MAYBE else str(level)
            if kind != "off":
                links[drain].append((src, kind, p_type))
                links[src].append((drain, kind, p_type))
        for x, y in wires:
            links[x].append((y, "on", None))
            links[y].append((x, "on", None))
        new = dict(source)
        for net in nets - set(source):
            new[net] = _level(net, source, links)
        if guess is not None:
            natural = new[defect.a]
            new[defect.a] = new[defect.b] = guess
        if new == value:
            break
        value = new
    return value, natural


def _level(net: str, source: dict[str, State], links: Links) -> State:
    def reach(kinds: tuple[str, ...], full: int | None = None) -> set[str]:
        """What a path of these kinds connects to; ``full``: only through transistors
        that pass that level whole."""
        seen, todo = {net}, [net]
        while todo:
            at = todo.pop()
            if at in source:
                continue
            for other, kind, p_type in links[at]:
                whole = full is None or p_type is None or p_type == bool(full)
                if kind in kinds and other not in seen and whole:
                    seen.add(other)
                    todo.append(other)
        return seen

    may = reach(("on", FIGHT, FLOATS))
    if any(kind == FLOATS for n in may - set(source) for _, kind, _ in links[n]):
        return FLOATS
    if not any(n in source for n in reach(("on", FIGHT))):
        return FLOATS
    sure = [q for q in (0, 1) if any(source.get(n) == q for n in reach(("on",), q))]
    if not sure:
        return MAYBE
    return sure[0] if len({source[n] for n in may if n in source}) == 1 else FIGHT


def _cone(cell: Subckt, outputs: tuple[str, ...], defect: Defect) -> set[str]:
    """The outputs, and every net that controls a transistor on the way to them."""
    channel: dict[str, set[str]] = collections.defaultdict(set)
    for t in cell.transistors:
        channel[t.drain].add(t.source)
        channel[t.source].add(t.drain)
    if defect.kind == "short":
        channel[defect.a].add(defect.b)
        channel[defect.b].add(defect.a)

    def connected(net: str) -> Iterator[str]:
        seen, todo = {net}, [net]
        while todo:
            at = todo.pop()
            yield at
            new = {n for n in channel[at] if n not in seen and n not in RAILS}
            seen |= new
            todo += new

    found: set[str] = set()
    todo = list(outputs)
    while todo:
        net = todo.pop()
        if net in found or net in RAILS:
            continue
        found.add(net)
        part = set(connected(net))
        todo += [t.gate for t in cell.transistors if {t.drain, t.source} & part]
    return found
