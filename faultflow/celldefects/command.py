"""build-cell-defects, check-cell-defects, list-cell-defects and compare-cell-defects,
the same from the command line and the Tcl shell."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import threading
import time
from concurrent.futures import Executor, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from faultflow.celldefects import tables
from faultflow.celldefects.build import METHOD, CellBuild, Limits, shows_count
from faultflow.celldefects.errors import CellDefectError, Skipped
from faultflow.celldefects.library import LibraryCell, pick, read_cell
from faultflow.celldefects.netlist import read_subckt, subckt_names
from faultflow.celldefects.pdks import (
    NGSPICE,
    XYCE,
    MakeModels,
    conditions,
    family,
    models_by_hand,
)
from faultflow.celldefects.spice import SLOT, Bench
from faultflow.external_tools import TOOLS, need_tool, tool_version
from faultflow.pdk.resolve import pdk_root, resolve_library
from faultflow.pdk.roles import library_roles

log = logging.getLogger(__name__)

DEFAULT_ROOT = Path("cell_defects")


@dataclass(frozen=True)
class Defaults:
    """The library a config or the Tcl session is on, when no flag names one."""

    pdk: str | None = None
    library: str | None = None
    pdk_root: Path | None = None


@dataclass(frozen=True)
class Spec:
    """A library at one set of conditions."""

    pdk: str
    library: str
    folder: Path  # the PDK variant's
    netlist: Path
    cell_map: dict[str, Any]
    make_models: MakeModels
    corner: str
    volts: float
    celsius: float
    load: float
    low_below: float
    high_above: float
    short_ohms: float
    reduced_check: bool

    @property
    def name(self) -> str:
        volts = f"{self.volts:.2f}".replace(".", "v")
        sign = "n" if self.celsius < 0 else ""
        return f"{self.corner}_{volts}_{sign}{abs(self.celsius):g}C"


def make_spec(args: argparse.Namespace, defaults: Defaults) -> Spec:
    by_hand = bool(args.netlist or args.models)
    library = args.library or defaults.library
    pdk = args.pdk or defaults.pdk or ("" if not by_hand else "none")
    if not library or not pdk:
        raise CellDefectError("name the library: a PDK and a library of it")
    liberty: Path | None = None
    folder = Path()
    if by_hand:
        if not (args.netlist and args.models and args.cell_map and args.volts):
            raise CellDefectError(
                "a library by hand needs its netlist, its models, its cell map and "
                "the supply voltage"
            )
        netlist, cell_map = Path(args.netlist), Path(args.cell_map)
        make = models_by_hand([Path(m) for m in args.models], args.model_corner)
        corner, reduced = args.corner or args.model_corner or "typical", False
        volts, celsius = args.volts, 25.0
    else:
        root = pdk_root(args.pdk_root or defaults.pdk_root)
        known = family(pdk)
        resolved = resolve_library(pdk, library, root=root)
        liberty, folder = resolved.liberty, root / pdk
        netlist = folder / f"libs.ref/{library}/spice/{library}.spice"
        cell_map, make = Path(args.cell_map or resolved.cell_map), known.models
        corner, reduced = args.corner or known.corner, known.reduced_check
        if args.volts is None or args.temp is None:
            volts, celsius = conditions(liberty)
        volts = args.volts if args.volts is not None else volts
    if args.temp is not None:
        celsius = args.temp
    low = args.low_below if args.low_below is not None else 0.3 * volts
    high = args.high_above if args.high_above is not None else 0.7 * volts
    if not 0 < low < high < volts:
        raise CellDefectError(
            f"0 < low-below ({low:g} V) < high-above ({high:g} V) < the supply "
            f"({volts:g} V) must hold"
        )
    return Spec(
        pdk,
        library,
        folder,
        netlist,
        json.loads(cell_map.read_text(encoding="utf-8")),
        make,
        corner,
        volts,
        celsius,
        args.load,
        float(f"{low:.6g}"),
        float(f"{high:.6g}"),
        args.short_ohms,
        reduced,
    )


_hashes: dict[Path, str] = {}


def _hash(path: Path) -> str:
    if path not in _hashes:
        if not path.exists():
            raise CellDefectError(f"no transistor models at {path}")
        _hashes[path] = hashlib.sha256(path.read_bytes()).hexdigest()
    return _hashes[path]


class SpecBuild:
    """One spec's tables on one simulator, in one folder."""

    def __init__(
        self, spec: Spec, simulator: str, folder: Path, *, reduced: bool = False
    ) -> None:
        self.spec, self.simulator, self.folder = spec, simulator, folder
        self.reduced = reduced
        program = need_tool(simulator, "building defect tables")
        # "ngspice-45 : Circuit level simulation program": the name is enough.
        self.version = tool_version(TOOLS[simulator], program).split(" : ")[0]
        self.roles = library_roles(spec.cell_map)
        role = self.roles["inv"]
        self.inverter = read_subckt(spec.netlist, role.cell)
        self.inverter_pins = role.pins["a"], role.pins["out"]
        self.index: dict[str, Any] = {
            "format": tables.FORMAT,
            "provenance": {
                "method": METHOD,
                "defect_source": "schematic",
                "pdk": spec.pdk,
                "library": spec.library,
                "simulator": self.version,
                "models": "reduced to what both simulators have" if reduced else "full",
                "corner": spec.corner,
                "volts": spec.volts,
                "celsius": spec.celsius,
                "load_farads": spec.load,
                "low_below": spec.low_below,
                "high_above": spec.high_above,
                "short_ohms": spec.short_ohms,
                "slot_seconds": SLOT,
                "input_driver": self.inverter.name,
            },
            "library": [],
            "cells": {},
            "skipped": {},
            "failed": {},
        }

    def open(self, rebuild: bool) -> None:
        """Take up what the folder already has; another spec's tables are refused."""
        if not (self.folder / tables.INDEX).exists():
            return
        old = tables.load_index(self.folder)
        ours = self.index["provenance"]
        changed = [k for k in ours if old["provenance"].get(k) != ours[k]]
        # The same conditions built with another simulator version or method: rebuilt
        # cell by cell, by their keys.
        fixed = [k for k in changed if k not in ("method", "simulator", "input_driver")]
        if fixed and not rebuild:
            raise CellDefectError(
                f"{self.folder} holds tables at another spec ({', '.join(fixed)} "
                "differ): give another name or folder, or rebuild it"
            )
        if not fixed:
            for part in ("library", "cells", "skipped", "failed"):
                self.index[part] = old[part]
            if "checked_with" in old:
                self.index["checked_with"] = old["checked_with"]

    def bench(self, cell: LibraryCell) -> Bench:
        spec = self.spec
        used = sorted(cell.netlist.models | self.inverter.models)
        models = spec.make_models(
            spec.folder, spec.corner, self.simulator, used, self.reduced
        )
        return Bench(
            cell.netlist,
            cell.inputs,
            cell.outputs,
            self.inverter,
            *self.inverter_pins,
            self.simulator,
            models,
            spec.volts,
            spec.celsius,
            spec.load,
            spec.short_ohms,
        )

    def key(self, cell: LibraryCell, bench: Bench) -> str:
        """Everything the cell's table follows from."""
        parts = [
            {k: v for k, v in self.index["provenance"].items() if k != "library"},
            repr(cell),
            repr(self.inverter),
            [_hash(path) for path in bench.models.files],
        ]
        return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()

    def build(self, name: str, cell: LibraryCell, pool: Executor, again: bool) -> bool:
        """The cell's file; False if it was there already."""
        path = self.folder / f"{name}.json"
        bench = self.bench(cell)
        key = self.key(cell, bench)
        entry = self.index["cells"].get(name)
        if not again and path.exists() and entry is not None:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if entry["sha256"] == digest and tables.load(path).get("key") == key:
                return False
        limits = Limits(self.spec.low_below, self.spec.high_above)
        behaviours = CellBuild(cell, bench, limits).table(pool)
        digest = tables.write(
            path,
            {
                "cell": name,
                "inputs": list(cell.inputs),
                "outputs": list(cell.outputs),
                "key": key,
                "behaviours": behaviours,
            },
        )
        self.index["cells"][name] = {
            "file": path.name,
            "sha256": digest,
            "defects": sum(len(b["defects"]) for b in behaviours),
            "rows": sum(
                len(b["defects"]) * (len(b["one"]) + len(b["two"])) for b in behaviours
            ),
        }
        return True

    def save(self) -> None:
        tables.write(self.folder / tables.INDEX, self.index)


