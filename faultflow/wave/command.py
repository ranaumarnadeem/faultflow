"""``ff.py write-vcd`` and ``view-wave``, and the shell's: a waveform of exported scan
patterns, or of a combinational campaign's vectors, with one fault or none.

The pattern of a fault is found by simulating it on the patterns, not by the campaign's
record: compaction may have dropped the one that found it first."""

from __future__ import annotations

import argparse
import fnmatch
import json
import multiprocessing
import os
import shutil
import subprocess
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path
from typing import Any

from faultflow.config import FaultflowConfig
from faultflow.db import CAMPAIGN_TYPE_COMB, connect
from faultflow.netlist.cell_names import FLOP, LATCH
from faultflow.netlist.graph import NetlistGraph, Place
from faultflow.netlist.show import Looker, fault_kind
from faultflow.scan.chain_test import CHAIN_TEST, chain_test
from faultflow.scan.cell_map import resolve_scan_cell_map
from faultflow.scan.errors import ScanError
from faultflow.scan.reports import load_manifest
from faultflow.scan.shift_controls import reset_holds
from faultflow.scan.tester_program import (
    Chip,
    Cycle,
    chip_of,
    cycles,
    pattern_numbers,
    port_bits,
)
from faultflow.scan.timing import Timing, in_ns
from faultflow.wave.signals import POWER_UPS, Shown, Wave, build, buses
from faultflow.wave.trace import (
    TRANSITION,
    Fault,
    Seen,
    Steps,
    failures,
    simulate,
    steps_of,
)
from faultflow.wave.vcd import write_gtkw, write_vcd

VIEWERS = ("gtkwave", "surfer")
FAN_IN_DEPTH = 3
# The core's ids for the nets of a constant 0 and 1 (common/types.hpp).
CONST0_NET, CONST1_NET = -1, -2


class WaveError(RuntimeError):
    """A waveform that can't be made; the message says why."""


# Patterns a search tries by itself before it starts other processes.
_ALONE = 32
_work: Any = None  # what over_patterns' processes run: they are forked with it


def _call(number: int) -> Any:
    return _work(number)


def over_patterns(work: Callable[[int], Any], numbers: Sequence[int]) -> Iterator[Any]:
    """``work`` of each pattern, in order. Many are shared out over processes, forked so
    that they have the netlist already; stop early and they end."""
    global _work
    yield from map(work, numbers[:_ALONE])
    rest = numbers[_ALONE:]
    if not rest:
        return
    workers = min(8, os.cpu_count() or 1)
    if workers == 1 or "fork" not in multiprocessing.get_all_start_methods():
        yield from map(work, rest)
        return
    _work = work
    try:
        with multiprocessing.get_context("fork").Pool(workers) as pool:
            yield from pool.imap(_call, rest, chunksize=4)
    finally:
        _work = None


@dataclass(frozen=True)
class Target:
    """What the waveform is about: a place, and its fault if one is asked for."""

    place: Place | None = None
    site_key: str = ""
    kind: str = ""  # sa0, sa1, str, stf; "" without a fault
    text: str = ""
    status: str = ""  # what the campaign says of it


