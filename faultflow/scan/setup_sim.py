"""Three-valued simulation of a test setup program (:mod:`faultflow.scan.setup`): what
it leaves in the non-scan flops, whatever state the chip powered up in.

The C++ core is two-valued, by design, and grades a pattern from every flop at 0. A
flop a setup program loads may be tied in the scan view only if the program leaves it
the same value from any power-up state, which no two-valued run from one state shows.
This runs the program with every flop unknown (X) at the start, over the cells that can
reach the flops asked about, step for step as the core runs it (``setup_test_cycles``,
``scan_pattern_sim.cpp``), and reads each flop at the end: known, or X.

A gate's output is known when it is the same for every value of its unknown inputs, by
the core's own gate function (``eval_gate``); a flop's next state likewise, over every
value of its unknown clock levels, clear, preset, enable, scan enable and inputs, by
the core's flop update (``golden_ref_sim.cpp``). That is the usual pessimistic
three-valued simulation: it may call a value X that a closer look would find known,
never the reverse. A literal x or z on a pin is 0, as the core ties it.

A run can carry one stuck-at, active in every step: whether a fault changes what the
program leaves (:func:`changed_by`). :class:`FaultReplay` answers the same for many
faults by evaluating only what each one changes.
"""

from __future__ import annotations

import heapq
import itertools
from dataclasses import dataclass
from functools import cached_property, lru_cache, partial
from typing import Any, Callable, Mapping, Sequence

from faultflow.control_trace import Netlist, one_net
from faultflow.scan.errors import ScanError
from faultflow.scan.setup import SetupCycle, setup_test_cycles

Value = int | None  # 0, 1, or None: unknown

# A stuck-at: (net, the cell reading it and that cell's pin -- a branch -- or None and
# None for the net's stem, value).
Stuck = tuple[int, str | None, str | None, int]

# Bits a literal pin connection carries (the core ties x and z to 0).
_CONSTANTS = {"0": 0, "1": 1, "x": 0, "z": 0}

# An adder's outputs: each its own gate (graph_compiler.cpp, by the cell map's
# logical output name). The half adder's carry is AND2's formula (gate_eval.cpp),
# which eval_gate knows by that name.
_SPLIT = {
    ("ADDF", True): "ADDF",
    ("ADDF", False): "ADDF_CO",
    ("ADDH", True): "ADDH",
    ("ADDH", False): "AND2",
}


@lru_cache(maxsize=None)
def _core() -> Any:
    """The C++ core, found once: each search walks the file system."""
    from faultflow.runner.runner import _load_core

    core = _load_core()
    if core is None:
        raise ScanError("the setup simulation needs the C++ core (eval_gate)")
    return core


@lru_cache(maxsize=None)
def _eval(gate: str, bits: tuple[bool, ...]) -> int:
    return int(_core().eval_gate(gate, list(bits)))


def _join(values: Sequence[Value], fn: Callable[[tuple[int, ...]], int]) -> Value:
    """fn over every value of the unknowns in ``values``: its value if one, else X."""
    free = [i for i, v in enumerate(values) if v is None]
    found: set[int] = set()
    for assignment in itertools.product((0, 1), repeat=len(free)):
        given = dict(zip(free, assignment))
        bits = tuple(given[i] if v is None else int(v) for i, v in enumerate(values))
        found.add(fn(bits))
        if len(found) > 1:
            return None
    return found.pop()


@lru_cache(maxsize=None)
def _gate_value(gate: str, inputs: tuple[Value, ...]) -> Value:
    """A gate's output over every value of its unknown inputs."""
    if gate == "CONST0":
        return 0
    if gate == "CONST1":
        return 1
    return _join(inputs, lambda bits: _eval(gate, tuple(map(bool, bits))))


Pin = tuple[str, Any]  # (pin, the bit on it: a net, or a literal "0"/"1"/"x"/"z")
Reader = Callable[[Pin], Value]  # a flop's view of one of its pins' nets


@dataclass(frozen=True)
class _Gate:
    instance: str
    gate: str
    inputs: tuple[Pin, ...]
    output: int


@dataclass(frozen=True)
class _Control:
    pin: Pin
    active: int
    value: int


@dataclass(frozen=True)
class _Flop:
    instance: str
    q: int
    clock: Pin
    negedge: bool
    data: Pin
    clear: _Control | None
    preset: _Control | None
    conflict: int
    enable: tuple[Pin, int] | None  # (pin, active level)
    scan: tuple[Pin, Pin, int] | None  # (scan in, scan enable, active level)

    @cached_property
    def kind(self) -> _Kind:
        return _Kind(
            negedge=self.negedge,
            clear=(self.clear.active, self.clear.value) if self.clear else None,
            preset=(self.preset.active, self.preset.value) if self.preset else None,
            conflict=self.conflict,
            enable=self.enable[1] if self.enable else None,
            scan=self.scan[2] if self.scan else None,
        )


