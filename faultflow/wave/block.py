"""``show-block``: where a fault's effect stops in a pattern that misses it, and in a
whole set of them what stops it most.

A pattern is played with the fault as a waveform is (:mod:`faultflow.wave.trace`), and
the good and faulty chip are compared as the capture samples them, gate by gate from the
fault on. A pattern misses a fault for one of these reasons:

- it doesn't activate it: the net already has the stuck value, or, for a transition
  fault, doesn't make the change;
- a gate stops the effect: another input holds its output (*blocked*), or the effect
  comes in by several inputs and cancels (*cancelled*);
- it reaches a flop that doesn't capture it, or a place the tester doesn't compare.

An input *blocks* when the gate's output would show the effect with that input alone the
other way: any one of those named would do. Where no single one does, all the inputs
without the effect are named, which stop it together."""

from __future__ import annotations

import argparse
import json
from collections import Counter, deque
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from faultflow.config import FaultflowConfig
from faultflow.netlist.cell_names import BLACKBOX, BLOCKS, FLOP, LATCH
from faultflow.netlist.show import Looker, table
from faultflow.scan.tester_program import Cycle, pattern_numbers
from faultflow.wave.command import (
    Bench,
    Target,
    WaveError,
    bench_of,
    over_patterns,
    target_of,
)
from faultflow.wave.trace import TRANSITION, Fault

BLOCKED, CANCELLED = "blocked", "cancelled"
CAPTURED, NOT_CAPTURED = "captured", "not captured"
OUTPUT, NOT_COMPARED = "output", "not compared"
# Ends the tester can see the effect at.
SEEN = (CAPTURED, OUTPUT)
SHOWN = 12


@dataclass(frozen=True)
class Stop:
    """Where the effect ends: ``kind``, and ``at``, the pin or port it got to. ``by``: a
    gate's inputs that stop it, each with its value, and ``together`` when no one of
    them does alone. ``depth``: cells from the fault."""

    kind: str
    at: str
    cell_type: str = ""
    by: tuple[tuple[str, int], ...] = ()
    depth: int = 0
    together: bool = False


@dataclass
class Missed:
    """One pattern, for one fault. ``before``: the good value of its net at the launch,
    None without one; ``value``: at the capture. ``passed``: gates the effect went
    through."""

    pattern: int
    active: bool
    before: int | None
    value: int
    detected: bool | None = None
    passed: int = 0
    stops: list[Stop] = field(default_factory=list)


class _Sampled:
    """Every net of the chip at one step, good and faulty."""

    def __init__(self, bench: Bench, row: bytes, place: dict[int, int]) -> None:
        self._bench = bench
        self._row = row
        self._place = place

    def compiled(self, net: int) -> tuple[int, int]:
        byte = self._row[self._place[net]]
        return byte & 1, byte >> 1 & 1

    def net(self, net: int | str) -> tuple[int, int]:
        compiled = self._bench.nets.get(self._bench.yosys_net(net))
        return (0, 0) if compiled is None else self.compiled(compiled)

    def pin(self, instance: str, pin: str) -> tuple[int, int]:
        """An input pin's values: its branch's own, where the net has branches."""
        (net,) = self._bench.graph.nets_at(instance, pin)
        key = f"net:{self._bench.yosys_net(net)}:branch:{instance}:{pin}"
        branch = self._bench.sites.get(key)
        return self.net(net) if branch is None else self.compiled(branch)


def _differs(values: tuple[int, int]) -> bool:
    return values[0] != values[1]


def _compiled(bench: Bench, instance: str, pin: str) -> list[int]:
    """The compiled nets of a cell's pin: its branch's, or its net's."""
    found = []
    for net in bench.graph.nets_at(instance, pin):
        number = bench.yosys_net(net)
        branch = bench.sites.get(f"net:{number}:branch:{instance}:{pin}")
        found += [n for n in (bench.nets.get(number), branch) if n is not None]
    return found