class Bench:
    """A netlist, its patterns as tester cycles, and the simulator to play them on."""

    def __init__(self, cfg: FaultflowConfig, core: Any, graph: NetlistGraph) -> None:
        self.cfg = cfg
        self.core = core
        self.graph = graph
        self.chip: Chip
        self.cell_map: Path
        self.patterns: list[Any]
        self.source = ""
        self.flops: frozenset[str] = frozenset()  # on the chains
        self.before: list[Cycle] = []  # the chain test, when asked for

    def _index(self) -> None:
        """Compiled nets, by fault site key and by Yosys net."""
        self.sites: dict[str, int] = {}
        self.nets: dict[int, int] = {}
        for row in self.core.list_site_keys(
            str(self.chip.json_path), str(self.cell_map), self.policy
        ):
            compiled = int(row["compiled_net_index"])
            self.sites[str(row["site_key"])] = compiled
            if row["kind"] == "stem":
                self.nets[int(row["yosys_net_id"])] = compiled
        self.key_of = {net: key for key, net in self.sites.items()}
        self.timing = Timing(
            self.cfg.clock_speeds, self.chip.clocks, self.cfg.clock_groups
        )

    @property
    def policy(self) -> str:
        return str(self.cfg.simulation.graph_policy)

    def program(self, numbers: Sequence[int]) -> list[Cycle]:
        raise NotImplementedError

    def launches(self, number: int) -> bool:
        raise NotImplementedError

    def on_a_site(self, target: Target) -> Target:
        """The target at a fault site: a pin that alone reads its net has no branch of
        its own, and is the net's stem."""
        place = target.place
        if target.site_key in self.sites or place is None or place.net is None:
            return target
        return replace(target, site_key=f"net:{self.yosys_net(place.net)}:stem")

    def fault(self, target: Target) -> Fault | None:
        if not target.kind:
            return None
        if target.site_key not in self.sites:
            raise WaveError(
                f"the simulated netlist has no fault site {target.site_key}"
            )
        _, _, site = target.site_key.split(":", 2)
        consumer = site.removeprefix("branch:").rpartition(":")[0]
        return Fault(self.sites[target.site_key], target.kind, consumer in self.flops)

    def play(
        self,
        numbers: Sequence[int],
        nets: Sequence[int],
        fault: Fault | None,
        power_ups: int = 2,
        *,
        until: str | None = None,
        strobes: bool = False,
    ) -> tuple[list[Cycle], Steps, list[bytes], dict[int, int], list[Seen]]:
        """The patterns' cycles, their steps, the values of ``nets`` and of what the
        compares need, each net's column in them, and what fails. ``until``: to the end
        of the last cycle of that phase. ``strobes``: values only where a cycle
        compares, and at both ends of a launch and a capture."""
        program = [*self.before, *(self.program(numbers) if numbers else [])]
        if until is not None:
            last = max(i for i, c in enumerate(program) if c.phase == until)
            program = program[: last + 1]
        steps = steps_of(self.chip, program, self.timing, fault)
        sample: list[bool] = []
        if strobes:
            sample = [False] * len(steps.rows)
            for cycle, first, end in zip(
                program, steps.first, [*steps.first[1:], len(steps.rows)]
            ):
                edges = cycle.phase in ("launch", "capture")
                if edges or any(v is not None for v in cycle.expect.values()):
                    sample[first] = True
                if edges:
                    sample[end - 1] = True
        outputs = {
            port: self.nets[self.output_nets[port]]
            for port in dict.fromkeys(
                p for c in program for p, v in c.expect.items() if v is not None
            )
        }
        place: dict[int, int] = {}
        site = () if fault is None else (fault.net,)
        for net in (*nets, *outputs.values(), *site):
            place.setdefault(net, len(place))
        values = simulate(
            self.core,
            self.chip,
            self.cell_map,
            steps,
            list(place),
            fault,
            self.policy,
            power_ups,
            sample,
        )
        column = {port: place[net] for port, net in outputs.items()}
        failed = failures(
            program,
            steps,
            values,
            column,
            fault,
            place[fault.net] if fault else 0,
            power_ups,
        )
        return program, steps, values, place, failed

    @staticmethod
    def yosys_net(net: int | str) -> int:
        """A net's id: a constant has one too, and an x or z reads 0, as the simulator
        has it."""
        if isinstance(net, int):
            return net
        return CONST1_NET if net == "1" else CONST0_NET

    @cached_property
    def output_nets(self) -> dict[str, int]:
        found = {}
        for port in self.chip.outputs:
            named = self.graph.place(port).net
            assert named is not None
            net = self.yosys_net(named)
            if net in self.nets:
                found[port] = net
        return found

    def first_showing(self, fault: Fault) -> int | None:
        """The first pattern on whose compares the fault shows."""

        def shows(number: int) -> bool:
            # A compared bit rarely depends on the power-up state: one first.
            return all(
                self.play([number], (), fault, k, strobes=True)[4] for k in (1, 2)
            )

        wanted = [
            n
            for n in range(len(self.patterns))
            if fault.kind not in TRANSITION or self.launches(n)
        ]
        for number, found in zip(wanted, over_patterns(shows, wanted)):
            if found:
                return number
        return None


