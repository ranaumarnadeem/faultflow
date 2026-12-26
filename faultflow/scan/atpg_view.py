from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, Sequence

from faultflow.coverage.site_key import (
    SiteProvenance,
    canonical_site_key,
    stem_site_key,
)
from faultflow.scan.capture_sets import (
    CAPTURE_SELECT_PREFIX,
    CAPTURE_SETS_ATTR,
    select_ports,
)
from faultflow.scan.errors import ScanError
from faultflow.scan.manifest import (
    clock_cell_outputs,
    clock_path_cells,
    clock_path_nets,
    manifest_clock_net_ids,
    manifest_clock_off_states,
    manifest_clock_ports,
)
from faultflow.scan.sharing import pin_location
from faultflow.scan.stitch import (
    CONST_NETS,
    SCAN_CELL_TYPES,
    YOSYS_CAPTURE_AND_CELL,
    YOSYS_CAPTURE_INV_CELL,
    YOSYS_CAPTURE_OR_CELL,
    _load_json,
    _top_module,
)

if TYPE_CHECKING:
    from faultflow.scan.nonscan import NonscanSetup

PPI_PREFIX = "__ppi_"
PPO_PREFIX = "__ppo_"
OBSERVE_BUF_CELL = "$faultflow_observe_buf"
D_BRANCH_BUF_CELL = "$faultflow_d_branch_buf"
# A constant-0 cell with no inputs: each opaque blackbox output gets its own,
# rather than a buffer on the design's shared constant-0 net -- that net is a
# fault site of the real netlist, and a tie hanging off it would give its
# stuck-at-1 a path through the blackbox the real netlist doesn't have.
TIE0_CELL = "$faultflow_tie0"
TIE1_CELL = "$faultflow_tie1"
# Bare (unescaped) spelling of stitch.py's YOSYS_CAPTURE_*_CELL constants --
# derived, not re-typed, so the two producers of these cell types can't drift.
CAPTURE_AND_CELL = YOSYS_CAPTURE_AND_CELL.lstrip("\\")
CAPTURE_OR_CELL = YOSYS_CAPTURE_OR_CELL.lstrip("\\")
CAPTURE_INV_CELL = YOSYS_CAPTURE_INV_CELL.lstrip("\\")
DATA_PIN = "D"
# Generic scan-cell types carry their async control on these pins (active-low):
#   reset variant ($scanff_r): RESET_B, captured value 0 when active.
#   set   variant ($scanff_s): SET_B,   captured value 1 when active.
SCAN_RESET_TYPES = frozenset({"$scanff_r_faultflow", "\\$scanff_r_faultflow"})
SCAN_SET_TYPES = frozenset({"$scanff_s_faultflow", "\\$scanff_s_faultflow"})
ATPG_VIEW_SCHEMA_VER = "scan-atpg-view-undriven-outputs-4"
# In an opaque view (_model_blackboxes_opaque) a tie cell named with the first
# prefix drives each blackbox output, and a dangling reader named with the
# second reads each net a blackbox input read. The view's blackbox-transparent
# twin (make_blackbox_transparent) feeds each tie from an input port named with
# the third prefix and observes each reader through an output port named with
# the fourth. The C++ held_real_pis skips the third prefix too.
BLACKBOX_TIE_PREFIX = "$bbtie0_"
BLACKBOX_SINK_PREFIX = "$bbsink_"
BLACKBOX_FREE_PORT_PREFIX = "__bbfree_"
BLACKBOX_OBSERVE_PORT_PREFIX = "__bbobs_"
# Each tie cell's attribute naming the blackbox instance it stands in for.
BLACKBOX_INSTANCE_ATTR = "faultflow_blackbox"
# Non-scan cells (_model_nonscan): a tie named with the first prefix and its value
# drives a forced non-scan flop's output, one named with the second an X source's; a
# dangling reader named with the third reads each of its input pins; and a tie named
# with the fourth drives each held input, whose port the view drops. Each flop's cells
# name it in the attribute; an X source's tie is also marked with the last.
NONSCAN_TIE_PREFIX = "$nstie"
NONSCAN_X_PREFIX = "$nsx_"
NONSCAN_SINK_PREFIX = "$nssink_"
HOLD_TIE_PREFIX = "$nshold_"
# An output bit nothing drives, tied off in the view, and the dangling reader that
# keeps its net there (_tie_undriven_outputs).
UNDRIVEN_TIE_PREFIX = "$undriven_tie_"
UNDRIVEN_SINK_PREFIX = "$undriven_sink_"
# A clock gate's test enable, tied off in the view (_mark_clock_gates).
GATE_TEST_TIE_PREFIX = "$icgtest_tie_"
NONSCAN_INSTANCE_ATTR = "faultflow_nonscan"
NONSCAN_X_ATTR = "faultflow_nonscan_x"
# The view's hold twin (make_nonscan_free) feeds each of those ties from an input
# port named with the first prefix and observes each reader through an output port
# named with the second. The C++ held_real_pis skips the first prefix too.
NONSCAN_FREE_PORT_PREFIX = "__nsfree_"
NONSCAN_OBSERVE_PORT_PREFIX = "__nsobs_"
# Top-module attribute of a scan ATPG view: space-separated net ids of output
# bits nothing may observe (x_mask.py). Mirrors kUnobservedNetsAttr in
# src/core/ir/normalized_graph/normalized_graph.hpp, which drops them from
# every simulator's and SAT miter's observable set.
UNOBSERVED_NETS_ATTR = "faultflow_unobserved_nets"
# A clock gate's cell attribute in the view (_mark_clock_gates): it evaluates to its
# enable. Mirrors kIcgEnableAttr in src/core/ir/normalized_graph/normalized_graph.hpp.
ICG_ENABLE_ATTR = "faultflow_icg_enable"
# A tie cell's attribute in the view of a campaign on the X engine ([simulation]
# engine = x, x_mask.mark_unknown_ties): its output, a blackbox output's or a frozen
# non-scan flop's, is unknown, and the X engine reads it so (GateType CONSTX) in
# place of the cone masking (UNOBSERVED_NETS_ATTR). Mirrors kUnknownTieAttr in
# src/core/ir/normalized_graph/normalized_graph.hpp; a two-valued load refuses it.
UNKNOWN_ATTR = "faultflow_unknown"


def _ppi_name(instance: str) -> str:
    return f"{PPI_PREFIX}{instance}"


def _ppo_name(instance: str) -> str:
    return f"{PPO_PREFIX}{instance}"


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


def _check_pseudo_names_free(module: dict[str, Any], instances: list[str]) -> None:
    existing = _name_set(module)
    names = [_ppi_name(instance) for instance in instances] + [
        _ppo_name(instance) for instance in instances
    ]
    for name in names:
        if name in existing:
            raise ScanError(f"scan ATPG pseudo-port name already exists: {name}")
    if len(set(names)) != len(names):
        raise ScanError("generated scan ATPG pseudo-port names are not unique")


def _add_port(module: dict[str, Any], name: str, direction: str, bit: int) -> None:
    module.setdefault("ports", {})[name] = {"direction": direction, "bits": [bit]}
    module.setdefault("netnames", {})[name] = {
        "hide_name": 0,
        "bits": [bit],
        "attributes": {},
    }


