"""The names of the cells of a design's netlists, kept in its campaign database."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from faultflow.config import FaultflowConfig
from faultflow.netlist.cell_names import (
    CellNames,
    basis_of,
    block_of_instances,
    changed_prefixes,
    load,
    name_cells,
    store,
)
from faultflow.netlist.graph import NetlistGraph
from faultflow.scan.cell_map import resolve_scan_cell_map
from faultflow.scan.stitch import _lookup_cell
from faultflow.scan.tester_program import Chip

log = logging.getLogger(__name__)
_GRAPHS: dict[tuple[Any, ...], NetlistGraph] = {}


def _top(path: Path, top: str) -> dict[str, Any]:
    modules = json.loads(path.read_text(encoding="utf-8"))["modules"]
    return dict(modules[top])


def _tails(
    chip: Chip, manifest: Mapping[str, Any], cell_map: Mapping[str, Any]
) -> set[int]:
    """The nets of the composed chip its chains' last flops drive."""
    nets: set[int] = set()
    for chain in manifest.get("chains", []):
        if not chain.get("cells"):
            continue
        cell = chip.module["cells"][f"{chip.instance_prefix}{chain['cells'][-1]}"]
        found = _lookup_cell(cell_map, str(cell["type"]))
        for pin in (found[1].get("outputs") or {}).values() if found else ():
            nets.update(b for b in cell["connections"].get(pin, []) if type(b) is int)
    return nets


def design_graph(
    conn: sqlite3.Connection,
    cfg: FaultflowConfig,
    netlist: Path,
    *,
    synthesized: Path | None = None,
    chip: Chip | None = None,
    manifest: Mapping[str, Any] | None = None,
) -> NetlistGraph:
    """:func:`design_names`' netlist, indexed. The last two are kept: a shell session
    asks for the same one again and again."""
    stat = netlist.stat()
    chains = (manifest or {}).get("chains", [])
    key = (
        str(netlist.resolve()),
        stat.st_mtime_ns,
        stat.st_size,
        _basis(cfg, synthesized, chip, manifest),
        json.dumps([chain.get("cells", []) for chain in chains]),
    )
    if key not in _GRAPHS:
        names = design_names(
            conn,
            cfg,
            netlist,
            synthesized=synthesized,
            chip=chip,
            manifest=manifest,
        )
        cell_map = json.loads(resolve_scan_cell_map(cfg).read_text(encoding="utf-8"))
        while len(_GRAPHS) > 1:
            del _GRAPHS[next(iter(_GRAPHS))]
        _GRAPHS[key] = NetlistGraph(
            _top(netlist, chip.top if chip else cfg.top),
            cell_map,
            names,
            chains=chains,
            core_prefix=chip.instance_prefix if chip else "",
        )
    return _GRAPHS[key]


def _basis(
    cfg: FaultflowConfig,
    synthesized: Path | None,
    chip: Chip | None,
    manifest: Mapping[str, Any] | None,
) -> str:
    from faultflow.runner.runner import _hash_file

    instances_from = cfg.autombist_manifest
    return basis_of(
        cfg.top,
        _hash_file(synthesized) if synthesized else "",
        _hash_file(cfg.cell_lib),
        sorted(cfg.blackbox_instances),
        _hash_file(instances_from) if instances_from else "",
        [chip.top, chip.instance_prefix] if chip else [],
        (
            [
                chain.get("cells", [])[-1:]
                for chain in (manifest or {}).get("chains", [])
            ]
            if chip
            else []
        ),
    )


def design_names(
    conn: sqlite3.Connection,
    cfg: FaultflowConfig,
    netlist: Path,
    *,
    synthesized: Path | None = None,
    chip: Chip | None = None,
    manifest: Mapping[str, Any] | None = None,
) -> CellNames:
    """The names of ``netlist``'s cells (Yosys JSON): the stored ones, or made and
    stored. ``synthesized``: the netlist whose cells are numbered first. ``chip`` and
    the scan ``manifest``, when ``netlist`` is the chip scan compression or compaction
    composed around the scanned design."""
    from faultflow.runner.runner import _hash_file

    netlist_hash = _hash_file(netlist)
    instances_from = cfg.autombist_manifest
    basis = _basis(cfg, synthesized, chip, manifest)
    stored = load(conn, netlist_hash, basis)
    if stored is not None:
        return CellNames(stored)
    cell_map = json.loads(resolve_scan_cell_map(cfg).read_text(encoding="utf-8"))
    instances: dict[str, str] = {}
    if instances_from is not None:
        from faultflow.integrations.autombist import load_autombist_manifest
        from faultflow.integrations.autombist_coverage import instance_categories

        instances = block_of_instances(
            instance_categories(load_autombist_manifest(instances_from))
        )
    prefix = chip.instance_prefix if chip else ""
    module = _top(netlist, chip.top if chip else cfg.top)
    rows = name_cells(
        module,
        cell_map,
        base=_top(synthesized, cfg.top).get("cells", {}) if synthesized else (),
        blackboxes=set(cfg.blackbox_instances),
        instances=instances,
        core_prefix=prefix,
        scan_outs=_tails(chip, manifest, cell_map) if chip and manifest else (),
    )
    for old, new in changed_prefixes(module, prefix).items():
        if any(row.name.startswith(new) for row in rows):
            log.warning(
                "the netlist has names of its own like %s1: its cells' short names "
                "start with %s instead",
                old,
                new,
            )
    store(conn, netlist_hash, basis, rows)
    return CellNames(rows)
