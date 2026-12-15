"""An autoMBIST chip, read from the records autoMBIST's spec flow writes and from
the netlist its ``add_jtag`` inserted the TAP into.

autoMBIST's spec flow::

    autombist generate mbist.yml   -> out/build.json, out/<name>.v (the MBIST top),
                                      out/controllers/<ctrl>/<dir>/manifest.json
    autombist add_jtag jtag.yml    -> out/jtag/<top>_test_access.v (.bsd, .icl),
                                      out/jtag/chip.json

writes no ``test_access`` block: every controller's manifest.json has
``"test_access": null``. :func:`load_autombist_chip` builds the same synthesis
plan (an :class:`AutombistTestAccess`) from

- chip.json: the module the TAP went into, the access (``ijtag``: an IJTAG
  network; ``jtag``: plain JTAG, a data register per branch), the network's
  branches, the netlist and its SHA-256, and the TAP's facts;
- build.json (chip.json ``jtag.build``): each controller's wrapper module and the
  pins it brings to the MBIST top;
- each controller's manifest.json, in the directory of its ``config``: its
  memories (blackboxes, with their stubs) and its controller and repair logic, at
  paths relative to the wrapper;
- the netlist, read with Yosys: warptap's cells, instantiated in the top the TAP
  went into, each carrying ``warptap_*`` attributes that say what it is, and the
  wrappers' instances.

Every warptap cell is a "separate" instance, synthesized from the netlist by
module: ``tap_core``/``tap_core_tdr`` -> jtag_tap, ``sib_cell`` -> ijtag_sib,
``scan_mux_cell`` -> ijtag_scan_mux, the bit cells and ``tck_reset_sync`` ->
ijtag_tdr. The controllers' instances are separate too, found in their wrappers
and spelled as the netlist spells them (``\\$paramod$<hash>\\march_c_top``); the
wrappers themselves flatten into the glue, so an instance ``u_mem_ram0`` of the
wrapper instantiated as ``u_mbist1`` is ``u_mbist1.u_mem_ram0``. Each memory is a
blackbox from its manifest's stub.

The netlist is refused unless its SHA-256 is the one chip.json records (it was
changed after ``add_jtag``), and a warptap cell without the attributes
``add_jtag`` put on it is refused by name: a synthesis or PnR tool may drop them,
and a cell's role is never guessed from its instance name.

An MBIST top without a TAP (``generate`` run, ``add_jtag`` not) has no netlist of
autoMBIST's: :func:`elaborate_build` elaborates it from build.json as add_jtag
does and records it (a FaultFlow build record, with its SHA-256), and
:func:`load_autombist_build` reads that into the same plan with access "none":
the controllers and memories, no TAP.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from faultflow.integrations.autombist import (
    AutombistManifest,
    AutombistManifestError,
    AutombistTdrRegister,
    AutombistTestAccess,
    AutombistTestAccessInstance,
    AutombistTestAccessInstrument,
    _quote,
    load_instance_manifest,
    read_json_object,
)

CHIP_FORMAT = "autombist-chip"
BUILD_FORMAT = "autombist-spec-build"
# FaultFlow's own record of an MBIST top it elaborated without a TAP
# (elaborate_build), shaped like chip.json's netlist entry.
BUILD_RECORD_FORMAT = "faultflow-autombist-build"
SCHEMA_VERSION = 1
MISSING_ATTRIBUTES = (
    "the warptap attributes are missing: use the netlist add_jtag wrote"
)

TAP_CELLS = {"ijtag": "tap_core", "jtag": "tap_core_tdr"}
SIB_CELL = "sib_cell"
SCAN_MUX_CELL = "scan_mux_cell"
RESET_SYNC_CELL = "tck_reset_sync"
WRITE_CELLS = frozenset({"instrument_write", "instrument_write_clr"})
READ_CELLS = frozenset({"bc1_shift_only", "bc1_shift_only_sync"})
SYNC_READ_CELL = "bc1_shift_only_sync"
WARPTAP_CATEGORIES: dict[str, str] = {
    "tap_core": "jtag_tap",
    "tap_core_tdr": "jtag_tap",
    SIB_CELL: "ijtag_sib",
    SCAN_MUX_CELL: "ijtag_scan_mux",
    **{cell: "ijtag_tdr" for cell in sorted(WRITE_CELLS | READ_CELLS)},
    RESET_SYNC_CELL: "ijtag_tdr",
}
# The cells only an IJTAG network has.
NETWORK_CELLS = frozenset({SIB_CELL, SCAN_MUX_CELL})

INSTRUMENT_BIT = "warptap_instrument_bit"
INSTRUMENT_NAME = "warptap_instrument_name"
SIB_NAME = "warptap_sib_name"
TDR_INSTRUMENT = "warptap_tdr_instrument"
TDR_REGISTER = "warptap_tdr_register"
# The attributes add_jtag puts on each bit cell, by access.
BIT_ATTRIBUTES = {
    "ijtag": (INSTRUMENT_BIT, SIB_NAME),
    "jtag": (INSTRUMENT_BIT, TDR_INSTRUMENT, TDR_REGISTER),
}
# The chip reset tck_reset_sync releases into the TCK domain: an active-low pin.
CHIP_RESET_PIN = "chip_rst_n"
SHOWN = 5  # how many cells a refusal names


class AutombistChipError(AutombistManifestError):
    """A chip record, its build record or its netlist that FaultFlow can't use as
    it stands; the message says why."""


@dataclass(frozen=True)
class _Pin:
    controller: str
    direction: str
    width: int


@dataclass(frozen=True)
class NetworkSib:
    """A SIB on a chip's scan path: a port's (`instrument`, with no `nested`), or a
    branch's, over the SIBs `nested` behind it, TDI side first."""

    name: str
    instrument: str | None
    nested: tuple[NetworkSib, ...] = ()


