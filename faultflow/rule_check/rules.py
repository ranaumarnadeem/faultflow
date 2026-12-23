"""DFT rule set. Each rule reads the structural NetlistFacts (and, when present,
the scan manifest) and returns Violations. New structural rules live here;
scan-chain rules reuse the existing `check_scan_structure`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from faultflow.control_trace import port_bits
from faultflow.rule_check.facts import CellFact, NetlistFacts, build_netlist_facts
from faultflow.rule_check.model import RuleCheckReport, Severity, Violation
from faultflow.scan.stitch import _load_json, _top_module


@dataclass(frozen=True)
class ClockRoots:
    """Each flop clock net's root, as scan stitching traces it
    (faultflow.scan.clock_gates.clock_path, with [scan] hold): the input port
    net it reaches, or the net itself when it reaches none; and each cell on the
    paths with the net it passes on rather than reads as data. The cell a path stops
    at passes nothing on: it makes the clock, from what it reads."""

    root: dict[int, int] = field(default_factory=dict)
    passes: frozenset[tuple[str, int]] = frozenset()
    # Every net on the paths, the flop pins' to the roots: each one is a clock.
    nets: frozenset[int] = frozenset()

    def of(self, net: int) -> int:
        return self.root.get(net, net)


def clock_roots(
    module: dict[str, Any],
    cell_map: dict[str, Any],
    facts: NetlistFacts,
    holds: Mapping[str, int] | None = None,
) -> ClockRoots:
    from faultflow.control_trace import Netlist
    from faultflow.scan.clock_gates import clock_gates, clock_path

    netlist = Netlist(module, cell_map)
    gates = clock_gates(module, cell_map)
    root: dict[int, int] = {}
    passes: set[tuple[str, int]] = set()
    nets: set[int] = set()
    for net in facts.clock_nets:
        found = clock_path(net, gates, netlist, holds)
        nets.update(found.nets)
        if isinstance(found.root, int) and found.root in facts.pis:
            root[net] = found.root
        passes.update(
            (netlist.drivers[on][0], source)
            for on, source in zip(found.nets, found.nets[1:])
            if on in netlist.drivers
        )
    return ClockRoots(root, frozenset(passes), frozenset(nets))


def _cell_index(facts: NetlistFacts) -> dict[str, CellFact]:
    return {c.instance: c for c in facts.cells}


def _net(facts: NetlistFacts, net: int) -> str:
    return f"{facts.net_name(net)} (net {net})"


# --- CLK003: informational — multi-clock is fully supported ---
def rule_multiple_clock_domains(
    facts: NetlistFacts, roots: ClockRoots
) -> list[Violation]:
    domains = {roots.of(n) for n in facts.clock_nets}
    if len(domains) <= 1:
        return []
    ff_per_domain: dict[int, int] = {n: 0 for n in domains}
    for cell in facts.cells:
        if cell.is_ff and cell.clock_net is not None:
            ff_per_domain[roots.of(cell.clock_net)] += 1

    def _dom(n: int) -> str:
        count = ff_per_domain[n]
        label = "FF" if count == 1 else "FFs"
        return f"{facts.net_name(n)} ({count} {label})"

    domain_strs = ", ".join(_dom(n) for n in sorted(domains))
    return [
        Violation(
            "CLK003",
            Severity.INFO,
            "multiple clock domains",
            f"design has {len(domains)} clock domains: {domain_strs}; "
            "stuck-at, scan ATPG, and per-domain at-speed transition are supported",
        )
    ]


# --- CLK004: informational — FF->FF cross-domain data paths ---
def rule_cross_domain_data_paths(
    facts: NetlistFacts,
    roots: ClockRoots,
    grouped: Mapping[int, int] | None = None,
) -> list[Violation]:
    """FF->FF paths between clock domains: the two capture in separate patterns
    (faultflow.scan.capture_sets), and a transition fault such a path alone tests
    is excluded_cross_domain. `grouped`: a clock root net -> its [clocks]
    group's first root net; a group is one domain."""
    group_of = dict(grouped or {})

    def domain(net: int) -> int:
        root = roots.of(net)
        return group_of.get(root, root)

    if len({domain(n) for n in facts.clock_nets}) <= 1:
        return []
    cell_by_inst: dict[str, CellFact] = {c.instance: c for c in facts.cells}

    def _ff_d_reachable(start_net: int) -> set[tuple[str, str]]:
        visited: set[int] = set()
        worklist = [start_net]
        reached: set[tuple[str, str]] = set()
        while worklist:
            net = worklist.pop()
            if net in visited:
                continue
            visited.add(net)
            for sink_inst, sink_pin in facts.sinks_of.get(net, []):
                sink = cell_by_inst.get(sink_inst)
                if sink is None:
                    continue
                if sink.is_ff:
                    if sink_pin != sink.clock_pin:
                        reached.add((sink_inst, sink_pin))
                else:
                    worklist.extend(sink.outputs.values())
        return reached

    seen: set[tuple[str, str]] = set()
    cross_pairs: list[tuple[str, str]] = []
    for cell in facts.cells:
        if not cell.is_ff:
            continue
        for q_net in cell.outputs.values():
            for dst_inst, _pin in _ff_d_reachable(q_net):
                dst = cell_by_inst.get(dst_inst)
                if dst is None or not dst.is_ff:
                    continue
                if dst.clock_net is None or cell.clock_net is None:
                    continue
                if domain(dst.clock_net) != domain(cell.clock_net):
                    pair = (cell.instance, dst_inst)
                    if pair not in seen:
                        seen.add(pair)
                        cross_pairs.append(pair)

    if not cross_pairs:
        return []

    def _pair_str(src: str, dst: str) -> str:
        return f"{src}->{dst}"

    pair_strs = ", ".join(_pair_str(s, d) for s, d in sorted(cross_pairs))
    return [
        Violation(
            "CLK004",
            Severity.INFO,
            "cross-domain data paths",
            f"{len(cross_pairs)} cross-domain FF->FF data path(s): {pair_strs}; "
            "the domains capture in separate patterns, and a transition fault "
            "only such a path tests is excluded_cross_domain ([clocks] groups "
            "pulses synchronous clocks together)",
        )
    ]


