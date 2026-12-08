from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from faultflow.control_trace import Netlist
from faultflow.scan.errors import ScanError
from faultflow.scan.reports import hash_file
from faultflow.scan.sharing import pin_location
from faultflow.scan.stitch import SCAN_CELL_TYPES, _load_json, _top_module


@dataclass(frozen=True)
class StructuralCheckResult:
    warnings: list[str]
    errors: list[str]

    @property
    def passed(self) -> bool:
        return not self.errors


def _port_bit(module: dict[str, Any], name: str, direction: str) -> int:
    """The net of scan port ``name``: a one-bit port, or a bit "name[i]" of a bus
    scan shares (faultflow.scan.sharing)."""
    ports = module.get("ports", {})
    found = pin_location(module, name) if isinstance(ports, dict) else None
    if found is None:
        if isinstance(ports, dict) and name in ports:
            raise ScanError(f"scan port {name} must be one concrete bit")
        raise ScanError(f"missing scan port: {name}")
    port = ports[found[0]]
    if not isinstance(port, dict) or port.get("direction") != direction:
        raise ScanError(f"scan port {name} must be direction {direction}")
    bit = port["bits"][found[1]]
    if not isinstance(bit, int):
        raise ScanError(f"scan port {name} must be one concrete bit")
    return int(bit)


def _conn_bit(cell: dict[str, Any], pin: str, instance: str) -> int:
    conns = cell.get("connections", {})
    if not isinstance(conns, dict):
        raise ScanError(f"{instance}: connections must be an object")
    bits = conns.get(pin)
    if not isinstance(bits, list) or len(bits) != 1 or not isinstance(bits[0], int):
        raise ScanError(f"{instance}.{pin} must be one concrete bit")
    return int(bits[0])


@dataclass(frozen=True)
class Transparent:
    """What the scan test holds while the chains shift, so a scan cell's SDI or
    SE may reach its chain or the scan enable through gates those values keep
    passing it on (control_trace.Netlist.through) -- a chain-head mux a held
    select steers, an OR that a held 0 keeps open: ``holds``, input port bits at
    their values, and ``known``, the nets of flops the test ties (forced,
    settled or programmed non-scan flops). The SE is traced with scan enable free,
    the SDI with it on."""

    cell_map: Mapping[str, Any]
    holds: Mapping[str, int] = field(default_factory=dict)
    known: Mapping[int, int] = field(default_factory=dict)
    # A compressed block's wrapper chain heads, which the EXTEST pin's hold opens to a
    # plain port through a mux of gates no single net passes: the head's net -> the
    # plain port's (manifest["compressed_blocks"]).
    bridges: Mapping[int, int] = field(default_factory=dict)


def compressed_block_bridges(manifest: Mapping[str, Any]) -> dict[int, int]:
    """Each plain head port's net -> the net of the wrapper chain head it loads, over
    the compressed blocks a SoC's scan manifest records."""
    return {
        int(plain): int(head)
        for block in manifest.get("compressed_blocks", [])
        for plain, head in block.get("bridges", {}).items()
    }


def compressed_block_cells(manifest: Mapping[str, Any]) -> set[str]:
    """The scan cells of the compressed blocks' own chains, which a SoC's chains
    don't hold: their decompressors drive them, and each block's flow checks them."""
    return {
        str(cell)
        for block in manifest.get("compressed_blocks", [])
        for cell in block.get("core_cells", [])
    }


def _source(
    netlist: Netlist | None,
    net: int,
    values: Mapping[str, int],
    known: Mapping[int, int],
) -> int:
    """The net `net` passes on, non-inverted, through gates `values` and `known`
    keep open; `net` itself without a netlist or such a path."""
    if netlist is None:
        return net
    found = netlist.through(net, values, known)
    if found.inverted or not isinstance(found.source, int):
        return net
    return found.source