class ScanBench(Bench):
    refuses = "waveforms don't show"

    def __init__(
        self,
        cfg: FaultflowConfig,
        core: Any,
        graph: NetlistGraph,
        manifest: Mapping[str, Any],
        path: Path,
    ) -> None:
        super().__init__(cfg, core, graph)
        self.patterns = json.loads(path.read_text(encoding="utf-8"))
        self.source = str(path)
        self._refuse(manifest)
        self.chip = chip_of(manifest)
        self.cell_map = resolve_scan_cell_map(cfg)
        self.flops = frozenset(f for flops in graph.chains.values() for f in flops)
        # The inputs that must keep the scan flops' resets off while the chains shift.
        self.resets = {
            port: bool(value)
            for port, value in reset_holds(
                self.chip.module, json.loads(self.cell_map.read_text(encoding="utf-8"))
            ).items()
        }
        self._index()

    def _refuse(self, manifest: Mapping[str, Any]) -> None:
        def enabled(key: str) -> bool:
            entry = manifest.get(key)
            return isinstance(entry, Mapping) and bool(entry.get("enabled"))

        for what, present in {
            "scan compression": enabled("compression"),
            "response compaction": enabled("compaction"),
            "launch on shift": any(p.get("launch") == "los" for p in self.patterns),
            "a wrapper's test modes": self.cfg.test_mode != "functional"
            or any(p.get("access") for p in self.patterns),
            "blackboxes": bool(self.cfg.blackbox_instances),
            "the X engine": self.cfg.simulation.engine == "x",
        }.items():
            if present:
                raise WaveError(f"{self.refuses} {what} yet")

    def program(self, numbers: Sequence[int]) -> list[Cycle]:
        """One pattern alone, as FaultFlow grades it, or several as a tester applies
        them, each load unloading the pattern before."""
        chosen = [self.patterns[n] for n in numbers]
        program = cycles(self.chip, chosen, overlap=len(numbers) > 1)
        return [
            replace(
                cycle,
                pattern=numbers[cycle.pattern],
                unloading=(
                    None if cycle.unloading is None else numbers[cycle.unloading]
                ),
            )
            for cycle in program
        ]

    def launches(self, number: int) -> bool:
        return bool(self.patterns[number].get("launch"))

    def add_chain_test(self) -> None:
        self.before = chain_test(
            self.core,
            self.chip,
            self.patterns[0],
            self.cell_map,
            unsupported=self.policy,
        )


class VectorBench(Bench):
    """A combinational campaign's vectors, one cycle each: a transition campaign's are
    pairs, launch then capture at functional speed."""

    def __init__(
        self, cfg: FaultflowConfig, core: Any, graph: NetlistGraph, netlist: Path
    ) -> None:
        super().__init__(cfg, core, graph)
        if cfg.simulation.engine == "x":
            raise WaveError("waveforms don't show the X engine yet")
        if any(row.kind in (FLOP, LATCH) for row in graph.names.rows):
            raise WaveError(
                "the design has flip-flops: scan it, and give the patterns "
                "`sim --scan --export-patterns` writes"
            )
        module = json.loads(netlist.read_text(encoding="utf-8"))["modules"][cfg.top]
        self.chip = Chip(
            top=cfg.top,
            module=module,
            netlist=None,
            instance_prefix="",
            clocks=(),
            scan_enable="",
            scan_ins=(),
            scan_outs=(),
            channel_ins=(),
            channel_bits=(),
            fanout=(),
            chain_lengths={},
            max_chain_length=0,
            json_path=netlist,
        )
        self.cell_map = cfg.cell_lib
        inputs = port_bits(module["ports"], "input")
        with connect(cfg.db_path) as conn:
            rows = conn.execute(
                "SELECT pattern, launch_pattern FROM vectors WHERE run_id = ("
                "SELECT MAX(v.run_id) FROM vectors v JOIN campaigns c "
                "ON c.id = v.campaign_id WHERE c.campaign_type = ?) "
                "ORDER BY vector_index",
                (CAMPAIGN_TYPE_COMB,),
            ).fetchall()
        if not rows:
            raise WaveError("no combinational campaign yet: run sim first")
        if any(len(row["pattern"]) != len(inputs) for row in rows):
            raise WaveError("the campaign's vectors don't fit the netlist's inputs")

        def frame(bits: str) -> dict[str, int]:
            return {name: int(bit) for name, bit in zip(inputs, bits)}

        self.patterns = [
            (frame(r["launch_pattern"]) if r["launch_pattern"] else None, frame(r[0]))
            for r in rows
        ]
        self.source = "the sim campaign"
        self._index()

    def launches(self, number: int) -> bool:
        return self.patterns[number][0] is not None

    def program(self, numbers: Sequence[int]) -> list[Cycle]:
        bare = []
        for number in numbers:
            launch, capture = self.patterns[number]
            if launch is not None:
                bare.append(Cycle(number, "launch", launch, {}, pulse=False))
            bare.append(Cycle(number, "capture", capture, {}, pulse=False))
        # What the campaign compares: every output, with the good machine's value.
        ports = self.output_nets
        steps = steps_of(self.chip, bare, self.timing, None)
        nets = [self.nets[net] for net in ports.values()]
        good = simulate(
            self.core, self.chip, self.cell_map, steps, nets, None, self.policy
        )
        return [
            (
                replace(cycle, expect={p: row[i] & 1 for i, p in enumerate(ports)})
                if cycle.phase == "capture"
                else cycle
            )
            for cycle, row in zip(bare, good)
        ]