@dataclass(frozen=True)
class _Bit:
    path: str
    cell_type: str
    instrument: str
    bit: int
    sib_name: str | None
    register: str | None


def _field(obj: Mapping[str, Any], key: str, kind: type, where: str) -> Any:
    value = obj.get(key)
    if not isinstance(value, kind) or isinstance(value, bool) and kind is not bool:
        raise AutombistChipError(
            f"{where}: {key} must be a {kind.__name__}, got {value!r}"
        )
    return value


def _record(path: Path, fmt: str, what: str) -> dict[str, Any]:
    data = read_json_object(path, what)
    if data.get("format") != fmt:
        raise AutombistChipError(
            f"{path}: format is {data.get('format')!r}; a {what} is {fmt!r}"
        )
    version = data.get("schema_version")
    if version != SCHEMA_VERSION or isinstance(version, bool):
        raise AutombistChipError(
            f"{path}: unsupported schema_version {version!r}; expected "
            f"{SCHEMA_VERSION}"
        )
    return data


def _file(root: Path, files: Mapping[str, Any], kind: str, where: str) -> Path | None:
    entry = files.get(kind)
    if entry is None:
        return None
    if not isinstance(entry, dict):
        raise AutombistChipError(f"{where}.files.{kind} must be {{path, sha256}}")
    path = Path(_field(entry, "path", str, f"{where}.files.{kind}"))
    return (path if path.is_absolute() else root / path).resolve()


ADD_JTAG_CHANGED = (
    "the netlist was changed after add_jtag. Use the netlist add_jtag wrote, or "
    "rerun add_jtag"
)


def _check_sha256(
    netlist: Path,
    expected: Any,
    where: str,
    *,
    recorder: str = "chip.json",
    changed: str = ADD_JTAG_CHANGED,
) -> None:
    """Refuse a netlist that isn't byte for byte the one its record names."""
    if not isinstance(expected, str) or len(expected) != 64:
        raise AutombistChipError(f"{where}.files.verilog.sha256 must be a SHA-256")
    actual = hashlib.sha256(netlist.read_bytes()).hexdigest()
    if actual != expected.lower():
        raise AutombistChipError(
            f"{netlist}: its SHA-256 is {actual}, not the {expected} {recorder} "
            f"records: {changed}"
        )


def _yosys(script_lines: list[str], tmp: Path, what: str) -> None:
    """Run Yosys on a script; AutombistChipError naming `what` if it fails."""
    yosys = shutil.which("yosys")
    if yosys is None:
        raise AutombistChipError(f"{what} needs yosys")
    script = tmp / "script.ys"
    script.write_text("\n".join(script_lines) + "\n", encoding="utf-8")
    proc = subprocess.run(
        [yosys, "-q", "-s", str(script)], capture_output=True, text=True, check=False
    )
    if proc.returncode != 0:
        log = (proc.stderr or proc.stdout).strip().splitlines()[-5:]
        raise AutombistChipError(f"yosys failed {what}: " + " / ".join(log))


def read_netlist(netlist: Path) -> dict[str, Any]:
    """The netlist's modules as Yosys reads them: `read_verilog -sv`, attributes
    kept, processes lowered (`proc`) for the JSON backend. Module and cell type
    names are spelled as Yosys's JSON spells them."""
    with tempfile.TemporaryDirectory(prefix="faultflow_chip_") as tmp:
        out = Path(tmp) / "netlist.json"
        _yosys(
            [
                f"read_verilog -sv {_quote(netlist)}",
                "proc",
                f"write_json {_quote(out)}",
            ],
            Path(tmp),
            f"reading {netlist}",
        )
        data = json.loads(out.read_text(encoding="utf-8"))
    modules = data.get("modules")
    if not isinstance(modules, dict):
        raise AutombistChipError(f"yosys read no modules from {netlist}")
    return modules


def _attributes(cell: Mapping[str, Any]) -> dict[str, str]:
    """A cell's attributes as strings (Yosys's JSON writes a string attribute that
    looks like a bit vector with a trailing space)."""
    raw = cell.get("attributes") or {}
    return {str(k): str(v).rstrip(" ") for k, v in raw.items()}