def _collect_chain_cells(
    cells_obj: dict[str, Any],
    se_net: int,
    errors: list[str],
    *,
    netlist: Netlist | None = None,
    transparent: Transparent | None = None,
    scan_enable: str = "",
) -> tuple[dict[int, str], dict[str, int], set[int], set[str]]:
    """Index the scan cells for chain-connectivity validation.

    Returns (node_by_in, out_by_node, clock_nets, names): `node_by_in` maps the
    net feeding a cell's SDI -- through gates `transparent`'s values keep open --
    to the cell; `out_by_node` maps a cell to its Q net. Each cell's SE must be the
    manifest's scan enable (`se_net`), likewise."""
    holds = dict(transparent.holds) if transparent is not None else {}
    known = dict(transparent.known) if transparent is not None else {}
    # A head the EXTEST pin opens to its plain port (a compressed block's): the
    # chain's input is the port's net.
    by_head = (
        {head: plain for plain, head in transparent.bridges.items()}
        if transparent is not None
        else {}
    )
    shifting = {**holds, scan_enable: 1} if scan_enable else dict(holds)
    node_by_in: dict[int, str] = {}
    out_by_node: dict[str, int] = {}
    clock_nets: set[int] = set()
    names: set[str] = set()
    for instance, cell in cells_obj.items():
        if not isinstance(cell, dict) or cell.get("type") not in SCAN_CELL_TYPES:
            continue
        instance = str(instance)
        names.add(instance)
        chain_in = _source(netlist, _conn_bit(cell, "SDI", instance), shifting, known)
        chain_in = by_head.get(chain_in, chain_in)
        if chain_in in node_by_in:
            errors.append(f"multiple scan cells share SDI net {chain_in}")
        node_by_in[chain_in] = instance
        out_by_node[instance] = _conn_bit(cell, "Q", instance)
        clock_nets.add(_conn_bit(cell, "CLK", instance))
        if _source(netlist, _conn_bit(cell, "SE", instance), holds, known) != se_net:
            errors.append(f"{instance}: SE does not use shared scan enable")
    return node_by_in, out_by_node, clock_nets, names


def _validate_chains(
    module: dict[str, Any],
    raw_chains: list[Any],
    node_by_in: dict[int, str],
    out_by_node: dict[str, int],
    seen: set[str],
    errors: list[str],
    shared_out: Callable[[int], int] | None = None,
) -> None:
    """Re-derive each manifest chain's cell order from the netlist's SDI -> Q
    connectivity and require it to match the manifest exactly. ``shared_out``
    traces a shared scan-out pin's net back to what it unloads."""
    for raw_chain in raw_chains:
        if not isinstance(raw_chain, dict):
            errors.append("manifest chain entry must be an object")
            continue
        scan_in = str(raw_chain.get("scan_in"))
        scan_out = str(raw_chain.get("scan_out"))
        expected_cells = [str(cell) for cell in raw_chain.get("cells", [])]
        try:
            cur = _port_bit(module, scan_in, "input")
            scan_out_net = _port_bit(module, scan_out, "output")
        except ScanError as exc:
            errors.append(str(exc))
            continue
        if shared_out is not None:
            scan_out_net = shared_out(scan_out_net)
        derived: list[str] = []
        while cur in node_by_in:
            instance = node_by_in[cur]
            if instance in derived:
                errors.append(f"cycle found in chain {raw_chain.get('index')}")
                break
            derived.append(instance)
            cur = out_by_node[instance]
        if cur != scan_out_net:
            errors.append(
                f"chain {raw_chain.get('index')} terminates at net {cur}, "
                f"not scan_out {scan_out_net}"
            )
        if derived != expected_cells:
            errors.append(
                f"chain {raw_chain.get('index')} manifest order does not "
                "match JSON connectivity"
            )
        for instance in derived:
            if instance in seen:
                errors.append(f"duplicate scan cell in chains: {instance}")
            seen.add(instance)


def _check_channel_muxes(
    module: dict[str, Any], shared: Mapping[str, Any], se_net: int
) -> None:
    """The muxes a compactor drives shared outputs through (stitch): each reads its
    input and the core's scan enable."""
    cells = module.get("cells", {})
    record = shared.get("scan_enable")
    if record:  # the core's scan enable is the gate's output
        gate = cells.get(record["gate"], {})
        se_net = next(
            (
                int(bits[0])
                for pin, bits in gate.get("connections", {}).items()
                if gate.get("port_directions", {}).get(pin) == "output"
            ),
            se_net,
        )
    for output in shared.get("channel_outputs", []):
        driven = _port_bit(module, str(output["input"]), "input")
        read = cells.get(output["mux"], {}).get("connections", {}).values()
        nets = [bit for bits in read for bit in bits]
        if driven not in nets or se_net not in nets:
            raise ScanError(
                f"the mux on {output['pin']} doesn't read what a compactor drives "
                "while the chains shift"
            )