def build_cell_defects(args: argparse.Namespace, defaults: Defaults) -> str:
    spec = make_spec(args, defaults)
    check = args.check_with or (XYCE if args.simulator == NGSPICE else NGSPICE)
    if check == args.simulator:
        raise CellDefectError("check with the other simulator, or with none")
    folder = Path(args.out) if args.out else DEFAULT_ROOT / spec.library
    folder = folder / (args.name or spec.name)
    main = SpecBuild(spec, args.simulator, folder)
    builds = [main]
    against = main
    if check != "none":
        # With only a reduced model in common, both simulators run that one.
        for simulator in ((args.simulator, check) if spec.reduced_check else (check,)):
            builds.append(
                SpecBuild(
                    spec,
                    simulator,
                    folder / f"check-{simulator}",
                    reduced=spec.reduced_check,
                )
            )
        if spec.reduced_check:
            against = builds[1]
    for build in builds:
        build.open(args.rebuild)
    core = main.roles.core
    names = subckt_names(spec.netlist)
    prefix = f"{spec.library}__"
    if any(name.startswith(prefix) for name in names):
        names = [name for name in names if name.startswith(prefix)]
    cells: dict[str, LibraryCell] = {}
    skipped: dict[str, str] = {}
    chosen = pick(names, args.cells or [], False)
    for name in chosen:
        try:
            cells[name] = read_cell(spec.cell_map, spec.netlist, name, core)
        except Skipped as exc:
            skipped[name] = str(exc)
    if args.smallest:
        kept = set(pick(list(cells), [], True)) if cells else set()
        skipped.update(
            {n: "only the smallest size was asked for" for n in cells if n not in kept}
        )
        cells = {name: cell for name, cell in cells.items() if name in kept}
    for build in builds:
        index = build.index
        index["library"] = sorted({*index["library"], *chosen})
        index["skipped"].update(
            {n: why for n, why in skipped.items() if n not in index["cells"]}
        )
        for name in cells:
            index["skipped"].pop(name, None)
        if build is not main:
            continue
        if check != "none":
            index["checked_with"] = builds[-1].version
    log.info(
        "defects  %s %s: %d cells, %d skipped -> %s",
        spec.library,
        folder.name,
        len(cells),
        len(skipped),
        folder,
    )
    done, reused = _build_all(cells, builds, against, args)
    return _summary(main.index, folder, done, reused)