def _bit_number(value: str, path: str) -> int:
    try:
        return int(value, 2)
    except ValueError:
        raise AutombistChipError(
            f"{path}: {INSTRUMENT_BIT} = {value!r} is not a bit number"
        ) from None


def _named(cells: Iterable[str]) -> str:
    names = sorted(cells)
    more = f" and {len(names) - SHOWN} more" if len(names) > SHOWN else ""
    return ", ".join(names[:SHOWN]) + more


def _check_tap(warptap: Mapping[str, Any], access: str, where: str) -> str:
    """The one TAP of the chip's access, by cell type; the path of its cell."""
    taps = {p: c["type"] for p, c in warptap.items() if c["type"] in TAP_CELLS.values()}
    expected = TAP_CELLS[access]
    wrong = {p: t for p, t in taps.items() if t != expected}
    if wrong:
        found = ", ".join(f"{p} ({t})" for p, t in sorted(wrong.items()))
        raise AutombistChipError(
            f"{where} says access {access}, whose TAP is a {expected}, but the "
            f"netlist's TAP is {found}"
        )
    if len(taps) != 1:
        raise AutombistChipError(
            f"the netlist has {len(taps)} {expected} cells; a chip has one TAP"
        )
    if access == "jtag":
        network = sorted(p for p, c in warptap.items() if c["type"] in NETWORK_CELLS)
        if network:
            raise AutombistChipError(
                f"{where} says access jtag, but the netlist has IJTAG network "
                f"cells: {_named(network)}"
            )
    return next(iter(taps))


def _check_attributes(warptap: Mapping[str, Any], access: str) -> None:
    """Refuse warptap cells without the attributes add_jtag put on them."""
    missing = []
    for path, cell in warptap.items():
        attrs = _attributes(cell)
        if cell["type"] == SIB_CELL:
            needed: tuple[str, ...] = (SIB_NAME,)
        elif cell["type"] in WRITE_CELLS | READ_CELLS:
            needed = BIT_ATTRIBUTES[access]
        else:
            continue
        if any(not attrs.get(key) for key in needed):
            missing.append(path)
    if missing:
        raise AutombistChipError(f"{MISSING_ATTRIBUTES} (on {_named(missing)})")


def _bits(warptap: Mapping[str, Any], access: str) -> tuple[list[_Bit], list[str]]:
    """Every bit cell with the port it belongs to, and the branch SIBs (ijtag)."""
    bits: list[_Bit] = []
    branch_sibs: list[str] = []
    ports: dict[str, str] = {}  # a port SIB's name -> the port
    if access == "ijtag":
        names: dict[str, str] = {}
        for path, cell in sorted(warptap.items()):
            if cell["type"] != SIB_CELL:
                continue
            attrs = _attributes(cell)
            name = attrs[SIB_NAME]
            if name in names:
                raise AutombistChipError(
                    f"SIBs {names[name]} and {path} are both named {name!r}"
                )
            names[name] = path
            port = attrs.get(INSTRUMENT_NAME)
            if port:
                ports[name] = port
            else:
                branch_sibs.append(path)
    for path, cell in sorted(warptap.items()):
        if cell["type"] not in WRITE_CELLS | READ_CELLS:
            continue
        attrs = _attributes(cell)
        number = _bit_number(attrs[INSTRUMENT_BIT], path)
        if access == "ijtag":
            sib = attrs[SIB_NAME]
            if sib not in ports:
                raise AutombistChipError(
                    f"bit cell {path} sits behind {sib!r}, which is no port's SIB"
                )
            bits.append(_Bit(path, cell["type"], ports[sib], number, sib, None))
        else:
            bits.append(
                _Bit(
                    path,
                    cell["type"],
                    attrs[TDR_INSTRUMENT],
                    number,
                    None,
                    attrs[TDR_REGISTER],
                )
            )
    wrapped = {b.instrument for b in bits}
    empty = sorted(port for port in ports.values() if port not in wrapped)
    if empty:
        raise AutombistChipError(f"no bit cell sits behind the SIB of {empty}")
    return bits, branch_sibs