def _nets_used_by_cells(module: dict[str, Any]) -> set[int]:
    used: set[int] = set()
    cells = module.get("cells", {})
    if not isinstance(cells, dict):
        return used
    for cell in cells.values():
        if not isinstance(cell, dict):
            continue
        conns = cell.get("connections", {})
        if not isinstance(conns, dict):
            continue
        for bits in conns.values():
            used.update(_all_int_bits(bits))
    return used


def _scan_cell_records(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    cells = manifest.get("cells", [])
    if not isinstance(cells, list):
        raise ScanError("manifest cells must be a list")
    records = [cell for cell in cells if isinstance(cell, dict)]
    return sorted(records, key=lambda row: str(row.get("instance", "")))


def _manifest_scan_port_names(manifest: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    scan_enable = manifest.get("scan_enable")
    if isinstance(scan_enable, str) and scan_enable:
        names.add(scan_enable)
    for key in ("scan_inputs", "scan_outputs"):
        value = manifest.get(key, [])
        if isinstance(value, list):
            names.update(str(name) for name in value)
    return names


def _drop_dangling_scan_ports(module: dict[str, Any], manifest: dict[str, Any]) -> None:
    used = _nets_used_by_cells(module)
    scan_names = _manifest_scan_port_names(manifest)
    scan_names.update(manifest_clock_ports(manifest, module=module))
    ports = module.get("ports", {})
    netnames = module.get("netnames", {})
    if not isinstance(ports, dict) or not isinstance(netnames, dict):
        return
    for name in list(scan_names):
        port = ports.get(name)
        if not isinstance(port, dict):
            continue
        bits = _all_int_bits(port.get("bits"))
        if len(bits) != 1:
            continue
        if bits[0] not in used:
            ports.pop(name, None)
            netnames.pop(name, None)


def _current_data_net(cell: dict[str, Any], fallback: int) -> int:
    """The FF's D-pin net as it is *currently* wired.

    FFs are processed in instance-sort order, and each rewires its own Q net to a
    PPI bit everywhere in the module. When FF A's Q directly drives FF B's D (a
    shift-register / pipeline stage) and A is processed before B, A's rewrite has
    already replaced B's D pin with A's PPI net by the time B is processed. The
    manifest's `data_net` is the *pre-rewire* value and is now stale, so the
    observe buffer must be built from the cell's live D connection instead.
    Falls back to the manifest value if the D pin is not a single integer net
    (e.g. tied to a constant).
    """
    conns = cell.get("connections", {})
    if not isinstance(conns, dict):
        return fallback
    bits = _all_int_bits(conns.get(DATA_PIN, []))
    return bits[0] if len(bits) == 1 else fallback


def _bit_to_single_net_name(module: dict[str, Any]) -> dict[int, str]:
    """Map each single-bit net's bit id -> its net name (first name wins).

    Built once per module so resolving a net name from a bit id is an O(1) dict
    lookup instead of an O(netnames) linear scan. Called per scan FF, the old
    linear scan made view construction O(FFs * netnames) -- ~45 min on a
    12k-FF / 148k-net design; this makes it O(netnames + FFs).
    """
    result: dict[int, str] = {}
    netnames = module.get("netnames", {})
    if not isinstance(netnames, dict):
        return result
    for name, net in netnames.items():
        if not isinstance(net, dict):
            continue
        bits = _all_int_bits(net.get("bits"))
        if len(bits) == 1 and bits[0] not in result:
            result[bits[0]] = str(name)
    return result


class _BitIndex:
    """Incremental ``bit -> location`` index over a module's cells/ports/nets.

    Resolving "where does net bit B appear" and rewiring a net used to be a full
    scan of every cell (plus ports and nets) -- run once per scan FF, i.e.
    O(FFs * netlist_size), which spins for tens of minutes on a 12k-FF design.
    This index answers a consumer count in O(1) and rewires a net in
    O(occurrences of that net), and is kept in sync as the view builder rewires
    nets and inserts mux/buf cells. Behaviour matches the old per-scan rewrite
    for every location that actually holds the rewired bit.
    """

    def __init__(self, module: dict[str, Any]) -> None:
        cells = module.get("cells", {})
        ports = module.get("ports", {})
        netnames = module.get("netnames", {})
        self._cells: dict[str, Any] = cells if isinstance(cells, dict) else {}
        self._ports: dict[str, Any] = ports if isinstance(ports, dict) else {}
        self._netnames: dict[str, Any] = netnames if isinstance(netnames, dict) else {}
        self._cell_locs: dict[int, set[tuple[str, str]]] = {}
        self._port_locs: dict[int, set[str]] = {}
        self._net_locs: dict[int, set[str]] = {}
        for instance, cell in self._cells.items():
            self.add_cell(str(instance), cell)
        for name, port in self._ports.items():
            if isinstance(port, dict):
                for bit in _all_int_bits(port.get("bits")):
                    self._port_locs.setdefault(bit, set()).add(str(name))
        for name, net in self._netnames.items():
            if isinstance(net, dict):
                for bit in _all_int_bits(net.get("bits")):
                    self._net_locs.setdefault(bit, set()).add(str(name))

    def add_cell(self, instance: str, cell: dict[str, Any]) -> None:
        """Index a cell's connections (call for every cell inserted mid-build)."""
        if not isinstance(cell, dict):
            return
        conns = cell.get("connections", {})
        if not isinstance(conns, dict):
            return
        for pin, bits in conns.items():
            for bit in _all_int_bits(bits):
                self._cell_locs.setdefault(bit, set()).add((instance, str(pin)))

    def remove_cell(self, instance: str, cell: dict[str, Any]) -> None:
        """Drop a cell's connections from the index (call when it is removed).

        A scan FF cell is popped from the reduced view after its Q net is rewired;
        without this, its stale (instance, pin) sites would inflate later consumer
        counts (the old full-cell scan simply never saw the removed cell).
        """
        if not isinstance(cell, dict):
            return
        conns = cell.get("connections", {})
        if not isinstance(conns, dict):
            return
        for pin, bits in conns.items():
            for bit in _all_int_bits(bits):
                locs = self._cell_locs.get(bit)
                if locs is not None:
                    locs.discard((instance, str(pin)))

    def consumer_count(self, bit: int) -> int:
        """Number of distinct (cell, pin) sites that read/write ``bit``."""
        return len(self._cell_locs.get(bit, ()))

    def rewire(self, old_bit: int, new_bit: int, excluded_ports: set[str]) -> None:
        """Replace ``old_bit`` with ``new_bit`` everywhere it is wired."""
        if old_bit == new_bit:
            return
        for instance, pin in self._cell_locs.pop(old_bit, set()):
            cell = self._cells.get(instance)
            if not isinstance(cell, dict):
                continue
            conns = cell.get("connections", {})
            if not isinstance(conns, dict) or pin not in conns:
                continue
            raw_bits = _all_int_bits(conns[pin])
            conns[pin] = [new_bit if bit == old_bit else bit for bit in raw_bits]
            self._cell_locs.setdefault(new_bit, set()).add((instance, pin))
        moved_ports: set[str] = set()
        for name in self._port_locs.pop(old_bit, set()):
            if name in excluded_ports:
                self._port_locs.setdefault(old_bit, set()).add(name)
                continue
            port = self._ports.get(name)
            if isinstance(port, dict) and isinstance(port.get("bits"), list):
                port["bits"] = [
                    new_bit if bit == old_bit else bit for bit in port["bits"]
                ]
                moved_ports.add(name)
        if moved_ports:
            self._port_locs.setdefault(new_bit, set()).update(moved_ports)
        moved_nets: set[str] = set()
        for name in self._net_locs.pop(old_bit, set()):
            if name in excluded_ports:
                self._net_locs.setdefault(old_bit, set()).add(name)
                continue
            net = self._netnames.get(name)
            if isinstance(net, dict) and isinstance(net.get("bits"), list):
                net["bits"] = [
                    new_bit if bit == old_bit else bit for bit in net["bits"]
                ]
                moved_nets.add(name)
        if moved_nets:
            self._net_locs.setdefault(new_bit, set()).update(moved_nets)


def _add_internal_buf_cell(
    cells: dict[str, Any],
    instance: str,
    cell_type: str,
    in_bit: int | str,
    out_bit: int,
    index: "_BitIndex | None" = None,
) -> None:
    cells[instance] = {
        "hide_name": 0,
        "type": cell_type,
        "parameters": {},
        "attributes": {"faultflow_internal": "1"},
        "port_directions": {"A": "input", "Y": "output"},
        "connections": {"A": [in_bit], "Y": [out_bit]},
    }
    if index is not None:
        index.add_cell(instance, cells[instance])


def _add_internal_gate2_cell(
    cells: dict[str, Any],
    instance: str,
    cell_type: str,
    a_bit: int,
    b_bit: int,
    out_bit: int,
    index: "_BitIndex | None" = None,
) -> None:
    cells[instance] = {
        "hide_name": 0,
        "type": cell_type,
        "parameters": {},
        "attributes": {"faultflow_internal": "1"},
        "port_directions": {"A": "input", "B": "input", "Y": "output"},
        "connections": {"A": [a_bit], "B": [b_bit], "Y": [out_bit]},
    }
    if index is not None:
        index.add_cell(instance, cells[instance])


def _async_capture_control(cell: dict[str, Any]) -> tuple[str, str, int] | None:
    """The scan FF's async control as (kind, pin, control_net), or None.

    kind is "reset" (RESET_B, active-low, captured value 0) or "set"
    (SET_B, active-low, captured value 1).  The control net is read from the
    live cell connection so a prior FF's Q->PPI rewrite does not affect it.
    """
    cell_type = cell.get("type")
    conns = cell.get("connections", {})
    if not isinstance(conns, dict):
        return None
    if cell_type in SCAN_RESET_TYPES:
        bits = _all_int_bits(conns.get("RESET_B"))
        return ("reset", "RESET_B", bits[0]) if bits else None
    if cell_type in SCAN_SET_TYPES:
        bits = _all_int_bits(conns.get("SET_B"))
        return ("set", "SET_B", bits[0]) if bits else None
    return None


def _add_ctrl_branch(
    cells: dict[str, Any],
    *,
    instance: str,
    control: tuple[str, str, int],
    generic_net: int,
    next_id: int,
    index: "_BitIndex | None" = None,
) -> tuple[int, str, int]:
    """Fan the FF's async control through a dedicated branch buffer.

    Returns (control_branch_net, control_boundary_site_key, next_id).  Both the
    output mux (FF Q) and the capture mux (FF D) read this one branch net, so a
    fault on it models the generic netlist's control-pin branch fault (consumer
    = the scan FF, pin RESET_B/SET_B; the FF cell is removed from the reduced
    view).  Mirrors the D-observe boundary's dedicated-net mechanism.

    The site key names the control net as the generic netlist does
    (`generic_net`): a scan flop driving the control -- a reset synchronizer
    -- may already have rewired the live pin to its pseudo-input.
    """
    _kind, pin, control_net = control
    control_branch_net = next_id
    next_id += 1
    _add_internal_buf_cell(
        cells,
        f"$ffctrlbranch_{instance}",
        D_BRANCH_BUF_CELL,
        control_net,
        control_branch_net,
        index,
    )
    control_site_key = canonical_site_key(
        SiteProvenance(
            yosys_net_id=generic_net,
            kind="branch",
            consumer_instance=instance,
            input_pin=pin,
        )
    )
    return control_branch_net, control_site_key, next_id


def _ctrl_mux(
    cells: dict[str, Any],
    *,
    instance: str,
    suffix: str,
    data_in: int,
    kind: str,
    control_branch_net: int,
    next_id: int,
    index: "_BitIndex | None" = None,
) -> tuple[int, int]:
    """Model ``control_active ? control_value : data_in`` (active-low control).

    Returns (mux_out_net, next_id).  Used on both the FF output path
    (data_in = PPI) and the FF capture path (data_in = D observe), so the
    async control sits in the combinational cone of a scan-observable point and
    a control-line fault is detectable by implication.  ``suffix`` keeps the
    inserted cell names unique between the two paths.
    """
    if kind == "reset":
        # out = data_in AND RESET_B  (RESET_B=0 forces 0, else passes data_in).
        mux_out = next_id
        next_id += 1
        _add_internal_gate2_cell(
            cells,
            f"$ff{suffix}rstmux_{instance}",
            CAPTURE_AND_CELL,
            data_in,
            control_branch_net,
            mux_out,
            index,
        )
        return mux_out, next_id
    # out = data_in OR NOT(SET_B)  (SET_B=0 forces 1, else passes data_in).
    inv_out = next_id
    next_id += 1
    _add_internal_buf_cell(
        cells,
        f"$ff{suffix}setinv_{instance}",
        CAPTURE_INV_CELL,
        control_branch_net,
        inv_out,
        index,
    )
    mux_out = next_id
    next_id += 1
    _add_internal_gate2_cell(
        cells,
        f"$ff{suffix}setmux_{instance}",
        CAPTURE_OR_CELL,
        data_in,
        inv_out,
        mux_out,
        index,
    )
    return mux_out, next_id


def _gate_hold_mux(
    cells: dict[str, Any],
    *,
    instance: str,
    data_in: int,
    hold: int,
    enable: int,
    next_id: int,
    index: "_BitIndex | None" = None,
    tag: str = "ffgate",
) -> tuple[int, int]:
    """Model ``enable ? data_in : hold`` -- a gated flop's capture, ``enable`` its
    clock gate's (the gate's output net, its enable in the view); or, `tag`
    "ffcs", a flop's capture in its capture set (faultflow.scan.capture_sets),
    ``enable`` the set selected. Returns (mux_out_net, next_id)."""
    not_enable, d_on, q_on, out = next_id, next_id + 1, next_id + 2, next_id + 3
    _add_internal_buf_cell(
        cells, f"${tag}inv_{instance}", CAPTURE_INV_CELL, enable, not_enable, index
    )
    _add_internal_gate2_cell(
        cells, f"${tag}d_{instance}", CAPTURE_AND_CELL, data_in, enable, d_on, index
    )
    _add_internal_gate2_cell(
        cells, f"${tag}q_{instance}", CAPTURE_AND_CELL, hold, not_enable, q_on, index
    )
    _add_internal_gate2_cell(
        cells, f"${tag}or_{instance}", CAPTURE_OR_CELL, d_on, q_on, out, index
    )
    return out, next_id + 4


def _capture_selects(
    module: dict[str, Any], count: int, next_id: int, index: "_BitIndex"
) -> tuple[list[int], int]:
    """The view's capture-set select inputs (faultflow.scan.capture_sets) and, per
    set, the net that is 1 while it is the one selected: set k < count-1 when
    __cs_sel_k is 1 and every earlier one 0, the last when all are 0. Returns
    (selected net per set, next_id)."""
    cells = module.setdefault("cells", {})
    taken = [p for p in module.get("ports", {}) if p.startswith(CAPTURE_SELECT_PREFIX)]
    if taken:
        raise ScanError(f"the design's port {taken[0]} is a name the view takes")
    selected: list[int] = []
    none_before: int | None = None  # 1 while every select input so far is 0
    for k, port in enumerate(select_ports(count)):
        bit = next_id
        next_id += 1
        _add_port(module, port, "input", bit)
        if none_before is None:
            selected.append(bit)
        else:
            _add_internal_gate2_cell(
                cells,
                f"$cs_sel_{k}",
                CAPTURE_AND_CELL,
                none_before,
                bit,
                next_id,
                index,
            )
            selected.append(next_id)
            next_id += 1
        _add_internal_buf_cell(
            cells, f"$cs_inv_{k}", CAPTURE_INV_CELL, bit, next_id, index
        )
        not_bit = next_id
        next_id += 1
        if none_before is None:
            none_before = not_bit
        else:
            _add_internal_gate2_cell(
                cells,
                f"$cs_none_{k}",
                CAPTURE_AND_CELL,
                none_before,
                not_bit,
                next_id,
                index,
            )
            none_before = next_id
            next_id += 1
    assert none_before is not None
    selected.append(none_before)
    return selected, next_id


def _mark_clock_gates(module: dict[str, Any], manifest: dict[str, Any]) -> None:
    """Each clock gate scan flops are gated by evaluates, in the view, to its
    enable: ``root`` (enable or test enable), or ``chain`` -- clocked by another
    such gate, that gate's enable ANDed in (kIcgEnableAttr in the core)."""
    gates = manifest.get("clock_gates") or {}
    if not gates:
        return
    cells = module.get("cells", {})
    scan_enable = module.get("ports", {}).get(str(manifest.get("scan_enable"))) or {}
    scan_enable_bits = set(_all_int_bits(scan_enable.get("bits")))
    outputs: set[int] = set()
    for name, pins in gates.items():
        cell = cells.get(name)
        if isinstance(cell, dict):
            outputs.update(
                _all_int_bits(cell.get("connections", {}).get(pins["output_pin"]))
            )
    next_id = _next_net_id(module)
    for name, pins in gates.items():
        cell = cells.get(name)
        if not isinstance(cell, dict):
            continue
        conns = cell.setdefault("connections", {})
        clock = _all_int_bits(conns.get(pins["clock_pin"]))
        if "clocked_by" in pins:  # another gate's clock, through buffers or not
            chained = bool(pins["clocked_by"])
        else:
            chained = bool(clock) and clock[0] in outputs
        attrs = cell.setdefault("attributes", {})
        attrs[ICG_ENABLE_ATTR] = "chain" if chained else "root"
        if not chained:
            # A root gate's clock is no input of the view, as a flop's isn't: the
            # protocol pulses it (its pin's faults are clock faults).
            conns[pins["clock_pin"]] = ["0"]
        test = pins.get("test_pin")
        if test and set(_all_int_bits(conns.get(test))) & scan_enable_bits:
            # The scan enable is 0 in every capture (and no input of the view):
            # the gate is open on its enable alone. A tie of its own: the design's
            # constant-0 net is a fault site, and the real gate doesn't read it.
            cells[f"{GATE_TEST_TIE_PREFIX}{name}"] = _tie(0, next_id, {})
            conns[test] = [next_id]
            next_id += 1


def _read_clock_cells(module: dict[str, Any], manifest: dict[str, Any]) -> None:
    """Give each cell a clock path passes through with its other inputs fixed (a mux
    a hold steers, an AND a hold keeps open) a dangling reader of its output, as
    _model_nonscan does a non-scan flop's pins. The flops that read a clock path are
    gone from the view, so a fault only the path reads is UNSAT here though it
    changes the scan clock, or would once the hold lifts. The hold twin observes the
    reader (make_nonscan_free), and such a fault, testable there, isn't redundant."""
    cells = module.get("cells", {})
    next_id = _next_net_id(module)
    for net in sorted(clock_cell_outputs(manifest)):
        _add_internal_buf_cell(
            cells, f"{NONSCAN_SINK_PREFIX}clock_{net}", OBSERVE_BUF_CELL, net, next_id
        )
        next_id += 1


def _resolve_d_observe_boundary(
    cells: dict[str, Any],
    *,
    instance: str,
    d_net: int | str,
    generic_d_net: int,
    shared: bool,
    next_id: int,
    index: "_BitIndex | None" = None,
) -> tuple[int, str, int]:
    """Return (d_observe_net_id, d_boundary_site_key, next_id): the net the
    capture observes D at.

    `d_net` is the D pin as currently wired, `generic_d_net` as the generic
    netlist wires it: a flop processed earlier may have rewired D to its own
    pseudo-input, but the site key must name the generic net. `shared` says
    the generic D net has other sites than this D pin -- decided on the
    generic netlist, so the view is the same whatever order flops are
    processed in. A shared D gets a branch buffer that only this flop's
    capture reads. So does a constant D (a literal "0"/"1", `generic_d_net`
    the core's id for it): the capture needs a net of its own to be graded at,
    and the buffer reads the design's own constant net, so a fault on that
    net's stem still reaches the capture."""
    d_boundary_site_key = stem_site_key(generic_d_net)
    if not shared and not isinstance(d_net, str):
        return d_net, d_boundary_site_key, next_id

    d_branch_bit = next_id
    next_id += 1
    _add_internal_buf_cell(
        cells,
        f"$ffbranch_{instance}",
        D_BRANCH_BUF_CELL,
        d_net,
        d_branch_bit,
        index,
    )
    if shared:
        d_boundary_site_key = canonical_site_key(
            SiteProvenance(
                yosys_net_id=generic_d_net,
                kind="branch",
                consumer_instance=instance,
                input_pin=DATA_PIN,
            )
        )
    return d_branch_bit, d_boundary_site_key, next_id


def _constant_data(cell: dict[str, Any]) -> str | None:
    """The constant a flop's D is tied to ("0"/"1", as the parser reads it),
    or None for a net."""
    bits = (cell.get("connections") or {}).get(DATA_PIN)
    if isinstance(bits, list) and len(bits) == 1:
        bit = _parsed_net(bits[0])
        if bit in CONST_NETS:
            return str(bit)
    return None


def _constant_readers(module: dict[str, Any]) -> dict[str, int]:
    """How many cell input pins read each constant: the core gives a constant
    read by more than one pin a branch per pin, as it does a net."""
    readers = {bit: 0 for bit in CONST_NETS}
    for cell in (module.get("cells") or {}).values():
        if not isinstance(cell, dict):
            continue
        directions = cell.get("port_directions") or {}
        for pin, bits in (cell.get("connections") or {}).items():
            if directions.get(pin) == "output" or not isinstance(bits, list):
                continue
            for bit in {_parsed_net(b) for b in bits if isinstance(b, str)}:
                if bit in readers:
                    readers[str(bit)] += 1
    return readers


def _parsed_net(bit: object) -> object:
    """A connection bit as the netlist parser sees it: "x"/"z" tie to the same
    constant-0 net as "0"."""
    return "0" if bit in ("x", "z") else bit


def _model_blackboxes_opaque(module: dict[str, Any], instances: Sequence[str]) -> None:
    """Replace each blackbox instance with what a scan test can see of it:
    nothing. Its outputs are tied to constant 0 -- the value the scan protocol
    simulator already reads from an undriven blackbox output -- and its inputs
    are left unobserved, since no scan test can observe them. A scan test
    can't know a memory's output either, so the tie is only a placeholder a
    two-valued simulator needs: x_mask.py masks every observation point it
    can reach.

    The reduced view is what SAT and every reduced-view simulator run on, and
    it must see exactly what the full scan protocol does. Left as a boundary
    (outputs controllable, inputs observable test points), SAT sets outputs
    the protocol can't and credits observations the protocol can't make.

    Each net a blackbox input read keeps a dangling internal reader. It holds
    the net in the view even if nothing else reads it -- typically a constant
    tie-off -- since the real netlist keeps its fault sites, which need a site
    in the view to be graded; and it marks the blackbox's inputs for
    make_blackbox_transparent to observe.

    A blackbox with no connected pin -- a Yosys $scopeinfo cell a
    pre-synthesized netlist keeps -- has nothing to tie or observe, nor a net
    to fault: dropping it is exact, whatever its (empty) port_directions say.
    """
    cells = module.get("cells", {})
    input_bits: list[tuple[str, object]] = []
    for inst in instances:
        cell = cells.pop(inst, None)
        if not isinstance(cell, dict):
            raise ScanError(f"blackbox instance {inst!r} not found in the scan view")
        if not any((cell.get("connections") or {}).values()):
            continue
        dirs = cell.get("port_directions")
        if not isinstance(dirs, dict) or not dirs:
            raise ScanError(
                f"blackbox instance {inst!r} has no port_directions: its outputs "
                "can't be told from its inputs"
            )
        for pin, bits in cell.get("connections", {}).items():
            if pin not in dirs:
                raise ScanError(f"blackbox instance {inst!r}: no direction for {pin}")
            for i, bit in enumerate(bits):
                if dirs[pin] != "output":
                    input_bits.append((f"{inst}_{pin}_{i}", bit))
                elif isinstance(bit, int):
                    cells[f"{BLACKBOX_TIE_PREFIX}{inst}_{pin}_{i}"] = {
                        "hide_name": 0,
                        "type": TIE0_CELL,
                        "parameters": {},
                        "attributes": {
                            "faultflow_internal": "1",
                            BLACKBOX_INSTANCE_ATTR: inst,
                        },
                        "port_directions": {"Y": "output"},
                        "connections": {"Y": [bit]},
                    }
    next_id = _next_net_id(module)
    read: set[object] = set()
    for name, bit in input_bits:
        if _parsed_net(bit) in read:
            continue
        read.add(_parsed_net(bit))
        cells[f"{BLACKBOX_SINK_PREFIX}{name}"] = {
            "hide_name": 0,
            "type": OBSERVE_BUF_CELL,
            "parameters": {},
            "attributes": {"faultflow_internal": "1"},
            "port_directions": {"A": "input", "Y": "output"},
            "connections": {"A": [bit], "Y": [next_id]},
        }
        next_id += 1


def _tie(value: int, bit: int, attributes: dict[str, str]) -> dict[str, Any]:
    return {
        "hide_name": 0,
        "type": TIE1_CELL if value else TIE0_CELL,
        "parameters": {},
        "attributes": {"faultflow_internal": "1", **attributes},
        "port_directions": {"Y": "output"},
        "connections": {"Y": [bit]},
    }


def _model_nonscan(module: dict[str, Any], nonscan: NonscanSetup) -> None:
    """Replace each non-scan flop with what a scan test sees of it (scan/nonscan.py):
    a forced flop's output is tied to the value its held reset forces; an X source's
    to 0, a placeholder x_mask.py masks. Each of its input pins keeps a dangling
    reader of its own, which holds the net in the view as the flop's pin did and
    marks it for the hold twin to observe. Each held input's port is dropped and a
    tie drives its net, so ATPG can't assign it either."""
    cells = module.get("cells", {})
    next_id = _next_net_id(module)
    for flop in nonscan.flops:
        if cells.pop(flop.instance, None) is None:
            raise ScanError(
                f"non-scan flop {flop.instance!r} not found in the scan view"
            )
        attributes = {NONSCAN_INSTANCE_ATTR: flop.instance}
        if flop.value is None:
            name = f"{NONSCAN_X_PREFIX}{flop.instance}"
            cells[name] = _tie(0, flop.q, {**attributes, NONSCAN_X_ATTR: "1"})
        else:
            name = f"{NONSCAN_TIE_PREFIX}{flop.value}_{flop.instance}"
            cells[name] = _tie(flop.value, flop.q, attributes)
        for pin, bit in flop.inputs:
            cells[f"{NONSCAN_SINK_PREFIX}{flop.instance}_{pin}"] = {
                "hide_name": 0,
                "type": OBSERVE_BUF_CELL,
                "parameters": {},
                "attributes": {"faultflow_internal": "1", **attributes},
                "port_directions": {"A": "input", "Y": "output"},
                "connections": {"A": [bit], "Y": [next_id]},
            }
            next_id += 1
    ports = module.get("ports", {})
    for port, value in sorted(nonscan.holds.items()):
        entry = ports.pop(port, None)
        if not isinstance(entry, dict) or len(entry.get("bits", [])) != 1:
            raise ScanError(f"held input {port!r} is not a single-bit port of the view")
        cells[f"{HOLD_TIE_PREFIX}{port}"] = _tie(value, entry["bits"][0], {})


def _tie_shared_enable(module: dict[str, Any], manifest: dict[str, Any]) -> None:
    """With scan on functional pins (faultflow.scan.sharing) logic reads the scan
    enable -- the shared pin's own logic, and the muxes on shared scan-out pins --
    and it is 0 in every capture: the view ties it there as a held input, so ATPG
    can't assign it. A bus bit's port splits into one port per bit, named as
    patterns name them. What a compactor would drive the muxes of shared outputs
    through is tied at 0 too: no capture reads it."""
    shared = manifest.get("shared")
    if not shared:
        return
    for record in shared.get("channel_outputs", []):
        name = str(record["input"])
        port = module["ports"].pop(name, None)
        if port is not None:
            module.setdefault("cells", {})[f"{HOLD_TIE_PREFIX}{name}"] = _tie(
                0, port["bits"][0], {}
            )
            module.get("netnames", {}).pop(name, None)
    pin = str(manifest["scan_enable"])
    found = pin_location(module, pin)
    if found is None:
        return  # read by nothing in the view
    name, index = found
    ports = module["ports"]
    port = ports.pop(name)
    bits = port["bits"]
    cells = module.setdefault("cells", {})
    cells[f"{HOLD_TIE_PREFIX}{pin}"] = _tie(0, bits[index], {})
    if len(bits) == 1:
        module.get("netnames", {}).pop(name, None)
        return
    for position, bit in enumerate(bits):
        if position != index:
            ports[f"{name}[{position}]"] = {
                "direction": port["direction"],
                "bits": [bit],
            }


def _clock_read_as_data(module: dict[str, Any], manifest: dict[str, Any]) -> bool:
    """Whether an output port or a cell off the clock paths reads a net on one. The
    view's own cells don't count: they read a gate's output as its enable."""
    clocks = clock_path_nets(manifest) | set(manifest_clock_net_ids(manifest))
    for port in module.get("ports", {}).values():
        if port.get("direction") == "output" and clocks & set(port.get("bits", [])):
            return True
    on_path = clock_path_cells(manifest)
    for name, cell in module.get("cells", {}).items():
        if name in on_path or cell.get("attributes", {}).get("faultflow_internal"):
            continue
        for bits in cell.get("connections", {}).values():
            if clocks & set(_all_int_bits(bits)):
                return True
    return False


def _tie_clocks_read_as_data(module: dict[str, Any], manifest: dict[str, Any]) -> None:
    """A scan clock is at its off level ([clocks] off; 0 unless declared) whenever
    logic settles for a capture or an output is strobed: it pulses after the strobe.
    Left an input of the view, ATPG would find patterns with it at the other level
    that no scan test can apply, so when something reads one as data its port goes
    and a tie to its off level drives its net, as a held input's does. The hold
    twin frees that tie: a fault only the other level could test isn't redundant. A
    bus with a clock bit stays as the patterns name its bits: one port each."""
    if not _clock_read_as_data(module, manifest):
        return
    off = dict(
        zip(manifest_clock_net_ids(manifest), manifest_clock_off_states(manifest))
    )
    clocks = set(off)
    ports = module.get("ports", {})
    cells = module.get("cells", {})
    for name, port in list(ports.items()):
        bits = port.get("bits", [])
        if port.get("direction") != "input" or not clocks & set(bits):
            continue
        ports.pop(name)
        for index, bit in enumerate(bits):
            bit_name = name if len(bits) == 1 else f"{name}[{index}]"
            if bit in clocks:
                cells[f"{HOLD_TIE_PREFIX}{bit_name}"] = _tie(off[bit], bit, {})
            else:
                ports[bit_name] = {"direction": "input", "bits": [bit]}


def _tie_undriven_outputs(module: dict[str, Any]) -> None:
    """Give each output bit nothing drives ("x", "z") a tie cell of its own. The
    two-valued engine reads such a bit as the design's constant-0 net (_parsed_net),
    a fault site whose stuck-at-1 would then show at an output no tester can
    compare. A dangling reader keeps the bit's net in the view."""
    cells = module.setdefault("cells", {})
    next_id = _next_net_id(module)
    read: set[str] = set()
    for name, port in sorted(module.get("ports", {}).items()):
        if port.get("direction") != "output":
            continue
        bits = port.get("bits", [])
        for i, bit in enumerate(bits):
            if bit not in ("x", "z"):
                continue
            if bit not in read:
                read.add(bit)
                cells[f"{UNDRIVEN_SINK_PREFIX}{bit}"] = {
                    "hide_name": 0,
                    "type": OBSERVE_BUF_CELL,
                    "parameters": {},
                    "attributes": {"faultflow_internal": "1"},
                    "port_directions": {"A": "input", "Y": "output"},
                    "connections": {"A": [bit], "Y": [next_id]},
                }
                next_id += 1
            cells[f"{UNDRIVEN_TIE_PREFIX}{name}_{i}"] = _tie(0, next_id, {})
            bits[i] = next_id
            next_id += 1


def _branch_flop_outputs(
    module: dict[str, Any], pseudo_port_map: dict[str, dict[str, Any]]
) -> None:
    """Give a flop output's single reader a branch of its own when the flop
    output also drives a primary output.

    In the generic netlist that reader's pin is a branch: the flop's Q also
    feeds the next flop's scan-in. The view has no scan-in, so the reader
    would share one net with the output port, and a fault on its branch
    would be graded where the output sees it too. A buffer between the net
    and the output port keeps the two apart."""
    cells = module.get("cells", {})
    ports = module.get("ports", {})
    netnames = module.get("netnames", {})
    q_drives = {
        int(entry["q_drive_net_id"]): instance
        for instance, entry in pseudo_port_map.items()
    }
    # A flop output is driven by its PPI or its control mux; every other
    # site on it reads it.
    readers: dict[int, int] = {}
    for cell in cells.values():
        if not isinstance(cell, dict):
            continue
        directions = cell.get("port_directions") or {}
        for pin, bits in cell.get("connections", {}).items():
            if directions.get(pin) == "output":
                continue
            for bit in _all_int_bits(bits):
                if bit in q_drives:
                    readers[bit] = readers.get(bit, 0) + 1
    next_id = _next_net_id(module)
    for net, instance in sorted(q_drives.items(), key=lambda item: item[1]):
        if readers.get(net, 0) != 1:
            continue
        outputs = [
            name
            for name, port in ports.items()
            if isinstance(port, dict)
            and port.get("direction") == "output"
            and not str(name).startswith(PPO_PREFIX)
            and net in _all_int_bits(port.get("bits"))
        ]
        if not outputs:
            continue
        branch = next_id
        next_id += 1
        _add_internal_buf_cell(
            cells, f"$ffqpo_{instance}", D_BRANCH_BUF_CELL, net, branch
        )
        for name in outputs:
            for table in (ports, netnames):
                entry = table.get(name)
                if isinstance(entry, dict) and isinstance(entry.get("bits"), list):
                    entry["bits"] = [branch if b == net else b for b in entry["bits"]]


def make_blackbox_transparent(view: dict[str, Any], top: str) -> bool:
    """Turn an opaque scan ATPG view into its blackbox-transparent twin, in
    place: every blackbox tie cell becomes a buffer fed by its own new input
    port, so SAT may give each blackbox output any value; every blackbox
    input's reader drives a new output port, so SAT may observe it; and the
    points x_mask.py left unobserved, because a blackbox output's unknown
    value reaches them, are observed again. Returns False, leaving the view
    untouched, if the view models no blackbox.

    Only ties, ports and the mask change, so every fault site keeps its site
    key. A fault UNSAT in the view but SAT in its twin has a test only if a
    blackbox could be driven, observed or known, which no scan test can do:
    it is untestable because of the blackbox (Tessent's AU.BB), not
    redundant. UNSAT in both, it is redundant whatever the blackbox does. The
    twin serves that classification alone -- no pattern found on it is a
    pattern the scan protocol can apply.
    """
    _, module = _top_module(view, top)
    cells = module.get("cells", {})
    ties = {
        name: BLACKBOX_FREE_PORT_PREFIX + name[len(BLACKBOX_TIE_PREFIX) :]
        for name in cells
        if name.startswith(BLACKBOX_TIE_PREFIX)
    }
    sinks = {
        name: BLACKBOX_OBSERVE_PORT_PREFIX + name[len(BLACKBOX_SINK_PREFIX) :]
        for name in cells
        if name.startswith(BLACKBOX_SINK_PREFIX)
    }
    if not ties and not sinks:
        return False
    attributes = module.get("attributes")
    if isinstance(attributes, dict):
        attributes.pop(UNOBSERVED_NETS_ATTR, None)
    _free_and_observe(module, ties, sinks, "blackbox twin")
    return True


def make_nonscan_free(view: dict[str, Any], top: str) -> bool:
    """Turn a scan ATPG view that models non-scan cells (_model_nonscan) into its
    hold twin, in place: every non-scan tie -- a forced flop's output, an X
    source's, a held input's -- becomes a buffer fed by its own new input port, so
    SAT may give it any value, and every non-scan flop pin's reader, and clock
    cell's (_read_clock_cells), drives a new output port, so SAT may observe it. An
    X source's tie stops being one; what else is unknown, the caller masks. Returns
    False, leaving the view untouched, if the view has neither.

    Only ties and ports change, so every fault site keeps its site key. A fault
    UNSAT in the view but SAT in its hold twin has a test only if the held inputs,
    and the non-scan flops they keep in reset, were free, or the clock paths read:
    it is untestable because of [scan] hold (Tessent's AU.PC), not redundant. Like
    the blackbox twin, it serves that classification alone.
    """
    _, module = _top_module(view, top)
    cells = module.get("cells", {})
    ties = {
        name: NONSCAN_FREE_PORT_PREFIX + name.lstrip("$")
        for name in cells
        if name.startswith((NONSCAN_TIE_PREFIX, NONSCAN_X_PREFIX, HOLD_TIE_PREFIX))
    }
    sinks = {
        name: NONSCAN_OBSERVE_PORT_PREFIX + name[len(NONSCAN_SINK_PREFIX) :]
        for name in cells
        if name.startswith(NONSCAN_SINK_PREFIX)
    }
    if not ties and not sinks:
        return False
    for name in ties:
        cells[name].get("attributes", {}).pop(NONSCAN_X_ATTR, None)
    _free_and_observe(module, ties, sinks, "hold twin")
    return True


def _free_and_observe(
    module: dict[str, Any], ties: dict[str, str], sinks: dict[str, str], twin: str
) -> None:
    """Make each tie cell of `ties` a buffer fed by a new input port, named as
    `ties` maps it, and give each dangling reader of `sinks` a new output port,
    named as `sinks` maps it."""
    cells = module.get("cells", {})
    ports = module.setdefault("ports", {})
    netnames = module.setdefault("netnames", {})

    def add_port(name: str, direction: str, bit: int) -> None:
        if name in ports or name in netnames:
            raise ScanError(f"{twin} port name {name!r} is already taken")
        ports[name] = {"direction": direction, "bits": [bit]}
        netnames[name] = {"hide_name": 0, "bits": [bit], "attributes": {}}

    next_id = _next_net_id(module)
    for name, port in sorted(ties.items()):
        add_port(port, "input", next_id)
        tie = cells[name]
        tie["type"] = OBSERVE_BUF_CELL
        # A buffer now, fed by its port: no unknown value (x_mask, X engine).
        tie.get("attributes", {}).pop(UNKNOWN_ATTR, None)
        tie["port_directions"] = {"A": "input", "Y": "output"}
        tie["connections"] = {"A": [next_id], "Y": tie["connections"]["Y"]}
        next_id += 1
    for name, port in sorted(sinks.items()):
        (bit,) = cells[name]["connections"]["Y"]
        add_port(port, "output", bit)


def build_scan_atpg_view(
    generic_json: dict[str, Any],
    manifest: dict[str, Any],
    *,
    active_clock_net: int | None = None,
    blackbox_instances: Sequence[str] = (),
    nonscan: NonscanSetup | None = None,
    capture_sets: Sequence[Sequence[str]] = (),
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Return (reduced Yosys JSON, pseudo_port_map keyed by FF instance).

    When active_clock_net is given, only FFs clocked by that net get a PPO
    observe buffer (per-domain transition view).  All FFs still get a PPI so
    inactive-domain FF state can be controlled as held inputs.

    `capture_sets` (faultflow.scan.capture_sets), when more than one: the view
    gets the sets' select inputs, and each flop captures only while its set is
    selected -- its PPO `selected ? D : PPI`, inside its async control (a flop
    whose clock doesn't pulse is still forced by its clear or preset). Each
    flop's entry records its set (`capture_set`), the view the sets
    (CAPTURE_SETS_ATTR). One set, or none, leaves the view as it was.

    `blackbox_instances` are modeled opaque (`_model_blackboxes_opaque`), so
    the returned view contains none of them: load it with no blackbox list.
    `nonscan` (scan/nonscan.py) replaces the non-scan flops and held inputs
    with ties (`_model_nonscan`).
    """
    top = str(manifest["top"])
    _, source_module = _top_module(generic_json, top)
    view = copy.deepcopy(generic_json)
    _, module = _top_module(view, top)

    records = _scan_cell_records(manifest)
    if not records:
        # No scan flop to reduce to pseudo-ports: the netlist otherwise
        # unchanged; blackboxes are still modeled opaque.
        _model_blackboxes_opaque(module, blackbox_instances)
        if nonscan is not None:
            _model_nonscan(module, nonscan)
        _tie_undriven_outputs(module)
        return view, {}

    instances = [str(record["instance"]) for record in records]
    _check_pseudo_names_free(module, instances)

    cells = module.get("cells", {})
    if not isinstance(cells, dict):
        raise ScanError("top module cells must be an object")

    pseudo_port_map: dict[str, dict[str, Any]] = {}
    next_id = _next_net_id(module)
    scan_port_names = _manifest_scan_port_names(manifest)
    # Precompute bit -> net-name once (O(netnames)); the per-FF lookups below are
    # then O(1) instead of a linear scan over every net for every scan FF.
    net_name_by_bit = _bit_to_single_net_name(source_module)
    # Incremental bit -> location index so per-FF net rewiring and consumer counts
    # touch only each net's actual sites, not a full-module scan every iteration.
    bit_index = _BitIndex(module)
    # The same over the untouched generic netlist: site keys and branch
    # decisions follow it, whatever order the flops are processed in.
    source_index = _BitIndex(source_module)
    source_cells = source_module.get("cells", {})
    constant_readers = _constant_readers(source_module)

    # Each scan clock's capture set, and the net selecting each set.
    set_of_clock_net: dict[int, int] = {}
    selected_net: list[int] = []
    if len(capture_sets) > 1:
        ports = manifest_clock_ports(manifest, module=source_module)
        net_of_port = dict(zip(ports, manifest_clock_net_ids(manifest)))
        for k, members in enumerate(capture_sets):
            for port in members:
                if port not in net_of_port:
                    raise ScanError(f"capture set {k}: {port} is not a scan clock")
                set_of_clock_net[int(net_of_port[port])] = k
        selected_net, next_id = _capture_selects(
            module, len(capture_sets), next_id, bit_index
        )

    for record in records:
        instance = str(record["instance"])
        cell = cells.get(instance)
        if not isinstance(cell, dict):
            raise ScanError(f"scan cell missing from generic JSON: {instance}")
        if cell.get("type") not in SCAN_CELL_TYPES:
            raise ScanError(f"{instance}: expected scan FF cell type")
        source_cell = source_cells.get(instance, {})

        q_net = int(record["q_net"])
        record_clock_net = int(record.get("clock_net", -1))
        # An async control forces the FF asynchronously, so it overrides BOTH the
        # FF output (current state, drives logic + POs) and the captured value.
        # Model it on both paths so the reduced view matches the full protocol.
        control = _async_capture_control(cell)
        control_branch_net: int | None = None
        control_site_key: str | None = None
        if control is not None:
            generic_control = _async_capture_control(source_cell)
            control_branch_net, control_site_key, next_id = _add_ctrl_branch(
                cells,
                instance=instance,
                control=control,
                generic_net=(
                    generic_control[2] if generic_control is not None else control[2]
                ),
                next_id=next_id,
                index=bit_index,
            )
        ppi_port = _ppi_name(instance)
        ppi_bit = next_id
        next_id += 1

        _add_port(module, ppi_port, "input", ppi_bit)
        # FF output seen by downstream logic = control_active ? value : PPI.
        q_drive = ppi_bit
        if control is not None and control_branch_net is not None:
            q_drive, next_id = _ctrl_mux(
                cells,
                instance=instance,
                suffix="q",
                data_in=ppi_bit,
                kind=control[0],
                control_branch_net=control_branch_net,
                next_id=next_id,
                index=bit_index,
            )
        bit_index.rewire(q_net, q_drive, scan_port_names)

        # Read D from the live cell connection, AFTER this record's own Q->PPI
        # rewrite above: a prior FF's rewrite may already have rewired this D pin
        # (FF-to-FF stage), but a self-referencing FF -- D wired directly to its
        # own Q (e.g. stitch.py's constant-tied-enable-inactive "permanent hold"
        # case: no mux, D == Q) -- has its OWN just-completed rewrite invalidate
        # d_net within this same iteration. Reading it only once, before that
        # rewrite, would tap the stale (soon-orphaned) net instead of the PPI.
        d_net: int | str = _current_data_net(cell, int(record["data_net"]))
        generic_d_net = _current_data_net(source_cell, int(record["data_net"]))
        constant = _constant_data(source_cell)
        if constant is not None:
            # D tied to a constant: the core keys it as a net of its own, which
            # every pin tied to the same constant reads.
            d_net = constant
            generic_d_net = CONST_NETS[constant]
            d_shared = constant_readers[constant] > 1
        else:
            d_shared = source_index.consumer_count(generic_d_net) > 1

        # Create PPO only for FFs in the active domain (or always when single-domain).
        ppo_is_active = active_clock_net is None or record_clock_net == active_clock_net
        ppo_port: str | None
        ppo_bit: int | None
        boundary: dict[str, Any]
        if ppo_is_active:
            _ppo_port_str = _ppo_name(instance)
            _ppo_bit_int = next_id
            next_id += 1

            _add_port(module, _ppo_port_str, "output", _ppo_bit_int)
            d_observe_net_id, d_boundary_site_key, next_id = (
                _resolve_d_observe_boundary(
                    cells,
                    instance=instance,
                    d_net=d_net,
                    generic_d_net=generic_d_net,
                    shared=d_shared,
                    next_id=next_id,
                    index=bit_index,
                )
            )
            observe_input = d_observe_net_id
            # A gated flop captures only while its clock gate is open: the PPO is
            # `enable ? D : Q`, the enable the gate's output in the view (marked
            # below, faultflow.scan.clock_gates), so its enable logic is graded.
            if record.get("clock_gates"):
                observe_input, next_id = _gate_hold_mux(
                    cells,
                    instance=instance,
                    data_in=observe_input,
                    hold=ppi_bit,
                    enable=int(record["pin_clock_net"]),
                    next_id=next_id,
                    index=bit_index,
                )
            # Its clock pulses only while its capture set is selected; else it
            # holds what the load left in it.
            if selected_net:
                if record_clock_net not in set_of_clock_net:
                    raise ScanError(f"{instance}: its clock is in no capture set")
                observe_input, next_id = _gate_hold_mux(
                    cells,
                    instance=instance,
                    data_in=observe_input,
                    hold=ppi_bit,
                    enable=selected_net[set_of_clock_net[record_clock_net]],
                    next_id=next_id,
                    index=bit_index,
                    tag="ffcs",
                )
            # Model the async control on the capture path too, so the PPO (the
            # unloaded captured value) reflects `control_active ? value : D`.
            # Reuses the FF's one control branch net, so a control-line fault
            # propagates to a scan-observable PPO (implication-based detection).
            if control is not None and control_branch_net is not None:
                observe_input, next_id = _ctrl_mux(
                    cells,
                    instance=instance,
                    suffix="d",
                    data_in=observe_input,
                    kind=control[0],
                    control_branch_net=control_branch_net,
                    next_id=next_id,
                    index=bit_index,
                )
            _add_internal_buf_cell(
                cells,
                f"$ffobserve_{instance}",
                OBSERVE_BUF_CELL,
                observe_input,
                _ppo_bit_int,
                bit_index,
            )
            ppo_port = _ppo_port_str
            ppo_bit = _ppo_bit_int
            boundary = {
                "atpg_view_schema_ver": ATPG_VIEW_SCHEMA_VER,
                "d_boundary_site_key": d_boundary_site_key,
                "d_observe_net_id": d_observe_net_id,
                "q_stem_site_key": stem_site_key(q_net),
                "unload_capable": True,
            }
        else:
            ppo_port = None
            ppo_bit = None
            boundary = {}
        # The control branch fault maps to its dedicated branch net whether or
        # not this FF has a PPO: the output mux always feeds downstream logic
        # (which may reach an active observable), so record it on either path.
        if control_site_key is not None and control_branch_net is not None:
            boundary["control_boundary_site_key"] = control_site_key
            boundary["control_observe_net_id"] = control_branch_net

        bit_index.remove_cell(instance, cell)
        cells.pop(instance, None)
        pseudo_port_map[instance] = {
            "ppi_port": ppi_port,
            "ppo_port": ppo_port,
            "ppi_net_id": ppi_bit,
            # The net the flop's readers read: the PPI, or for an async flop
            # the control mux's output.
            "q_drive_net_id": q_drive,
            "ppo_net_id": ppo_bit,
            "original_q_net": net_name_by_bit.get(q_net) or str(q_net),
            # A constant D keeps its literal ("0"/"1") as its name.
            "original_d_net": (
                net_name_by_bit.get(d_net) if isinstance(d_net, int) else None
            )
            or str(d_net),
            "chain_id": int(record["chain_index"]),
            "position_in_chain": int(record["chain_position"]),
            "clock_net": record_clock_net,
            "boundary": boundary,
        }
        if selected_net:
            pseudo_port_map[instance]["capture_set"] = set_of_clock_net[
                record_clock_net
            ]
            # The net selecting its set: a launch shift (LOS) shifts it only then.
            pseudo_port_map[instance]["capture_select_net_id"] = selected_net[
                set_of_clock_net[record_clock_net]
            ]

    _mark_clock_gates(module, manifest)
    _read_clock_cells(module, manifest)
    _drop_dangling_scan_ports(module, manifest)
    _model_blackboxes_opaque(module, blackbox_instances)
    if nonscan is not None:
        _model_nonscan(module, nonscan)
    _tie_shared_enable(module, manifest)
    _tie_clocks_read_as_data(module, manifest)
    _branch_flop_outputs(module, pseudo_port_map)
    _tie_undriven_outputs(module)

    attrs = module.setdefault("attributes", {})
    if isinstance(attrs, dict):
        attrs["faultflow_atpg_view_schema_ver"] = ATPG_VIEW_SCHEMA_VER
        if selected_net:
            attrs[CAPTURE_SETS_ATTR] = json.dumps([list(s) for s in capture_sets])

    return view, pseudo_port_map


def build_scan_atpg_view_from_paths(
    generic_json_path: Path | str,
    manifest: dict[str, Any],
    *,
    active_clock_net: int | None = None,
    blackbox_instances: Sequence[str] = (),
    nonscan: NonscanSetup | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    return build_scan_atpg_view(
        _load_json(Path(generic_json_path)),
        manifest,
        active_clock_net=active_clock_net,
        blackbox_instances=blackbox_instances,
        nonscan=nonscan,
    )