# --- what is asked for --------------------------------------------------------------


def target_of(looker: Looker, args: argparse.Namespace) -> tuple[Target, str]:
    """The place and fault asked for, and the campaign a fault's number is of."""
    kinds = [kind for kind in ("sa0", "sa1", "str", "stf") if getattr(args, kind)]
    if args.fault is not None:
        if args.node is not None or kinds:
            raise WaveError("give a fault's number, or a node and its fault type")
        row = looker.fault(args.fault)
        key = str(row["fault_site_key"])
        kind = fault_kind(str(row["fault_type"]), str(row["fault_model"]))
        place = looker.graph.place(looker.place_key(key))
        name = looker.site_name(key)[0]
        text = f"fault {args.fault}, {kind} at {name} ({row['status']})"
        status = str(row["status"]) if row["exclusion"] == "none" else ""
        return Target(place, key, kind, text, status), str(row["campaign_type"])
    if args.node is None:
        if kinds:
            raise WaveError("a fault type needs the node it is at")
        return Target(), ""
    if len(kinds) > 1:
        raise WaveError("one fault at a time")
    place = looker.place(args.node)
    if place.cells or place.net is None:
        raise WaveError(f"{args.node} is no pin or net: name one of the cell's pins")
    net = Bench.yosys_net(place.net)
    key = f"net:{net}:stem"
    if place.pin is not None and not looker.graph.is_output(*place.pin):
        key = f"net:{net}:branch:{place.pin[0]}:{place.pin[1]}"
    kind = kinds[0] if kinds else ""
    return Target(place, key, kind, f"{kind} at {args.node}".strip()), ""


def export_of(cfg: FaultflowConfig, given: Path | None) -> Path | None:
    """The pattern file: the one given, else the last the scan campaign exported."""
    if given is not None:
        if not given.exists():
            raise WaveError(f"exported patterns not found: {given}")
        return Path(given)
    from faultflow.runner.runner import _hash_file

    with connect(cfg.db_path) as conn:
        row = conn.execute(
            "SELECT path, digest FROM scan_exports ORDER BY campaign_id DESC, "
            "rowid DESC LIMIT 1"
        ).fetchone()
    if row is None:
        return None
    path = Path(str(row["path"]))
    if not path.exists() or _hash_file(path) != str(row["digest"]):
        raise WaveError(
            f"{path}, the patterns the campaign exported last, "
            + ("changed since" if path.exists() else "is gone")
            + ": name a file with -patterns"
        )
    return path