def _instruments(
    bits: list[_Bit],
    sibs: Mapping[str, str],
    pins: Mapping[str, _Pin],
    where: str,
) -> list[AutombistTestAccessInstrument]:
    """The wrapped ports, in build.json's pin order: each the bit cells of one
    instrument name, its role the cells' type, its width their count."""
    by_name: dict[str, dict[int, _Bit]] = {}
    for b in bits:
        cells = by_name.setdefault(b.instrument, {})
        if b.bit in cells:
            raise AutombistChipError(
                f"{b.instrument}: bit {b.bit} has two cells, {cells[b.bit].path} "
                f"and {b.path}"
            )
        cells[b.bit] = b
    unknown = sorted(set(by_name) - set(pins))
    if unknown:
        raise AutombistChipError(
            f"the netlist wraps ports no {where} pin names: {unknown}"
        )
    instruments = []
    for name in (p for p in pins if p in by_name):
        cells = by_name[name]
        if sorted(cells) != list(range(len(cells))):
            raise AutombistChipError(
                f"{name}: its bit cells' numbers are not contiguous from 0: "
                f"{sorted(cells)}"
            )
        ordered = [cells[n] for n in range(len(cells))]
        types = {b.cell_type for b in ordered}
        registers = {b.register for b in ordered}
        if len(types) != 1 or len(registers) != 1:
            raise AutombistChipError(
                f"{name}: its bit cells mix cell types {sorted(types)} or "
                f"registers {sorted(map(str, registers))}"
            )
        cell_type = ordered[0].cell_type
        role = "control" if cell_type in WRITE_CELLS else "status"
        pin = pins[name]
        if (role, pin.direction) not in (("control", "input"), ("status", "output")):
            raise AutombistChipError(
                f"{name}: a {role} port ({cell_type}), but {where} has it as an "
                f"{pin.direction}"
            )
        if pin.width != len(ordered):
            raise AutombistChipError(
                f"{name}: {len(ordered)} bit cells, but {where} has it "
                f"{pin.width} bits wide"
            )
        sib_name = ordered[0].sib_name
        instruments.append(
            AutombistTestAccessInstrument(
                name=name,
                role=role,
                width=len(ordered),
                sib=None if sib_name is None else sibs[sib_name],
                tdr_bits=tuple(b.path for b in ordered),
                capture_sync=cell_type == SYNC_READ_CELL,
                register=ordered[0].register,
            )
        )
    return instruments


def _net(cell: Mapping[str, Any], pin: str, path: str) -> int:
    bits = cell.get("connections", {}).get(pin) or []
    if len(bits) != 1 or not isinstance(bits[0], int):
        raise AutombistChipError(f"{path}: its {pin} is not on a net")
    return int(bits[0])


def trace_network(netlist: Path, top_name: str) -> tuple[NetworkSib, ...]:
    """The chip's IJTAG network as the inserted netlist wires it, TDI side first:
    from the TAP's TDI along the scan path (each cell's `so` is the next one's `si`;
    a SIB's segment runs from its `nested_si` to its `nested_so`) back to the TAP.
    The order is the netlist's own, so no record of it has to be trusted. Raises
    AutombistChipError where the path is no chain of SIBs over the ports' registers,
    or leaves a SIB or a bit cell out."""
    cells = {
        str(name): cell
        for name, cell in read_netlist(netlist)[top_name].get("cells", {}).items()
        if cell.get("type") in WARPTAP_CATEGORIES
    }
    tap_path = _check_tap(cells, "ijtag", str(netlist))
    muxes = [p for p, c in cells.items() if c["type"] == SCAN_MUX_CELL]
    if muxes:
        raise AutombistChipError(
            f"the network has scan muxes ({_named(muxes)}); only SIBs are traced"
        )
    fed: dict[int, str] = {}  # a net -> the cell that scans in from it
    left = set()
    for path, cell in cells.items():
        if cell["type"] != SIB_CELL and cell["type"] not in WRITE_CELLS | READ_CELLS:
            continue
        net = _net(cell, "si", path)
        if net in fed:
            raise AutombistChipError(
                f"more than one cell scans in from one net: {fed[net]} and {path}"
            )
        fed[net] = path
        left.add(path)

    def chain(start: int, end: int, where: str) -> list[str]:
        found: list[str] = []
        net = start
        while net != end:
            path = fed.get(net)
            if path is None or path not in left:
                after = found[-1] if found else where
                raise AutombistChipError(f"the scan path breaks after {after}")
            left.discard(path)
            found.append(path)
            net = _net(cells[path], "so", path)
        return found

    def sib(path: str) -> NetworkSib:
        cell = cells[path]
        name = _attributes(cell)[SIB_NAME]
        inside = chain(
            _net(cell, "nested_si", path), _net(cell, "nested_so", path), path
        )
        kinds = {cells[p]["type"] == SIB_CELL for p in inside}
        if len(kinds) != 1:
            raise AutombistChipError(f"{path} holds neither SIBs nor one register")
        if kinds == {True}:
            return NetworkSib(name, None, tuple(sib(p) for p in inside))
        attrs = [_attributes(cells[p]) for p in inside]
        bits = [_bit_number(a[INSTRUMENT_BIT], p) for a, p in zip(attrs, inside)]
        if {a[SIB_NAME] for a in attrs} != {name} or bits != list(range(len(bits))):
            raise AutombistChipError(
                f"{path}: the bit cells behind it are not its port's, bit 0 first: "
                f"{_named(inside)}"
            )
        return NetworkSib(name, _attributes(cell).get(INSTRUMENT_NAME))

    tap = cells[tap_path]
    top = chain(
        _net(tap, "tdi", tap_path), _net(tap, "external_dr_tdo", tap_path), tap_path
    )
    if any(cells[p]["type"] != SIB_CELL for p in top):
        raise AutombistChipError("a register sits on the scan path behind no SIB")
    network = tuple(sib(p) for p in top)
    if left:
        raise AutombistChipError(f"not on the scan path: {_named(left)}")
    return network


