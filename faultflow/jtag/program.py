"""TCK programs for ``ff.py jtag``: the TMS/TDI/TRST_N to drive each TCK period and the
TDO each shift should show, in warptap's ``warptap-tck-program`` v1 format -- and v2,
which a boundary-scan register's program uses: also the chip pins to drive and the
output pins to check.

A program comes from warptap's ``build_integrity_program`` (the network rebuilt from an
autoMBIST manifest, or any warptap network) or from a file in the same format, so a
design warptap didn't build, or a machine without warptap, can still be graded.
faultflow only reads the format; it never needs warptap to grade.

warptap's format has no way to pulse another clock. The BIST run needs one (TCK stops
while the memory clock runs), so ``mbist-insert`` writes it in FaultFlow's own
``faultflow-clocked-tck-program``: the same columns, plus ``runs`` and ``memory``.
The tester keeps that clock stopped everywhere but in the runs.
"""

from __future__ import annotations

import hashlib
import inspect
import json
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Mapping

PROGRAM_FORMAT = "warptap-tck-program"
PROGRAM_VERSION = 1
PINS_VERSION = 2  # version 1 plus the chip pins to drive and to check
CLOCKED_FORMAT = "faultflow-clocked-tck-program"  # version 1, plus the clock runs
CLOCKED_VERSION = 1
_COLUMNS = ("tms", "tdi", "trst_n", "shift", "tdo", "care")


class JtagProgramError(ValueError):
    """A TCK program that can't be read, or can't be built from the given network."""


@dataclass(frozen=True)
class TapParams:
    """The TAP a program targets. ``ijtag_access_opcode``: the instruction that selects
    the network, for a TAP built with one (warptap's IJTAG_ACCESS); None, EXTEST."""

    ir_width: int
    has_idcode: bool
    idcode_value: int
    ijtag_access_opcode: int | None = None
    has_boundary: bool = False  # a boundary register (EXTEST, SAMPLE/PRELOAD)


@dataclass(frozen=True)
class PinColumn:
    """A chip pin of a v2 program: ``value`` per TCK period, driven (an input) or
    what the pin reads before its rising edge where ``care`` is 1 (an output).
    ``bit`` is the HDL bit number of a vector port, None for a 1-bit port. An inout
    pad is both, at different periods: the tester drives ``value`` where ``drive`` is 1
    (the chip's own driver is off) and checks it where ``care`` is 1 (the chip drives
    it); the two are never both 1."""

    port: str
    bit: int | None
    direction: str  # "input" | "output" | "inout"
    value: str
    care: str = ""  # outputs and inouts only
    drive: str = ""  # inouts only

    @property
    def name(self) -> str:
        return self.port if self.bit is None else f"{self.port}[{self.bit}]"


@dataclass(frozen=True)
class ClockRun:
    """``count`` pulses of the input ``clock`` before TCK period ``before``, with TCK
    stopped low and every other input as the period before left it."""

    before: int
    clock: str
    count: int


