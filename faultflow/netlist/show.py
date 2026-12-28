"""The commands that look around a design (``ff.py show-cell`` and the shell's
``show_cell``, and the like), each as the data ``--json`` prints and as text.

They read the scanned netlist once there is one, else the synthesized one; with
``chip``, the netlist a tester connects to."""

from __future__ import annotations

import argparse
import fnmatch
import json
import sqlite3
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

from faultflow.config import FaultflowConfig
from faultflow.netlist.cell_names import BLOCKS, KINDS, WRAPPER, CellName
from faultflow.netlist.graph import NetlistGraph, NetlistLookupError, Place, Step

KIND_WORDS = dict(
    zip(KINDS, ("gate", "flip-flop", "latch", "clock gate", "blackbox"), strict=True)
)
SHOWN = 50  # rows, without --limit
Result = tuple[dict[str, Any], str]
# A transition campaign stores a fault as the value the late net still has: slow to rise
# is sa0.
_TRANSITIONS = {"sa0": "str", "sa1": "stf"}


def fault_kind(stored: str, fault_model: str) -> str:
    """A fault's type as a user names it: sa0, sa1, str or stf."""
    kind = stored.lower()
    return _TRANSITIONS.get(kind, kind) if fault_model == "transition" else kind


class Looker:
    """A design's netlist, and its campaign database for the fault commands."""

    def __init__(self, graph: NetlistGraph, db_path: Path) -> None:
        self.graph = graph
        self.db_path = db_path

    def place(self, text: str) -> Place:
        """The place named; a number is a fault's of the latest campaign."""
        if text.isdigit():
            fault = self.fault(int(text))
            return self.graph.place(self.place_key(str(fault["fault_site_key"])))
        return self.graph.place(text)

    # --- cells and chains -----------------------------------------------------------

    def show_cell(self, args: argparse.Namespace) -> Result:
        graph = self.graph
        if args.cell in BLOCKS and args.cell != WRAPPER:
            return self._show_block(args.cell)
        place = self.place(args.cell)
        cells = place.cells or ((place.pin[0],) if place.pin else ())
        if not cells and isinstance(place.net, int):
            cells = tuple(i for i, _ in graph.drivers.get(place.net, []))
        if not cells:
            raise NetlistLookupError(
                f"{args.cell} is a net {graph.driver_name(place.net or 'x')} drives, "
                "no cell"
            )
        rows = [graph.row(instance) for instance in cells]
        data: dict[str, Any] = {
            "name": rows[0].name,
            "block": rows[0].block,
            "cells": [self._cell(row) for row in rows],
        }
        lines = []
        if rows[0].block:
            what, grader = BLOCKS[rows[0].block]
            data["graded_by"] = grader
            lines.append(f"{rows[0].name}: in the {what}, graded by {grader}")
        if len(rows) > 1:
            pins = graph.boundary_pins(rows)
            data["pins"] = {
                pin: self._net_label(graph.nets_at(*at)[0]) for pin, at in pins.items()
            }
            lines.append(
                "  " + ", ".join(f"{pin} on {net}" for pin, net in data["pins"].items())
            )
        for cell in data["cells"]:
            role = f" ({cell['role']})" if cell["role"] else ""
            lines.append(
                f"{cell['name']}{role}  {cell['instance']}  {cell['cell_type']}  "
                f"{KIND_WORDS[cell['kind']]}"
            )
            if "chain" in cell:
                lines.append(f"  on {cell['chain']}, place {cell['chain_place']}")
            lines += _table(
                [(p["pin"], p["role"], p["net"], p["other_end"]) for p in cell["pins"]],
                indent="  ",
            )
        return data, "\n".join(lines)

    def _net_label(self, net: int | str) -> str:
        return self.graph.net_name(net)

    def _cell(self, row: CellName) -> dict[str, Any]:
        graph = self.graph
        pins = []
        for outputs in (False, True):
            for pin in graph.pins(row.instance, outputs=outputs):
                for net in graph.nets_at(row.instance, pin):
                    pins.append(
                        {
                            "pin": pin,
                            "role": graph.role(row.instance, pin),
                            "net": self._net_label(net),
                            "other_end": self._other_end(net, outputs),
                        }
                    )
        cell: dict[str, Any] = {
            "name": row.name,
            "instance": row.instance,
            "cell_type": row.cell_type.lstrip("\\"),
            "kind": row.kind,
            "role": row.role,
            "pins": pins,
        }
        if row.instance in graph.place_in_chain:
            cell["chain"], cell["chain_place"] = graph.place_in_chain[row.instance]
        return cell

    def _other_end(self, net: int | str, drives: bool) -> str:
        graph = self.graph
        if not drives:
            return f"from {graph.driver_name(net)}"
        if isinstance(net, str):
            return ""
        ends = [graph.pin_name(*end) for end in graph.readers.get(net, [])]
        ends += graph.outputs.get(net, [])
        if not ends:
            return "to nothing"
        more = f" and {len(ends) - 3} more" if len(ends) > 3 else ""
        return f"to {', '.join(ends[:3])}{more}"

    def _show_block(self, block: str) -> Result:
        what, grader = BLOCKS[block]
        rows = [row for row in self.graph.names.rows if row.block == block]
        if not rows:
            raise NetlistLookupError(f"the netlist has no {what} ({block})")
        kinds = Counter(row.kind for row in rows)
        counts = {kind: kinds[kind] for kind in KINDS if kinds[kind]}
        data = {"block": block, "what": what, "graded_by": grader, "cells": counts}
        shown = ", ".join(f"{n} x {KIND_WORDS[k]}" for k, n in counts.items())
        return data, f"{block}: {what}, graded by {grader}\n  {shown}"

    def show_chain(self, args: argparse.Namespace) -> Result:
        chains = self.graph.chains
        if not chains:
            raise NetlistLookupError("the design has no scan chains: run scan first")
        if args.chain is None:
            data: dict[str, Any] = {
                "chains": {name: len(flops) for name, flops in chains.items()}
            }
            return data, "\n".join(
                f"{name}  {len(flops)} flops" for name, flops in chains.items()
            )
        if args.chain not in chains:
            raise NetlistLookupError(
                f"no chain {args.chain}: the design has {', '.join(chains)}"
            )
        flops = [self.graph.row(instance) for instance in chains[args.chain]]
        data = {
            "chain": args.chain,
            "flops": [{"name": r.name, "instance": r.instance} for r in flops],
        }
        body = [(str(i), r.name, r.instance) for i, r in enumerate(flops)]
        return data, "\n".join(
            [f"{args.chain}: {len(flops)} flops, scan input first", *_table(body)]
        )

    # --- tracing --------------------------------------------------------------------

    def _expand(self, args: argparse.Namespace) -> list[str]:
        for block in args.expand:
            if block not in BLOCKS:
                raise NetlistLookupError(
                    f"no block {block}: --expand takes {', '.join(BLOCKS)}"
                )
        return list(args.expand)

    def _steps(
        self, args: argparse.Namespace, outward: bool, whole: bool
    ) -> list[Step]:
        if args.depth is not None and args.depth < 1:
            raise NetlistLookupError("the depth is 1 or more")
        trace = self.graph.fan_out if outward else self.graph.fan_in
        return trace(
            self.place(args.place),
            depth=None if whole else args.depth or 1,
            through_ffs=args.through_ffs,
            expand=self._expand(args),
        )

    def fan_in(self, args: argparse.Namespace) -> Result:
        return self._fan(args, outward=False)

    def fan_out(self, args: argparse.Namespace) -> Result:
        return self._fan(args, outward=True)

    def _fan(self, args: argparse.Namespace, *, outward: bool) -> Result:
        steps = self._steps(args, outward, args.all)
        word = "drives" if outward else "is driven by"
        data = {"place": args.place, "steps": [asdict(step) for step in steps]}
        if not steps:
            return data, f"{args.place} {word} nothing"
        return data, "\n".join(
            [f"{args.place} {word}:", *self._steps_table(steps, args.limit)]
        )

    def trace_root(self, args: argparse.Namespace) -> Result:
        args.depth = None
        steps = [s for s in self._steps(args, False, True) if s.end]
        data = {"place": args.place, "roots": [asdict(step) for step in steps]}
        return data, "\n".join(
            [f"{args.place} starts at:", *self._steps_table(steps, args.limit)]
        )

    def trace_path(self, args: argparse.Namespace) -> Result:
        if args.max < 1:
            raise NetlistLookupError("--max is 1 or more")
        start, to = self.place(args.start), self.place(args.to)
        options = {"most": args.max, "through_ffs": args.through_ffs}
        begin, end = args.start, args.to
        paths = self.graph.paths(start, to, **options)
        if not paths:
            paths = self.graph.paths(to, start, **options)
            begin, end = (end, begin) if paths else (begin, end)
        data = {
            "from": begin,
            "to": end,
            "paths": [[asdict(hop) for hop in path] for path in paths],
        }
        if not paths:
            past = "" if args.through_ffs else " (-through_ffs goes on past flops)"
            return data, f"no path between {args.start} and {args.to}{past}"
        lines = []
        for number, path in enumerate(paths, 1):
            count = f"path {number} of {len(paths)}, " if len(paths) > 1 else ""
            lines.append(f"{begin} to {end}: {count}{len(path)} cells")
            lines += _table(
                [
                    (f"{h.name}  {h.in_pin} -> {h.out_pin}", h.cell_type, h.net)
                    for h in path
                ],
                indent="  ",
            )
        return data, "\n".join(lines)

    def _steps_table(self, steps: Sequence[Step], limit: int) -> list[str]:
        lines = _table(
            [
                (
                    str(step.depth),
                    (
                        self.graph.pin_name(step.instance, step.pin)
                        if step.instance and step.pin
                        else step.name
                    ),
                    step.cell_type,
                    "" if step.instance in ("", step.name) else step.instance,
                    f"by {step.net}" if step.net != step.name else "",
                    "(back to the start)" if step.loop else "",
                )
                for step in steps[:limit]
            ],
            indent="  ",
        )
        if len(steps) > limit:
            lines.append(f"  ... {len(steps) - limit} more (--limit)")
        return lines

    # --- faults ---------------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    def fault(self, fault_id: int) -> sqlite3.Row:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT f.*, c.campaign_type, c.fault_model FROM faults f "
                "JOIN campaigns c ON c.id = f.campaign_id WHERE f.id = ?",
                (fault_id,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise NetlistLookupError(f"the database has no fault {fault_id}")
        return row  # type: ignore[no-any-return]

    @staticmethod
    def place_key(key: str) -> str:
        """A scan view's pseudo site stands for the flop it names."""
        return key.split(":", 2)[2] if key.startswith("pseudo:") else key

    def site_name(self, key: str) -> tuple[str, str]:
        """A fault site's place, by the cells' short names and by the netlist's: the
        pin a branch enters, the pin or port that drives a stem."""
        try:
            place = self.graph.place(self.place_key(key))
        except NetlistLookupError:
            return key, key
        if place.cells:
            row = self.graph.row(place.cells[0])
            return row.name, row.instance
        at = place.pin
        if at is None:
            assert place.net is not None
            drivers = (
                self.graph.drivers.get(place.net, []) if type(place.net) is int else []
            )
            if not drivers:
                name = self.graph.driver_name(place.net)
                return name, name
            at = drivers[0]
        return self.graph.pin_name(*at), f"{at[0]}/{at[1]}"

    def list_faults(self, args: argparse.Namespace) -> Result:
        conn = self._connect()
        try:
            wanted = "WHERE campaign_type = ?" if args.campaign else ""
            campaign = conn.execute(
                f"SELECT id, campaign_type, fault_model FROM campaigns {wanted} "
                "ORDER BY id DESC LIMIT 1",
                (args.campaign,) if args.campaign else (),
            ).fetchone()
            if campaign is None:
                kind = f"{args.campaign} " if args.campaign else ""
                raise NetlistLookupError(f"no {kind}campaign yet: run sim first")
            query = (
                "SELECT id, fault_site_key, net_name, lower(fault_type) AS type, "
                "status, exclusion FROM faults WHERE campaign_id = ? "
                "AND collapsed_into IS NULL"
            )
            values: list[Any] = [campaign["id"]]
            if args.status == "excluded":
                query += " AND exclusion != 'none'"
            elif args.status:
                query += " AND status = ? AND exclusion = 'none'"
                values.append(args.status)
            model = str(campaign["fault_model"])
            if args.type:
                stored = [k for k in _TRANSITIONS if fault_kind(k, model) == args.type]
                query += " AND lower(fault_type) = ?"
                values.append(stored[0] if stored else args.type)
            rows = conn.execute(f"{query} ORDER BY id", values).fetchall()
        finally:
            conn.close()
        found: list[dict[str, Any]] = []
        total = 0
        for row in rows:
            # Naming every site to show the first few of 100,000 would be a waste.
            if not args.at and total >= args.limit:
                total += 1
                continue
            place, own = self.site_name(str(row["fault_site_key"]))
            cells = {place.partition("/")[0], own.rpartition("/")[0]}
            if args.at and not any(
                _matches(name, args.at)
                for name in (place, own, row["net_name"], *cells)
            ):
                continue
            total += 1
            if total > args.limit:
                continue
            found.append(
                {
                    "id": int(row["id"]),
                    "place": place,
                    "netlist_place": own,
                    "net": str(row["net_name"]),
                    "type": fault_kind(str(row["type"]), model),
                    "status": str(row["status"]),
                    "exclusion": str(row["exclusion"]),
                }
            )
        data = {
            "campaign": str(campaign["campaign_type"]),
            "total": total,
            "faults": found,
        }
        text = [f"{total} faults of the {campaign['campaign_type']} campaign"]
        text += _table(
            [
                (
                    str(f["id"]),
                    f["place"],
                    f["type"],
                    (
                        f["status"]
                        if f["exclusion"] == "none"
                        else f"{f['exclusion']} (excluded)"
                    ),
                    f["net"],
                )
                for f in found
            ]
        )
        if total > len(found):
            text.append(f"... {total - len(found)} more (--limit)")
        return data, "\n".join(text)

    def show_fault(self, args: argparse.Namespace) -> Result:
        row = self.fault(args.fault)
        key = str(row["fault_site_key"])
        place, own = self.site_name(key)
        conn = self._connect()
        try:
            first = conn.execute(
                "SELECT run_id, vector_index FROM fault_detections WHERE fault_id = ? "
                "ORDER BY run_id, vector_index LIMIT 1",
                (args.fault,),
            ).fetchone()
        finally:
            conn.close()
        data: dict[str, Any] = {
            "id": args.fault,
            "campaign": str(row["campaign_type"]),
            "place": place,
            "netlist_place": own,
            "site_key": key,
            "net": str(row["net_name"]),
            "type": fault_kind(str(row["fault_type"]), str(row["fault_model"])),
            "status": str(row["status"]),
            "exclusion": str(row["exclusion"]),
            "collapsed_into": row["collapsed_into"],
            "first_found": (
                {"run": int(first[0]), "vector": int(first[1])} if first else None
            ),
        }
        lines = [
            f"fault {args.fault}: {data['type']} at {place} ({own}), "
            f"{data['campaign']} campaign",
            f"  site    {key}",
            f"  net     {data['net']}",
            f"  status  {data['status']}",
        ]
        if data["exclusion"] != "none":
            lines.append(f"  excluded  {data['exclusion']}")
        if data["collapsed_into"] is not None:
            lines.append(f"  counted as fault {data['collapsed_into']} (collapsed)")
        rows = self.graph.names.find(place.partition("/")[0])
        if rows and rows[0].block:
            what, grader = BLOCKS[rows[0].block]
            data["graded_by"] = grader
            lines.append(f"  in the {what}, graded by {grader}")
        if first:
            # Not a number in an exported file: compaction picks and renumbers.
            lines.append(
                f"  first found by vector {first[1]} of run {first[0]}, as ATPG made "
                "them, before compaction"
            )
        return data, "\n".join(lines)


def _matches(name: Any, pattern: str) -> bool:
    """A glob in which brackets match themselves: ``data[3]``, ``u_alu*``."""
    return fnmatch.fnmatchcase(str(name), pattern.replace("[", "[[]"))


def _table(rows: Sequence[Sequence[str]], indent: str = "") -> list[str]:
    if not rows:
        return []
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    return [
        (indent + "  ".join(v.ljust(w) for v, w in zip(row, widths))).rstrip()
        for row in rows
    ]


COMMANDS: dict[str, Callable[[Looker, argparse.Namespace], Result]] = {
    "show-cell": Looker.show_cell,
    "show-chain": Looker.show_chain,
    "get-fan-in": Looker.fan_in,
    "get-fan-out": Looker.fan_out,
    "trace-root": Looker.trace_root,
    "trace-path": Looker.trace_path,
    "list-faults": Looker.list_faults,
    "show-fault": Looker.show_fault,
}


def look(cfg: FaultflowConfig, command: str, args: argparse.Namespace) -> str:
    """Run a command: its text, or with ``json`` its data."""
    from faultflow.runner.runner import Runner

    if getattr(args, "limit", 1) < 1:
        raise NetlistLookupError("the limit is 1 or more")
    graph = Runner(cfg).netlist_graph(chip=getattr(args, "chip", False))
    data, text = COMMANDS[command](Looker(graph, cfg.db_path), args)
    return json.dumps(data, indent=2) if args.json else text