def _instances_by_type(
    modules: Mapping[str, Any], top: str, wanted: set[str]
) -> dict[str, list[str]]:
    """Module type -> the paths of its instances under `top`, found by walking the
    hierarchy down the netlist's own modules (never into a wanted one)."""
    found: dict[str, list[str]] = {w: [] for w in wanted}
    stack = [(top, "")]
    while stack:
        module, prefix = stack.pop()
        for name, cell in modules[module].get("cells", {}).items():
            cell_type = str(cell.get("type", ""))
            if cell_type in wanted:
                found[cell_type].append(prefix + name)
            elif cell_type in modules and cell_type not in WARPTAP_CATEGORIES:
                stack.append((cell_type, f"{prefix}{name}."))
    return found


def _paramod_of(cell_type: str, module: str) -> bool:
    """`cell_type` is `module`, or Yosys's parameter specialization of it."""
    return cell_type == module or (
        cell_type.lstrip("\\").startswith("$paramod")
        and cell_type.endswith("\\" + module)
    )


def _controller_instances(
    modules: Mapping[str, Any],
    controller: Mapping[str, Any],
    wrapper_path: str,
    build_root: Path,
) -> list[AutombistTestAccessInstance]:
    """A controller's manifest instances, checked against its wrapper in the
    netlist and placed under the wrapper's instance path."""
    name = controller["name"]
    wrapper = controller["wrapper"]
    config = Path(str(controller["config"]))
    manifest_path = (build_root / config).parent / "manifest.json"
    manifest = load_instance_manifest(manifest_path)
    cells = modules[wrapper].get("cells", {})
    listed = {inst.hierarchical_path for inst in manifest.instances}
    # A generic Yosys cell's type starts with "$"; a module's never does (a
    # specialized one's is spelled "\$paramod...").
    found = {n for n, c in cells.items() if not str(c.get("type", "")).startswith("$")}
    if found != listed:
        raise AutombistChipError(
            f"{manifest_path} doesn't list the instances of the netlist's {wrapper} "
            f"(controller {name}): not in the netlist {sorted(listed - found)}, "
            f"not in the manifest {sorted(found - listed)}"
        )
    planned = []
    for inst in manifest.instances:
        cell = cells[inst.hierarchical_path]
        cell_type = str(cell.get("type", ""))
        defined = modules.get(cell_type)
        if inst.hierarchy_hint == "blackbox":
            if cell_type != inst.module_type:
                raise AutombistChipError(
                    f"{wrapper}.{inst.hierarchical_path} is a {cell_type}, but "
                    f"{manifest_path} has it a {inst.module_type}"
                )
            if defined is not None and not defined.get("attributes", {}).get(
                "blackbox"
            ):
                raise AutombistChipError(
                    f"the netlist defines the memory {cell_type}: FaultFlow tests "
                    "the memory as a blackbox from its stub; use the netlist "
                    "add_jtag wrote, which leaves it undefined"
                )
            stubs = [s for s in inst.sources if not s.is_file()]
            if stubs:
                raise AutombistChipError(
                    f"{manifest_path}: the stub of {inst.hierarchical_path} is "
                    f"missing: {stubs}"
                )
            module_type, sources = inst.module_type, inst.sources
        else:
            if not _paramod_of(cell_type, inst.module_type) or defined is None:
                raise AutombistChipError(
                    f"{wrapper}.{inst.hierarchical_path} is a {cell_type}, not a "
                    f"{inst.module_type} the netlist defines"
                )
            module_type, sources = cell_type, ()
        path = f"{wrapper_path}.{inst.hierarchical_path}"
        planned.append(
            AutombistTestAccessInstance(
                category=inst.category,
                hierarchical_path=path,
                hierarchy_hint=inst.hierarchy_hint,
                instance_name=path,
                module_type=module_type,
                sources=sources,
            )
        )
    return planned


def _warptap_instance(
    path: str, cell: Mapping[str, Any], bits: Mapping[str, _Bit]
) -> AutombistTestAccessInstance:
    attrs = _attributes(cell)
    b = bits.get(path)
    cell_type = str(cell["type"])
    return AutombistTestAccessInstance(
        category=WARPTAP_CATEGORIES[cell_type],
        hierarchical_path=path,
        hierarchy_hint="separate",
        instance_name=path,
        module_type=cell_type,
        sib_name=b.sib_name if b is not None else attrs.get(SIB_NAME),
        instrument=b.instrument if b is not None else attrs.get(INSTRUMENT_NAME),
        bit=None if b is None else b.bit,
        register=None if b is None else b.register,
    )


def _port_bits(top: Mapping[str, Any]) -> dict[str, list[Any]]:
    return {
        str(name): list(port.get("bits", []))
        for name, port in top.get("ports", {}).items()
    }


