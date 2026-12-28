"""Write a VCD (IEEE 1364), and a GTKWave save file that opens it with its signals
grouped. Neither knows anything of scan."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

# A var's VCD type, by its kind.
_TYPES = {"wire": "wire", "integer": "integer", "string": "string"}


@dataclass
class Signal:
    """One var: ``scope`` its scopes from the top down, ``width`` its bits, ``bits`` its
    range as written ("[7:0]"). ``changes``: (time, value), in time order; a value is a
    string of 0, 1 and x a bit (``wire``), a number (``integer``) or a word
    (``string``). ``label``: another name, for the save file."""

    scope: tuple[str, ...]
    name: str
    width: int = 1
    bits: str = ""
    kind: str = "wire"
    label: str = ""
    changes: list[tuple[int, str]] = field(default_factory=list)

    def at(self, time: int, value: str) -> None:
        """The value from ``time`` on. Times come in order; a later call for the same
        time wins."""
        while self.changes and self.changes[-1][0] >= time:
            self.changes.pop()
        if not self.changes or self.changes[-1][1] != value:
            self.changes.append((time, value))

    @property
    def path(self) -> str:
        return ".".join((*self.scope, vcd_name(self.name))) + self.bits


def vcd_name(name: str) -> str:
    """A netlist's name as one VCD word."""
    return re.sub(r"\s", "_", name)


def _code(number: int) -> str:
    code = ""
    while True:
        number, digit = divmod(number, 94)
        code += chr(33 + digit)
        if not number:
            return code
        number -= 1


def _value(signal: Signal, value: str, code: str) -> str:
    if signal.kind == "string":
        return f"s{vcd_name(value) or '-'} {code}"
    if signal.kind == "integer":
        return f"b{int(value):b} {code}"
    return f"{value}{code}" if signal.width == 1 else f"b{value} {code}"


def _unknown(signal: Signal) -> str:
    if signal.kind == "string":
        return ""
    return "0" if signal.kind == "integer" else "x" * signal.width


def write_vcd(
    path: Path,
    signals: Sequence[Signal],
    *,
    start: int = 0,
    end: int,
    comment: str = "",
) -> None:
    """Times are ps. Only what happens from ``start`` until ``end`` is written, with
    every signal's value at ``start``."""
    codes = [_code(i) for i in range(len(signals))]
    lines = ["$version FaultFlow $end"]
    if comment:
        lines.append(f"$comment {comment} $end")
    lines.append("$timescale 1ps $end")
    opened: tuple[str, ...] = ()
    # A scope is written once, so its signals come together.
    order = sorted(range(len(signals)), key=lambda i: _scope_order(signals, i))
    for i in order:
        signal = signals[i]
        shared = 0
        for a, b in zip(opened, signal.scope):
            if a != b:
                break
            shared += 1
        lines += ["$upscope $end"] * (len(opened) - shared)
        lines += [f"$scope module {vcd_name(s)} $end" for s in signal.scope[shared:]]
        opened = signal.scope
        width = 32 if signal.kind == "integer" else signal.width
        name = f"{vcd_name(signal.name)} {signal.bits}".rstrip()
        lines.append(f"$var {_TYPES[signal.kind]} {width} {codes[i]} {name} $end")
    lines += ["$upscope $end"] * len(opened)
    lines += ["$enddefinitions $end", f"#{start}", "$dumpvars"]
    events: list[tuple[int, int, str]] = []
    for i, signal in enumerate(signals):
        value = _unknown(signal)
        for time, new in signal.changes:
            if time <= start:
                value = new
            elif time < end:
                events.append((time, i, new))
        lines.append(_value(signal, value, codes[i]))
    lines.append("$end")
    now = start
    for time, i, new in sorted(events, key=lambda e: e[0]):
        if time != now:
            lines.append(f"#{time}")
            now = time
        lines.append(_value(signals[i], new, codes[i]))
    if now != end:
        lines.append(f"#{end}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _scope_order(signals: Sequence[Signal], index: int) -> tuple[int, ...]:
    """Each scope at the place its first signal has."""
    scope = signals[index].scope
    key = []
    for depth in range(1, len(scope) + 1):
        key.append(
            next(i for i, s in enumerate(signals) if s.scope[:depth] == scope[:depth])
        )
    return (*key, index)


def write_gtkw(
    path: Path, vcd: Path, signals: Sequence[Signal], *, marker: int
) -> None:
    """A GTKWave save file for ``vcd``: the signals under a heading per scope, with
    their labels, the marker at ``marker``."""
    lines = [
        "[*] FaultFlow",
        f'[dumpfile] "{vcd.resolve()}"',
        f"*-14.000000 {marker}" + " -1" * 26,
    ]
    scope: tuple[str, ...] = ()
    for signal in signals:
        if signal.scope != scope:
            scope = signal.scope
            lines += ["@200", f"-{' '.join(scope[1:]) or scope[0]}"]
        # Decimal, text (ASCII) or binary, right-justified.
        lines.append(
            {"integer": "@24", "string": "@820"}.get(
                signal.kind, "@28" if signal.width <= 64 else "@22"
            )
        )
        lines.append(
            f"+{{{signal.name}  {signal.label}}} {signal.path}"
            if signal.label
            else signal.path
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