def _active(spec: Mapping[str, Any]) -> int:
    return 0 if str(spec.get("level", "LOW")).upper() == "LOW" else 1


@dataclass(frozen=True)
class _Kind:
    """What a flop's update depends on besides its pins' values."""

    negedge: bool
    clear: tuple[int, int] | None  # (active level, value)
    preset: tuple[int, int] | None
    conflict: int
    enable: int | None  # active level
    scan: int | None  # active level


@lru_cache(maxsize=None)
def _flop_value(kind: _Kind, operands: tuple[Value, ...]) -> Value:
    """golden_ref_sim.cpp's update_ff_states over every value of the unknown
    ``operands`` (see :func:`_next_state`, which orders them)."""

    def update(bits: tuple[int, ...]) -> int:
        old, clock, data, q, clear, preset, enable, scan_in, scan_en, select = bits
        scanning = kind.scan is not None and scan_en == kind.scan
        cleared = not scanning and kind.clear is not None and clear == kind.clear[0]
        preset_on = (
            not scanning and kind.preset is not None and preset == kind.preset[0]
        )
        if cleared and preset_on:
            return kind.conflict
        if cleared:
            return kind.clear[1] if kind.clear else 0
        if preset_on:
            return kind.preset[1] if kind.preset else 1
        edge = (old, clock) == ((1, 0) if kind.negedge else (0, 1))
        if not edge:
            return q
        if kind.scan is not None and select == kind.scan:
            return scan_in
        if kind.enable is not None and enable != kind.enable:
            return q
        return data

    return _join(operands, update)


def _next_state(flop: _Flop, held: Value, now: Reader, before: Reader | None) -> Value:
    """The flop's next state from ``held``. An edge latches what settled in the step
    before (``before``: D, the scan mux, the enable); clear and preset, and scan
    enable gating them off, act on the step's own values (``now``). Before the first
    step (``before`` None) the core has every net at 0 (run_sequence); a chip has them
    unknown, and so does this."""
    sampled = now if before is None else before
    operands: tuple[Value, ...] = (
        None if before is None else before(flop.clock),
        now(flop.clock),
        sampled(flop.data),
        held,
        now(flop.clear.pin) if flop.clear else 0,
        now(flop.preset.pin) if flop.preset else 0,
        sampled(flop.enable[0]) if flop.enable else 0,
        sampled(flop.scan[0]) if flop.scan else 0,
        now(flop.scan[1]) if flop.scan else 0,
        sampled(flop.scan[1]) if flop.scan else 0,
    )
    return _flop_value(flop.kind, operands)


@dataclass(frozen=True)
class _Step:
    """One step of a recorded run."""

    first: Mapping[int, Value]  # the nets, settled before the flops update
    second: Mapping[int, Value]  # and after
    state: Mapping[str, Value]  # each flop's state after the step


