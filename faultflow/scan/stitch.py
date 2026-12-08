from __future__ import annotations

import copy
import dataclasses
import fnmatch
import itertools
import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from faultflow.pdk.roles import LIBRARY_KEY
from faultflow.scan.clock_gates import (
    ClockGate,
    ClockPath,
    clock_gates,
    clock_path,
    path_cell_outputs,
    path_cells,
)
from faultflow.scan.errors import ScanError
from faultflow.scan.sharing import (
    MUX_INPUT,
    SE_GATE,
    SHARED_ATTR,
    TAIL_MUX,
    PinSharing,
    check_sharing,
    mode_mux_readers,
    pin_bit,
    pin_location,
)

SCAN_CELL_TYPE = "$scanff_faultflow"
YOSYS_SCAN_CELL_TYPE = "\\$scanff_faultflow"
SCAN_CELL_PINS = ("CLK", "D", "SDI", "SE", "Q")
# Scan cells that preserve a single async control, for stitching async-reset/set
# FFs. Techmapped to sky130 sdfrtp_1 / sdfstp_1 (see faultflow/scan/techmap.py).
SCAN_RESET_CELL_TYPE = "$scanff_r_faultflow"
YOSYS_SCAN_RESET_CELL_TYPE = "\\$scanff_r_faultflow"
SCAN_SET_CELL_TYPE = "$scanff_s_faultflow"
YOSYS_SCAN_SET_CELL_TYPE = "\\$scanff_s_faultflow"

# Generic gate cells used to synthesize a clock-enable hold-mux ahead of a
# scan-replacement FF's D pin (see _add_enable_hold_mux). The generic scan
# cell ($scanff_faultflow) has no DE pin of its own -- only CLK/D/SDI/SE/Q --
# so an FF's enable behavior must be folded into its D input structurally.
# Canonical (escaped) spelling of these synthetic gate types; atpg_view.py's
# async-control mux derives its own bare-spelling constants from these rather
# than re-declaring them, so the two producers can't drift apart.
YOSYS_CAPTURE_AND_CELL = "\\$faultflow_capture_and"
YOSYS_CAPTURE_OR_CELL = "\\$faultflow_capture_or"
YOSYS_CAPTURE_INV_CELL = "\\$faultflow_capture_inv"

# Every faultflow generic scan-cell type (plain + async reset/set), in both the
# bare and Yosys-escaped spellings. Use this wherever scan cells are identified
# so the async-reset/set variants are recognized alongside the plain cell.
SCAN_CELL_TYPES = frozenset(
    {
        SCAN_CELL_TYPE,
        YOSYS_SCAN_CELL_TYPE,
        SCAN_RESET_CELL_TYPE,
        YOSYS_SCAN_RESET_CELL_TYPE,
        SCAN_SET_CELL_TYPE,
        YOSYS_SCAN_SET_CELL_TYPE,
    }
)
DEFAULT_SCAN_IN = "scan_in"
DEFAULT_SCAN_OUT = "scan_out"
DEFAULT_SCAN_ENABLE = "scan_en"
# The test-mode input a falling-edge flop's scan clock is turned by
# (_TestModeClocks; [scan] test_mode_port).
DEFAULT_TEST_MODE_PORT = "scan_test_mode"

# The net ids the core gives Yosys's constant bits (parsed_graph.cpp parse_bit):
# a flop whose D synthesis tied to a constant has one of these as its data_net,
# and its scan cell keeps the literal on D.
CONST_NETS = {"0": -1, "1": -2}
CONST_BITS = {net: bit for bit, net in CONST_NETS.items()}
# Every constant bit the parser reads: "x" and "z" tie to the "0" net.
PARSED_CONST_NETS = {**CONST_NETS, "x": -1, "z": -1}

# The scan ports of the IEEE 1500 wrapper's chains (faultflow.wrap): wbr_si and
# wbr_so, or wbr_si_<k> and wbr_so_<k> with more than one.
DEFAULT_WRAPPER_SCAN_IN = "wbr_si"
DEFAULT_WRAPPER_SCAN_OUT = "wbr_so"

INELIGIBLE_REASONS = {
    "has_async_reset",
    "has_async_set",
    "has_async_reset_set",
    "negedge_clock",
    "no_clock_pin",
    "no_data_pin",
    "no_output_pin",
    "unknown_cell_type",
    "existing_scan_cell",
    "unsupported_ff_shape",
    "multiple_clock_nets",
    "nonscan_policy",  # matched by [scan] nonscan_cells: left out of scan on purpose
    # An extra library's flop ([design] extra_libraries) with no scan flop of its
    # shape in its own library: scanned by another library's, it would change domain.
    "no_library_scan_cell",
    # Gated by a clock gate without a test enable, its library having no gate with
    # one to put in its place: nothing would open it in shift.
    "clock_gate_without_test",
    "inverted_output_used",
    # A clock no input port pulses through buffers, clock gates and the cells
    # [scan] hold keeps passing it on -- a divided clock, an unheld clock mux
    # (faultflow.scan.clock_gates.clock_path).
    "clock_not_from_port",
    # A falling-edge flop (negedge_clock: its cell's; inverted_clock: its path's)
    # behind a clock gate: test-mode clock inversion (_TestModeClocks) scans the
    # others.
    "inverted_clock",
}

# The parameter a generic scan cell (and its enable's gates) carries when the flop it
# replaces is an extra library's: the scan techmap maps it onto that library's cells.
LIBRARY_PARAMETER = "FAULTFLOW_LIBRARY"


@dataclass(frozen=True)
class ScanCellRecord:
    instance: str
    original_type: str
    chain_index: int
    chain_position: int
    clock_net: int  # the root clock (faultflow.scan.clock_gates)
    data_net: int
    scan_in_net: int
    scan_enable_net: int
    q_net: int
    # A gated flop's clock pin net and the clock gates from it to the root, the
    # nearest first; -1 and () for one its root clocks directly.
    pin_clock_net: int = -1
    clock_gates: tuple[str, ...] = ()


@dataclass(frozen=True)
class IneligibleFF:
    instance: str
    cell_type: str
    reason: str


@dataclass(frozen=True)
class ScanChainRecord:
    index: int
    scan_in: str
    scan_out: str
    scan_in_net: int
    scan_out_net: int
    cells: list[ScanCellRecord]
    # "core", or "wrapper": an IEEE 1500 wrapper's boundary cells, in ring order.
    kind: str = "core"

    @property
    def length(self) -> int:
        return len(self.cells)


@dataclass(frozen=True)
class ScanPlan:
    top: str
    chain_count: int
    cell_count: int
    clock_nets: list[int]
    scan_inputs: list[str]
    scan_outputs: list[str]
    scan_enable: str
    chains: list[ScanChainRecord]
    cells: list[ScanCellRecord]
    ineligible_ffs: list[IneligibleFF]


@dataclass(frozen=True)
class ScanStitchResult(ScanPlan):
    output_json: Path
    # Each clock gate a scan flop is gated by, by instance: its pins (clock_pin,
    # enable_pin, test_pin, output_pin) and edge, in the stitched netlist.
    clock_gates: dict[str, dict[str, str]] = dataclasses.field(default_factory=dict)
    # Each clock net's port, in clock_nets' order; and each port's clock path
    # (_clock_paths).
    clock_ports: list[str] = dataclasses.field(default_factory=list)
    clock_paths: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    # The test-mode input a falling-edge flop's clock is turned by
    # (_TestModeClocks) or the shared scan enable is gated with, held at 1 in every
    # scan test; None: neither.
    test_mode_port: str | None = None
    # Scan on functional pins (faultflow.scan.sharing): what the manifest's
    # ``shared`` block records; empty without it.
    shared: dict[str, Any] = dataclasses.field(default_factory=dict)


def _clock_paths(flops: Sequence["_EligibleFF"]) -> dict[str, dict[str, Any]]:
    """Each root clock port's paths to its scan flops' pins, merged: the nets on
    them (clock nets, Policy 3), the held inputs that keep them passing the clock
    on ([scan] hold; scan-check re-traces them), the cells driving those nets (any
    other reader reads the clock as data: atpg_view._tie_clocks_read_as_data), and the
    nets among them a cell with other inputs drives (the scan view reads those:
    atpg_view._read_clock_cells)."""
    nets: dict[str, set[int]] = {}
    holds: dict[str, set[tuple[str, int]]] = {}
    outputs: dict[str, set[int]] = {}
    cells: dict[str, set[str]] = {}
    for ff in flops:
        nets.setdefault(ff.clock_port, set()).update(ff.clock_path_nets)
        holds.setdefault(ff.clock_port, set()).update(ff.clock_holds)
        outputs.setdefault(ff.clock_port, set()).update(ff.clock_cell_outputs)
        cells.setdefault(ff.clock_port, set()).update(ff.clock_cells)
    return {
        port: {
            "nets": sorted(nets[port]),
            "holds": [
                {"port": name, "value": value} for name, value in sorted(holds[port])
            ],
            "cell_outputs": sorted(outputs[port]),
            "cells": sorted(cells[port]),
        }
        for port in sorted(nets)
    }