# --- CLK001: every FF clock must be controllable from a primary input ---
def rule_uncontrollable_clock(
    facts: NetlistFacts, roots: ClockRoots
) -> list[Violation]:
    out: list[Violation] = []
    for clock_net in sorted(facts.clock_nets):
        if roots.of(clock_net) in facts.pis:
            continue
        drv = facts.driver_of.get(clock_net)
        src = f"driven by {drv[0]}" if drv else "undriven internal net"
        out.append(
            Violation(
                "CLK001",
                Severity.ERROR,
                "uncontrollable clock",
                f"clock {_net(facts, clock_net)} is not controllable from a PI "
                f"({src}); the scan/capture protocol cannot pulse it",
            )
        )
    for instance, how in sorted(facts.unclocked):
        out.append(
            Violation(
                "CLK001",
                Severity.ERROR,
                "uncontrollable clock",
                f"flop {instance}'s clock pin is {how}; the scan/capture protocol "
                "cannot pulse it",
            )
        )
    return out


# --- CLK002: a clock net must not also be consumed as data/logic ---
def rule_clock_as_data(facts: NetlistFacts, roots: ClockRoots) -> list[Violation]:
    cells = _cell_index(facts)
    out: list[Violation] = []
    # The flops' clock pins' nets and every net upstream on their clock paths (a
    # clock gate's, an inverter's input): a data read of the root is one too.
    for clock_net in sorted(facts.clock_nets | roots.nets):
        for inst, pin in facts.sinks_of.get(clock_net, []):
            cell = cells.get(inst)
            if cell is None:
                continue
            if cell.is_ff and pin == cell.clock_pin:
                continue  # legitimate clock use
            if cell.is_buffer or (inst, clock_net) in roots.passes:
                continue  # clock distribution: a buffer, a held clock mux
            out.append(
                Violation(
                    "CLK002",
                    Severity.WARNING,
                    "clock-as-data",
                    f"clock {_net(facts, clock_net)} also drives data pin "
                    f"{inst}.{pin} ({cell.cell_type})",
                )
            )
    return out