class SetupSimulator:
    """The cells of ``netlist`` that can reach ``targets`` (flop instances), ready to
    simulate setup programs on."""

    def __init__(
        self,
        netlist: Netlist,
        targets: Sequence[str],
        blackbox_instances: Sequence[str] = (),
    ) -> None:
        self.netlist = netlist
        self.targets = tuple(targets)
        boxes = set(blackbox_instances)
        gates: dict[int, _Gate] = {}
        flops: dict[str, _Flop] = {}
        self.x_sources: set[int] = set()
        work: list[int] = []
        seen: set[int] = set()

        def explore(pins: Sequence[Pin]) -> None:
            for _, bit in pins:
                if isinstance(bit, int) and bit not in seen:
                    seen.add(bit)
                    work.append(bit)

        for instance in self.targets:
            flop = self._flop(instance)
            flops[instance] = flop
            explore(self.flop_pins(flop))
        while work:
            net = work.pop()
            if net in netlist.input_net_names:
                continue
            driver = netlist.drivers.get(net)
            if driver is None or driver[0] in boxes:
                self.x_sources.add(net)
                continue
            instance, pin = driver
            entry = netlist.entry(instance)
            kind = entry.get("node_type") if entry is not None else None
            if entry is not None and kind in ("GATE", "CONST"):
                gate = self._gate(instance, pin, entry, net)
                gates[net] = gate
                explore(gate.inputs)
            elif entry is not None and kind == "FF":
                if instance not in flops:
                    flops[instance] = self._flop(instance)
                    explore(self.flop_pins(flops[instance]))
            else:
                self.x_sources.add(net)
        self.flops = tuple(sorted(flops.values(), key=lambda f: f.instance))
        self.gates = self._ordered(gates)
        # Every net the cone reads or drives.
        self.nets = seen | {f.q for f in self.flops}

    def _pin(self, instance: str, pin: str) -> Pin:
        conns = self.netlist.cells[instance].get("connections", {})
        bit = one_net(conns.get(pin))
        if bit is None:
            raise ScanError(f"{instance}.{pin} is not one bit")
        return pin, bit

    def _gate(
        self, instance: str, out_pin: str, entry: Mapping[str, Any], net: int
    ) -> _Gate:
        gate = str(entry.get("gate_type", ""))
        if gate in ("ADDF", "ADDH"):
            logical = {
                str(physical): str(name)
                for name, physical in entry.get("outputs", {}).items()
            }.get(out_pin, out_pin)
            gate = _SPLIT[(gate, logical in ("S", "YS"))]
        inputs = tuple(self._pin(instance, str(p)) for p in entry.get("inputs", []))
        return _Gate(instance, gate, inputs, net)

    def _flop(self, instance: str) -> _Flop:
        entry = self.netlist.entry(instance) or {}
        ff = entry.get("ff")
        if entry.get("node_type") != "FF" or not isinstance(ff, dict):
            raise ScanError(f"{instance} is not a flop the cell map knows")
        q = one_net(
            self.netlist.cells[instance]
            .get("connections", {})
            .get(str(ff.get("output", "Q")))
        )
        if not isinstance(q, int):
            raise ScanError(f"flop {instance} has no single-bit output net")

        def control(kind: str) -> _Control | None:
            spec = ff.get(kind)
            if not isinstance(spec, dict):
                return None
            return _Control(
                self._pin(instance, str(spec["pin"])),
                _active(spec),
                int(spec.get("value", 0 if kind == "clear" else 1)),
            )

        enable = ff.get("enable")
        scan = ff.get("scan")
        return _Flop(
            instance=instance,
            q=q,
            clock=self._pin(instance, str(ff.get("clock", "CLK"))),
            negedge=str(ff.get("trigger", "POSEDGE")).upper() == "NEGEDGE",
            data=self._pin(instance, str(ff.get("data", "D"))),
            clear=control("clear"),
            preset=control("preset"),
            conflict=int(ff.get("clear_preset_conflict_value", 0)),
            enable=(
                (self._pin(instance, str(enable["pin"])), _active(enable))
                if isinstance(enable, dict)
                else None
            ),
            scan=(
                (
                    self._pin(instance, str(scan["in"])),
                    self._pin(instance, str(scan["enable"])),
                    (
                        0
                        if str(scan.get("enable_polarity", "HIGH")).upper() == "LOW"
                        else 1
                    ),
                )
                if isinstance(scan, dict)
                else None
            ),
        )

    @staticmethod
    def flop_pins(flop: _Flop) -> list[Pin]:
        pins = [flop.clock, flop.data]
        for control in (flop.clear, flop.preset):
            if control is not None:
                pins.append(control.pin)
        if flop.enable is not None:
            pins.append(flop.enable[0])
        if flop.scan is not None:
            pins += [flop.scan[0], flop.scan[1]]
        return pins

    @staticmethod
    def _ordered(gates: Mapping[int, _Gate]) -> tuple[_Gate, ...]:
        """The gates, each after every gate driving one of its inputs."""
        pending = {
            net: {b for _, b in g.inputs if isinstance(b, int) and b in gates}
            for net, g in gates.items()
        }
        readers: dict[int, list[int]] = {}
        for net, needs in pending.items():
            for need in needs:
                readers.setdefault(need, []).append(net)
        ready = sorted(net for net, needs in pending.items() if not needs)
        order: list[_Gate] = []
        while ready:
            net = ready.pop()
            order.append(gates[net])
            for reader in readers.get(net, []):
                pending[reader].discard(net)
                if not pending[reader]:
                    ready.append(reader)
        if len(order) != len(gates):
            raise ScanError("the setup simulation found a combinational loop")
        return tuple(order)

    def run(
        self,
        cycles: Sequence[SetupCycle],
        clock_off: Mapping[str, int],
        final: Mapping[str, int],
        fault: Stuck | None = None,
        record: list[_Step] | None = None,
    ) -> tuple[dict[str, Value], set[int]]:
        """Each target flop's value once ``cycles`` have run from an unknown state
        and one step more: the test's first, every scan clock off, each input in
        ``final`` (the test's held inputs) at its value and every other unknown.
        Also every net known at some step (a stuck-at on a net that never is can't
        change a known value). ``clock_off``: each scan clock's off level.
        ``record``: collects every step's values."""
        steps: list[tuple[dict[str, Value], dict[str, int]]] = [
            ({k: v for k, v in inputs.items()}, clocks)
            for inputs, clocks in setup_test_cycles(cycles, clock_off)
        ]
        held: dict[str, Value] = {
            name: None for name in self.netlist.input_net_names.values()
        }
        held.update({name: int(v) for name, v in final.items()})
        steps.append((held, dict(clock_off)))

        stem = branch = None
        if fault is not None:
            net, consumer, pin, stuck = fault
            if consumer is None:
                stem = (net, stuck)
            else:
                branch = (net, consumer, pin, stuck)

        values: dict[int, Value] = {}
        state: dict[str, Value] = {f.instance: None for f in self.flops}
        prev: dict[int, Value] | None = None  # the last step's values; none yet
        known: set[int] = set()
        names = self.netlist.input_net_names

        def read(pin: Pin, instance: str, at: Mapping[int, Value]) -> Value:
            name, bit = pin
            if isinstance(bit, str):
                return _CONSTANTS.get(bit, 0)
            if (
                branch is not None
                and bit == branch[0]
                and instance == branch[1]
                and name == branch[2]
            ):
                return branch[3]
            return at.get(bit)

        def put(net: int, value: Value) -> None:
            values[net] = stem[1] if stem is not None and net == stem[0] else value

        def settle() -> None:
            for flop in self.flops:
                put(flop.q, state[flop.instance])
            for gate in self.gates:
                ins = tuple(read(pin, gate.instance, values) for pin in gate.inputs)
                put(gate.output, _gate_value(gate.gate, ins))
            known.update(net for net in self.nets if values.get(net) is not None)

        def next_state(flop: _Flop) -> Value:
            here = flop.instance
            last = prev
            return _next_state(
                flop,
                state[here],
                lambda pin: read(pin, here, values),
                None if last is None else lambda pin: read(pin, here, last),
            )

        for inputs, clocks in steps:
            given = {**inputs, **clocks}
            for net, name in names.items():
                put(net, given.get(name, 0))
            for net in self.x_sources:
                put(net, None)
            settle()
            first = dict(values) if record is not None else {}
            state = {f.instance: next_state(f) for f in self.flops}
            settle()
            prev = dict(values)
            if record is not None:
                record.append(_Step(first, prev, state))
        return {t: state[t] for t in self.targets}, known


