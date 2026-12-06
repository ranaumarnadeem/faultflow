"""A compressed or compacted block as an SoC splices it: its composed chip in the core's
own coordinates.

``scan-compress`` and ``scan-compact`` wrap a scanned block (its ``generic_json``, which
every campaign grades) in a decompressor and a compactor: one flat netlist whose core
cells are named ``core_inst__<cell>`` on nets of their own (:mod:`faultflow.scan.
compression`). A SoC of such blocks splices the composed chip, so the tester's access --
the channel pins, EXTEST's plain ports -- is the SoC's, and grades the core as the
block's own flow does: the identity of a fault of the SoC with a fault of its block
(:mod:`faultflow.project.identity`) is by the block's cell names and net numbers.

:func:`normalise_block` gives the composed chip in those coordinates: every core cell
under the name it has in ``generic_json``, on the nets it has there, and the cells the
wrapper added -- the shell -- under ``dft__<name>``, tagged ``faultflow_dft``
(:data:`EXTMUX` for the muxes EXTEST's plain ports pass through, :data:`SHELL` for the
decompressor and the compactor), on nets numbered above every core net. The module
takes the block's name, and its ports are the composed chip's: the core's, the
channels and the plain ports.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from faultflow.project.manifest import ProjectError
from faultflow.scan.tester_program import CORE_INSTANCE

DFT_ATTR = "faultflow_dft"
EXTMUX = "extmux"
SHELL = "dft"
SHELL_PREFIX = "dft__"


def is_composed(manifest: Mapping[str, Any]) -> bool:
    """Whether a block's scan manifest records scan compression or compaction."""
    return any(
        isinstance(manifest.get(key), dict) and manifest[key].get("enabled")
        for key in ("compression", "compaction")
    )


def check_composed_block(name: str, manifest: Mapping[str, Any]) -> None:
    """Refuse a block the SoC can't splice composed: one a WSP controls (its serial
    path through the decompressor isn't traced yet), or a pin-wrapped one whose
    decompressor was composed before it had EXTEST's plain head ports (run
    scan-compress again)."""
    wrapper = manifest.get("wrapper")
    if isinstance(wrapper, Mapping) and wrapper.get("control") == "wsp":
        raise ProjectError(
            f"block {name} has scan compression or compaction and a WSP controls its "
            "wrapper: a project doesn't take that together yet"
        )
    compression = manifest.get("compression")
    if (
        isinstance(compression, Mapping)
        and compression.get("enabled")
        and not compression.get("extest")
    ):
        raise ProjectError(
            f"block {name}'s decompressor has no plain port for EXTEST's wrapper "
            "chains: run scan-compress again"
        )
    compaction = manifest.get("compaction")
    if (
        isinstance(compaction, Mapping)
        and compaction.get("enabled")
        and not compaction.get("extest_tails")
    ):
        raise ProjectError(
            f"block {name}'s compactor has no plain port for EXTEST's wrapper "
            "chains: run scan-compact again"
        )


@dataclass(frozen=True)
class NormalisedBlock:
    """The composed chip in the core's coordinates (Yosys JSON, one module named as
    the block's top), and its EXTEST bridges: each plain head port's net -> the net
    of the head of the wrapper chain it loads, which a chain trace passes through
    while the EXTEST pin holds the mux open."""

    data: dict[str, Any]
    bridges: dict[int, int]


def _bits(raw: Any) -> list[Any]:
    return list(raw) if isinstance(raw, list) else []


def _pair(
    found: dict[int, int], composed: list[Any], generic: list[Any], where: str
) -> None:
    if len(composed) != len(generic):
        raise ProjectError(f"{where}: {len(composed)} bits composed, {len(generic)}")
    for c, g in zip(composed, generic):
        if isinstance(c, int) and isinstance(g, int):
            if found.setdefault(c, g) != g:
                raise ProjectError(
                    f"{where}: composed net {c} is both generic net {found[c]} and {g}"
                )
        elif c != g:
            raise ProjectError(f"{where}: composed bit {c!r}, generic {g!r}")


def _net_ids(module: Mapping[str, Any]) -> set[int]:
    """Every net number the module's ports, netnames and cells use."""
    found: set[int] = set()
    lists = [port.get("bits") for port in module.get("ports", {}).values()]
    lists += [net.get("bits") for net in module.get("netnames", {}).values()]
    lists += [
        bits
        for cell in module.get("cells", {}).values()
        for bits in cell.get("connections", {}).values()
    ]
    for bits in lists:
        found.update(b for b in _bits(bits) if isinstance(b, int))
    return found


def _max_net(module: Mapping[str, Any]) -> int:
    return max(_net_ids(module), default=-1)


# The output pins of the cells a composed chip's shell is made of (a real library
# cell's port_directions is empty: pin roles come from the cell's own names).
_OUTPUT_PINS = frozenset({"X", "Y", "Q", "Q_N", "SUM", "COUT", "GCLK", "HI", "LO"})