# --- NET001: every net has exactly one driver (no bus contention) ---
def rule_multi_driver(facts: NetlistFacts) -> list[Violation]:
    out: list[Violation] = []
    for net, drivers in sorted(facts.multi_driven.items()):
        out.append(
            Violation(
                "NET001",
                Severity.ERROR,
                "multi-driver net",
                f"net {_net(facts, net)} is driven by {len(drivers)} cells: "
                + ", ".join(drivers),
            )
        )
    return out


# --- STRUCT001: no combinational feedback loop ---
def _find_comb_cycle(facts: NetlistFacts) -> list[int] | None:
    adj: dict[int, list[int]] = {}
    for cell in facts.cells:
        if cell.is_ff:
            continue  # FF Q is state, not a combinational dependency
        for inet in cell.inputs.values():
            for onet in cell.outputs.values():
                if inet == onet:
                    continue
                adj.setdefault(inet, []).append(onet)
    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[int, int] = {}
    for root in list(adj.keys()):
        if color.get(root, WHITE) != WHITE:
            continue
        stack: list[tuple[int, int]] = [(root, 0)]
        path: list[int] = []
        color[root] = GRAY
        path.append(root)
        while stack:
            node, idx = stack[-1]
            succs = adj.get(node, [])
            if idx < len(succs):
                stack[-1] = (node, idx + 1)
                nxt = succs[idx]
                c = color.get(nxt, WHITE)
                if c == GRAY:
                    start = path.index(nxt)
                    return path[start:] + [nxt]
                if c == WHITE:
                    color[nxt] = GRAY
                    path.append(nxt)
                    stack.append((nxt, 0))
            else:
                color[node] = BLACK
                stack.pop()
                if path and path[-1] == node:
                    path.pop()
    return None


def rule_combinational_feedback(facts: NetlistFacts) -> list[Violation]:
    cycle = _find_comb_cycle(facts)
    if cycle is None:
        return []
    chain = " -> ".join(facts.net_name(n) for n in cycle)
    return [
        Violation(
            "STRUCT001",
            Severity.ERROR,
            "combinational feedback loop",
            f"combinational cycle through nets: {chain}",
        )
    ]


# --- Scan-chain rules: reuse the existing structural checks + FF eligibility ---
def rules_scan(manifest: dict[str, Any]) -> list[Violation]:
    from faultflow.scan.checks import check_scan_structure

    out: list[Violation] = []
    try:
        result = check_scan_structure(manifest)
    except Exception as exc:  # defensive: a malformed manifest is itself a finding
        return [
            Violation(
                "SCAN001",
                Severity.ERROR,
                "scan structure",
                f"scan structural check failed: {exc}",
            )
        ]
    for err in result.errors:
        out.append(Violation("SCAN001", Severity.ERROR, "scan structure", err))
    for warn in result.warnings:
        out.append(Violation("SCAN001", Severity.WARNING, "scan structure", warn))

    ineligible = manifest.get("ineligible_ffs", [])
    if isinstance(ineligible, list):
        for ff in ineligible:
            if not isinstance(ff, dict):
                continue
            if ff.get("reason") == "nonscan_policy":
                # Left out of scan on purpose ([scan] nonscan_cells): not a defect.
                out.append(
                    Violation(
                        "SCAN011",
                        Severity.INFO,
                        "non-scan by policy",
                        f"FF {ff.get('instance')} ({ff.get('cell_type')}) is left out "
                        "of scan by [scan] nonscan_cells",
                    )
                )
                continue
            out.append(
                Violation(
                    "SCAN010",
                    Severity.WARNING,
                    "non-scannable FF",
                    f"FF {ff.get('instance')} ({ff.get('cell_type')}) is not "
                    f"scannable: {ff.get('reason')}",
                )
            )
    return out