def bench_of(
    cfg: FaultflowConfig, graph: NetlistGraph, args: argparse.Namespace, campaign: str
) -> Bench:
    from faultflow.runner.runner import Runner, _load_core

    core = _load_core()
    if core is None or not hasattr(core, "trace_sequence"):
        raise WaveError("waveforms need this version's C++ core: rebuild it")
    path = None if campaign == CAMPAIGN_TYPE_COMB else export_of(cfg, args.patterns)
    if path is not None:
        if not cfg.scan_manifest_path.exists():
            raise WaveError("the design has no scan chains: run scan first")
        return ScanBench(cfg, core, graph, load_manifest(cfg.scan_manifest_path), path)
    if campaign not in ("", CAMPAIGN_TYPE_COMB):
        raise WaveError(
            "the scan campaign exported no patterns: run it with --export-patterns, "
            "or name a file with -patterns"
        )
    netlist = Runner(cfg)._existing_json_netlist()
    assert netlist is not None  # the graph is of it, or of its scanned one
    if cfg.scan_manifest_path.exists() and campaign == "":
        raise WaveError(
            "no exported patterns: run sim --scan with --export-patterns, or name a "
            "file with -patterns"
        )
    return VectorBench(cfg, core, graph, netlist)


# --- which signals --------------------------------------------------------------------


def _shown(bench: Bench, target: Target, args: argparse.Namespace) -> Iterator[Shown]:
    graph, nets = bench.graph, bench.nets

    def one(group: str, net: int, name: str = "") -> Shown:
        if net < 0:
            return Shown(group, f"constant_{-1 - net}", (nets[net],))
        label = graph.driver_name(net)
        name = name or graph.net_name(net)
        return Shown(group, name, (nets[net],), label="" if label == name else label)

    ports = bench.output_nets
    for name, bits, members in buses(list(ports)):
        yield Shown("outputs", name, tuple(nets[ports[m]] for m in members), bits)
    for chain, flops in graph.chains.items():
        ends = [graph.nets_at(f, graph.pins(f, outputs=True)[0])[0] for f in flops]
        yield Shown(
            "chains",
            chain,
            tuple(nets[n] for n in ends if isinstance(n, int)),
            f"[0:{len(ends) - 1}]",
        )
    done: set[int] = set()
    if target.place is not None:
        yield from _around(bench, target, args, one, done)
    for pattern in args.signals:
        found = sorted(
            net
            for net, name in graph.net_names().items()
            if net in nets and _matches(graph, net, name, pattern)
        )
        if not found:
            raise WaveError(f"no net or cell matches {pattern}")
        yield from (one("signals", net) for net in found)
    if args.all_nets:
        yield from (one("nets", net) for net in sorted(nets) if net >= 0)


def _matches(graph: NetlistGraph, net: int, name: str, pattern: str) -> bool:
    glob = pattern.replace("[", "[[]")
    drivers = graph.drivers.get(net, [])
    own = [f"{i}/{p}" for i, p in drivers] + [i for i, _ in drivers]
    short = [graph.pin_name(i, p) for i, p in drivers]
    short += [graph.row(i).name for i, _ in drivers]
    return any(fnmatch.fnmatchcase(n, glob) for n in (name, *own, *short))


def _around(
    bench: Bench,
    target: Target,
    args: argparse.Namespace,
    one: Any,
    done: set[int],
) -> Iterator[Shown]:
    """The place's net, what it reaches up to the flops and outputs, those gates' other
    inputs, and for a node asked for, what drives it."""
    graph, nets = bench.graph, bench.nets
    assert target.place is not None and target.place.net is not None
    net = bench.yosys_net(target.place.net)
    site = bench.sites.get(target.site_key, nets[net])
    if site != nets[net] and target.place.pin is not None:
        # The branch: the stem and its other branches don't have the fault.
        yield Shown("fault_path", "/".join(target.place.pin), (site,))
    yield one("fault_path", net)
    done.add(net)
    gates = []
    for step in graph.fan_out(target.place, depth=args.depth):
        if step.what != "cell" or graph.kind(step.instance) in (FLOP, LATCH):
            continue
        gates.append(step.instance)
        for pin in graph.pins(step.instance, outputs=True):
            for onto in graph.nets_at(step.instance, pin):
                if isinstance(onto, int) and onto in nets and onto not in done:
                    done.add(onto)
                    yield one("fault_path", onto)
    for gate in gates:
        for pin in graph.pins(gate, outputs=False):
            for source in graph.nets_at(gate, pin):
                if isinstance(source, int) and source in nets and source not in done:
                    done.add(source)
                    yield one("side_inputs", source)
    if args.node is None:
        return
    for step in graph.fan_in(target.place, depth=args.depth or FAN_IN_DEPTH):
        if not step.instance or step.what == "port":
            continue
        for pin in graph.pins(step.instance, outputs=False):
            for source in graph.nets_at(step.instance, pin):
                if isinstance(source, int) and source in nets and source not in done:
                    done.add(source)
                    yield one("fan_in", source)