def _nets(cell: Mapping[str, Any], direction: str | None = None) -> set[int]:
    """The nets on a cell's pins (of one `direction` only, if given)."""
    directions = cell.get("port_directions") or {}
    return {
        bit
        for pin, bits in cell.get("connections", {}).items()
        if direction is None or directions.get(pin) == direction
        for bit in bits
        if isinstance(bit, int)
    }


def _boundary_ports(top: Mapping[str, Any], tap: Mapping[str, Any]) -> tuple[str, ...]:
    """The top's ports the TAP connects to, directly or through one generic cell
    (TDO's tri-state driver), in the top's port order."""
    nets = _nets(tap)
    reached = set(nets)
    for cell in top.get("cells", {}).values():
        if str(cell.get("type", "")).startswith("$") and _nets(cell, "input") & nets:
            reached |= _nets(cell, "output")
    return tuple(
        name for name, bits in _port_bits(top).items() if reached.intersection(bits)
    )


def _chip_reset(top: Mapping[str, Any], warptap: Mapping[str, Any]) -> str | None:
    """The input port the chip reset's synchronizer reads, if it reads one."""
    syncs = [c for c in warptap.values() if c["type"] == RESET_SYNC_CELL]
    if len(syncs) != 1:
        return None
    bits = syncs[0].get("connections", {}).get(CHIP_RESET_PIN)
    for name, port in top.get("ports", {}).items():
        if port.get("direction") == "input" and port.get("bits") == bits:
            return str(name)
    return None


def _tap_facts(
    chip: Mapping[str, Any], access: str, registers: set[str], where: str
) -> tuple[int | None, int, str, int, tuple[AutombistTdrRegister, ...]]:
    """(IDCODE, IR width, network instruction, its opcode, registers) from
    chip.json `tap`; for plain JTAG each register's instruction is its name in
    capitals, as add_jtag names it."""
    tap = chip.get("tap")
    if not isinstance(tap, dict):
        raise AutombistChipError(f"{where}: tap must be an object")
    if tap.get("access", access) != access:
        raise AutombistChipError(
            f"{where}: tap.access {tap.get('access')!r} contradicts jtag.access "
            f"{access!r}"
        )
    raw_idcode = tap.get("idcode")
    try:
        idcode = None if raw_idcode is None else int(str(raw_idcode), 16)
    except ValueError:
        raise AutombistChipError(
            f"{where}: tap.idcode must be 0x... or null, got {raw_idcode!r}"
        ) from None
    width = _field(tap, "instruction_length", int, f"{where}.tap")

    def opcode(value: Any, what: str) -> int:
        if not isinstance(value, str) or len(value) != width:
            raise AutombistChipError(
                f"{where}: {what} must be {width} bits, got {value!r}"
            )
        try:
            return int(value, 2)
        except ValueError:
            raise AutombistChipError(
                f"{where}: {what} is not binary: {value!r}"
            ) from None

    if access == "ijtag":
        instruction = _field(tap, "network_access_instruction", str, f"{where}.tap")
        code = opcode(tap.get("network_access_opcode"), "tap.network_access_opcode")
        return idcode, width, instruction, code, ()
    instructions = tap.get("instructions")
    if not isinstance(instructions, dict):
        raise AutombistChipError(f"{where}: tap.instructions must be an object")
    names = {name.upper(): name for name in registers}
    if set(names) != set(instructions):
        raise AutombistChipError(
            f"{where}: tap.instructions {sorted(instructions)} are not the "
            f"netlist's registers {sorted(registers)}"
        )
    found = tuple(
        AutombistTdrRegister(
            names[instr], instr, opcode(bits, f"tap.instructions.{instr}")
        )
        for instr, bits in instructions.items()
    )
    return idcode, width, "none", 0, found


def _build_pins(controllers: list[Any], build_path: Path) -> dict[str, _Pin]:
    """Each pin the MBIST top has (build.json pins[].top), in build.json's order:
    its controller, direction and width."""
    pins: dict[str, _Pin] = {}
    for i, ctrl in enumerate(controllers):
        at = f"{build_path}: controllers[{i}]"
        if not isinstance(ctrl, dict):
            raise AutombistChipError(f"{at} must be an object")
        for key in ("name", "wrapper", "config"):
            _field(ctrl, key, str, at)
        try:
            for pin in _field(ctrl, "pins", list, at):
                pins.setdefault(
                    str(pin["top"]),
                    _Pin(ctrl["name"], str(pin["direction"]), int(pin["width"])),
                )
        except (KeyError, TypeError, ValueError) as exc:
            raise AutombistChipError(f"{at}.pins is malformed: {exc!r}") from exc
    return pins


def _network(chip: Mapping[str, Any], build_names: set[str], where: str) -> list[Any]:
    network = chip["jtag"].get("network")
    if not isinstance(network, list) or not network:
        raise AutombistChipError(f"{where}: jtag.network must list the branches")
    for i, entry in enumerate(network):
        at = f"{where}: jtag.network[{i}]"
        if not isinstance(entry, dict) or not isinstance(entry.get("branch"), str):
            raise AutombistChipError(f"{at} must be {{branch, controllers}}")
        controllers = entry.get("controllers")
        if not isinstance(controllers, list) or not set(controllers) <= build_names:
            raise AutombistChipError(
                f"{at}: controllers must name build.json controllers, got "
                f"{controllers!r}"
            )
    return network