def nets_of(bench: Bench, fault: Fault) -> list[int]:
    """The compiled nets :func:`analyse` reads: every pin of every cell the effect can
    get to before a flop, and the scan flops' outputs. All of them where other flops may
    start the capture off wrong: for a stuck-at with a launch, and for a fault that gets
    to a flop's clock, clear or preset."""
    everything = [*bench.nets.values(), *bench.sites.values()]
    if fault.kind not in TRANSITION and any(
        bench.launches(n) for n in range(len(bench.patterns))
    ):
        return everything
    graph = bench.graph
    place = graph.place(bench.key_of[fault.net])
    found: dict[int, None] = {fault.net: None}
    if isinstance(place.net, int):
        found[bench.nets[place.net]] = None
    for flops in graph.chains.values():
        for flop in flops:
            for pin in graph.pins(flop, outputs=True):
                found.update(dict.fromkeys(_compiled(bench, flop, pin)))
    # Every net the effect may be on: the place's, and each gate's outputs.
    spread = {place.net}
    steps = [
        step.instance
        for step in graph.fan_out(place, depth=None, expand=list(BLOCKS))
        if step.instance in graph.cells
    ]
    for instance in steps:
        if graph.kind(instance) not in (FLOP, LATCH):
            for pin in graph.pins(instance, outputs=True):
                spread.update(graph.nets_at(instance, pin))
    for instance in steps:
        for outputs in (False, True):
            for pin in graph.pins(instance, outputs=outputs):
                found.update(dict.fromkeys(_compiled(bench, instance, pin)))
                if graph.role(instance, pin) in ("clock", "clear", "preset"):
                    if spread.intersection(graph.nets_at(instance, pin)):
                        return everything
    return list(found)


def analyse(
    bench: Bench,
    fault: Fault,
    number: int,
    *,
    whole: bool = True,
    nets: Sequence[int] | None = None,
) -> Missed:
    """What pattern ``number`` does with the fault. ``whole``: to the end of its unload,
    which says whether the tester sees it. ``nets``: :func:`nets_of`, when it is known.
    """
    nets = nets_of(bench, fault) if nets is None else nets
    until = None if whole else "capture"
    program, steps, values, place, failed = bench.play(
        [number], nets, fault, 2 if whole else 1, until=until, strobes=True
    )
    at = next(i for i, c in enumerate(program) if c.phase == "capture")
    last = steps.first[at + 1] if at + 1 < len(steps.first) else len(values)
    settled = _Sampled(bench, values[steps.first[at]], place)
    after = _Sampled(bench, values[last - 1], place)
    value = settled.compiled(fault.net)[0]
    launch = next((i for i, c in enumerate(program) if c.phase == "launch"), None)
    before = None
    if launch is not None:
        before = values[steps.first[launch]][place[fault.net]] & 1
    active = value != fault.stuck
    if fault.kind in TRANSITION:
        active = active and before == fault.stuck
    found = Missed(number, active, before, value, bool(failed) if whole else None)
    if active or (launch is not None and fault.kind not in TRANSITION):
        _follow(bench, fault, program[at], settled, after, found)
    return found


def _follow(
    bench: Bench,
    fault: Fault,
    capture: Cycle,
    settled: _Sampled,
    after: _Sampled,
    found: Missed,
) -> None:
    graph = bench.graph
    front: deque[tuple[int, str, str]] = deque()  # depth, cell, the pin reached
    spread: set[int] = set()
    done: set[str] = set()

    def reach(net: int, depth: int) -> None:
        """A net with the effect: on to what reads it."""
        if net in spread:
            return
        spread.add(net)
        for instance, pin in graph.readers.get(net, []):
            if _differs(settled.pin(instance, pin)):
                front.append((depth + 1, instance, pin))
        for port in graph.outputs.get(net, []):
            compared = capture.expect.get(port) is not None
            found.stops.append(
                Stop(OUTPUT if compared else NOT_COMPARED, port, depth=depth)
            )

    key = bench.key_of[fault.net]
    place = graph.place(key)
    if place.pin is not None:
        front.append((1, *place.pin))  # a branch: its own cell alone
    elif isinstance(place.net, int) and _differs(settled.net(place.net)):
        reach(place.net, 0)
    # A stuck-at acts in the launch too: flops may start the capture off wrong.
    for flops in graph.chains.values():
        for flop in flops:
            for pin in graph.pins(flop, outputs=True):
                for net in graph.nets_at(flop, pin):
                    if isinstance(net, int) and _differs(settled.net(net)):
                        reach(net, 0)
    while front:
        depth, instance, pin = front.popleft()
        if instance in done:
            continue
        done.add(instance)
        row = graph.row(instance)
        cell_type = row.cell_type.lstrip("\\")
        name = graph.pin_name(instance, pin)
        if row.kind in (FLOP, LATCH):
            pins = [
                p
                for p in graph.pins(instance, outputs=False)
                if _differs(settled.pin(instance, p))
            ]
            # In a capture the scan input isn't read.
            if all(graph.role(instance, p) == "scan in" for p in pins):
                continue
            taken = any(
                _differs(after.net(net))
                for p in graph.pins(instance, outputs=True)
                for net in graph.nets_at(instance, p)
            )
            kind = CAPTURED if taken else NOT_CAPTURED
            pin = next(p for p in pins if graph.role(instance, p) != "scan in")
            name = graph.pin_name(instance, pin)
            found.stops.append(Stop(kind, name, cell_type, depth=depth))
            continue
        if row.kind == BLACKBOX:
            found.stops.append(Stop(NOT_COMPARED, name, cell_type, depth=depth))
            continue
        onward = [
            net
            for p in graph.pins(instance, outputs=True)
            for net in graph.nets_at(instance, p)
            if isinstance(net, int) and _differs(settled.net(net))
        ]
        if onward:
            found.passed += 1
            for net in onward:
                reach(net, depth)
            continue
        kind, by, together = _why(bench, instance, settled)
        found.stops.append(Stop(kind, name, cell_type, by, depth, together))


