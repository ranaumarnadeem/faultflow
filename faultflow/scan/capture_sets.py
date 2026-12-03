"""Capture sets: the scan clocks one pattern pulses at its launch and capture.

A tester can't pulse two asynchronous clocks in one capture: where a data path
joins their domains, the flop at its end would take its source flop's old value
or its new one depending on the clocks' skew. So every scan pattern captures in
one capture set: a clock domain, with the clocks a [clocks] group says a tester
pulses together (synchronous), and every other domain no data path joins to them
-- no path, no race, so they capture in the same pulse. Each set is planned once
per campaign from the reduced ATPG view (`capture_crossings`: which domains' flops
a domain's flops reach, through the logic, clock gates' enables and async
controls included), greedily in scan-clock order (`plan_capture_sets`).

With more than one set, the view gets select inputs (`select_ports`): exactly one
set is selected for any values of them (`selected_set`), and a flop of a set not
selected holds its loaded value (faultflow.scan.atpg_view). SAT picks the set that
tests a fault -- UNSAT is then untestable in every set -- and the pattern carries
the set's clocks (ScanPattern.capture_clocks), the only clocks the protocol
pulses at its launch and capture. The load and unload shift every chain: chains
never span two domains, so shifting is safe whatever the clocks."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from faultflow.scan.errors import ScanError

# The view's capture-set select inputs: __cs_sel_0 .. __cs_sel_<n-2>.
CAPTURE_SELECT_PREFIX = "__cs_sel_"
# The view's attribute recording the sets (JSON), when there are several.
CAPTURE_SETS_ATTR = "faultflow_capture_sets"

CaptureSets = tuple[tuple[str, ...], ...]


def plan_capture_sets(
    clock_ports: Sequence[str],
    off_states: Sequence[int],
    groups: Sequence[Sequence[str]],
    crossings: Collection[tuple[str, str]],
) -> CaptureSets:
    """The capture sets of scan clocks `clock_ports` (their off levels
    `off_states`): each [clocks] group (`groups`) and each other clock is a
    domain; a domain joins the first set where no data path (`crossings`: (from
    clock, to clock), either way) joins it to a domain already there, else starts
    a set. Raises ScanError for a group whose clocks idle at different levels --
    a clock idling high captures at its pulse's end, one idling low at its start."""
    order = {port: k for k, port in enumerate(clock_ports)}
    off = dict(zip(clock_ports, off_states))
    domain_of: dict[str, int] = {}
    domains: list[list[str]] = []
    for group in groups:
        members = sorted((p for p in group if p in order), key=order.__getitem__)
        if not members:
            continue
        levels = {int(off.get(p, 0)) for p in members}
        if len(levels) > 1:
            raise ScanError(
                f"[clocks] groups: {', '.join(members)} idle at different levels "
                "([clocks] off): a group's clocks capture together, on one edge"
            )
        for port in members:
            domain_of[port] = len(domains)
        domains.append(members)
    for port in clock_ports:
        if port not in domain_of:
            domain_of[port] = len(domains)
            domains.append([port])
    domains.sort(key=lambda members: order[members[0]])
    domain_of = {port: k for k, members in enumerate(domains) for port in members}
    joined: set[tuple[int, int]] = set()
    for source, target in crossings:
        if source in domain_of and target in domain_of:
            a, b = domain_of[source], domain_of[target]
            if a != b:
                joined |= {(a, b), (b, a)}
    sets: list[list[int]] = []
    for domain in range(len(domains)):
        for chosen in sets:
            if not any((domain, other) in joined for other in chosen):
                chosen.append(domain)
                break
        else:
            sets.append([domain])
    return tuple(
        tuple(sorted((p for d in chosen for p in domains[d]), key=order.__getitem__))
        for chosen in sets
    )


def select_ports(count: int) -> list[str]:
    """The view's select inputs for `count` capture sets: one fewer than the sets
    (none for one)."""
    return [f"{CAPTURE_SELECT_PREFIX}{k}" for k in range(max(count - 1, 0))]


def select_values(index: int, count: int) -> dict[str, bool]:
    """The select inputs' values that pick set `index` of `count`: set k < count-1
    is picked by __cs_sel_k at 1 and every earlier one at 0, the last by all 0."""
    return {port: k == index for k, port in enumerate(select_ports(count))}


def selected_set(values: Mapping[str, bool], count: int) -> int:
    """The set `values` of the select inputs pick (absent ones read 0): the first
    select input at 1, or the last set."""
    for k, port in enumerate(select_ports(count)):
        if values.get(port, False):
            return k
    return count - 1


def capture_crossings(
    core: Any,
    view_path: Path,
    cell_map: Path,
    unsupported: str,
    pseudo_port_map: Mapping[str, Mapping[str, Any]],
    clock_port_of_net: Mapping[int, str],
) -> set[tuple[str, str]]:
    """Each (from clock, to clock) whose flops' outputs reach the other's flops'
    captures in the reduced view at `view_path` (its PPIs to its PPOs, through
    whatever the view puts between: logic, clock gates' enables, async controls)."""
    flops_of: dict[str, list[Mapping[str, Any]]] = {}
    clock_of_ppo: dict[int, str] = {}
    for entry in pseudo_port_map.values():
        clock = clock_port_of_net.get(int(entry["clock_net"]))
        if clock is None:
            raise ScanError(
                f"scan flop {entry.get('original_q_net')} is clocked by no scan clock"
            )
        flops_of.setdefault(clock, []).append(entry)
        if entry.get("ppo_net_id") is not None:
            clock_of_ppo[int(entry["ppo_net_id"])] = clock
    crossings: set[tuple[str, str]] = set()
    for clock, flops in flops_of.items():
        sources = [int(entry["ppi_net_id"]) for entry in flops]
        found = core.combinational_reach(
            str(view_path), str(cell_map), sources, unsupported
        )
        for net in found["observable"]:
            target = clock_of_ppo.get(int(net))
            if target is not None and target != clock:
                crossings.add((clock, target))
    return crossings