def _read_build(build_path: Path) -> tuple[dict[str, Any], list[Any], dict[str, _Pin]]:
    """build.json: the record, its controllers and the MBIST top's pins."""
    build = _record(build_path, BUILD_FORMAT, "build record (build.json)")
    controllers = _field(build, "controllers", list, str(build_path))
    return build, controllers, _build_pins(controllers, build_path)


def _top(modules: Mapping[str, Any], name: str, netlist: Path) -> dict[str, Any]:
    top = modules.get(name)
    if not isinstance(top, dict):
        raise AutombistChipError(f"the netlist {netlist} defines no {name}")
    return top


def _mbist_instances(
    modules: Mapping[str, Any],
    top_name: str,
    controllers: list[Any],
    build_path: Path,
) -> list[AutombistTestAccessInstance]:
    """Every controller's manifest instances, each wrapper found under `top_name` by
    its module type."""
    wrappers = _instances_by_type(
        modules, top_name, {c["wrapper"] for c in controllers}
    )
    instances: list[AutombistTestAccessInstance] = []
    for ctrl in controllers:
        paths = wrappers.get(ctrl["wrapper"], [])
        if ctrl["wrapper"] not in modules or len(paths) != 1:
            raise AutombistChipError(
                f"controller {ctrl['name']}: the netlist has {len(paths)} instances "
                f"of its wrapper {ctrl['wrapper']!r} under {top_name}; one expected"
            )
        instances += _controller_instances(modules, ctrl, paths[0], build_path.parent)
    return instances


def elaborate_build(build_json: Path, out_dir: Path) -> Path:
    """Elaborate the MBIST top an autoMBIST spec build wrote (build.json) the way
    add_jtag elaborates it, without a TAP: every controller's sources and memory
    stub, each file once (by content: two controllers copy the same shared RTL),
    then the top; `hierarchy -check -top <name>; proc; memory_collect`, as
    warptap's ingest does; written as Verilog, which leaves the memories' blackbox
    stubs out (<out_dir>/<name>_elaborated.v). The netlist
    is recorded with its SHA-256 and the build in <out_dir>/build_record.json
    (BUILD_RECORD_FORMAT), which is returned: load_autombist_build reads it."""
    build_path = Path(build_json).resolve()
    where = str(build_path)
    build, controllers, _ = _read_build(build_path)
    name = _field(build, "name", str, where)
    root = build_path.parent
    files: list[Path] = []
    digests: set[str] = set()
    for ctrl in controllers:
        at = f"{where}: controller {ctrl['name']}"
        sources = _field(ctrl, "sources", list, at)
        for rel in [*sources, _field(ctrl, "blackbox", str, at)]:
            path = root / str(rel)
            if not path.is_file():
                raise AutombistChipError(f"{at}: {path} is missing")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest not in digests:
                digests.add(digest)
                files.append(path)
    top_file = root / _field(build, "top", str, where)
    if not top_file.is_file():
        raise AutombistChipError(f"{where}: the MBIST top {top_file} is missing")
    files.append(top_file)

    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    netlist = out_dir / f"{name}_elaborated.v"
    with tempfile.TemporaryDirectory(prefix="faultflow_build_") as tmp:
        _yosys(
            [
                "read_verilog -sv " + " ".join(_quote(p) for p in files),
                f"hierarchy -check -top {name}",
                # As warptap's ingest does before add_jtag writes its netlist:
                # Verilog of unlowered processes isn't always valid Verilog.
                "proc",
                "memory_collect",
                f"write_verilog {_quote(netlist)}",
            ],
            Path(tmp),
            f"elaborating {name} from {build_path}",
        )
    record = {
        "format": BUILD_RECORD_FORMAT,
        "schema_version": SCHEMA_VERSION,
        "name": name,
        "build": os.path.relpath(build_path, out_dir),
        "files": {
            "verilog": {
                "path": netlist.name,
                "sha256": hashlib.sha256(netlist.read_bytes()).hexdigest(),
            }
        },
    }
    path = out_dir / "build_record.json"
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return path