# --- COMP001: scan compression structural check ---
def rules_compression(manifest: dict[str, Any], cell_map_json: Path) -> list[Violation]:
    """Simulates the synthesized decompressor symbolically over GF(2) and requires
    every chain's scan-in at every shift to be the continuous model's -- see
    faultflow.scan.decompressor_check.check_composed_decompressor. No-op
    (returns []) when compression is absent/disabled in the manifest.
    """
    from faultflow.scan.decompressor_check import check_composed_decompressor

    try:
        result = check_composed_decompressor(manifest, cell_map_json)
    except Exception as exc:  # defensive: a malformed manifest is itself a finding
        return [
            Violation(
                "COMP001",
                Severity.ERROR,
                "compression structure",
                f"compression structural check failed: {exc}",
            )
        ]
    out: list[Violation] = []
    for err in result.errors:
        out.append(Violation("COMP001", Severity.ERROR, "compression structure", err))
    return out


# --- COMP002: scan compaction (space compactor) structural check ---
def rules_compaction(
    manifest: dict[str, Any], cell_map_json: Path | None = None
) -> list[Violation]:
    """Re-derives the static XOR-tree compactor's fanout structure from the
    synthesized netlist and diffs it against the manifest -- see
    faultflow.scan.compaction_checks.check_compaction_structure for the
    algorithm. Unlike COMP001, this check covers the compactor completely
    (no register/feedback structure to defer). No-op (returns []) when
    compaction is absent/disabled in the manifest.
    """
    from faultflow.scan.compaction_checks import check_compaction_structure

    try:
        result = check_compaction_structure(manifest, cell_map_json)
    except Exception as exc:  # defensive: a malformed manifest is itself a finding
        return [
            Violation(
                "COMP002",
                Severity.ERROR,
                "compaction structure",
                f"compaction structural check failed: {exc}",
            )
        ]
    out: list[Violation] = []
    for err in result.errors:
        out.append(Violation("COMP002", Severity.ERROR, "compaction structure", err))
    for warn in result.warnings:
        out.append(Violation("COMP002", Severity.WARNING, "compaction structure", warn))
    return out


def run_rule_check(
    netlist_json: Path,
    cell_map_json: Path,
    top: str,
    manifest: dict[str, Any] | None = None,
    holds: Mapping[str, int] | None = None,
    groups: Sequence[Sequence[str]] = (),
) -> RuleCheckReport:
    """``holds``: [scan] hold, the inputs a scan test holds -- a clock mux or
    gate they keep passing a clock on is part of its path, as stitching sees it.
    ``groups``: [clocks] groups, clock ports a tester pulses together."""
    cell_map = _load_json(cell_map_json)
    _, module = _top_module(_load_json(netlist_json), top)
    facts = build_netlist_facts(module, cell_map, top)
    roots = clock_roots(module, cell_map, facts, holds)
    net_of = dict(port_bits(module, "input"))  # input bit name -> net
    grouped: dict[int, int] = {}
    for group in groups:
        nets = [net_of[name] for name in group if name in net_of]
        for net in nets:
            grouped[net] = nets[0]
    report = RuleCheckReport(top=top)
    report.violations.extend(rule_multiple_clock_domains(facts, roots))
    report.violations.extend(rule_cross_domain_data_paths(facts, roots, grouped))
    report.violations.extend(rule_uncontrollable_clock(facts, roots))
    report.violations.extend(rule_clock_as_data(facts, roots))
    report.violations.extend(rule_multi_driver(facts))
    report.violations.extend(rule_combinational_feedback(facts))
    if manifest is not None:
        report.violations.extend(rules_scan(manifest))
        report.violations.extend(rules_compression(manifest, cell_map_json))
        report.violations.extend(rules_compaction(manifest, cell_map_json))
    return report
