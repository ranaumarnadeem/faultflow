"""Transistor netlists: one cell's ``.subckt`` from a library's SPICE file."""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass
from pathlib import Path

from faultflow.celldefects.errors import CellDefectError, Skipped

# The supply and well pins the supported libraries use, and their level.
RAILS = {
    **dict.fromkeys(("VPWR", "VPB", "VDD", "VNW", "VCC"), 1),
    **dict.fromkeys(("VGND", "VNB", "VSS", "VPW", "GND"), 0),
}
_TOKEN = re.compile(r"(?:[^\s'{]|'[^']*'|\{[^}]*\})+")


@dataclass(frozen=True)
class Transistor:
    name: str
    drain: str
    gate: str
    source: str
    bulk: str
    model: str
    params: str

    @property
    def p_type(self) -> bool:
        return re.search(r"pfet|pmos", self.model, re.I) is not None

    @property
    def nets(self) -> tuple[str, str, str, str]:
        return self.drain, self.gate, self.source, self.bulk


@dataclass(frozen=True)
class Subckt:
    name: str
    ports: tuple[str, ...]
    transistors: tuple[Transistor, ...]

    @property
    def models(self) -> frozenset[str]:
        return frozenset(t.model for t in self.transistors)


@functools.lru_cache(maxsize=4)
def _bodies(path: Path) -> dict[str, tuple[tuple[str, ...], tuple[str, ...]]]:
    """Every subckt of a file: its ports and its lines."""
    lines: list[str] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise CellDefectError(f"cannot read the netlist {path}: {exc}") from exc
    for raw in text.splitlines():
        if raw.startswith("+") and lines:
            lines[-1] += " " + raw[1:]
        else:
            lines.append(raw)
    found: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}
    name = ""
    ports: tuple[str, ...] = ()
    body: list[str] = []
    for line in lines:
        words = line.split()
        if not words or words[0].startswith("*"):
            continue
        key = words[0].lower()
        if key == ".subckt":
            name, body = words[1], []
            ports = tuple(w for w in words[2:] if "=" not in w)
        elif key == ".ends":
            found[name] = (ports, tuple(body))
            name = ""
        elif name and not key.startswith("."):
            body.append(line)
    return found


def subckt_names(path: Path) -> list[str]:
    return sorted(_bodies(path))


def read_subckt(path: Path, name: str) -> Subckt:
    bodies = _bodies(path)
    if name not in bodies:
        raise Skipped("no transistor netlist")
    ports, body = bodies[name]
    transistors = []
    for line in body:
        words = _TOKEN.findall(line)
        plain = [w for w in words if "=" not in w]
        if words[0][0] not in "XxMm" or len(plain) != 6:
            raise Skipped(f"has a part that isn't a transistor: {words[0]}")
        *_, model = plain
        if not re.search(r"[np](fet|mos)", model, re.I):
            raise Skipped(f"has a part that isn't a transistor: {model}")
        params = " ".join(w for w in words if "=" in w)
        drain, gate, source, bulk = plain[1:5]
        transistors.append(
            Transistor(words[0], drain, gate, source, bulk, model, params)
        )
    if not transistors:
        raise Skipped("has no transistors")
    return Subckt(name, ports, tuple(transistors))
