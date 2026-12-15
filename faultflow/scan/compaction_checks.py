"""Structural verification for the static XOR-tree space compactor:
re-derives the compactor's XOR structure from the SYNTHESIZED netlist's own
connectivity and diffs it against what the manifest declares -- the same
"structural re-derivation, not SAT-based LEC" discipline as
``check_scan_structure``.

The compactor has NO register/feedback structure at all -- it's purely
combinational, a single static XOR tree -- so, unlike the decompressor's
structural check (``decompressor_check``, which simulates the ring symbolically),
this check covers the compactor completely in one pass.

Confirmed by direct inspection of real Yosys/abc output (do not "fix" this file to
trust any of these again without re-verifying against a real synthesized netlist):

1. Cell INSTANCE NAMES are Yosys/abc-generated and unstable
   (``$auto$ff.cc:337:slice$93``, ``$abc$130$auto$blifparse.cc:...``) -- never
   usable as an identification anchor. NET NAMES the RTL explicitly declares do
   survive synthesis as ``netnames`` entries, which is why this check anchors on
   those, not cell instances.
2. **Every real Sky130 library cell's ``port_directions`` dict in this project's
   synthesized JSON is EMPTY** (``{}``). Input vs. output pin roles therefore
   cannot be read from it for any real library cell: they come from the
   design's cell map (its XOR / XNOR / INV / BUF entries), exactly as the C++
   core never trusts Yosys JSON for cell semantics (CLAUDE.md: "Truth comes from the
   ``gate_type`` + port mapping + ``gate_eval.cpp`` semantics code").
3. A single-chain fanout row gets optimized to a pure net alias (no gate at
   all) -- the walker's leaf check must run BEFORE looking for a driving cell.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from faultflow.cell_map import load_cell_map, lookup_cell
from faultflow.control_trace import Netlist, one_net
from faultflow.scan.errors import ScanError
from faultflow.scan.ring_generator import bitmask_to_index_list
from faultflow.scan.sharing import pin_location
from faultflow.scan.stitch import _load_json, _top_module

# The linear gate types, and whether each inverts.
_LINEAR_GATE_TYPES = {
    "XOR2": False,
    "XOR3": False,
    "BUF": False,
    "XNOR2": True,
    "XNOR3": True,
    "INV": True,
}
_DEFAULT_CELL_MAP = (
    Path(__file__).resolve().parents[2] / "cells/sky130/sky130_fd_sc_hd.json"
)

# A linear cell's (output pin, input pins, inverting).
_LinearSpec = tuple[str, tuple[str, ...], bool]


@dataclass(frozen=True)
class CompactionStructuralCheckResult:
    warnings: list[str]
    errors: list[str]

    @property
    def passed(self) -> bool:
        return not self.errors


class _LinearCells:
    """The library's linear cells, by the cell map: a cell's gate type, input pins
    (in order) and output pin come from its entry, as the C++ core takes them."""

    def __init__(self, entries: list[tuple[str, dict[str, Any]]]) -> None:
        self._entries = entries
        self._specs: dict[str, _LinearSpec | None] = {}

    def __call__(self, ctype: str) -> _LinearSpec | None:
        if ctype not in self._specs:
            self._specs[ctype] = self._spec(ctype)
        return self._specs[ctype]

    def _spec(self, ctype: str) -> _LinearSpec | None:
        entry = lookup_cell(ctype, self._entries)
        if entry is None or entry.get("node_type") != "GATE":
            return None
        inverting = _LINEAR_GATE_TYPES.get(str(entry.get("gate_type")))
        outputs = entry.get("outputs")
        if inverting is None or not isinstance(outputs, dict) or len(outputs) != 1:
            return None
        out_pin = str(next(iter(outputs.values())))
        return (out_pin, tuple(str(p) for p in entry.get("inputs", [])), inverting)


def _build_net_index(module: dict[str, Any]) -> dict[int, list[tuple[str, str, dict]]]:
    index: dict[int, list[tuple[str, str, dict]]] = {}
    for name, cell in module.get("cells", {}).items():
        if not isinstance(cell, dict):
            continue
        conns = cell.get("connections", {})
        if not isinstance(conns, dict):
            continue
        ctype = str(cell.get("type", ""))
        nets_seen: set[int] = set()
        for nets in conns.values():
            for net in nets:
                if isinstance(net, int):
                    nets_seen.add(net)
        for net in nets_seen:
            index.setdefault(net, []).append((str(name), ctype, conns))
    return index


def _linear_cone(
    net_id: int,
    net_index: dict[int, list[tuple[str, str, dict]]],
    leaf_index: dict[int, int],
    cache: dict[int, tuple[int, bool]],
    linear: _LinearCells,
) -> tuple[int, bool]:
    """(coefficient bitmask over leaf_index's leaves, inverted) for net_id's
    driving cone. Raises ScanError on a non-linear gate, a fan-in count that
    doesn't match the gate's arity, or an undriven net that isn't a declared
    leaf."""
    if net_id in leaf_index:
        return (1 << leaf_index[net_id], False)
    if net_id in cache:
        return cache[net_id]
    for name, ctype, conns in net_index.get(net_id, []):
        spec = linear(ctype)
        if spec is None:
            continue
        out_pin, in_pins, inverting = spec
        if net_id not in conns.get(out_pin, []):
            continue
        input_nets = [
            n for pin in in_pins for n in conns.get(pin, []) if isinstance(n, int)
        ]
        if len(input_nets) != len(in_pins):
            raise ScanError(
                f"{name} ({ctype}): expected {len(in_pins)} input(s), "
                f"found {len(input_nets)}"
            )
        mask = 0
        combined_inv = False
        for input_net in input_nets:
            in_mask, in_inv = _linear_cone(
                input_net, net_index, leaf_index, cache, linear
            )
            mask ^= in_mask
            combined_inv = combined_inv != in_inv
        inverted = combined_inv != inverting
        cache[net_id] = (mask, inverted)
        return (mask, inverted)
    for name, ctype, _conns in net_index.get(net_id, []):
        if linear(ctype) is None:
            raise ScanError(
                f"non-linear gate {ctype!r} (instance {name}) in "
                f"compactor cone feeding net {net_id}"
            )
    raise ScanError(f"net {net_id} has no driver and is not a declared leaf")


def _tail_errors(
    chain_port: str,
    plain: str,
    ports: dict[str, Any],
    scan_out_ports: list[str],
    cone: tuple[Any, dict[int, int], dict[int, tuple[int, bool]], _LinearCells],
) -> list[str]:
    """What is wrong with an EXTEST tail: the chip's output port `plain` must be
    chain `chain_port`'s own scan-out, through nothing but buffers."""
    net_index, leaf_index, cache, linear = cone
    port = ports.get(plain)
    if not isinstance(port, dict) or port.get("direction") != "output":
        return [f"{plain}: the EXTEST tail of {chain_port} isn't an output port"]
    bits = port.get("bits", [])
    if not isinstance(bits, list) or len(bits) != 1 or not isinstance(bits[0], int):
        return [f"{plain}: the EXTEST tail of {chain_port} isn't one bit"]
    if chain_port not in scan_out_ports:
        return [f"{plain}: {chain_port} isn't a scan-out port"]
    try:
        mask, inverted = _linear_cone(
            int(bits[0]), net_index, leaf_index, cache, linear
        )
    except ScanError as exc:
        return [f"{plain}: {exc}"]
    if inverted or mask != 1 << scan_out_ports.index(chain_port):
        return [
            f"{plain}: the EXTEST tail of {chain_port} is "
            f"{'an inverted ' if inverted else ''}"
            f"{bitmask_to_index_list(mask)} of the chains' ends, not {chain_port}'s own"
        ]
    return []


def _mux_errors(
    module: dict[str, Any],
    cell_map_json: Path,
    manifest: dict[str, Any],
    channel_bits: list[Any],
    chain_nets: list[int],
) -> list[str]:
    """What is wrong with what drives the muxes on shared output pins
    (faultflow.scan.sharing): input k must be channel k -- or, with a bypass,
    chain k's end while the bypass pin is 1, and past the channels always."""
    from faultflow.runner.runner import _load_core

    compaction = manifest["compaction"]
    inputs = [str(name) for name in compaction.get("mux_inputs", [])]
    if not inputs:
        return []
    core = _load_core()
    if core is None:
        return ["checking the shared outputs needs the C++ core (eval_gate)"]
    netlist = Netlist(module, json.loads(Path(cell_map_json).read_text("utf-8")))
    netnames = module.get("netnames", {})
    compression = manifest.get("compression") or {}
    bypass = compression.get("bypass") if compaction.get("with_decompressor") else None
    select: Any = None
    if bypass and compression.get("core_select"):
        driver = compression["core_select"]
        cell = module["cells"].get(f"core_inst__{driver['cell']}", {})
        select = one_net(cell.get("connections", {}).get(driver["pin"]))
        if not isinstance(select, int):
            return [f"the chip's core has no {driver['cell']} to choose the bypass"]
    elif bypass:
        found = pin_location(module, str(bypass["select"]))
        if found is None:
            return [f"the chip has no bypass pin {bypass['select']}"]
        select = module["ports"][found[0]]["bits"][found[1]]

    def value(net: Any, given: dict[int, bool], depth: int = 0) -> bool:
        if net in ("0", "1"):
            return net == "1"
        if net in given:
            return given[net]
        driver = netlist.drivers.get(net)
        entry = netlist.entry(driver[0]) if driver else None
        if driver is None or entry is None or depth > 32:
            raise ScanError("it reads more than its channel, its chain and the pin")
        gate = str(entry.get("gate_type", ""))
        if gate in ("CONST0", "CONST1"):
            return gate == "CONST1"
        if entry.get("node_type") != "GATE":
            raise ScanError(f"{driver[0]} isn't a gate")
        conns = netlist.cells[driver[0]].get("connections", {})
        bits = [
            value(one_net(conns.get(str(pin))), given, depth + 1)
            for pin in entry.get("inputs", [])
        ]
        return bool(core.eval_gate(gate, bits))

    errors = []
    for k, name in enumerate(inputs):
        bits = netnames.get(name, {}).get("bits", [])
        if len(bits) != 1:
            errors.append(f"{name}: the wire to the pin's mux isn't in the netlist")
            continue
        channel = channel_bits[k] if k < len(channel_bits) else None
        chain = chain_nets[k] if select is not None else None
        leaves = [net for net in (select, chain, channel) if net is not None]
        try:
            for assignment in range(1 << len(leaves)):
                given = {net: bool(assignment >> i & 1) for i, net in enumerate(leaves)}
                if select is not None and (channel is None or given[select]):
                    assert chain is not None
                    want = given[chain]
                else:
                    want = given[channel] if channel is not None else False
                if value(bits[0], given) != want:
                    errors.append(f"{name}: isn't what the pin should show")
                    break
        except ScanError as exc:
            errors.append(f"{name}: {exc}")
    return errors


def check_compaction_structure(
    manifest: dict[str, Any],
    cell_map_json: Path | None = None,
) -> CompactionStructuralCheckResult:
    """Re-derive each compactor output bit's XOR fanout from the synthesized,
    COMPOSED netlist (``manifest["compaction"]["composed_json"]`` -- never
    ``manifest["generic_json"]``, which must stay pointed at the plain,
    uncompacted netlist so ATPG keeps working, same rule as the decompressor
    side) and require it to match ``manifest["compaction"]["fanout"]`` exactly.

    A no-op (no errors, no warnings) when compaction is absent/disabled in
    the manifest -- opt-in, matching ``check_composed_decompressor``.
    The linear cells are the ones ``cell_map_json`` (the design's cell map,
    Sky130 HD's by default) maps to XOR, XNOR, INV and BUF gates.
    """
    errors: list[str] = []
    warnings: list[str] = []
    try:
        compaction = manifest.get("compaction")
        if not isinstance(compaction, dict) or not compaction.get("enabled"):
            return CompactionStructuralCheckResult(warnings=[], errors=[])

        composed_json = Path(str(compaction["composed_json"]))
        data = _load_json(composed_json)
        top = str(compaction.get("composed_top") or f"{manifest['top']}_compacted")
        _, module = _top_module(data, top)
        netnames = module.get("netnames", {})
        if not isinstance(netnames, dict):
            raise ScanError("module netnames must be an object")

        num_outputs = int(compaction["num_outputs"])
        scan_out_ports = [str(p) for p in compaction["scan_out_ports"]]
        channel_port = str(compaction.get("channel_port", "tdo"))
        fanout = compaction["fanout"]
        if len(fanout) != num_outputs:
            raise ScanError(
                "manifest compaction.fanout length does not match num_outputs"
            )

        leaf_index: dict[int, int] = {}
        for c, port in enumerate(scan_out_ports):
            if port not in netnames:
                raise ScanError(f"{port}: scan-out wire not found in netlist")
            bits = netnames[port].get("bits", [])
            if not isinstance(bits, list) or len(bits) != 1:
                raise ScanError(f"{port}: scan-out wire must be exactly one bit")
            leaf_index[int(bits[0])] = c

        if channel_port not in netnames:
            raise ScanError(
                f"declared channel_port {channel_port!r} not found in netlist"
            )
        channel_bits = netnames[channel_port].get("bits", [])
        if not isinstance(channel_bits, list) or len(channel_bits) != num_outputs:
            raise ScanError(
                f"{channel_port!r} has "
                f"{len(channel_bits) if isinstance(channel_bits, list) else '?'} "
                f"bits, expected num_outputs={num_outputs}"
            )

        net_index = _build_net_index(module)
        cache: dict[int, tuple[int, bool]] = {}
        linear = _LinearCells(load_cell_map(cell_map_json or _DEFAULT_CELL_MAP))

        for o, expected_row in zip(range(num_outputs), fanout):
            try:
                mask, inverted = _linear_cone(
                    int(channel_bits[o]), net_index, leaf_index, cache, linear
                )
            except ScanError as exc:
                errors.append(f"{channel_port}[{o}]: {exc}")
                continue
            if inverted:
                errors.append(
                    f"{channel_port}[{o}]: compactor cone is inverted, "
                    "expected a non-inverting XOR tree"
                )
                continue
            expected_mask = 0
            for chain in expected_row:
                expected_mask ^= 1 << int(chain)
            if mask != expected_mask:
                errors.append(
                    f"{channel_port}[{o}]: synthesized compactor fanout "
                    f"{bitmask_to_index_list(mask)} does not match "
                    f"manifest-declared fanout {sorted(int(c) for c in expected_row)}"
                )
        ports = module.get("ports", {})
        for key in ("extest_tails", "bypass_tails"):
            for chain_port, plain in (compaction.get(key) or {}).items():
                errors += _tail_errors(
                    str(chain_port),
                    str(plain),
                    ports,
                    scan_out_ports,
                    (net_index, leaf_index, cache, linear),
                )
        errors += _mux_errors(
            module,
            cell_map_json or _DEFAULT_CELL_MAP,
            manifest,
            list(channel_bits),
            sorted(leaf_index, key=lambda net: leaf_index[net]),
        )
    except (KeyError, ScanError, OSError) as exc:
        errors.append(str(exc))
    return CompactionStructuralCheckResult(warnings=warnings, errors=errors)