@dataclass(frozen=True)
class TckProgram:
    """One entry per TCK period in each column (a string of ``0``/``1``): ``tms``,
    ``tdi``, ``trst_n`` are driven for the period; on a ``shift`` period TDO is sampled
    before the rising edge and should equal ``tdo`` where ``care``. ``tests`` names the
    period ranges ``[start, stop)`` in program order.

    ``runs``: the clock pulses between TCK periods, in program order. ``memory``
    marks the care bits whose expected value comes from a memory's contents (BIST's
    fail flag), which a simulator without the memory can't check."""

    tap: TapParams
    tests: tuple[tuple[str, int, int], ...]
    tms: str
    tdi: str
    trst_n: str
    shift: str
    tdo: str
    care: str
    pins: tuple[PinColumn, ...] = ()
    runs: tuple[ClockRun, ...] = ()
    memory: str = ""

    def __len__(self) -> int:
        return len(self.tms)

    def test_of(self, period: int) -> str:
        for name, start, stop in self.tests:
            if start <= period < stop:
                return name
        raise IndexError(period)

    def shift_periods(self) -> list[int]:
        """The periods with a TDO sample, in order: sample ``s`` is period
        ``shift_periods()[s]``."""
        return [i for i, bit in enumerate(self.shift) if bit == "1"]

    def to_json(self) -> dict[str, Any]:
        tap: dict[str, Any] = {
            "ir_width": self.tap.ir_width,
            "has_idcode": self.tap.has_idcode,
            "idcode_value": self.tap.idcode_value,
        }
        if self.tap.ijtag_access_opcode is not None:
            tap["ijtag_access_opcode"] = self.tap.ijtag_access_opcode
        if self.tap.has_boundary:
            tap["has_boundary"] = True
        clocked = bool(self.runs or self.memory)
        if clocked and self.pins:
            raise JtagProgramError("a program with clock runs can't drive pins")
        data: dict[str, Any] = {
            "format": CLOCKED_FORMAT if clocked else PROGRAM_FORMAT,
            "version": (
                CLOCKED_VERSION
                if clocked
                else PINS_VERSION if self.pins else PROGRAM_VERSION
            ),
            "tap": tap,
            "tests": [
                {"name": name, "start": start, "stop": stop}
                for name, start, stop in self.tests
            ],
            **{column: getattr(self, column) for column in _COLUMNS},
        }
        if clocked:
            data["runs"] = [
                {"before": run.before, "clock": run.clock, "count": run.count}
                for run in self.runs
            ]
            if self.memory:
                data["memory"] = self.memory
        if self.pins:
            data["pins"] = [
                {
                    "port": pin.port,
                    "bit": pin.bit,
                    "direction": pin.direction,
                    "value": pin.value,
                    **({"care": pin.care} if pin.direction != "input" else {}),
                    **({"drive": pin.drive} if pin.direction == "inout" else {}),
                }
                for pin in self.pins
            ]
        return data

    def digest(self) -> str:
        text = json.dumps(self.to_json(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> TckProgram:
        version = data.get("version")
        clocked = data.get("format") == CLOCKED_FORMAT and version == CLOCKED_VERSION
        if not clocked and (
            data.get("format") != PROGRAM_FORMAT
            or version not in (PROGRAM_VERSION, PINS_VERSION)
        ):
            raise JtagProgramError(
                f"not a {PROGRAM_FORMAT} v{PROGRAM_VERSION} or v{PINS_VERSION} or "
                f"{CLOCKED_FORMAT} v{CLOCKED_VERSION} program "
                f"(format={data.get('format')!r}, version={version!r})"
            )
        try:
            columns = {c: str(data[c]) for c in _COLUMNS}
            tap = data["tap"]
            access = tap.get("ijtag_access_opcode")
            params = TapParams(
                ir_width=int(tap["ir_width"]),
                has_idcode=bool(tap["has_idcode"]),
                idcode_value=int(tap["idcode_value"]),
                ijtag_access_opcode=None if access is None else int(access),
                has_boundary=bool(tap.get("has_boundary", False)),
            )
            tests = tuple(
                (str(t["name"]), int(t["start"]), int(t["stop"])) for t in data["tests"]
            )
            pins = tuple(
                PinColumn(
                    port=str(p["port"]),
                    bit=None if p["bit"] is None else int(p["bit"]),
                    direction=str(p["direction"]),
                    value=str(p["value"]),
                    care=str(p.get("care", "")),
                    drive=str(p.get("drive", "")),
                )
                for p in (
                    data["pins"] if not clocked and version == PINS_VERSION else ()
                )
            )
            runs = tuple(
                ClockRun(
                    before=int(r["before"]),
                    clock=str(r["clock"]),
                    count=int(r["count"]),
                )
                for r in (data["runs"] if clocked else ())
            )
            memory = str(data.get("memory", "")) if clocked else ""
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise JtagProgramError(f"malformed TCK program: {exc}") from exc
        count = len(columns["tms"])
        if count == 0:
            raise JtagProgramError("TCK program has no cycles")
        for name, column in columns.items():
            if len(column) != count or set(column) - {"0", "1"}:
                raise JtagProgramError(
                    f"TCK program column {name!r} must be {count} characters of 0/1"
                )
        expected_start = 0
        for name, start, stop in tests:
            if start != expected_start or stop <= start:
                raise JtagProgramError(
                    f"TCK program test {name!r} has range {start}..{stop}"
                )
            expected_start = stop
        if expected_start != count:
            raise JtagProgramError("TCK program tests don't cover every cycle")
        if any(
            c == "1" and s == "0" for c, s in zip(columns["care"], columns["shift"])
        ):
            raise JtagProgramError("TCK program marks a non-shift cycle as care")
        names: set[str] = set()
        for pin in pins:
            strings = [pin.value]
            strings += [pin.care] if pin.direction in ("output", "inout") else []
            strings += [pin.drive] if pin.direction == "inout" else []
            if (
                pin.direction not in ("input", "output", "inout")
                or pin.name in names
                or any(len(s) != count or set(s) - {"0", "1"} for s in strings)
                or (
                    pin.direction == "inout"
                    and any(c == "1" and d == "1" for c, d in zip(pin.care, pin.drive))
                )
            ):
                raise JtagProgramError(f"TCK program has a malformed pin {pin.name!r}")
            names.add(pin.name)
        last = 0
        for run in runs:
            if not (last <= run.before < count and run.count >= 1 and run.clock):
                raise JtagProgramError(f"TCK program has a malformed clock run {run}")
            last = run.before
        if memory and (
            len(memory) != count
            or set(memory) - {"0", "1"}
            or any(m == "1" and c == "0" for m, c in zip(memory, columns["care"]))
        ):
            raise JtagProgramError(
                "TCK program column 'memory' must mark care bits, one 0/1 per cycle"
            )
        return cls(
            tap=params,
            tests=tests,
            pins=pins,
            runs=runs,
            memory=memory,
            **columns,
        )


def load_program(path: str | Path) -> TckProgram:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise JtagProgramError(f"cannot read TCK program {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise JtagProgramError(f"TCK program {path} is not a JSON object")
    return TckProgram.from_json(data)


def program_from_warptap(
    graph: Any,
    root: Any,
    *,
    ir_width: int,
    has_idcode: bool,
    idcode_value: int,
    margin: int,
    exhaustive_opcodes: bool,
    ijtag_access_opcode: int | None = None,
    boundary: Any = None,
    reset_pins: dict[str, int] | None = None,
    wsp_chains: Mapping[str, Any] | None = None,
) -> TckProgram:
    """warptap's integrity program for a network it describes (needs warptap
    importable, with ``warptap.tap_integrity``), reached through IJTAG_ACCESS at
    ``ijtag_access_opcode``, or EXTEST if None. ``boundary``: the two-state plan of a
    boundary register on the TAP (a version 2 program; without a network,
    ``ijtag_access_opcode`` None). ``reset_pins``: the register's pins that reset the
    chip, each with the level that does. ``wsp_chains``: by the name of a segment of
    IEEE 1500 wrappers behind the TAP (warptap.wsp_tap), its wrappers (warptap's
    Wrapper1500, WSI side first, with their boundary cells), whose WIRs reset with
    WRSTN: the program then also runs their 1500 integrity test through the TAP."""
    try:
        from warptap.tap_integrity import (  # type: ignore[import-not-found]
            TapConfig,
            TapIntegrityError,
            build_integrity_program,
        )
    except ImportError as exc:
        raise JtagProgramError(
            "building the JTAG integrity program needs warptap with tap_integrity "
            "importable; pass a program file instead"
        ) from exc
    params: dict[str, Any] = {
        "ir_width": ir_width,
        "has_idcode": has_idcode,
        "idcode_value": idcode_value,
    }
    known = {f.name for f in fields(TapConfig)}
    # Always given where warptap takes it: its default is IJTAG_ACCESS from 0.0.7,
    # and a network behind EXTEST needs None.
    if "ijtag_access_opcode" in known:
        params["ijtag_access_opcode"] = ijtag_access_opcode
    elif ijtag_access_opcode is not None:
        raise JtagProgramError(
            "the installed warptap can't build a program for a network behind "
            "IJTAG_ACCESS (it predates ijtag_access_opcode); update it, or pass a "
            "program file"
        )
    options: dict[str, Any] = {}
    if boundary is not None:
        if "has_boundary" not in known:
            raise JtagProgramError(
                "the installed warptap can't build a program for a boundary-scan "
                "register; update it, or pass a program file"
            )
        params["has_boundary"] = True
        options["boundary"] = boundary
    if reset_pins:
        if "reset_pins" not in inspect.signature(build_integrity_program).parameters:
            raise JtagProgramError(
                "the installed warptap can't drive a boundary register's reset pin; "
                "update it, or pass a program file"
            )
        options["reset_pins"] = dict(reset_pins)
    if wsp_chains:
        if "wsp_chains" not in inspect.signature(build_integrity_program).parameters:
            raise JtagProgramError(
                "the installed warptap can't test IEEE 1500 wrappers behind the TAP "
                "(0.0.12 or later); update it, or pass a program file"
            )
        options["wsp_chains"] = dict(wsp_chains)
        options["wsp_wir_reset"] = True
    try:
        program = build_integrity_program(
            graph,
            root,
            tap=TapConfig(**params),
            margin=margin,
            exhaustive_opcodes=exhaustive_opcodes,
            **options,
        )
    except TapIntegrityError as exc:
        raise JtagProgramError(f"warptap can't build the program: {exc}") from exc
    return TckProgram.from_json(program.to_json())