def _build_all(
    cells: dict[str, LibraryCell],
    builds: list[SpecBuild],
    against: SpecBuild,
    args: argparse.Namespace,
) -> tuple[int, int]:
    lock = threading.Lock()
    main, count = builds[0], {"done": 0, "reused": 0, "failed": 0}

    def one(name: str) -> None:
        began, new, bad = time.monotonic(), False, ""
        for build in builds:
            try:
                new |= build.build(name, cells[name], pool, args.rebuild)
                with lock:
                    build.index["failed"].pop(name, None)
            except CellDefectError as exc:
                bad = f"{build.simulator}: {exc}"
                with lock:
                    build.index["failed"][name] = str(exc)
                    build.index["cells"].pop(name, None)
        with lock:
            entry = main.index["cells"].get(name)
            other = builds[-1]
            note = ""
            if len(builds) > 1 and entry and not bad:
                found = tables.compare(
                    tables.load(against.folder / f"{name}.json"),
                    tables.load(other.folder / f"{name}.json"),
                )
                entry["check"] = {
                    "rows": found.rows,
                    "differ": found.differ,
                    "clear": found.clear,
                    "defects": list(found.defects),
                }
                note = f", {found.differ} of {found.rows} rows differ"
            count["failed" if bad else "done" if new else "reused"] += 1
            for build in builds:
                build.save()
            at = sum(count.values())
            log.info(
                "defects  %d/%d %s: %s%s  %.0fs",
                at,
                len(cells),
                name,
                bad or (f"{entry['rows']} rows" if entry else "failed"),
                note if new else " (built before)",
                time.monotonic() - began,
            )

    # The simulator runs share one pool; the cells wait in their own, so a big cell's
    # last deck doesn't leave the others idle.
    with (
        ThreadPoolExecutor(args.workers) as pool,
        ThreadPoolExecutor(args.workers) as waiting,
    ):
        # The biggest first, so that none is left to run on its own at the end.
        order = sorted(
            cells,
            key=lambda n: (
                -(4 ** len(cells[n].inputs)) * len(cells[n].netlist.transistors) ** 2,
                n,
            ),
        )
        try:
            list(waiting.map(one, order))
        except BaseException:
            waiting.shutdown(cancel_futures=True)
            pool.shutdown(cancel_futures=True)
            raise
    if not cells:
        for build in builds:
            build.save()
    return count["done"], count["reused"]