# --- the commands ---------------------------------------------------------------------


def make(cfg: FaultflowConfig, args: argparse.Namespace) -> tuple[str, Path]:
    """Write the waveform: what is in it, and its GTKWave save file."""
    from faultflow.runner.runner import Runner

    if args.depth is not None and args.depth < 1:
        raise WaveError("the depth is 1 or more")
    graph = Runner(cfg).netlist_graph()
    target, campaign = target_of(Looker(graph, cfg.db_path), args)
    bench = bench_of(cfg, graph, args, campaign)
    if not bench.patterns:
        raise WaveError(f"{bench.source} has no patterns")
    target = bench.on_a_site(target)
    fault = bench.fault(target)
    which = ""
    made: Path | None = None
    if args.chain_test:
        if not isinstance(bench, ScanBench):
            raise WaveError("a chain test needs scan chains: run scan first")
        bench.add_chain_test()
    if args.new:
        if fault is None:
            raise WaveError("-new makes a pattern for a fault: name one")
        if args.pattern is not None:
            raise WaveError("-new makes a pattern of its own: leave out -pattern")
        if not isinstance(bench, ScanBench):
            raise WaveError("-new makes scan patterns: scan the design first")
        from faultflow.wave.fresh import fresh_pattern

        manifest = load_manifest(cfg.scan_manifest_path)
        fresh = fresh_pattern(bench, target, fault, manifest)
        numbers = [len(bench.patterns)]
        bench.patterns.append(fresh)
        which = ", made for it"
    elif args.chain_test and args.pattern is None:
        numbers = []
    elif args.pattern is not None:
        numbers = pattern_numbers(args.pattern, len(bench.patterns))
    elif fault is None:
        numbers = [0]
    else:
        # The campaign graded this fault on these very patterns.
        known = args.patterns is None and target.status in ("undetected", "redundant")
        first = None if known else bench.first_showing(fault)
        if first is None:
            raise WaveError(
                f"none of the {len(bench.patterns)} patterns of {bench.source} shows "
                f"{target.text}: name one with -pattern to see what it does there"
            )
        numbers = [first]
        which = f", the first of {len(bench.patterns)} that shows it"
    shown = list(_shown(bench, target, args))
    nets = [net for item in shown for net in item.nets]
    program, steps, values, place, failed = bench.play(numbers, nets, fault, POWER_UPS)
    if fault is None and failed:
        cycle = program[failed[0].cycle]
        raise WaveError(
            f"pattern {cycle.pattern}'s {cycle.phase} expects another value at "
            f"{failed[0].output} than this netlist gives: the patterns are of another"
        )
    wave = build(
        bench.chip,
        program,
        steps,
        values,
        place,
        shown,
        failed,
        faulty=fault is not None,
    )
    start, end = _window(wave, args.phase)
    output = Path(args.output) if args.output else _default_output(cfg, args, numbers)
    what = f"pattern {args_text(numbers)}" if numbers else ""
    if args.new:
        what = "a new pattern"
    if args.chain_test:
        what = f"the chain test{f' and {what}' if what else ''}"
    comment = f"{cfg.top}: {target.text or 'fault-free'}, {what}"
    made = output.with_suffix(".json")
    if args.new and made.exists() and made.samefile(bench.source):
        raise WaveError(
            f"the new pattern goes into {made}, which holds the patterns it is added "
            "to: choose another -o"
        )
    write_vcd(output, wave.signals, start=start, end=end, comment=comment)
    if args.new:
        made.write_text(json.dumps([bench.patterns[-1]]) + "\n", encoding="utf-8")
    save = output.with_suffix(".gtkw")
    write_gtkw(save, output, wave.signals, marker=max(start, min(wave.marker, end)))
    lines = [
        f"waveform written: {output} ({in_ns(end - start)}, "
        f"{len(wave.signals)} signals; GTKWave: {save})",
        f"  {target.text or 'fault-free'}, {what}{which}",
    ]
    if made is not None:
        lines.append(f"  the pattern, as an export of its own: {made}")
    if fault is not None:
        lines.append(f"  {_seen(bench, program, steps, failed)}")
    return "\n".join(lines), save