def _shared_cells(
    module: dict[str, Any],
    shared: Mapping[str, Any],
    chains: list[Any],
    se_net: int,
) -> tuple[int, dict[int, int]]:
    """Pin sharing's cells as the netlist has them: the net the scan cells' SE reads
    (the shared scan enable's gate output, which must read the pin; else
    ``se_net``), and each shared scan-out pin's net mapped to what its mux unloads
    -- the mux on the pin itself or behind its boundary-scan mode mux."""
    cells = module.get("cells", {})

    def pins(cell: str, direction: str) -> list[int]:
        found = cells.get(cell, {})
        ways = found.get("port_directions", {})
        return [
            bits[0]
            for pin, bits in sorted(found.get("connections", {}).items())
            if ways.get(pin) == direction
        ]

    record = shared.get("scan_enable")
    if record:
        out = pins(str(record["gate"]), "output")
        if not out or se_net not in pins(str(record["gate"]), "input"):
            raise ScanError("the shared scan enable's gate doesn't read its pin")
        se_net = int(out[0])
    tails: dict[int, int] = {}
    muxes = shared.get("scan_outputs", {})
    for chain in chains:
        pin = str(chain.get("scan_out"))
        if pin not in muxes:
            continue
        if chain.get("scan_out_net") not in pins(str(muxes[pin]), "input"):
            raise ScanError(f"the mux on {pin} doesn't read its chain's end")
        tails[_port_bit(module, pin, "output")] = int(chain["scan_out_net"])
    return se_net, tails


def check_scan_structure(
    manifest: dict[str, object],
    require_techmap: bool = False,
    transparent: Transparent | None = None,
) -> StructuralCheckResult:
    """The scanned netlist's chains are the manifest's: each scan cell's SDI is the
    one before's Q, or its chain's scan input, and its SE the scan enable --
    directly or, with `transparent`, through gates the scan test's held values
    keep open."""
    errors: list[str] = []
    warnings: list[str] = []
    try:
        generic_json = Path(str(manifest["generic_json"]))
        expected_hash = str(manifest.get("generic_json_hash", ""))
        actual_hash = hash_file(generic_json)
        if actual_hash != expected_hash:
            errors.append("generic JSON hash does not match manifest")
        data = _load_json(generic_json)
        top = str(manifest["top"])
        _, module = _top_module(data, top)

        scan_enable = str(manifest["scan_enable"])
        se_net = _port_bit(module, scan_enable, "input")

        chains = manifest.get("chains", [])
        if not isinstance(chains, list):
            raise ScanError("manifest chains must be a list")

        cells_obj = module.get("cells", {})
        if not isinstance(cells_obj, dict):
            raise ScanError("scanned module cells must be an object")

        # Every scan flop -- an IEEE 1500 wrapper's among them, on chains of
        # their own -- shifts SDI -> Q on the manifest's scan enable.
        netlist = (
            Netlist(module, transparent.cell_map) if transparent is not None else None
        )
        # Scan on functional pins (faultflow.scan.sharing). Without held values to
        # trace through, its gate and muxes are checked as stitching built them.
        raw_shared = manifest.get("shared")
        shared: dict[str, Any] = raw_shared if isinstance(raw_shared, dict) else {}
        tails: dict[int, int] = {}  # shared scan-out pin's net -> what it unloads
        _check_channel_muxes(module, shared, se_net)
        if netlist is None and shared:
            se_net, tails = _shared_cells(module, shared, chains, se_net)
        ff_in, ff_out, ff_clocks, ff_names = _collect_chain_cells(
            cells_obj,
            se_net,
            errors,
            netlist=netlist,
            transparent=transparent,
            scan_enable=scan_enable,
        )
        if not ff_clocks:
            errors.append("scanned design has no scan clock net")

        # A shared scan-out pin shows its chain's end while the scan enable is on.
        holds = dict(transparent.holds) if transparent is not None else {}
        known = dict(transparent.known) if transparent is not None else {}
        shifting = {**holds, scan_enable: 1}

        def unloaded(net: int) -> int:
            if netlist is None:
                return tails.get(net, net)
            return _source(netlist, net, shifting, known)

        shared_out = unloaded if shared.get("scan_outputs") else None

        seen: set[str] = set()
        _validate_chains(module, chains, ff_in, ff_out, seen, errors, shared_out)

        # A SoC's compressed blocks' own chains are the blocks' to check.
        missing = ff_names - seen - compressed_block_cells(manifest)
        extra = seen - ff_names
        if missing:
            errors.append(
                "scan FFs missing from manifest: " + ", ".join(sorted(missing))
            )
        if extra:
            errors.append("manifest lists non-scan FFs: " + ", ".join(sorted(extra)))

        if require_techmap:
            sky = manifest.get("sky130_verilog")
            if not isinstance(sky, str) or not sky or not Path(sky).exists():
                errors.append("required Sky130 techmap artifact is missing")
    except (KeyError, ScanError, OSError) as exc:
        errors.append(str(exc))
    return StructuralCheckResult(warnings=warnings, errors=errors)
