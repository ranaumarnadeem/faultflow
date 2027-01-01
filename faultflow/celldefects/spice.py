"""Decks for ngspice and Xyce, and their results.

A *copy* is one instance of the cell with a defect, a first and a second input pattern,
and the level its floating nets start at. Copies don't touch each other, so many share
one transient run. Each input is driven by the library's smallest inverter, as another
gate would: a short on an input is then a fight between two gates."""

from __future__ import annotations

import logging
import re
import struct
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple, Sequence

from faultflow.celldefects.netlist import RAILS, Subckt
from faultflow.celldefects.pdks import NGSPICE, Models
from faultflow.external_tools import ToolError, ToolMissing, need_tool, run_tool

log = logging.getLogger(__name__)

SLOT, EDGE = 2e-9, 50e-12  # one pattern's time, and its edges'
TIME_LIMIT = 900.0  # seconds for one deck


class Defect(NamedTuple):
    """``short`` a, b; ``off`` / ``on`` the transistor named a; ``open`` the pin a."""

    kind: str
    a: str
    b: str = ""

    def __str__(self) -> str:
        return f"{self.kind}:{self.a},{self.b}" if self.b else f"{self.kind}:{self.a}"


class Copy(NamedTuple):
    defect: Defect | None
    first: int
    when: int
    start: int


class Seen(NamedTuple):
    volts: tuple[float, ...]  # of each output, at the end of the second pattern
    amps: float  # drawn from the supply and through the inputs


@dataclass(frozen=True)
class Bench:
    """A cell, what drives it and the conditions: all a deck is made from."""

    cell: Subckt
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]
    inverter: Subckt
    inverter_in: str
    inverter_out: str
    simulator: str
    models: Models
    volts: float
    celsius: float
    load: float
    short_ohms: float
    slot: float = SLOT


def _safe(net: str) -> str:
    return re.sub(r"\W", "_", net).lower()


def _card(name: str, kind: str, nets: Sequence[str], model: str, params: str) -> str:
    return f"{kind}{name} {' '.join(nets)} {model} {params}".rstrip()


def _copy(
    bench: Bench, k: int, copy: Copy
) -> tuple[list[str], list[tuple[str, float]]]:
    """One copy's lines, and the voltages its nets start at."""
    volts, supply, defect = bench.volts, f"p{k}", copy.defect

    def net(name: str) -> str:
        if name in RAILS:
            return supply if RAILS[name] else "0"
        return f"n{k}_{_safe(name)}"

    lines = [f"vm{k} vdd {supply} 0"]
    starts = [(supply, volts)]
    for i, pin in enumerate(bench.inputs):
        # The inverter's input: the pattern's opposite.
        first = volts * (1 - (copy.first >> i & 1))
        then = volts * (1 - (copy.when >> i & 1))
        slot = bench.slot
        wave = (
            f"dc {first:g}"
            if first == then
            else f"pwl(0 {first:g} {slot:g} {first:g} {slot + EDGE:g} {then:g})"
        )
        lines.append(f"vi{k}_{i} s{k}_{i} 0 {wave}")
        for t in bench.inverter.transistors:
            nets = [
                (
                    f"s{k}_{i}"
                    if n == bench.inverter_in
                    else (
                        net(pin)
                        if n == bench.inverter_out
                        else net(n) if n in RAILS else f"g{k}_{i}_{_safe(n)}"
                    )
                )
                for n in t.nets
            ]
            name = f"d{k}_{i}_{_safe(t.name)}"
            model = bench.models.rename(t.model)
            lines.append(_card(name, _kind(t.name), nets, model, t.params))
        starts += [(f"s{k}_{i}", first), (net(pin), volts - first)]
    seen: set[str] = set()
    for t in bench.cell.transistors:
        nets = [net(n) for n in t.nets]
        if defect is not None and defect.kind == "open":
            cut = net(defect.a)
            nets = [f"{cut}_fl" if n == cut else n for n in nets]
        if defect is not None and defect.kind in ("on", "off") and defect.a == t.name:
            # A gate at the supply turns an NMOS on and a PMOS off.
            nets[1] = supply if (defect.kind == "on") != t.p_type else "0"
        seen.update(nets)
        name, model = f"{k}_{_safe(t.name)}", bench.models.rename(t.model)
        lines.append(_card(name, _kind(t.name), nets, model, t.params))
    if defect is not None and defect.kind == "short":
        a, b = net(defect.a), net(defect.b)
        lines.append(f"rd{k} {a} {b} {bench.short_ohms:g}")
    for out in bench.outputs:
        lines.append(f"cl{k}_{_safe(out)} {net(out)} 0 {bench.load:g}")
    driven = {net(pin) for pin in bench.inputs} | {supply, "0"}
    starts += [(n, volts * copy.start) for n in sorted(seen - driven)]
    if defect is not None and defect.kind == "open":
        # Nothing drives the cut pin: a weak tie holds what it started at.
        tie = supply if copy.start else "0"
        lines.append(f"rf{k} {net(defect.a)}_fl {tie} 1e5")
    return lines, starts