class FaultReplay:
    """A setup program run once without a fault, every step recorded, to answer
    :func:`changed_by` for many stuck-ats. A faulty run differs from the recorded one
    only downstream of its fault, so each step evaluates only the cells reading
    something that differs, and a fault whose net already sits at the stuck value
    costs nothing until it doesn't. ``values`` and ``known`` are the good run's, as
    :meth:`SetupSimulator.run` returns them."""

    def __init__(
        self,
        sim: SetupSimulator,
        cycles: Sequence[SetupCycle],
        clock_off: Mapping[str, int],
        final: Mapping[str, int],
    ) -> None:
        self.sim = sim
        self.steps: list[_Step] = []
        self.values, self.known = sim.run(cycles, clock_off, final, record=self.steps)
        self.flop_index = {f.instance: i for i, f in enumerate(sim.flops)}
        self.gate_readers: dict[int, list[int]] = {}
        self.instance_gates: dict[str, list[int]] = {}
        self.flop_readers: dict[int, list[int]] = {}
        pins: dict[int, set[tuple[str, str]]] = {}
        for index, gate in enumerate(sim.gates):
            self.instance_gates.setdefault(gate.instance, []).append(index)
            for pin, bit in gate.inputs:
                if isinstance(bit, int):
                    self.gate_readers.setdefault(bit, []).append(index)
                    pins.setdefault(bit, set()).add((gate.instance, pin))
        for index, flop in enumerate(sim.flops):
            for pin, bit in sim.flop_pins(flop):
                if isinstance(bit, int):
                    self.flop_readers.setdefault(bit, []).append(index)
                    pins.setdefault(bit, set()).add((flop.instance, pin))
        # A net one pin reads: its stem and that branch change the same values.
        self.sole_reader = {net: min(r) for net, r in pins.items() if len(r) == 1}
        self._changed: dict[Stuck, Mapping[int, Value]] = {}

    def changes(self, fault: Stuck, expected: Mapping[str, Value]) -> bool:
        """Whether ``fault``, active throughout, leaves any flop in ``expected`` at
        another value than that."""
        net, consumer, pin, stuck = fault
        if consumer is not None and self.sole_reader.get(net) == (consumer, pin):
            fault = (net, None, None, stuck)
        diffs = self._changed.get(fault)
        if diffs is None:
            diffs = self._changed[fault] = self._replay(fault)
        last = self.steps[-1].state
        return any(
            diffs.get(self.flop_index[name], last[name]) != value
            for name, value in expected.items()
        )

    def _replay(self, fault: Stuck) -> dict[int, Value]:
        """The flops (by index) the program leaves differently with ``fault``, and
        what it leaves in them."""
        net, consumer, pin, stuck = fault
        active = [
            index
            for index, step in enumerate(self.steps)
            if step.first.get(net) != stuck or step.second.get(net) != stuck
        ]
        if not active:
            return {}
        stem = consumer is None
        gates = self.sim.gates
        flops = self.sim.flops
        branch_gates = () if consumer is None else self.instance_gates.get(consumer, ())
        branch_flop = None if consumer is None else self.flop_index.get(consumer)

        def read(
            at: Pin,
            instance: str,
            diff: Mapping[int, Value],
            good: Mapping[int, Value],
        ) -> Value:
            name, bit = at
            if isinstance(bit, str):
                return _CONSTANTS.get(bit, 0)
            if not stem and bit == net and instance == consumer and name == pin:
                return stuck
            return diff[bit] if bit in diff else good.get(bit)

        def settle(diff: dict[int, Value], good: Mapping[int, Value]) -> None:
            """``diff``: the nets differing from ``good``, from the flops' outputs."""
            if stem:
                if good.get(net) != stuck:
                    diff[net] = stuck
                else:
                    diff.pop(net, None)
            queued = set(branch_gates)
            for changed in diff:
                queued.update(self.gate_readers.get(changed, ()))
            heap = list(queued)
            heapq.heapify(heap)  # gates are in evaluation order
            while heap:
                gate = gates[heapq.heappop(heap)]
                if stem and gate.output == net:
                    continue
                ins = tuple(read(p, gate.instance, diff, good) for p in gate.inputs)
                value = _gate_value(gate.gate, ins)
                if value == good.get(gate.output):
                    continue
                diff[gate.output] = value
                for reader in self.gate_readers.get(gate.output, ()):
                    if reader not in queued:
                        queued.add(reader)
                        heapq.heappush(heap, reader)

        def outputs(
            state: Mapping[int, Value], good: Mapping[int, Value]
        ) -> dict[int, Value]:
            return {
                flops[i].q: v for i, v in state.items() if v != good.get(flops[i].q)
            }

        state: dict[int, Value] = {}  # flop index -> its state, where it differs
        previous: dict[int, Value] = {}  # the last step's differing nets
        for index in range(active[0], len(self.steps)):
            # A branch's flop still samples the step before: one step past the last.
            if index > active[-1] + 1 and not state and not previous:
                break
            step = self.steps[index]
            before = self.steps[index - 1] if index else None
            now = outputs(state, step.first)
            settle(now, step.first)
            updates = set(state)
            for changed in itertools.chain(now, previous):
                updates.update(self.flop_readers.get(changed, ()))
            if branch_flop is not None:
                updates.add(branch_flop)
            updated: dict[int, Value] = {}
            for i in updates:
                flop = flops[i]
                here = flop.instance
                if i in state:
                    held = state[i]
                else:
                    held = None if before is None else before.state[here]
                sampled: Reader | None = None
                if before is not None:
                    sampled = partial(
                        read, instance=here, diff=previous, good=before.second
                    )
                value = _next_state(
                    flop,
                    held,
                    partial(read, instance=here, diff=now, good=step.first),
                    sampled,
                )
                if value != step.state[here]:
                    updated[i] = value
            state = updated
            previous = outputs(state, step.second)
            settle(previous, step.second)
        return state


def changed_by(
    sim: SetupSimulator,
    cycles: Sequence[SetupCycle],
    clock_off: Mapping[str, int],
    final: Mapping[str, int],
    expected: Mapping[str, Value],
    fault: Stuck,
) -> bool:
    """Whether ``fault``, active throughout, changes any target's value from
    ``expected`` (the fault-free run's) -- to the other value, or to unknown."""
    found, _ = sim.run(cycles, clock_off, final, fault)
    return any(found[t] != expected[t] for t in expected)