def _summary(index: dict[str, Any], folder: Path, done: int, reused: int) -> str:
    cells = index["cells"]
    lines = [
        f"cell defects {index['provenance']['library']} {folder.name}: "
        f"{done} cells built, {reused} already there, {len(index['skipped'])} skipped, "
        f"{len(index['failed'])} failed -> {folder}"
    ]
    checks = [entry["check"] for entry in cells.values() if "check" in entry]
    if checks:
        rows, differ = (sum(c[k] for c in checks) for k in ("rows", "differ"))
        share = 100.0 * differ / rows if rows else 0.0
        lines.append(
            f"  checked with {index['checked_with']}: {differ} of {rows} rows differ "
            f"({share:.2f}%)"
        )
    lines += [
        f"  failed {name}: {why}" for name, why in sorted(index["failed"].items())
    ]
    return "\n".join(lines)


def check_cell_defects(args: argparse.Namespace, defaults: Defaults) -> str:
    folder = Path(args.folder)
    found = tables.problems(folder)
    if found:
        found = [f"{len(found)} problems", *found]
        raise CellDefectError(f"{folder}: " + "\n  ".join(found))
    index = tables.load_index(folder)
    return (
        f"{folder}: {len(index['cells'])} cells good, {len(index['skipped'])} skipped "
        "with a reason"
    )


def list_cell_defects(args: argparse.Namespace, defaults: Defaults) -> str:
    root = Path(args.folder) if args.folder else DEFAULT_ROOT
    found = [
        path.parent
        for path in sorted(root.rglob(tables.INDEX))
        if not path.parent.name.startswith("check-")
    ]
    if not found:
        return f"no defect tables under {root}"
    lines = []
    for folder in found:
        index = tables.load_index(folder)
        about = index["provenance"]
        shows: dict[str, int] = {}
        for entry in index["cells"].values():
            behaviours = tables.load(folder / entry["file"])["behaviours"]
            for kind, count in shows_count(behaviours).items():
                shows[kind] = shows.get(kind, 0) + count
        counted = ", ".join(f"{n} {kind}" for kind, n in sorted(shows.items()))
        when = time.strftime(
            "%Y-%m-%d", time.localtime((folder / tables.INDEX).stat().st_mtime)
        )
        lines.append(
            f"{about['library']} {folder.name}  ({about['corner']}, {about['volts']:g} "
            f"V, {about['celsius']:g} C)\n"
            f"  {len(index['cells'])} cells, {len(index['skipped'])} skipped, "
            f"{len(index['failed'])} failed; {about['simulator']}; {when}\n"
            f"  defects: {counted}\n"
            f"  {folder}"
        )
    return "\n".join(lines)


def compare_cell_defects(args: argparse.Namespace, defaults: Defaults) -> str:
    a, b = Path(args.a), Path(args.b)
    left, right = tables.load_index(a)["cells"], tables.load_index(b)["cells"]
    both = sorted(set(left) & set(right))
    if not both:
        raise CellDefectError(f"{a} and {b} have no cell in common")
    lines, rows, differ, clear = [], 0, 0, 0
    for name in both:
        found = tables.compare(
            tables.load(a / left[name]["file"]), tables.load(b / right[name]["file"])
        )
        rows, differ = rows + found.rows, differ + found.differ
        clear += found.clear
        if found.defects:
            shown = " ".join(found.defects[:6])
            more = (
                f" and {len(found.defects) - 6} more" if len(found.defects) > 6 else ""
            )
            lines.append(
                f"  {name}: {found.differ} of {found.rows} rows: {shown}{more}"
            )
    share = 100.0 * differ / rows if rows else 0.0
    alone = len(set(left) ^ set(right))
    return "\n".join(
        [
            f"{len(both)} cells in both, {alone} in one only: {differ} of {rows} rows "
            f"differ ({share:.2f}%), {clear} of them not close to a voltage limit",
            *lines,
        ]
    )


COMMANDS: dict[str, Callable[[argparse.Namespace, Defaults], str]] = {
    "build-cell-defects": build_cell_defects,
    "check-cell-defects": check_cell_defects,
    "list-cell-defects": list_cell_defects,
    "compare-cell-defects": compare_cell_defects,
}


def run(command: str, args: argparse.Namespace, defaults: Defaults) -> str:
    return COMMANDS[command](args, defaults)