def _kind(name: str) -> str:
    return name[0].lower()


def _signals(bench: Bench, k: int) -> tuple[list[str], str, list[str]]:
    outs = [f"v(n{k}_{_safe(out)})" for out in bench.outputs]
    return outs, f"i(vm{k})", [f"i(vi{k}_{i})" for i in range(len(bench.inputs))]


def deck(bench: Bench, copies: Sequence[Copy]) -> str:
    lines = ["* FaultFlow cell defects", *bench.models.lines]
    lines.append(f"vdd vdd 0 {bench.volts:g}")
    starts, signals = [("vdd", bench.volts)], []
    for k, copy in enumerate(copies):
        more, at = _copy(bench, k, copy)
        lines += more
        starts += at
        outs, supply, inputs = _signals(bench, k)
        signals += [*outs, supply, *inputs]
    lines += [f".ic v({net})={value:g}" for net, value in starts]
    end = 2 * bench.slot
    rows = [" ".join(signals[i : i + 40]) for i in range(0, len(signals), 40)]
    if bench.simulator == NGSPICE:
        lines += [f".options temp={bench.celsius:g}", f".tran 10p {end:g} uic"]
        lines += [f".save {row}" for row in rows]
    else:
        lines += [
            f".options device temp={bench.celsius:g}",
            f".options output initial_interval={end:g}",
            f".tran 10p {end:g} uic",
            ".print tran format=csv",
            *(f"+ {row}" for row in rows),
        ]
    return "\n".join([*lines, ".end", ""])


def _last_ngspice(path: Path) -> dict[str, float]:
    """The last point of a binary raw file."""
    data = path.read_bytes()
    split = data.index(b"Binary:\n")
    head = data[:split].decode("utf-8", "replace").splitlines()

    def count(key: str) -> int:
        line = next(line for line in head if line.startswith(key))
        return int(line.split(":", 1)[1])

    width, points = count("No. Variables"), count("No. Points")
    at = next(i for i, line in enumerate(head) if line.startswith("Variables:")) + 1
    names = [line.split()[1].lower() for line in head[at : at + width]]
    offset = split + len(b"Binary:\n") + (points - 1) * width * 8
    return dict(zip(names, struct.unpack_from(f"<{width}d", data, offset)))


def _last_xyce(path: Path) -> dict[str, float]:
    rows = path.read_text(encoding="utf-8").strip().splitlines()
    names = [name.strip().lower() for name in rows[0].split(",")]
    return dict(zip(names, map(float, rows[-1].split(","))))


def _simulate(bench: Bench, copies: Sequence[Copy]) -> list[Seen]:
    with tempfile.TemporaryDirectory(prefix="faultflow-cell-") as folder:
        work = Path(folder)
        (work / "d.sp").write_text(deck(bench, copies), encoding="utf-8")
        program = need_tool(bench.simulator, "building defect tables")
        if bench.simulator == NGSPICE:
            init = [*bench.models.init, "set num_threads=1", ""]
            (work / ".spiceinit").write_text("\n".join(init), encoding="utf-8")
            argv = [program, "-b", "-r", "o.raw", "d.sp"]
        else:
            argv = [program, "-hspice-ext", "all", "d.sp"]
        done = run_tool(argv, merge_stderr=True, cwd=work, seconds=TIME_LIMIT)
        try:
            if bench.simulator == NGSPICE:
                last = _last_ngspice(work / "o.raw")
            else:
                last = _last_xyce(work / "d.sp.csv")
        except (OSError, ValueError, StopIteration, struct.error) as exc:
            raise ToolError(f"no result: {done.stdout[-400:]}") from exc
    if abs(last["time"] - 2 * bench.slot) > 1e-12:
        raise ToolError(f"stopped at {last['time']:g} s: {done.stdout[-400:]}")
    found = []
    for k in range(len(copies)):
        outs, supply, inputs = _signals(bench, k)
        amps = last[supply] + sum(max(0.0, -last[name]) for name in inputs)
        found.append(Seen(tuple(round(last[o], 4) for o in outs), amps))
    return found


def simulate(bench: Bench, copies: Sequence[Copy]) -> list[Seen | None]:
    """What each copy does; None for one that doesn't simulate even on its own."""
    try:
        return list(_simulate(bench, copies))
    except ToolMissing:
        raise
    except ToolError as exc:
        if len(copies) == 1:
            log.warning("%s %s: %s", bench.cell.name, copies[0], exc)
            return [None]
    half = len(copies) // 2
    return simulate(bench, copies[:half]) + simulate(bench, copies[half:])