def args_text(numbers: Sequence[int]) -> str:
    return ",".join(str(n) for n in numbers)


def _default_output(
    cfg: FaultflowConfig, args: argparse.Namespace, numbers: Sequence[int]
) -> Path:
    what = f"fault{args.fault}_" if args.fault is not None else ""
    if args.chain_test:
        what += "chain_test_" if numbers else "chain_test"
    if args.new:
        what += "new"
    elif numbers:
        what += f"pattern{'_'.join(str(n) for n in numbers)}"
    name = f"{what}.vcd"
    return Path(cfg.output_dir) / "waves" / name


def _window(wave: Wave, phases: Sequence[str]) -> tuple[int, int]:
    if not phases:
        return 0, wave.end
    spans = [(a, b) for phase, a, b in wave.spans if phase in phases]
    if not spans:
        there = ", ".join(dict.fromkeys(phase for phase, _, _ in wave.spans))
        raise WaveError(f"the pattern has no {' or '.join(phases)}: it has {there}")
    return min(a for a, _ in spans), max(b for _, b in spans)


def _seen(
    bench: Bench, program: Sequence[Cycle], steps: Steps, failed: Sequence[Seen]
) -> str:
    """Where the fault is first seen: the output, and in an unload the flop whose
    captured bit it is."""
    if not failed:
        return "no compare fails: this doesn't show it"
    first = failed[0]
    cycle = program[first.cycle]
    when = steps.start[first.cycle] + steps.timing[first.cycle].strobe
    where = f"at {first.output}"
    if cycle.phase in ("load", "unload") and first.output in bench.chip.scan_outs:
        index = bench.chip.scan_outs.index(first.output)
        shifted = 0
        while (
            first.cycle - shifted > 0
            and program[first.cycle - shifted - 1].unloading == cycle.unloading
        ):
            shifted += 1
        chain, flops = list(bench.graph.chains.items())[index]
        # A load that is also an unload starts with a decompressor's warm-up, if any;
        # the last flop's bit comes out first.
        if shifted < len(flops):
            at = len(flops) - 1 - shifted
            name = bench.graph.row(flops[at]).name
            where += f", the bit {name} captured ({chain}, place {at})"
    more = f"; {len(failed)} compares fail" if len(failed) > 1 else ""
    if cycle.phase == CHAIN_TEST:
        chain = list(bench.graph.chains)[bench.chip.scan_outs.index(first.output)]
        where += f", the end of {chain}"
    wanted = cycle.expect[first.output]
    return (
        f"first seen in the {cycle.phase}, at {in_ns(when)}, {where}: "
        f"{1 - int(wanted or 0)} for {int(wanted or 0)}{more}"
    )


def write_vcd_command(cfg: FaultflowConfig, args: argparse.Namespace) -> str:
    return make(cfg, args)[0]


def view_wave_command(cfg: FaultflowConfig, args: argparse.Namespace) -> str:
    text, save = make(cfg, args)
    given = args.viewer or cfg.report.wave_viewer
    names = (given,) if given else VIEWERS
    found = next((path for name in names if (path := shutil.which(name))), None)
    if found is None:
        return (
            f"{text}\n  no {' or '.join(names)} on PATH: open it yourself, or name a "
            "viewer with -viewer or [report] wave_viewer"
        )
    # GTKWave takes the save file, which names the VCD; another viewer the VCD.
    opened = save if Path(found).stem == "gtkwave" else save.with_suffix(".vcd")
    if opened.suffix == ".vcd" and args.output:
        opened = Path(args.output)
    subprocess.Popen(
        [found, str(opened)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return f"{text}\n  opened in {Path(found).name}"


COMMANDS: dict[str, Any] = {
    "write-vcd": write_vcd_command,
    "view-wave": view_wave_command,
}


def run(cfg: FaultflowConfig, command: str, args: argparse.Namespace) -> str:
    from faultflow.wave.block import show_block

    try:
        if command == "show-block":
            return show_block(cfg, args)
        return str(COMMANDS[command](cfg, args))
    except ScanError as exc:
        raise WaveError(str(exc)) from exc