def _why(
    bench: Bench, instance: str, settled: _Sampled
) -> tuple[str, tuple[tuple[str, int], ...], bool]:
    """Why a gate the effect enters doesn't show it."""
    graph = bench.graph
    entry = graph.entry(instance)
    pins = [str(p) for p in entry.get("inputs", [])]
    values = {p: settled.pin(instance, p) for p in pins}
    still = [p for p in pins if not _differs(values[p])]
    arriving = len(pins) - len(still)
    gate = str(entry.get("gate_type", ""))
    single = []
    if gate and entry.get("node_type") == "GATE" and len(entry.get("outputs", {})) == 1:
        for turned in still:
            good, bad = (
                bench.core.eval_gate(
                    gate, [bool(values[p][side]) ^ (p == turned) for p in pins]
                )
                for side in (0, 1)
            )
            if good != bad:
                single.append(turned)
    if arriving > 1 and not single:
        return CANCELLED, (), False
    named = single or still
    by = tuple((graph.pin_name(instance, p), values[p][0]) for p in named)
    return BLOCKED, by, not single and len(by) > 1


# --- the command ----------------------------------------------------------------------


def _sentence(stop: Stop) -> str:
    if stop.kind == BLOCKED:
        word = " and " if stop.together else ", or "
        by = word.join(f"{pin} is {value}" for pin, value in stop.by)
        return f"blocked: {by}" if by else "blocked"
    return {
        CANCELLED: "cancelled: the effect comes in by several inputs",
        CAPTURED: "captured",
        NOT_CAPTURED: "not captured: its clock, enable, set or reset",
        OUTPUT: "an output the tester compares",
        NOT_COMPARED: "the tester doesn't compare it",
    }[stop.kind]


def _gates(count: int) -> str:
    return f"{count} gate{'' if count == 1 else 's'}"


def _activation(fault: Fault, missed: Missed) -> str:
    if fault.kind in TRANSITION:
        change = "rise" if fault.kind == "str" else "fall"
        if missed.before is None:
            return "not activated: the pattern has no launch"
        values = f"{missed.before} at the launch, {missed.value} at the capture"
        if missed.active:
            return f"activated: the net does {change} ({values})"
        return f"not activated: the net doesn't {change} ({values})"
    if missed.active:
        return f"activated: the net is {missed.value}, faulty {fault.stuck}"
    return f"not activated: the net is {missed.value} anyway"


def _one(
    target: Target, fault: Fault, missed: Missed, limit: int
) -> tuple[dict[str, Any], str]:
    data = asdict(missed)
    verdict = "detected" if missed.detected else "not detected"
    lines = [f"{target.text}, pattern {missed.pattern}: {verdict}"]
    lines.append(f"  {_activation(fault, missed)}")
    if missed.passed:
        lines.append(f"  its effect passes {_gates(missed.passed)}")
    stops = sorted(missed.stops, key=lambda s: (s.kind not in SEEN, s.depth))
    if not missed.active and stops:
        lines.append("  but it acts in the launch, and changes what is captured from")
    if missed.active and not stops:
        lines.append("  nothing reads its net")
    lines += table(
        [(s.at, s.cell_type, _sentence(s)) for s in stops[:limit]], indent="  "
    )
    if len(stops) > limit:
        lines.append(f"  ... {len(stops) - limit} more (--limit)")
    if missed.detected and not any(s.kind in SEEN for s in stops):
        lines.append("  the tester sees it as the scan chains shift out")
    if missed.detected is False and any(s.kind in SEEN for s in stops):
        lines.append(
            "  captured, but the tester doesn't compare that bit, or the fault changes "
            "it back on its way out"
        )
    return data, "\n".join(lines)