def load_autombist_build(path: str | Path) -> AutombistManifest:
    """Read the MBIST top elaborate_build recorded: an AutombistManifest whose
    `test_access` is the plan without a TAP (access "none": the controllers'
    instances and the memories, no instruments), `wrapper` the elaborated netlist,
    `instances` empty. The netlist is refused unless its SHA-256 is the recorded
    one."""
    record_path = Path(path).resolve()
    where = str(record_path)
    record = _record(record_path, BUILD_RECORD_FORMAT, "FaultFlow build record")
    root = record_path.parent
    name = _field(record, "name", str, where)
    files = _field(record, "files", dict, where)
    netlist = _file(root, files, "verilog", where)
    if netlist is None or not netlist.is_file():
        raise AutombistChipError(f"{where}: the netlist files.verilog is missing")
    _check_sha256(
        netlist,
        files["verilog"].get("sha256"),
        where,
        recorder=record_path.name,
        changed="the netlist was changed after FaultFlow elaborated it; rerun "
        "ff.py autombist-generate",
    )
    build_path = (root / _field(record, "build", str, where)).resolve()
    _, controllers, _ = _read_build(build_path)
    modules = read_netlist(netlist)
    _top(modules, name, netlist)
    instances = _mbist_instances(modules, name, controllers, build_path)
    plan = AutombistTestAccess(
        top_module=name,
        output_verilog=netlist,
        boundary_ports=(),
        instances=tuple(instances),
        instruments=(),
        network_instruction="none",
        network_opcode=0,
        access="none",
    )
    return AutombistManifest(
        top_module=name,
        wrapper=netlist,
        instances=(),
        test_access=plan,
        root=root,
        path=record_path,
    )


def load_autombist_chip(path: str | Path) -> AutombistManifest:
    """Read the chip that chip.json records (see the module docstring): an
    AutombistManifest whose `test_access` is the synthesis plan, `wrapper` the
    inserted netlist, `instances` empty. Raises AutombistChipError (an
    AutombistManifestError) for anything FaultFlow can't use as it stands."""
    chip_path = Path(path).resolve()
    where = str(chip_path)
    chip = _record(chip_path, CHIP_FORMAT, "chip record (chip.json)")
    root = chip_path.parent
    top_name = _field(chip, "name", str, where)
    jtag = _field(chip, "jtag", dict, where)
    access = jtag.get("access", "ijtag")  # older files have none: IJTAG
    if access not in TAP_CELLS:
        raise AutombistChipError(
            f"{where}: jtag.access must be 'ijtag' or 'jtag', got {access!r}"
        )
    files = _field(chip, "files", dict, where)
    netlist = _file(root, files, "verilog", where)
    if netlist is None or not netlist.is_file():
        raise AutombistChipError(f"{where}: the netlist files.verilog is missing")
    _check_sha256(netlist, files["verilog"].get("sha256"), where)

    build_path = (root / _field(jtag, "build", str, f"{where}.jtag")).resolve()
    _, controllers, pins = _read_build(build_path)
    network = _network(chip, {c["name"] for c in controllers}, where)

    modules = read_netlist(netlist)
    top = _top(modules, top_name, netlist)
    warptap = {
        str(name): cell
        for name, cell in top.get("cells", {}).items()
        if cell.get("type") in WARPTAP_CATEGORIES
    }
    tap_path = _check_tap(warptap, access, where)
    _check_attributes(warptap, access)
    bits, branch_sibs = _bits(warptap, access)
    sib_paths = {
        _attributes(c)[SIB_NAME]: p for p, c in warptap.items() if c["type"] == SIB_CELL
    }
    instruments = _instruments(bits, sib_paths, pins, str(build_path))

    branches = {entry["branch"]: set(entry["controllers"]) for entry in network}
    if access == "ijtag" and len(branch_sibs) != len(branches):
        raise AutombistChipError(
            f"the netlist has {len(branch_sibs)} branch SIBs, {where} "
            f"{len(branches)} branches"
        )
    for ins in instruments:
        owner = pins[ins.name].controller
        if access == "jtag" and owner not in branches.get(str(ins.register), set()):
            raise AutombistChipError(
                f"{ins.name} (controller {owner}) sits in register "
                f"{ins.register!r}, not its branch's"
            )
    idcode, ir_width, instruction, opcode, registers = _tap_facts(
        chip, access, {str(b.register) for b in bits if b.register}, where
    )
    if access == "jtag" and {r.name for r in registers} != set(branches):
        raise AutombistChipError(
            f"the netlist's registers {sorted(r.name for r in registers)} are not "
            f"{where}'s branches {sorted(branches)}"
        )
    order = list(branches)
    registers = tuple(sorted(registers, key=lambda r: order.index(r.name)))

    instances = _mbist_instances(modules, top_name, controllers, build_path)
    by_bit = {b.path: b for b in bits}
    instances += [_warptap_instance(p, warptap[p], by_bit) for p in sorted(warptap)]

    plan = AutombistTestAccess(
        top_module=top_name,
        output_verilog=netlist,
        boundary_ports=_boundary_ports(top, warptap[tap_path]),
        instances=tuple(instances),
        instruments=tuple(instruments),
        icl_path=_file(root, files, "icl", where),
        bsdl_path=_file(root, files, "bsdl", where),
        network_instruction=instruction,
        network_opcode=opcode,
        chip_reset=_chip_reset(top, warptap),
        chip_reset_active_low=True,
        idcode_value=idcode,
        access=access,
        instruction_length=ir_width,
        branch_sibs=tuple(branch_sibs),
        registers=registers,
    )
    return AutombistManifest(
        top_module=top_name,
        wrapper=netlist,
        instances=(),
        test_access=plan,
        root=root,
        path=chip_path,
    )