@dataclass(frozen=True)
class _EligibleFF:
    instance: str
    cell: dict[str, Any]
    ff_meta: dict[str, Any]
    original_type: str
    clock_net: int
    data_net: int
    q_net: int
    # Single async control to preserve through scan stitching: "none" | "reset" |
    # "set". async_net is the control net (-1 if none); async_pin is the cell pin
    # (RESET_B / SET_B) the scan-cell variant wires it to.
    async_kind: str = "none"
    async_net: int = -1
    async_pin: str | None = None
    # Clock-enable (e.g. sky130 edfxtp's DE) to preserve through scan stitching.
    # enable_net is the control net (-1 if none/constant-tied); enable_level is
    # "HIGH" or "LOW" (which value of the enable net means "load D", per the
    # cell-map ff.enable spec). The generic scan cell has no enable pin, so
    # stitch_scan_json synthesizes a hold-mux ahead of D instead of wiring
    # this directly. enable_const is set instead of enable_net when the
    # enable pin is tied to a compile-time constant ("0"/"1") rather than a
    # real net -- no mux is needed then, D is wired straight to either the
    # original data net (always-active) or the FF's own Q (always-inactive,
    # permanent hold).
    enable_net: int = -1
    enable_level: str = "HIGH"
    enable_const: bool | None = None
    # The extra library the flop is from ([design] extra_libraries), "" for the
    # primary: its scan cell is that library's, its chain only that library's.
    library: str = ""
    # A flop its root clock (clock_net) reaches through cells -- buffers, clock
    # gates, a held mux: its pin's net and its clock gates.
    pin_clock_net: int = -1
    clock_gates: tuple[str, ...] = ()
    # The root clock's port, the nets from the pin to it, and the held inputs
    # ((port bit, value)) that keep the cells on the way passing it on.
    clock_port: str = ""
    clock_path_nets: tuple[int, ...] = ()
    clock_holds: tuple[tuple[str, int], ...] = ()
    clock_cell_outputs: tuple[int, ...] = ()
    clock_cells: tuple[str, ...] = ()
    # A falling-edge cell, and a path inverting the clock: the rising-edge scan
    # cell's clock is turned (_TestModeClocks) where they don't cancel.
    negedge: bool = False
    clock_inverted: bool = False