def _many(
    target: Target, fault: Fault, found: Sequence[Missed], limit: int
) -> tuple[dict[str, Any], str]:
    active = [m for m in found if m.active]
    seen = [m for m in found if any(s.kind in SEEN for s in m.stops)]
    # A gate counts once a pattern, however many ways in the effect has.
    reasons: Counter[tuple[str, str, str]] = Counter()
    for missed in found:
        # In the order found: a set's would change from run to run.
        reasons.update(
            dict.fromkeys(
                (s.at, s.cell_type, _sentence(s))
                for s in missed.stops
                if s.kind not in SEEN
            ).keys()
        )
    farthest = max(found, key=lambda m: (m.active, m.passed))
    ranked = reasons.most_common()
    data = {
        "patterns": len(found),
        "activated": len(active),
        "reach_a_compared_place": [m.pattern for m in seen],
        "farthest": {"pattern": farthest.pattern, "gates": farthest.passed},
        "stops": [
            {"at": at, "cell_type": kind, "why": why, "patterns": count}
            for (at, kind, why), count in ranked
        ],
    }
    lines = [f"{target.text}, over {len(found)} patterns"]
    change = {"str": "make the net rise", "stf": "make the net fall"}
    what = change.get(fault.kind, f"set the net to {1 - fault.stuck}")
    lines.append(f"  {len(active)} of them activate it ({what})")
    if active:
        lines.append(
            f"  its effect gets farthest in pattern {farthest.pattern}, past "
            f"{_gates(farthest.passed)}"
            if farthest.passed
            else "  its effect passes no gate in any"
        )
    if seen:
        some = ", ".join(str(m.pattern) for m in seen[:5])
        more = "" if len(seen) <= 5 else f" and {len(seen) - 5} more"
        lines.append(f"  a flop captures it, or an output shows it, in {some}{more}")
    if ranked:
        lines.append("  what stops it, by the patterns it does in:")
        lines += table(
            [(str(count), at, kind, why) for (at, kind, why), count in ranked[:limit]],
            indent="    ",
        )
        if len(ranked) > limit:
            lines.append(f"    ... {len(ranked) - limit} more (--limit)")
    return data, "\n".join(lines)


def show_block(cfg: FaultflowConfig, args: argparse.Namespace) -> str:
    from faultflow.runner.runner import Runner

    if args.limit < 1:
        raise WaveError("the limit is 1 or more")
    graph = Runner(cfg).netlist_graph()
    target, campaign = target_of(Looker(graph, cfg.db_path), args)
    if not target.kind:
        raise WaveError(
            "name a fault: its number, or a node with -sa0, -sa1, -str, -stf"
        )
    bench = bench_of(cfg, graph, args, campaign)
    target = bench.on_a_site(target)
    fault = bench.fault(target)
    assert fault is not None
    note = ""
    if target.status == "redundant":
        note = (
            "the campaign proved that no pattern can detect this fault; what follows "
            "is what its patterns do"
        )
    if args.pattern is not None:
        numbers = pattern_numbers(args.pattern, len(bench.patterns))
        results = [
            _one(target, fault, analyse(bench, fault, n), args.limit) for n in numbers
        ]
        data: Any = [r[0] for r in results]
        text = "\n".join(r[1] for r in results)
    else:
        nets = nets_of(bench, fault)
        found = list(
            over_patterns(
                lambda n: analyse(bench, fault, n, whole=False, nets=nets),
                range(len(bench.patterns)),
            )
        )
        if not found:
            raise WaveError(f"{bench.source} has no patterns")
        data, text = _many(target, fault, found, args.limit)
    if args.json:
        given = {"fault": target.text, "redundant": bool(note)}
        return json.dumps({**given, "result": data}, indent=2)
    return f"{note}\n{text}" if note else text