def normalise_block(manifest: Mapping[str, Any], top: str) -> NormalisedBlock:
    """The composed chip `manifest` records (compaction's, which holds the
    decompressor too, else compression's) in the coordinates of the block's
    ``generic_json`` -- see the module docstring."""
    entries = [
        manifest[key]
        for key in ("compaction", "compression")
        if isinstance(manifest.get(key), dict) and manifest[key].get("enabled")
    ]
    if not entries:
        raise ProjectError("the block has no scan compression or compaction")
    composed_entry = entries[0]
    generic = json.loads(Path(str(manifest["generic_json"])).read_text("utf-8"))
    composed = json.loads(Path(str(composed_entry["composed_json"])).read_text("utf-8"))
    gmod = generic["modules"][top]
    cmod = composed["modules"][str(composed_entry["composed_top"])]
    prefix = f"{CORE_INSTANCE}__"
    core_names = {n[len(prefix) :] for n in cmod["cells"] if n.startswith(prefix)}
    if core_names != set(gmod["cells"]):
        raise ProjectError(
            "the composed chip's core cells aren't the scanned block's: "
            f"{sorted(core_names ^ set(gmod['cells']))[:5]}"
        )
    nets: dict[int, int] = {}
    for name in sorted(core_names):
        ccell, gcell = cmod["cells"][prefix + name], gmod["cells"][name]
        if ccell["type"] != gcell["type"]:
            raise ProjectError(f"{name}: composed as {ccell['type']}, {gcell['type']}")
        for pin, bits in gcell["connections"].items():
            _pair(nets, _bits(ccell["connections"].get(pin)), _bits(bits), name)
    for name, port in gmod["ports"].items():
        if name in cmod["ports"]:
            _pair(nets, _bits(cmod["ports"][name]["bits"]), _bits(port["bits"]), name)
    fresh = max(_max_net(gmod), max(nets.values(), default=-1)) + 1
    for ident in sorted(_net_ids(cmod)):
        if ident not in nets:
            nets[ident] = fresh
            fresh += 1

    def mapped(bits: Any) -> list[Any]:
        return [nets[b] if isinstance(b, int) else b for b in _bits(bits)]

    cells: dict[str, Any] = {}
    for name in sorted(core_names):
        cells[name] = copy.deepcopy(gmod["cells"][name])
        again = {
            pin: mapped(bits)
            for pin, bits in cmod["cells"][prefix + name]["connections"].items()
        }
        if again != {
            p: _bits(b) for p, b in gmod["cells"][name]["connections"].items()
        }:
            raise ProjectError(f"{name}: its connections changed in the composed chip")
    shell = sorted(n for n in cmod["cells"] if not n.startswith(prefix))
    extest = composed_entry_extest(manifest)
    ports = {
        name: {**port, "bits": mapped(port["bits"])}
        for name, port in cmod["ports"].items()
    }
    pivots: set[int] = set()
    bridges: dict[int, int] = {}
    if extest is not None:
        select, heads = extest
        pivots.add(ports[select]["bits"][0])
        for scan_in, plain in heads.items():
            plain_net = ports[plain]["bits"][0]
            pivots.add(plain_net)
            bridges[plain_net] = gmod["ports"][scan_in]["bits"][0]
    readers: dict[int, list[str]] = {}
    for name in shell:
        for bits in cmod["cells"][name]["connections"].values():
            for b in mapped(bits):
                if isinstance(b, int):
                    readers.setdefault(b, []).append(name)
    extmux: set[str] = set()
    frontier = list(pivots)
    seen = set(pivots)
    while frontier:
        net = frontier.pop()
        for name in readers.get(net, []):
            if name in extmux:
                continue
            extmux.add(name)
            cell = cmod["cells"][name]
            for pin, bits in cell["connections"].items():
                if pin in _OUTPUT_PINS:
                    for out in mapped(bits):
                        if isinstance(out, int) and out not in seen:
                            seen.add(out)
                            frontier.append(out)
    for name in shell:
        cell = copy.deepcopy(cmod["cells"][name])
        cell["connections"] = {
            pin: mapped(bits) for pin, bits in cell["connections"].items()
        }
        cell.setdefault("attributes", {})[DFT_ATTR] = (
            EXTMUX if name in extmux else SHELL
        )
        cells[SHELL_PREFIX + name] = cell
    netnames: dict[str, Any] = {}
    for name, net in cmod.get("netnames", {}).items():
        netnames[name[len(prefix) :] if name.startswith(prefix) else name] = {
            **net,
            "bits": mapped(net.get("bits")),
        }
    data = {
        "creator": composed.get("creator", "faultflow-composed-block"),
        "modules": {
            top: {
                "attributes": dict(cmod.get("attributes", {})),
                "ports": ports,
                "cells": cells,
                "netnames": netnames,
            }
        },
    }
    return NormalisedBlock(data, bridges)


def composed_entry_extest(
    manifest: Mapping[str, Any],
) -> tuple[str, dict[str, str]] | None:
    """The EXTEST pin and plain head ports scan-compress gave the block, or None."""
    compression = manifest.get("compression")
    if not isinstance(compression, dict) or not compression.get("enabled"):
        return None
    extest = compression.get("extest")
    if not isinstance(extest, dict) or not extest.get("heads"):
        return None
    return str(extest["select"]), {str(k): str(v) for k, v in extest["heads"].items()}