def _truthy_attr(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    text = str(value).strip().lower()
    if text in {"1", "true"}:
        return True
    if set(text) <= {"0", "1"}:
        return "1" in text
    return False


def _top_module(data: dict[str, Any], requested_top: str) -> tuple[str, dict[str, Any]]:
    modules = data.get("modules")
    if not isinstance(modules, dict):
        raise ScanError("Yosys JSON is missing modules")
    if requested_top in modules:
        module = modules[requested_top]
        if not isinstance(module, dict):
            raise ScanError(f"module {requested_top} is malformed")
        return requested_top, module
    for name, module in modules.items():
        if not isinstance(module, dict):
            continue
        attrs = module.get("attributes", {})
        if isinstance(attrs, dict) and _truthy_attr(attrs.get("top", False)):
            return str(name), module
    raise ScanError(f"Cannot find top module {requested_top}")


def _load_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ScanError(f"Cannot parse JSON {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ScanError(f"JSON root must be an object: {path}")
    return data


def _lookup_cell(
    cell_map: Mapping[str, Any], cell_type: str
) -> tuple[str, dict[str, Any]] | None:
    exact = cell_map.get(cell_type)
    if isinstance(exact, dict):
        return cell_type, exact

    matches: list[tuple[int, str, dict[str, Any]]] = []
    for pattern, entry in cell_map.items():
        if not isinstance(entry, dict):
            continue
        if fnmatch.fnmatchcase(cell_type, pattern):
            matches.append((len(pattern.rstrip("*")), pattern, entry))
    if not matches:
        return None
    _, pattern, entry = max(matches, key=lambda item: (item[0], item[1]))
    return pattern, entry


def _one_bit(value: Any, context: str) -> int:
    if not isinstance(value, list) or len(value) != 1:
        raise ScanError(f"{context} must be exactly one bit")
    bit = value[0]
    if not isinstance(bit, int):
        raise ScanError(f"{context} must be a concrete net bit, got {bit!r}")
    return bit


def _maybe_one_bit(value: Any) -> int | None:
    if not isinstance(value, list) or len(value) != 1:
        return None
    bit = value[0]
    return bit if isinstance(bit, int) else None


def _data_net(value: Any) -> int | None:
    """A flop's D connection as a net: the net, the core's id for a constant
    ("0"/"1": abc proved the next state constant), or None."""
    bit = _maybe_one_bit(value)
    if bit is not None:
        return bit
    if isinstance(value, list) and len(value) == 1 and value[0] in CONST_NETS:
        return CONST_NETS[value[0]]
    return None


def _wire_bit(net: int) -> int | str:
    """``net`` as a connection bit: a constant's literal, else the net."""
    return CONST_BITS.get(net, net)


def _resolve_enable_bit(
    conns: dict[str, Any], pin: str
) -> tuple[int | None, bool | None]:
    """Resolve an FF's enable-pin connection.

    Returns (net_id, None) for a real net, (None, const_value) if the pin is
    tied to a Yosys constant bit (the literal strings "0"/"1", not a net --
    e.g. one bit of a wider enable-gated register that synthesis proved is
    never/always written), or (None, None) if the connection is missing or
    malformed (multi-bit, "x"/"z", etc.)."""
    value = conns.get(pin)
    if not isinstance(value, list) or len(value) != 1:
        return None, None
    bit = value[0]
    if isinstance(bit, int):
        return bit, None
    if bit in ("0", "1"):
        return None, bit == "1"
    return None, None


def _ff_pin(ff_meta: dict[str, Any], key: str) -> str | None:
    value = ff_meta.get(key)
    return value if isinstance(value, str) and value else None


def _async_control(ff_meta: dict[str, Any]) -> tuple[str, str | None]:
    """The single async control of an FF as (kind, pin): ("reset", "RESET_B"),
    ("set", "SET_B"), or ("none", None). Reads the cell-map `ff:` clear/preset
    metadata (a {"pin": ...} dict, or a bare pin string)."""
    for key, kind in (
        ("clear", "reset"),
        ("reset", "reset"),
        ("preset", "set"),
        ("set", "set"),
    ):
        spec = ff_meta.get(key)
        if spec is None:
            continue
        if isinstance(spec, dict):
            pin = spec.get("pin")
            return kind, pin if isinstance(pin, str) and pin else None
        if isinstance(spec, str) and spec:
            return kind, spec
        return kind, None
    return "none", None


def _async_held_inactive(ff_meta: dict[str, Any], conns: dict[str, Any]) -> bool:
    """Whether an FF's single async control is tied to the constant that keeps it
    inactive: synthesis onto a library without a plain flop (IHP SG13G2, Sky130
    hdll and lp) maps one to a reset flop with its reset tied off. Such a flop is a
    plain one."""
    kind, pin = _async_control(ff_meta)
    if kind == "none" or pin is None:
        return False
    value = conns.get(pin)
    if not isinstance(value, list) or len(value) != 1 or value[0] not in ("0", "1"):
        return False
    spec = ff_meta.get("clear" if kind == "reset" else "preset")
    if spec is None:
        spec = ff_meta.get(kind)
    level = spec.get("level", "LOW") if isinstance(spec, dict) else "LOW"
    return value[0] == ("1" if level == "LOW" else "0")


def _enable_control(ff_meta: dict[str, Any]) -> tuple[str | None, str]:
    """The clock-enable of an FF as (pin, level): reads the cell-map `ff:`
    enable metadata ({"pin": "DE", "level": "HIGH"|"LOW"}, e.g. sky130
    edfxtp). Returns (None, "HIGH") if the FF has no enable. `level` is which
    value of the enable net means "load D" (HIGH if unspecified)."""
    spec = ff_meta.get("enable")
    if not isinstance(spec, dict):
        return None, "HIGH"
    pin = spec.get("pin")
    if not isinstance(pin, str) or not pin:
        return None, "HIGH"
    level = spec.get("level")
    return pin, level if level in ("HIGH", "LOW") else "HIGH"


def _all_int_bits(value: object) -> list[int]:
    if not isinstance(value, list):
        return []
    return [bit for bit in value if isinstance(bit, int)]


def _next_net_id(module: dict[str, Any]) -> int:
    max_id = -1
    for port in module.get("ports", {}).values():
        if isinstance(port, dict):
            max_id = max(max_id, *(_all_int_bits(port.get("bits")) or [-1]))
    for net in module.get("netnames", {}).values():
        if isinstance(net, dict):
            max_id = max(max_id, *(_all_int_bits(net.get("bits")) or [-1]))
    for cell in module.get("cells", {}).values():
        if not isinstance(cell, dict):
            continue
        conns = cell.get("connections", {})
        if not isinstance(conns, dict):
            continue
        for bits in conns.values():
            max_id = max(max_id, *(_all_int_bits(bits) or [-1]))
    return max_id + 1


def _name_set(module: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for key in ("ports", "netnames"):
        value = module.get(key, {})
        if isinstance(value, dict):
            names.update(str(name) for name in value)
    return names


def _check_names_free(module: dict[str, Any], names: list[str]) -> None:
    existing = _name_set(module)
    for name in names:
        if name in existing:
            raise ScanError(f"scan artifact name already exists: {name}")
    if len(set(names)) != len(names):
        raise ScanError("generated scan port names are not unique")


def _add_port(module: dict[str, Any], name: str, direction: str, bit: int) -> None:
    module.setdefault("ports", {})[name] = {"direction": direction, "bits": [bit]}
    module.setdefault("netnames", {})[name] = {
        "hide_name": 0,
        "bits": [bit],
        "attributes": {},
    }


def _is_ffish(cell_type: str) -> bool:
    lowered = cell_type.lower()
    return "dff" in lowered or lowered.endswith("ff") or "scanff" in lowered


def _reason_for_ff(
    instance: str,
    cell: dict[str, Any],
    ff_meta: dict[str, Any],
) -> str | None:
    del instance
    conns = cell.get("connections", {})
    if not isinstance(conns, dict):
        return "unsupported_ff_shape"

    if "scan" in ff_meta:
        return "existing_scan_cell"
    has_clear = "clear" in ff_meta or "reset" in ff_meta
    has_preset = "preset" in ff_meta or "set" in ff_meta
    # A single async reset OR set is now scannable: stitching maps it to a scan
    # cell that keeps the control net (sdfrtp/sdfstp) and the sim gates the
    # control off during shift. Reset AND set together (dfbb*) has no sky130 scan
    # cell, so it stays ineligible; the control pin must be a single net.
    if has_clear and has_preset:
        return "has_async_reset_set"
    if (has_clear or has_preset) and not _async_held_inactive(ff_meta, conns):
        _, pin = _async_control(ff_meta)
        if pin is None or _maybe_one_bit(conns.get(pin)) is None:
            return "unsupported_ff_shape"
    if "enable" in ff_meta:
        enable_pin, _ = _enable_control(ff_meta)
        if enable_pin is None:
            return "unsupported_ff_shape"
        enable_net, enable_const = _resolve_enable_bit(conns, enable_pin)
        if enable_net is None and enable_const is None:
            return "unsupported_ff_shape"
    # A falling-edge flop is scanned on test mode (_TestModeClocks), unless a clock
    # gate is on its path (_collect_ffs).
    if ff_meta.get("trigger") not in ("POSEDGE", "NEGEDGE"):
        return "unsupported_ff_shape"

    for key, reason in (
        ("clock", "no_clock_pin"),
        ("data", "no_data_pin"),
        ("output", "no_output_pin"),
    ):
        pin = _ff_pin(ff_meta, key)
        # D may be a constant (_data_net): the flop still holds state -- a set or
        # reset loads the other value, and the scan load any value.
        read = _data_net if key == "data" else _maybe_one_bit
        if pin is None or read(conns.get(pin)) is None:
            return reason
    return None


def _collect_ffs(
    module: dict[str, Any],
    cell_map: dict[str, Any],
    nonscan_cells: Sequence[str] = (),
    holds: Mapping[str, int] | None = None,
) -> tuple[list[_EligibleFF], list[IneligibleFF]]:
    """Every flop of ``module``, eligible for scan or not. A flop whose instance name
    matches a ``nonscan_cells`` glob stays out of scan whatever its shape, and so
    does an IEEE 1500 WSP's (faultflow.wrap.wsp: reason ``wsp``). Each one's clock
    is followed back to the input port that pulses it (clock_gates.clock_path,
    ``holds`` the scan test's held inputs); one no port pulses that way stays out
    (``clock_not_from_port``). One capturing on the falling edge -- a negedge cell,
    or a path inverting the clock -- is scanned on test mode (_TestModeClocks),
    unless a clock gate is on its path (``negedge_clock``, ``inverted_clock``)."""
    from faultflow.control_trace import Netlist  # it imports this module
    from faultflow.wrap.wsp import WSP_ATTR  # wrap imports scan

    cells = module.get("cells", {})
    if not isinstance(cells, dict):
        raise ScanError("top module cells must be an object")

    eligible: list[_EligibleFF] = []
    ineligible: list[IneligibleFF] = []
    library_cells = _LibraryScanCells(cell_map)
    gates = clock_gates(module, cell_map)
    netlist = Netlist(module, cell_map)
    paths: dict[int, ClockPath] = {}
    test_gates = _TestClockGates(cell_map)
    # How many connections each net bit has, across every cell pin and top port: a
    # flop's inverted output is in use when its net has another.
    bit_uses: Counter[Any] = Counter()
    for other in cells.values():
        if isinstance(other, dict):
            for bits in (other.get("connections") or {}).values():
                bit_uses.update(b for b in bits if isinstance(b, int))
    for port in (module.get("ports") or {}).values():
        if isinstance(port, dict):
            bit_uses.update(b for b in port.get("bits", []) if isinstance(b, int))
    for instance, cell in sorted(cells.items()):
        if not isinstance(cell, dict):
            raise ScanError(f"{instance}: cell entry is malformed")
        cell_type = str(cell.get("type", ""))
        if cell_type in SCAN_CELL_TYPES:
            ineligible.append(
                IneligibleFF(str(instance), cell_type, "existing_scan_cell")
            )
            continue
        match = _lookup_cell(cell_map, cell_type)
        if match is None:
            if _is_ffish(cell_type):
                ineligible.append(
                    IneligibleFF(str(instance), cell_type, "unknown_cell_type")
                )
            continue
        _, entry = match
        if entry.get("node_type") != "FF":
            continue
        if any(fnmatch.fnmatchcase(str(instance), glob) for glob in nonscan_cells):
            ineligible.append(IneligibleFF(str(instance), cell_type, "nonscan_policy"))
            continue
        if WSP_ATTR in cell.get("attributes", {}):
            ineligible.append(IneligibleFF(str(instance), cell_type, "wsp"))
            continue
        ff_meta = entry.get("ff")
        if not isinstance(ff_meta, dict):
            ineligible.append(
                IneligibleFF(str(instance), cell_type, "unsupported_ff_shape")
            )
            continue
        qn_pin = (entry.get("outputs") or {}).get("QN")
        if qn_pin is not None:
            qn_bits = (cell.get("connections") or {}).get(qn_pin) or []
            if any(isinstance(b, int) and bit_uses[b] > 1 for b in qn_bits):
                # Stitching replaces the flop by a scan flop driving Q alone.
                ineligible.append(
                    IneligibleFF(str(instance), cell_type, "inverted_output_used")
                )
                continue
        reason = _reason_for_ff(str(instance), cell, ff_meta)
        if reason is not None:
            ineligible.append(IneligibleFF(str(instance), cell_type, reason))
            continue

        conns = cell["connections"]
        clk_pin = _ff_pin(ff_meta, "clock")
        d_pin = _ff_pin(ff_meta, "data")
        q_pin = _ff_pin(ff_meta, "output")
        if clk_pin is None or d_pin is None or q_pin is None:
            raise ScanError(f"{instance}: internal FF metadata validation failed")
        data_net = _data_net(conns.get(d_pin))
        if data_net is None:
            raise ScanError(f"{instance}: internal FF metadata validation failed")
        async_kind, async_pin = _async_control(ff_meta)
        if _async_held_inactive(ff_meta, conns):
            async_kind, async_pin = "none", None  # a plain flop (see above)
        async_net = (
            _one_bit(conns.get(async_pin), f"{instance}.{async_pin}")
            if async_kind != "none" and async_pin is not None
            else -1
        )
        enable_pin, enable_level = _enable_control(ff_meta)
        if enable_pin is not None:
            enable_net_resolved, enable_const = _resolve_enable_bit(conns, enable_pin)
            enable_net = enable_net_resolved if enable_net_resolved is not None else -1
        else:
            enable_net, enable_const = -1, None
        library = str(entry.get(LIBRARY_KEY, ""))
        if library and not library_cells.has(library, async_kind, enable_net != -1):
            ineligible.append(
                IneligibleFF(str(instance), cell_type, "no_library_scan_cell")
            )
            continue
        pin_clock = _one_bit(conns.get(clk_pin), f"{instance}.{clk_pin}")
        if pin_clock not in paths:  # flops on one clock leaf share its path
            paths[pin_clock] = clock_path(pin_clock, gates, netlist, holds)
        found = paths[pin_clock]
        root, path = found.root, found.gates
        if path and not isinstance(root, int):
            ineligible.append(IneligibleFF(str(instance), cell_type, "no_clock_pin"))
            continue
        if root not in netlist.input_net_names:
            # A clock logic makes (a divider, a mux nothing holds): no port of
            # the scan test pulses it.
            ineligible.append(
                IneligibleFF(str(instance), cell_type, "clock_not_from_port")
            )
            continue
        negedge = ff_meta.get("trigger") == "NEGEDGE"
        if (negedge or found.inverted) and path:
            # Its edge is the port pulse's trailing one, behind a clock gate: test
            # mode doesn't turn it (the gate's latch opens on the other phase).
            ineligible.append(
                IneligibleFF(
                    str(instance),
                    cell_type,
                    "negedge_clock" if negedge else "inverted_clock",
                )
            )
            continue
        if path:
            # Gated: scanned on its root clock, each gate opened in shift by its
            # test enable -- one without has to become the library's gate with
            # one (clock_gates.py).
            if any(not g.test_pin and test_gates.role(g) is None for g in path):
                ineligible.append(
                    IneligibleFF(str(instance), cell_type, "clock_gate_without_test")
                )
                continue
        eligible.append(
            _EligibleFF(
                instance=str(instance),
                cell=cell,
                ff_meta=ff_meta,
                original_type=cell_type,
                clock_net=root,
                pin_clock_net=pin_clock if pin_clock != root else -1,
                clock_gates=tuple(g.instance for g in path),
                clock_port=netlist.input_net_names[root],
                clock_path_nets=found.nets,
                clock_holds=tuple(
                    (netlist.input_net_names[net], value)
                    for net, _cell, _pin, value in found.holds
                    if net in netlist.input_net_names
                ),
                clock_cells=path_cells(found, netlist),
                clock_cell_outputs=path_cell_outputs(found, gates, netlist),
                data_net=data_net,
                q_net=_one_bit(conns.get(q_pin), f"{instance}.{q_pin}"),
                async_kind=async_kind,
                async_net=async_net,
                async_pin=async_pin,
                enable_net=enable_net,
                enable_level=enable_level,
                enable_const=enable_const,
                library=library,
                negedge=negedge,
                clock_inverted=found.inverted,
            )
        )
    return eligible, ineligible


@dataclass(frozen=True)
class _ClockTurn:
    """What test-mode clock inversion adds to a flop's clock path: the net its
    scan cell clocks on, the cells driving the nets added, the nets a cell with
    other inputs drives (the XOR), and the input it holds."""

    clock_net: int
    cells: tuple[str, ...] = ()
    nets: tuple[int, ...] = ()
    cell_outputs: tuple[int, ...] = ()
    holds: tuple[tuple[str, int], ...] = ()


class _TestModeClocks:
    """Test-mode clock inversion. A flop capturing on its clock port's falling
    edge -- a negedge cell, or a rising-edge cell behind an inverted path -- is
    scanned by the rising-edge scan cell, its clock read through the library's XOR
    with the test-mode input (``port``): ``pin XNOR test_mode`` (an XOR with the
    input's complement) for a negedge cell, ``pin XOR test_mode`` behind an
    inversion. In function (test mode 0) it still captures on the falling edge;
    every scan test holds test mode at 1, where it captures on the rising edge with
    every other scan flop -- one edge, so chains mix and the one-frame view stays
    exact. A negedge cell behind an inversion captures on the rising edge already:
    an inverter alone. The input is added on first use, unless the design has it."""

    def __init__(
        self, module: dict[str, Any], cell_map: dict[str, Any], port: str
    ) -> None:
        self.module = module
        self.cell_map = cell_map
        self.port = port
        self.port_net: int | None = None
        # False when the test mode is a net of the design (a test-access TDR's),
        # which a test setup program sets, not an input the test holds.
        self.is_port = True
        self.roles: dict[str, Any] = {}
        self.complement: dict[str, int] = {}  # by library: INV(test mode)

    @property
    def used(self) -> bool:
        return self.port_net is not None

    def _roles(self, library: str) -> Any:
        from faultflow.pdk.roles import library_maps, library_roles

        if library not in self.roles:
            own = library_maps(self.cell_map).get(library, {})
            self.roles[library] = library_roles(own, name=library or None)
        return self.roles[library]

    def _add(
        self, name: str, role: str, library: str, inputs: dict[str, int], out: int
    ) -> None:
        from faultflow.pdk.roles import PdkError, role_cell

        try:
            found = role_cell(
                self._roles(library),
                role,
                {"faultflow_test_mode_clock": "1"},
                inputs,
                {"out": out},
            )
        except PdkError as exc:
            raise ScanError(
                f"test-mode clock inversion needs the library's {role}: {exc}"
            ) from exc
        self.module["cells"][name] = found

    def _test_mode(self, next_id: int) -> tuple[int, int]:
        if self.port_net is None:
            port = (self.module.get("ports") or {}).get(self.port)
            net = (self.module.get("netnames") or {}).get(self.port)
            if port is None and net is not None:
                bits = net.get("bits") or []
                if len(bits) != 1 or not isinstance(bits[0], int):
                    raise ScanError(
                        f"[scan] test_mode_port {self.port} is a net of the design "
                        "that isn't one bit"
                    )
                self.port_net, self.is_port = int(bits[0]), False
            elif port is None:
                self.port_net = next_id
                next_id += 1
                _add_port(self.module, self.port, "input", self.port_net)
            else:
                bits = port.get("bits") or []
                if (
                    port.get("direction") != "input"
                    or len(bits) != 1
                    or not isinstance(bits[0], int)
                ):
                    raise ScanError(
                        f"[scan] test_mode_port {self.port} is a port of the design "
                        "that isn't a one-bit input"
                    )
                self.port_net = int(bits[0])
        return self.port_net, next_id

    def clock(
        self, ff: "_EligibleFF", pin_net: int, next_id: int
    ) -> tuple[_ClockTurn, int]:
        """The clock ``ff``'s scan cell reads (its pin's net ``pin_net`` before),
        and the next free net id."""
        if ff.negedge == ff.clock_inverted:
            if not ff.negedge:
                return _ClockTurn(pin_net), next_id
            out, name = next_id, f"$tmclk_inv_{ff.instance}"
            self._add(name, "inv", ff.library, {"a": pin_net}, out)
            return _ClockTurn(out, (name,), (out,)), next_id + 1
        test_mode, next_id = self._test_mode(next_id)
        if not self.is_port:
            raise ScanError(
                f"{ff.instance} captures on a falling edge, which test mode turns: "
                f"[scan] test_mode_port must be an input, and {self.port} is a net"
            )
        other = test_mode
        if ff.negedge:
            if ff.library not in self.complement:
                self.complement[ff.library] = next_id
                self._add(
                    f"$tmclk_n_{ff.library or 'primary'}",
                    "inv",
                    ff.library,
                    {"a": test_mode},
                    next_id,
                )
                next_id += 1
            other = self.complement[ff.library]
        out, name = next_id, f"$tmclk_xor_{ff.instance}"
        self._add(name, "xor2", ff.library, {"a": pin_net, "b": other}, out)
        turn = _ClockTurn(out, (name,), (out,), (out,), ((self.port, 1),))
        return turn, next_id + 1


class _TestClockGates:
    """The clock gate with a test enable (roles icg, icg_negedge) of a gate's own
    library and edge, which stitching puts in place of a gate without one."""

    def __init__(self, cell_map: dict[str, Any]) -> None:
        self.cell_map = cell_map
        self.roles: dict[str, Any] = {}
        self.found: dict[tuple[str, str], Any] = {}  # by gate cell type, edge

    def role(self, gate: ClockGate) -> Any:
        from faultflow.pdk.roles import PdkError, library_maps, library_roles

        key = (gate.cell_type, gate.edge)
        if key in self.found:
            return self.found[key]
        match = _lookup_cell(self.cell_map, gate.cell_type)
        library = str(match[1].get(LIBRARY_KEY, "")) if match else ""
        if library not in self.roles:
            own = library_maps(self.cell_map).get(library, {})
            self.roles[library] = library_roles(own, name=library or None)
        try:
            found = self.roles[library][
                "icg" if gate.edge == "POSEDGE" else "icg_negedge"
            ]
        except PdkError:
            found = None
        self.found[key] = found
        return found


class _LibraryScanCells:
    """Which scan flops (and enable gates) each extra library of a combined cell
    map has: what its scan techmap maps onto (faultflow.scan.techmap), found when
    first asked."""

    def __init__(self, cell_map: dict[str, Any]) -> None:
        self.cell_map = cell_map
        self.techmaps: dict[str, Any] = {}

    def has(self, library: str, async_kind: str, enable: bool) -> bool:
        from faultflow.pdk.roles import library_maps
        from faultflow.scan.techmap import extra_scan_techmap  # techmap imports us

        if library not in self.techmaps:
            own = library_maps(self.cell_map).get(library, {})
            self.techmaps[library] = extra_scan_techmap(own, library)
        cfg = self.techmaps[library]
        if cfg is None:
            return False
        cell = {"none": cfg.library_cell, "reset": cfg.reset_cell, "set": cfg.set_cell}
        return bool(cell[async_kind]) and (
            not enable or bool(cfg.and_cell and cfg.or_cell and cfg.inv_cell)
        )


def scan_port_names(
    chain_count: int,
    scan_in_base: str = DEFAULT_SCAN_IN,
    scan_out_base: str = DEFAULT_SCAN_OUT,
) -> tuple[list[str], list[str]]:
    if chain_count < 1:
        raise ScanError("scan_chains must be >= 1")
    if chain_count == 1:
        return [scan_in_base], [scan_out_base]
    return (
        [f"{scan_in_base}_{index}" for index in range(chain_count)],
        [f"{scan_out_base}_{index}" for index in range(chain_count)],
    )


def balanced_chain_lengths(ff_count: int, chain_count: int) -> list[int]:
    if chain_count < 1:
        raise ScanError("scan_chains must be >= 1")
    if ff_count < 1:
        raise ScanError("no eligible FF cells found to stitch")
    if chain_count > ff_count:
        raise ScanError("scan_chains cannot exceed eligible FF count")
    base, extra = divmod(ff_count, chain_count)
    return [base + (1 if index < extra else 0) for index in range(chain_count)]


def _domain(ff: _EligibleFF) -> tuple[int, str]:
    """A flop's scan domain: its clock, and its library -- a chain never spans two
    clocks, nor (each its own supply, Sky130 hd and hvl) two libraries."""
    return (ff.clock_net, ff.library)


def _domain_sizes(eligible: list[_EligibleFF]) -> list[int]:
    """FF count per scan domain, in (clock net, library) order: the order
    _build_plan packs the domains into chains."""
    counts: dict[tuple[int, str], int] = {}
    for ff in eligible:
        counts[_domain(ff)] = counts.get(_domain(ff), 0) + 1
    return [counts[domain] for domain in sorted(counts)]


def _chains_per_domain(domain_sizes: list[int], chain_count: int) -> list[int]:
    """Whole chains for each domain, `chain_count` in all: one each, then each
    further chain to the domain whose chains are longest, which keeps the
    longest chain as short as the count allows."""
    counts = [1] * len(domain_sizes)
    for _ in range(chain_count - len(domain_sizes)):
        open_domains = [d for d, n in enumerate(domain_sizes) if counts[d] < n]
        widest = max(open_domains, key=lambda d: domain_sizes[d] / counts[d])
        counts[widest] += 1
    return counts


def chain_lengths(domain_sizes: list[int], chain_count: int) -> list[int]:
    """Chain lengths, in packing order, for domains of `domain_sizes` FFs.

    FFs split as evenly as the chain count allows (balanced_chain_lengths).
    A chain may not span two clock domains, so when that split would straddle
    a domain boundary, each domain instead gets whole chains -- in proportion
    to its FF count -- split evenly within it."""
    lengths = balanced_chain_lengths(sum(domain_sizes), chain_count)
    chain_ends = set(itertools.accumulate(lengths))
    if set(itertools.accumulate(domain_sizes)) <= chain_ends:
        return lengths
    counts = _chains_per_domain(domain_sizes, chain_count)
    return [
        length
        for size, count in zip(domain_sizes, counts)
        for length in balanced_chain_lengths(size, count)
    ]


def _chain_count_from_options(
    domain_sizes: list[int], scan_chains: int, max_chain_length: int | None
) -> int:
    """The chain count: `scan_chains`, or -- when only one chain was asked for
    and `max_chain_length` is set -- as many as keep every chain within it.
    Chains never span clock domains, so each domain counts on its own."""
    if scan_chains < 1:
        raise ScanError("scan_chains must be >= 1")
    if max_chain_length is not None and max_chain_length < 1:
        raise ScanError("max_chain_length must be >= 1")
    if max_chain_length is not None and scan_chains == 1:
        scan_chains = max(1, sum(-(-n // max_chain_length) for n in domain_sizes))
    return scan_chains


def _build_plan(
    top: str,
    module: dict[str, Any],
    eligible: list[_EligibleFF],
    ineligible: list[IneligibleFF],
    scan_chains: int,
    max_chain_length: int | None,
    scan_in_base: str,
    scan_out_base: str,
    scan_enable: str,
    scan_enable_bit: int,
    scan_in_bits: list[int],
    allow_empty: bool = False,
    sharing: PinSharing = PinSharing(),
) -> ScanPlan:
    if not eligible and allow_empty:
        _check_names_free(module, [scan_enable])
        return ScanPlan(
            top=top,
            chain_count=0,
            cell_count=0,
            clock_nets=[],
            scan_inputs=[],
            scan_outputs=[],
            scan_enable=scan_enable,
            chains=[],
            cells=[],
            ineligible_ffs=ineligible,
        )
    if not eligible:
        if ineligible:
            reasons = ", ".join(sorted({ff.reason for ff in ineligible}))
            raise ScanError(f"no eligible FF cells found to stitch; reasons: {reasons}")
        raise ScanError("no eligible FF cells found to stitch")
    unique_clock_nets = sorted({ff.clock_net for ff in eligible})
    # Sort FFs by (domain, instance) so all FFs of each domain are adjacent;
    # chain_lengths then lets chain boundaries fall between domains, never
    # across them.
    eligible = sorted(eligible, key=lambda ff: (*_domain(ff), ff.instance))
    domain_sizes = _domain_sizes(eligible)

    chain_count = _chain_count_from_options(domain_sizes, scan_chains, max_chain_length)
    domains = len(domain_sizes)
    if chain_count < domains:
        if domains == len(unique_clock_nets):
            kinds = "clock domains"
        else:
            kinds = "scan domains: clock domains, each split by cell library"
        raise ScanError(
            f"scan_chains ({chain_count}) must be >= number of {kinds} "
            f"({domains}) so each domain gets at least one chain"
        )
    lengths = chain_lengths(domain_sizes, chain_count)
    if max_chain_length is not None:
        for length in lengths:
            if length > max_chain_length:
                raise ScanError(
                    f"computed chain length {length} exceeds max_chain_length "
                    f"{max_chain_length}"
                )

    scan_inputs, scan_outputs = scan_port_names(
        chain_count, scan_in_base, scan_out_base
    )
    heads = sharing.heads(chain_count)
    tails = sharing.tails(chain_count)
    added = [
        *([] if heads else scan_inputs),
        *([] if tails else scan_outputs),
        *([] if sharing.scan_enable else [scan_enable]),
        *(
            MUX_INPUT.format(index=index)
            for index in range(len(sharing.channel_outputs(chain_count)))
        ),
    ]
    _check_names_free(module, added)
    if heads:
        scan_inputs = list(heads)
    if tails:
        scan_outputs = list(tails)

    records: list[ScanCellRecord] = []
    chains: list[ScanChainRecord] = []
    cursor = 0
    for chain_index, length in enumerate(lengths):
        previous_q = scan_in_bits[chain_index]
        chain_cells: list[ScanCellRecord] = []
        chain_ffs = eligible[cursor : cursor + length]
        chain_clock_nets = {ff.clock_net for ff in chain_ffs}
        if len(chain_clock_nets) > 1:
            raise ScanError(
                f"chain {chain_index} spans multiple clock domains "
                f"({sorted(chain_clock_nets)}); increase scan_chains so each "
                f"domain occupies complete chains"
            )
        if len({ff.library for ff in chain_ffs}) > 1:
            raise ScanError(f"chain {chain_index} spans two cell libraries")
        for chain_position, ff in enumerate(chain_ffs):
            record = _cell_record(
                ff, chain_index, chain_position, previous_q, scan_enable_bit
            )
            chain_cells.append(record)
            records.append(record)
            previous_q = ff.q_net
        chains.append(
            ScanChainRecord(
                index=chain_index,
                scan_in=scan_inputs[chain_index],
                scan_out=scan_outputs[chain_index],
                scan_in_net=scan_in_bits[chain_index],
                scan_out_net=previous_q,
                cells=chain_cells,
            )
        )
        cursor += length

    return ScanPlan(
        top=top,
        chain_count=chain_count,
        cell_count=len(records),
        clock_nets=unique_clock_nets,
        scan_inputs=scan_inputs,
        scan_outputs=scan_outputs,
        scan_enable=scan_enable,
        chains=chains,
        cells=records,
        ineligible_ffs=ineligible,
    )


def _cell_record(
    ff: _EligibleFF,
    chain_index: int,
    chain_position: int,
    scan_in_net: int,
    scan_enable_bit: int,
) -> ScanCellRecord:
    return ScanCellRecord(
        instance=ff.instance,
        original_type=ff.original_type,
        chain_index=chain_index,
        chain_position=chain_position,
        clock_net=ff.clock_net,
        data_net=ff.data_net,
        scan_in_net=scan_in_net,
        scan_enable_net=scan_enable_bit,
        q_net=ff.q_net,
        pin_clock_net=ff.pin_clock_net,
        clock_gates=ff.clock_gates,
    )


def _split_wrapper(
    eligible: list[_EligibleFF],
) -> tuple[list[_EligibleFF], list[_EligibleFF]]:
    """The core flops, and the IEEE 1500 wrapper's (faultflow.wrap.cell), in ring
    order."""
    from faultflow.wrap.cell import INDEX_ATTR, ROLE_ATTR  # wrap imports scan

    def attributes(ff: _EligibleFF) -> dict[str, Any]:
        found = ff.cell.get("attributes", {})
        return found if isinstance(found, dict) else {}

    wrapper = [ff for ff in eligible if attributes(ff).get(ROLE_ATTR) == "ff"]
    core = [ff for ff in eligible if attributes(ff).get(ROLE_ATTR) != "ff"]
    wrapper.sort(key=lambda ff: int(str(attributes(ff)[INDEX_ATTR])))
    return core, wrapper


def wrapper_chain_count(
    flops: int,
    core_lengths: Sequence[int],
    requested: int | None,
    max_chain_length: int | None,
) -> int:
    """How many chains the wrapper's ``flops`` get: ``requested``, else as many as
    keep each no longer than the longest core chain (with no core chain,
    ``max_chain_length``; with neither, one)."""
    if flops == 0:
        return 0
    if requested is not None:
        if not 1 <= requested <= flops:
            raise ScanError(f"wrapper_chains must be between 1 and {flops}")
        return requested
    limit = max(core_lengths, default=0) or max_chain_length or flops
    return -(-flops // limit)


def _with_wrapper(
    plan: ScanPlan,
    module: dict[str, Any],
    wrapper: list[_EligibleFF],
    count: int,
    scan_enable_bit: int,
    first_bit: int,
) -> ScanPlan:
    """``plan`` with the wrapper's flops, in ring order, on ``count`` balanced chains
    after the core's: scan ins ``first_bit`` on."""
    if not wrapper:
        return plan
    inputs, outputs = scan_port_names(
        count, DEFAULT_WRAPPER_SCAN_IN, DEFAULT_WRAPPER_SCAN_OUT
    )
    _check_names_free(module, [*inputs, *outputs])
    chains: list[ScanChainRecord] = []
    cursor = 0
    for k, length in enumerate(balanced_chain_lengths(len(wrapper), count)):
        index = plan.chain_count + k
        previous_q = first_bit + k
        cells: list[ScanCellRecord] = []
        for position, ff in enumerate(wrapper[cursor : cursor + length]):
            cells.append(_cell_record(ff, index, position, previous_q, scan_enable_bit))
            previous_q = ff.q_net
        chains.append(
            ScanChainRecord(
                index=index,
                scan_in=inputs[k],
                scan_out=outputs[k],
                scan_in_net=first_bit + k,
                scan_out_net=previous_q,
                cells=cells,
                kind="wrapper",
            )
        )
        cursor += length
    added = [cell for chain in chains for cell in chain.cells]
    return dataclasses.replace(
        plan,
        chain_count=plan.chain_count + count,
        cell_count=plan.cell_count + len(added),
        clock_nets=sorted(set(plan.clock_nets) | {cell.clock_net for cell in added}),
        scan_inputs=[*plan.scan_inputs, *inputs],
        scan_outputs=[*plan.scan_outputs, *outputs],
        chains=[*plan.chains, *chains],
        cells=[*plan.cells, *added],
    )


def _plan(
    module: dict[str, Any],
    cell_map: dict[str, Any],
    top: str,
    scan_chains: int,
    max_chain_length: int | None,
    scan_in_base: str,
    scan_out_base: str,
    scan_enable: str,
    nonscan_cells: Sequence[str],
    wrapper_chains: int | None,
    holds: Mapping[str, int] | None = None,
    sharing: PinSharing = PinSharing(),
) -> tuple[ScanPlan, list[_EligibleFF], int, int]:
    """The scan plan of ``module`` -- its core flops on the requested chains, an IEEE
    1500 wrapper's on chains of their own -- every eligible flop, the scan enable's
    net, and the first net id the plan leaves free. ``sharing``: the pins the scan
    path shares; the scan enable's net is then the core's, which stitching drives."""
    eligible, ineligible = _collect_ffs(module, cell_map, nonscan_cells, holds)
    core, wrapper = _split_wrapper(eligible)
    if sharing and wrapper:
        raise ScanError(
            "[scan] pin sharing (share_scan_in, share_scan_out, share_scan_enable) "
            "doesn't combine with an IEEE 1500 wrapper's chains"
        )
    chain_count = (
        _chain_count_from_options(_domain_sizes(core), scan_chains, max_chain_length)
        if core or not wrapper
        else 0
    )
    if sharing:
        check_sharing(
            module,
            sharing,
            chain_count,
            {net for ff in eligible for net in (ff.clock_net, ff.pin_clock_net)},
            {ff.async_net for ff in eligible if ff.async_kind},
        )
    next_id = _next_net_id(module)
    scan_in_bits = [next_id + index for index in range(chain_count)]
    if sharing.heads(chain_count):
        scan_in_bits = [
            pin_bit(module, pin, "input") for pin in sharing.heads(chain_count)
        ]
    scan_enable_bit = next_id + chain_count
    plan = _build_plan(
        top=top,
        module=module,
        eligible=core,
        ineligible=ineligible,
        scan_chains=scan_chains,
        max_chain_length=max_chain_length,
        scan_in_base=scan_in_base,
        scan_out_base=scan_out_base,
        scan_enable=scan_enable,
        scan_enable_bit=scan_enable_bit,
        scan_in_bits=scan_in_bits,
        allow_empty=bool(wrapper),
        sharing=sharing,
    )
    count = wrapper_chain_count(
        len(wrapper),
        [chain.length for chain in plan.chains],
        wrapper_chains,
        max_chain_length,
    )
    plan = _with_wrapper(
        plan, module, wrapper, count, scan_enable_bit, scan_enable_bit + 1
    )
    return plan, eligible, scan_enable_bit, scan_enable_bit + 1 + count


def scan_clock_domains(
    netlist_json: Path,
    cell_map_json: Path,
    top: str,
    nonscan_cells: Sequence[str] = (),
    holds: Mapping[str, int] | None = None,
) -> dict[int, int]:
    """Scan-eligible FF count per clock net: the clock domains stitching
    gives chains of their own."""
    _, module = _top_module(_load_json(netlist_json), top)
    eligible, _ = _collect_ffs(module, _load_json(cell_map_json), nonscan_cells, holds)
    counts: dict[int, int] = {}
    for ff in eligible:
        counts[ff.clock_net] = counts.get(ff.clock_net, 0) + 1
    return counts


def scan_domain_count(
    netlist_json: Path,
    cell_map_json: Path,
    top: str,
    nonscan_cells: Sequence[str] = (),
    holds: Mapping[str, int] | None = None,
) -> int:
    """How many scan domains -- clock domains, each split by cell library
    ([design] extra_libraries) -- stitching gives chains of their own: the
    fewest chains it takes."""
    _, module = _top_module(_load_json(netlist_json), top)
    eligible, _ = _collect_ffs(module, _load_json(cell_map_json), nonscan_cells, holds)
    return len({_domain(ff) for ff in eligible})


def plan_scan_json(
    netlist_json: Path,
    cell_map_json: Path,
    top: str,
    scan_chains: int = 1,
    max_chain_length: int | None = None,
    scan_in_base: str = DEFAULT_SCAN_IN,
    scan_out_base: str = DEFAULT_SCAN_OUT,
    scan_enable: str = DEFAULT_SCAN_ENABLE,
    nonscan_cells: Sequence[str] = (),
    *,
    wrapper_chains: int | None = None,
    holds: Mapping[str, int] | None = None,
    sharing: PinSharing = PinSharing(),
) -> ScanPlan:
    data = _load_json(netlist_json)
    cell_map = _load_json(cell_map_json)
    top_name, module = _top_module(data, top)
    plan, _, _, _ = _plan(
        module,
        cell_map,
        top_name,
        scan_chains,
        max_chain_length,
        scan_in_base,
        scan_out_base,
        sharing.scan_enable or scan_enable,
        nonscan_cells,
        wrapper_chains,
        holds,
        sharing,
    )
    return plan


def _add_internal_buf1_cell(
    cells: dict[str, Any], instance: str, cell_type: str, in_bit: int, out_bit: int
) -> None:
    cells[instance] = {
        "hide_name": 0,
        "type": cell_type,
        "parameters": {},
        "attributes": {"faultflow_internal": "1"},
        "port_directions": {"A": "input", "Y": "output"},
        "connections": {"A": [in_bit], "Y": [out_bit]},
    }


def _add_internal_gate2_cell(
    cells: dict[str, Any],
    instance: str,
    cell_type: str,
    a_bit: int | str,
    b_bit: int,
    out_bit: int,
) -> None:
    cells[instance] = {
        "hide_name": 0,
        "type": cell_type,
        "parameters": {},
        "attributes": {"faultflow_internal": "1"},
        "port_directions": {"A": "input", "B": "input", "Y": "output"},
        "connections": {"A": [a_bit], "B": [b_bit], "Y": [out_bit]},
    }


def _add_enable_hold_mux(
    cells: dict[str, Any],
    instance: str,
    d_net: int | str,
    q_net: int,
    enable_net: int,
    enable_level: str,
    next_id: int,
    library: str = "",
) -> tuple[int, int]:
    """Synthesize muxed_d = (enable active) ? D : Q ahead of a scan-replacement
    FF's D pin, since the generic scan cell has no enable pin of its own (see
    cells/sky130/sky130_fd_sc_hd.json's $scanff_faultflow: only CLK/D/SDI/SE).
    Decomposed into INV/AND2/OR2 -- the same synthetic gate types
    atpg_view.py's async-control mux uses -- rather than a Sky130 mux2 cell,
    to keep this on the most foundational, extensively-tested gate types.

    The gates are the flop's library's: an extra library's carry its name
    (LIBRARY_PARAMETER), as its scan cell does.

    Returns (muxed_d_net, next_id).
    """
    muxed_d, next_id = _hold_mux_gates(
        cells, instance, d_net, q_net, enable_net, enable_level, next_id
    )
    if library:
        for gate in ("inv", "d", "q", "or"):
            cells[f"$ffenmux_{gate}_{instance}"]["parameters"] = {
                LIBRARY_PARAMETER: library
            }
    return muxed_d, next_id


def _hold_mux_gates(
    cells: dict[str, Any],
    instance: str,
    d_net: int | str,
    q_net: int,
    enable_net: int,
    enable_level: str,
    next_id: int,
) -> tuple[int, int]:
    not_enable_net = next_id
    next_id += 1
    _add_internal_buf1_cell(
        cells,
        f"$ffenmux_inv_{instance}",
        YOSYS_CAPTURE_INV_CELL,
        enable_net,
        not_enable_net,
    )
    d_gate_signal = enable_net if enable_level == "HIGH" else not_enable_net
    q_gate_signal = not_enable_net if enable_level == "HIGH" else enable_net

    d_gated = next_id
    next_id += 1
    _add_internal_gate2_cell(
        cells,
        f"$ffenmux_d_{instance}",
        YOSYS_CAPTURE_AND_CELL,
        d_net,
        d_gate_signal,
        d_gated,
    )
    q_gated = next_id
    next_id += 1
    _add_internal_gate2_cell(
        cells,
        f"$ffenmux_q_{instance}",
        YOSYS_CAPTURE_AND_CELL,
        q_net,
        q_gate_signal,
        q_gated,
    )
    muxed_d = next_id
    next_id += 1
    _add_internal_gate2_cell(
        cells,
        f"$ffenmux_or_{instance}",
        YOSYS_CAPTURE_OR_CELL,
        d_gated,
        q_gated,
        muxed_d,
    )
    return muxed_d, next_id


def stitch_scan_json(
    netlist_json: Path,
    cell_map_json: Path,
    top: str,
    output_json: Path,
    scan_chains: int = 1,
    max_chain_length: int | None = None,
    scan_in_base: str = DEFAULT_SCAN_IN,
    scan_out_base: str = DEFAULT_SCAN_OUT,
    scan_enable: str = DEFAULT_SCAN_ENABLE,
    nonscan_cells: Sequence[str] = (),
    *,
    wrapper_chains: int | None = None,
    holds: Mapping[str, int] | None = None,
    test_mode_port: str = DEFAULT_TEST_MODE_PORT,
    sharing: PinSharing = PinSharing(),
) -> ScanStitchResult:
    """``netlist_json`` scanned into ``output_json``: its core flops on the requested
    chains; an IEEE 1500 wrapper's flops (faultflow.wrap) on chains of their own,
    after them, in ring order -- ``wrapper_chains`` of them, else as many as keep
    each no longer than the longest core chain. A wrapper an IEEE 1500 WSP controls
    gets its serial instructions' path through those chains
    (faultflow.wrap.wsp.link_wsp). A flop capturing on its clock's falling edge is
    scanned on test mode (_TestModeClocks, input ``test_mode_port``). ``sharing``:
    scan on functional pins (faultflow.scan.sharing)."""
    from faultflow.wrap.errors import WrapError  # wrap imports scan
    from faultflow.pdk.roles import library_roles
    from faultflow.wrap.wsp import link_wsp, wsp_of

    data = _load_json(netlist_json)
    cell_map = _load_json(cell_map_json)
    top_name, module = _top_module(data, top)
    stitched = copy.deepcopy(data)
    _, stitched_module = _top_module(stitched, top_name)

    plan, eligible, scan_enable_bit, free_id = _plan(
        stitched_module,
        cell_map,
        top_name,
        scan_chains,
        max_chain_length,
        scan_in_base,
        scan_out_base,
        sharing.scan_enable or scan_enable,
        nonscan_cells,
        wrapper_chains,
        holds,
        sharing,
    )
    heads = sharing.heads(len(plan.chains))
    if not heads:
        for chain in plan.chains:
            _add_port(stitched_module, chain.scan_in, "input", chain.scan_in_net)
    if not sharing.scan_enable:
        _add_port(stitched_module, plan.scan_enable, "input", scan_enable_bit)

    cells = stitched_module["cells"]
    by_instance = {ff.instance: ff for ff in eligible}
    # Running counter for enable-hold-mux nets (see _add_enable_hold_mux) --
    # NOT re-scanned per FF (_next_net_id is O(module size); this loop can
    # touch thousands of FFs on real designs).
    mux_next_id = free_id
    test_clocks = _TestModeClocks(stitched_module, cell_map, test_mode_port)
    shared: dict[str, Any] = {}
    if sharing.scan_enable:
        shared["scan_enable"], mux_next_id = _gate_scan_enable(
            stitched_module,
            cell_map,
            test_clocks,
            sharing.scan_enable,
            scan_enable_bit,
            mux_next_id,
        )
    if heads:
        shared["scan_inputs"] = list(plan.scan_inputs)
    if channel_ins := sharing.channel_inputs(len(plan.chains)):
        shared["channel_inputs"] = list(channel_ins)
    turns: dict[str, _ClockTurn] = {}
    for record in plan.cells:
        ff = by_instance[record.instance]
        attrs = dict(ff.cell.get("attributes", {}))
        attrs.update(
            {
                "faultflow_original_type": record.original_type,
                "faultflow_scan": "1",
                "faultflow_scan_chain": str(record.chain_index),
                "faultflow_scan_index": str(record.chain_position),
            }
        )
        port_directions = {
            "CLK": "input",
            "D": "input",
            "SDI": "input",
            "SE": "input",
            "Q": "output",
        }
        data_net: int | str = _wire_bit(record.data_net)
        if ff.enable_net != -1:
            # Generic scan cell has no enable pin -- synthesize the hold-mux
            # ahead of D instead of dropping the enable behavior entirely.
            data_net, mux_next_id = _add_enable_hold_mux(
                cells,
                record.instance,
                data_net,
                record.q_net,
                ff.enable_net,
                ff.enable_level,
                mux_next_id,
                ff.library,
            )
        elif ff.enable_const is not None:
            # Enable tied to a compile-time constant -- no mux needed: always
            # active behaves like a plain FF (D straight through); always
            # inactive holds forever (D wired to the FF's own Q).
            active = (
                ff.enable_const if ff.enable_level == "HIGH" else not ff.enable_const
            )
            data_net = data_net if active else record.q_net
        # A flop stays on its pin's clock: a buffer's, a gate's -- turned by test
        # mode if it captures on the falling edge.
        turn, mux_next_id = test_clocks.clock(
            ff,
            record.pin_clock_net if record.pin_clock_net >= 0 else record.clock_net,
            mux_next_id,
        )
        turns[record.instance] = turn
        connections = {
            "CLK": [turn.clock_net],
            "D": [data_net],
            "SDI": [record.scan_in_net],
            "SE": [record.scan_enable_net],
            "Q": [record.q_net],
        }
        # Preserve a single async control by emitting the matching scan-cell
        # variant and wiring its RESET_B / SET_B to the original control net.
        if ff.async_kind == "reset":
            cell_type = YOSYS_SCAN_RESET_CELL_TYPE
            port_directions["RESET_B"] = "input"
            connections["RESET_B"] = [ff.async_net]
        elif ff.async_kind == "set":
            cell_type = YOSYS_SCAN_SET_CELL_TYPE
            port_directions["SET_B"] = "input"
            connections["SET_B"] = [ff.async_net]
        else:
            cell_type = YOSYS_SCAN_CELL_TYPE
        parameters = dict(ff.cell.get("parameters", {}))
        if ff.library:
            parameters[LIBRARY_PARAMETER] = ff.library
        cells[record.instance] = {
            "hide_name": ff.cell.get("hide_name", 0),
            "type": cell_type,
            "parameters": parameters,
            "attributes": attrs,
            "port_directions": port_directions,
            "connections": connections,
        }

    if sharing.tails(len(plan.chains)):
        shared["scan_outputs"] = {}
        for chain in plan.chains:
            shared["scan_outputs"][chain.scan_out], mux_next_id = _splice_tail_mux(
                stitched_module,
                cell_map,
                chain.scan_out,
                chain.index,
                chain.scan_out_net,
                scan_enable_bit,
                mux_next_id,
            )
    else:
        for chain in plan.chains:
            _add_port(stitched_module, chain.scan_out, "output", chain.scan_out_net)
    for index, pin in enumerate(sharing.channel_outputs(len(plan.chains))):
        # What a compactor's wrapper shows on the pin while the chains shift.
        name = MUX_INPUT.format(index=index)
        driven, mux_next_id = mux_next_id, mux_next_id + 1
        _add_port(stitched_module, name, "input", driven)
        mux, mux_next_id = _splice_tail_mux(
            stitched_module,
            cell_map,
            pin,
            index,
            driven,
            scan_enable_bit,
            mux_next_id,
        )
        shared.setdefault("channel_outputs", []).append(
            {"pin": pin, "mux": mux, "input": name}
        )
    gate_pins = _open_clock_gates(stitched_module, cell_map, plan, scan_enable_bit)
    try:
        link_wsp(
            stitched_module,
            [
                {
                    "index": chain.index,
                    "kind": chain.kind,
                    "cells": [cell.instance for cell in chain.cells],
                }
                for chain in plan.chains
            ],
            plan.scan_enable,
            # The cells it adds are the design's library's (faultflow.pdk.roles).
            library_roles(cell_map) if wsp_of(stitched_module) is not None else None,
        )
    except WrapError as exc:
        raise ScanError(str(exc)) from exc

    output_json.parent.mkdir(parents=True, exist_ok=True)
    output_json.write_text(
        json.dumps(stitched, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    scanned = {c.instance for c in plan.cells}
    return ScanStitchResult(
        top=plan.top,
        output_json=output_json,
        chain_count=plan.chain_count,
        cell_count=plan.cell_count,
        clock_nets=plan.clock_nets,
        scan_inputs=plan.scan_inputs,
        scan_outputs=plan.scan_outputs,
        scan_enable=plan.scan_enable,
        chains=plan.chains,
        cells=plan.cells,
        ineligible_ffs=plan.ineligible_ffs,
        clock_gates=gate_pins,
        clock_ports=[
            next(ff.clock_port for ff in eligible if ff.clock_net == net)
            for net in plan.clock_nets
        ],
        clock_paths=_clock_paths(
            [
                dataclasses.replace(
                    ff,
                    clock_path_nets=ff.clock_path_nets + turns[ff.instance].nets,
                    clock_holds=ff.clock_holds + turns[ff.instance].holds,
                    clock_cell_outputs=ff.clock_cell_outputs
                    + turns[ff.instance].cell_outputs,
                    clock_cells=ff.clock_cells + turns[ff.instance].cells,
                )
                for ff in eligible
                if ff.instance in scanned
            ]
        ),
        test_mode_port=(
            test_mode_port if test_clocks.used and test_clocks.is_port else None
        ),
        shared=shared,
    )


def _role(
    module: dict[str, Any],
    cell_map: dict[str, Any],
    name: str,
    role: str,
    tag: str,
    inputs: dict[str, int | str],
    out: int,
) -> None:
    """Add the library's ``role`` cell ``name`` for pin sharing."""
    from faultflow.pdk.roles import PdkError, library_roles, role_cell

    try:
        module["cells"][name] = role_cell(
            library_roles(cell_map), role, {SHARED_ATTR: tag}, inputs, {"out": out}
        )
    except PdkError as exc:
        raise ScanError(f"pin sharing needs the library's {role}: {exc}") from exc


def _gate_scan_enable(
    module: dict[str, Any],
    cell_map: dict[str, Any],
    test_clocks: _TestModeClocks,
    pin: str,
    core_net: int,
    next_id: int,
) -> tuple[dict[str, Any], int]:
    """The shared scan enable: the core's (``core_net``) is the pin AND the test
    mode. What the manifest records, and the next free net id."""
    pin_net = pin_bit(module, pin, "input")
    test_mode, next_id = test_clocks._test_mode(next_id)
    _role(
        module,
        cell_map,
        SE_GATE,
        "and2",
        "scan_enable",
        {"a": test_mode, "b": pin_net},
        core_net,
    )
    record = {
        "pin": pin,
        "gate": SE_GATE,
        "test_mode": test_clocks.port,
        "test_mode_is_input": test_clocks.is_port,
    }
    return record, next_id


def _splice_tail_mux(
    module: dict[str, Any],
    cell_map: dict[str, Any],
    pin: str,
    number: int,
    unload_net: int,
    core_enable: int,
    next_id: int,
) -> tuple[str, int]:
    """Unload through the output pin ``pin``: mux ``number`` passes ``unload_net``
    (a chain's last Q, or what a compactor drives) while the scan enable is on, the
    pin's logic otherwise -- on the core side of its boundary-scan mode mux where
    there is one. The mux's name and the next free net id."""
    found = pin_location(module, pin)
    assert found is not None  # check_sharing resolved it
    port, index = found
    name = TAIL_MUX.format(index=number)
    muxed = next_id
    next_id += 1
    before = module.get("netnames", {}).get(f"{port}_pre_bsr")
    if before is not None:  # a boundary register: mux what its mode mux reads
        core = before["bits"][index]
        readers = mode_mux_readers(module, core)
        if not readers:
            raise ScanError(f"{pin}: no boundary-scan mode mux reads its core side")
        _role(
            module,
            cell_map,
            name,
            "mux2",
            "scan_out",
            {"a0": core, "a1": unload_net, "s": core_enable},
            muxed,
        )
        for cell, cell_pin, position in readers:
            module["cells"][cell]["connections"][cell_pin][position] = muxed
        return name, next_id
    core = module["ports"][port]["bits"][index]
    _role(
        module,
        cell_map,
        name,
        "mux2",
        "scan_out",
        {"a0": core, "a1": unload_net, "s": core_enable},
        muxed,
    )
    module["ports"][port]["bits"][index] = muxed
    if port in module.get("netnames", {}):
        module["netnames"][port]["bits"] = list(module["ports"][port]["bits"])
    return name, next_id


def _open_clock_gates(
    module: dict[str, Any],
    cell_map: dict[str, Any],
    plan: ScanPlan,
    scan_enable_bit: int,
) -> dict[str, dict[str, str]]:
    """Open every clock gate a scan flop is gated by while the chains shift: one
    whose test enable the netlist ties off (or leaves unconnected) gets the scan
    enable on it; one without a test enable becomes its library's gate with one
    (role icg / icg_negedge), the scan enable on that. A test enable the netlist
    drives is left to scan-check, which proves it open in shift. Each gate's
    pins, by instance."""
    used = sorted({name for cell in plan.cells for name in cell.clock_gates})
    if not used:
        return {}
    by_name = {g.instance: g for g in clock_gates(module, cell_map).values()}
    test_gates = _TestClockGates(cell_map)
    # The gate each gate's clock comes from, directly or through buffers.
    upstream = {
        gate: cell.clock_gates[index + 1]
        for cell in plan.cells
        for index, gate in enumerate(cell.clock_gates[:-1])
    }
    cells = module["cells"]
    found: dict[str, dict[str, str]] = {}
    for name in used:
        gate = by_name[name]
        cell = cells[name]
        conns = cell.setdefault("connections", {})
        directions = cell.setdefault("port_directions", {})
        pins = {
            "clock_pin": gate.clock_pin,
            "enable_pin": gate.enable_pin,
            "test_pin": gate.test_pin,
            "output_pin": gate.output_pin,
            "edge": gate.edge,
            "clocked_by": upstream.get(name, ""),
        }
        if not gate.test_pin:
            role = test_gates.role(gate)
            if role is None:  # _collect_ffs left its flops out of scan
                raise ScanError(f"{name}: no clock gate with a test enable")
            cell["attributes"] = {
                **(cell.get("attributes") or {}),
                "faultflow_original_type": gate.cell_type,
            }
            cell["type"] = role.cell
            cell["connections"] = {
                role.pins["clk"]: conns[gate.clock_pin],
                role.pins["en"]: conns[gate.enable_pin],
                role.pins["te"]: [scan_enable_bit],
                role.pins["gclk"]: conns[gate.output_pin],
            }
            cell["port_directions"] = {
                **{role.pins[p]: "input" for p in ("clk", "en", "te")},
                role.pins["gclk"]: "output",
            }
            pins.update(
                clock_pin=role.pins["clk"],
                enable_pin=role.pins["en"],
                test_pin=role.pins["te"],
                output_pin=role.pins["gclk"],
            )
        elif not conns.get(gate.test_pin) or conns[gate.test_pin][0] in (
            "0",
            "x",
            "z",
        ):
            conns[gate.test_pin] = [scan_enable_bit]
            directions[gate.test_pin] = "input"
        found[name] = pins
    return found
