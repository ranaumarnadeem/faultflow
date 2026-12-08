"""FaultReplay (faultflow.scan.setup_sim) replays one stuck-at against the recorded
good run, evaluating only what differs. It must answer exactly as changed_by does,
which simulates the whole program again: on every stem and branch of random chips with
every kind of flop, constants and unknown sources."""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

import pytest

from faultflow.control_trace import Netlist
from faultflow.runner.runner import _load_core
from faultflow.scan.setup import SetupCycle
from faultflow.scan.setup_sim import FaultReplay, SetupSimulator, Stuck, changed_by

ROOT = Path(__file__).resolve().parents[3]
CELL_MAP = json.loads(
    (ROOT / "cells/sky130/sky130_fd_sc_hd.json").read_text(encoding="utf-8")
)
GATES = ("inv", "nand2", "nor3", "xor2", "mux2", "a21oi", "fa")
FLOPS = (
    "dfxtp",
    "dfrtp",
    "dfstp",
    "dfbbn",
    "dfbbp",
    "sdfxtp",
    "sdfrtp",
    "edfxtp",
)


def _entry(kind: str) -> dict[str, Any]:
    return dict(CELL_MAP[f"sky130_fd_sc_hd__{kind}_*"])


def _cell(kind: str, inputs: dict[str, Any], outputs: dict[str, int]) -> dict[str, Any]:
    conns = {**inputs, **outputs}
    return {
        "hide_name": 0,
        "type": f"sky130_fd_sc_hd__{kind}_1",
        "parameters": {},
        "attributes": {},
        "port_directions": {p: "output" if p in outputs else "input" for p in conns},
        "connections": {p: [n] for p, n in conns.items()},
    }


def _flop_inputs(kind: str) -> tuple[list[str], str]:
    ff = _entry(kind)["ff"]
    pins = [ff.get("clock", "CLK"), ff.get("data", "D")]
    for key in ("clear", "preset", "enable"):
        if isinstance(ff.get(key), dict):
            pins.append(ff[key]["pin"])
    if isinstance(ff.get("scan"), dict):
        pins += [ff["scan"]["in"], ff["scan"]["enable"]]
    return pins, ff.get("output", "Q")


def _chip(rng: random.Random) -> tuple[dict[str, Any], list[str], list[str]]:
    """A random module, its input names (the first two are clocks) and flop names."""
    inputs = {f"i{k}": 2 + k for k in range(5)}
    floating = 50  # no driver: an unknown source
    flop_q = {f"f{k}": 100 + k for k in range(rng.randint(2, 6))}
    nets: list[Any] = [*inputs.values(), *flop_q.values(), floating]
    cells: dict[str, Any] = {}
    next_net = 200

    def pick() -> Any:
        if rng.random() < 0.08:
            return rng.choice(["0", "1", "x"])
        return rng.choice(nets)

    for k in range(rng.randint(3, 14)):
        kind = rng.choice(GATES)
        entry = _entry(kind)
        ins = {str(pin): pick() for pin in entry["inputs"]}
        outs = {}
        for physical in entry["outputs"].values():
            outs[str(physical)] = next_net
            next_net += 1
        cells[f"g{k}"] = _cell(kind, ins, outs)
        nets += list(outs.values())
    for name, q in flop_q.items():
        kind = rng.choice(FLOPS)
        pins, out = _flop_inputs(kind)
        conns = {pin: pick() for pin in pins}
        # Mostly a clock input on the clock pin, so edges happen.
        if rng.random() < 0.8:
            conns[pins[0]] = rng.choice([inputs["i0"], inputs["i1"]])
        cells[name] = _cell(kind, conns, {out: q})
    ports = {n: {"direction": "input", "bits": [b]} for n, b in inputs.items()}
    module = {
        "attributes": {"top": "1"},
        "ports": ports,
        "cells": cells,
        "netnames": {
            n: {"hide_name": 0, "bits": [b], "attributes": {}}
            for n, b in inputs.items()
        },
    }
    return module, list(inputs), list(flop_q)


def _program(rng: random.Random, inputs: list[str]) -> tuple[SetupCycle, ...]:
    clocks, data = inputs[:2], inputs[2:]
    cycles = []
    for _ in range(rng.randint(2, 9)):
        values = {n: rng.randint(0, 1) for n in data if rng.random() < 0.7}
        pulse = tuple(c for c in clocks if rng.random() < 0.6)
        cycles.append(SetupCycle(tuple(sorted(values.items())), pulse))
    return tuple(cycles)


def _sites(sim: SetupSimulator, known: set[int]) -> list[Stuck]:
    readers: set[tuple[int, str, str]] = set()
    for gate in sim.gates:
        readers |= {
            (bit, gate.instance, pin)
            for pin, bit in gate.inputs
            if isinstance(bit, int)
        }
    for flop in sim.flops:
        readers |= {
            (bit, flop.instance, pin)
            for pin, bit in SetupSimulator.flop_pins(flop)
            if isinstance(bit, int)
        }
    sites: list[tuple[int, str | None, str | None]] = [
        (n, None, None) for n in sorted(known)
    ]
    sites += sorted(r for r in readers if r[0] in known)
    return [(n, c, p, s) for n, c, p in sites for s in (0, 1)]


@pytest.mark.parametrize("seed", range(40))
def test_the_replay_answers_as_a_full_run_does(seed: int) -> None:
    if _load_core() is None:
        pytest.skip("needs the C++ core")
    rng = random.Random(seed)
    checked = 0
    changed = 0
    for _ in range(12):
        module, inputs, flops = _chip(rng)
        netlist = Netlist(module, CELL_MAP)
        targets = rng.sample(flops, rng.randint(1, len(flops)))
        sim = SetupSimulator(netlist, targets)
        program = _program(rng, inputs)
        clock_off = {c: rng.randint(0, 1) for c in inputs[:2]}
        final = {n: rng.randint(0, 1) for n in inputs[2:] if rng.random() < 0.5}
        good, known = sim.run(program, clock_off, final)
        replay = FaultReplay(sim, program, clock_off, final)
        assert replay.values == good and replay.known == known
        for fault in _sites(sim, known):
            reference = changed_by(sim, program, clock_off, final, good, fault)
            assert replay.changes(fault, good) == reference, (module, program, fault)
            checked += 1
            changed += reference
    # Both answers occur, or the comparison shows nothing.
    assert 0 < changed < checked
