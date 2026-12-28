"""show-block (faultflow.wave.block): why a pattern misses a fault.

- On gates built by hand, each reason: not activated, blocked by one input, by several
  together, cancelled where two ways in meet.
- On a design's own patterns, for every fault: the effect gets to a place the tester
  compares exactly when the fault grader's protocol sees it there, and every gate named
  as stopping it does, by the library's truth tables."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from faultflow.cli import main
from faultflow.config import load_config
from faultflow.runner.runner import Runner, _load_core
from faultflow.wave.block import (
    BLOCKED,
    CANCELLED,
    CAPTURED,
    OUTPUT,
    SEEN,
    analyse,
)
from faultflow.wave.command import ScanBench
from faultflow.wave.trace import TRANSITION, Fault
from wave_design import CELLS, campaign_of

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("yosys") is None, reason="needs Yosys on PATH"),
]


def _gate(kind: str, inputs: str, out: str, *nets: int) -> dict[str, Any]:
    pins = [*inputs, out]
    return {
        "hide_name": 0,
        "type": f"sky130_fd_sc_hd__{kind}",
        "parameters": {},
        "attributes": {},
        "port_directions": {p: "output" if p == out else "input" for p in pins},
        "connections": {p: [n] for p, n in zip(pins, nets)},
    }


@pytest.fixture
def gates(tmp_path: Path, require_cpp_core: Any) -> tuple[Any, Path, list[str]]:
    """a & b -> n; y = ~(n | c | d); z = a ^ ~a, where a's two ways in cancel."""
    ports = {
        name: {"direction": way, "bits": [net]}
        for net, (name, way) in enumerate(
            [(n, "input") for n in "abcd"] + [("y", "output"), ("z", "output")], 2
        )
    }
    cells = {
        "g_and": _gate("and2_1", "AB", "X", 2, 3, 20),
        "g_nor": _gate("nor3_1", "ABC", "Y", 20, 4, 5, 6),
        "g_inv": _gate("inv_1", "A", "Y", 2, 21),
        "g_xor": _gate("xor2_1", "AB", "X", 2, 21, 7),
    }
    module = {
        "attributes": {"top": "1"},
        "ports": ports,
        "cells": cells,
        "netnames": {"n": {"hide_name": 0, "bits": [20], "attributes": {}}},
    }
    netlist = tmp_path / "g.json"
    netlist.write_text(json.dumps({"modules": {"g": module}}), encoding="utf-8")
    ofs = tmp_path / "g.ofs"
    ofs.write_text(
        f"[design]\nnetlist = {netlist}\noutput_root = {tmp_path / 'out'}\n"
        f"cell_lib = {CELLS / 'sky130_fd_sc_hd.json'}\n[simulation]\nverify = false\n"
        "[fault_model]\ncollapsing = false\n",
        encoding="utf-8",
    )
    where = ["--top", "g", "-c", str(ofs)]
    assert main(["sim", *where]) == 0
    from faultflow.wave.command import VectorBench

    cfg = load_config(ofs, "g")
    bench = VectorBench(cfg, _load_core(), Runner(cfg).netlist_graph(), netlist)
    bench.patterns = [
        (None, dict(zip("abcd", map(int, bits)))) for bits in ("1100", "1111", "0100")
    ] + [(None, dict(zip("abcd", map(int, "1110"))))]
    return bench, netlist, where


def test_each_reason_on_gates(gates: Any) -> None:
    bench, _, _ = gates
    stem = Fault(bench.sites["net:20:stem"], "sa0")
    shown = analyse(bench, stem, 0)
    assert shown.active and shown.detected and shown.passed == 1
    assert [(s.kind, s.at) for s in shown.stops] == [(OUTPUT, "y")]
    # c alone holds the NOR.
    (stop,) = analyse(bench, stem, 3).stops
    assert (stop.kind, stop.together) == (BLOCKED, False)
    assert [value for _, value in stop.by] == [1] and stop.by[0][0].endswith("/B")
    # c and d both do: neither alone.
    (stop,) = analyse(bench, stem, 1).stops
    assert stop.together and [p.partition("/")[2] for p, _ in stop.by] == ["B", "C"]
    missed = analyse(bench, stem, 2)
    assert (missed.active, missed.value, missed.stops) == (False, 0, [])
    # a reaches the XOR by itself and inverted: the two cancel. b is 1, so it also gets
    # through the AND.
    stops = analyse(bench, Fault(bench.sites["net:2:stem"], "sa0"), 0).stops
    assert {s.kind for s in stops} == {CANCELLED, OUTPUT}


def test_the_command_on_gates(gates: Any, capsys: pytest.CaptureFixture[str]) -> None:
    _, _, where = gates
    capsys.readouterr()
    assert main(["show-block", "--node", "z", "--sa1", *where]) == 0
    said = capsys.readouterr().out
    assert "sa1 at z, over" in said and "0 of them activate it" in said
    with pytest.raises(SystemExit):
        main(["show-block", "--node", "n", *where])
    assert "name a fault" in capsys.readouterr().err


@pytest.fixture(scope="module", params=["stuck_at", "transition"])
def campaign(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> tuple[str, ScanBench, list[str], list[dict[str, Any]]]:
    if _load_core() is None:
        pytest.skip("needs the C++ core")
    work = tmp_path_factory.mktemp(request.param)
    ofs, where = campaign_of(work, request.param)
    cfg = load_config(ofs, "acc")
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    graph = Runner(cfg).netlist_graph()
    bench = ScanBench(cfg, _load_core(), graph, manifest, work / "p.json")
    return request.param, bench, where, manifest


def _truth(bench: Any, instance: str, values: dict[str, int]) -> int:
    entry = bench.graph.entry(instance)
    return int(
        bench.core.eval_gate(
            entry["gate_type"], [bool(values[p]) for p in entry["inputs"]]
        )
    )


def test_every_reason_holds_on_real_patterns(campaign: Any) -> None:
    model, bench, _, _ = campaign
    kinds = ("str", "stf") if model == "transition" else ("sa0", "sa1")
    flops = {f for chain in bench.graph.chains.values() for f in chain}
    seen_kinds: dict[str, int] = {}
    for key, net in bench.sites.items():
        reader = key.split(":", 2)[2].removeprefix("branch:").rpartition(":")
        driver = bench.graph.place(key).net
        drivers = bench.graph.drivers.get(driver, [("", "")])
        pin = reader[2] if reader[0] in flops else ""
        if key.startswith("net:-") or pin in ("SDI", "SE", "CLK", "RESET_B"):
            continue
        name = bench.graph.net_name(driver)
        if name in (*bench.chip.scan_ins, *bench.chip.clocks, "scan_en", "rst_n"):
            continue
        for kind in kinds:
            fault = Fault(net, kind, reader[0] in flops)
            for number in range(len(bench.patterns)):
                missed = analyse(bench, fault, number)
                reaches = any(s.kind in SEEN for s in missed.stops)
                if kind in TRANSITION and not missed.active:
                    assert not missed.stops and not missed.detected
                    continue
                if drivers[0][0] in flops and ":stem" in key:
                    # A flop's output is on the scan path too: seen as it shifts out.
                    assert missed.detected or not reaches or kind not in TRANSITION
                    continue
                assert reaches == missed.detected, (key, kind, number, missed)
                if missed.active and not missed.stops:
                    assert not bench.graph.readers.get(driver)
                for stop in missed.stops:
                    seen_kinds[stop.kind] = seen_kinds.get(stop.kind, 0) + 1
    assert seen_kinds[BLOCKED] and seen_kinds[CAPTURED] and seen_kinds[OUTPUT]


def test_a_named_input_does_block(campaign: Any) -> None:
    """Turning it lets the effect through, by the gate's truth table; turning any one of
    several that stop it together doesn't."""
    model, bench, _, _ = campaign
    kind = "str" if model == "transition" else "sa0"
    checked = {True: 0, False: 0}
    for key, net in list(bench.sites.items())[::3]:
        if not key.startswith("net:-"):
            for number in range(min(4, len(bench.patterns))):
                fault = Fault(net, kind)
                for stop in analyse(bench, fault, number, whole=False).stops:
                    if stop.kind != BLOCKED:
                        continue
                    name, _, pin = stop.at.rpartition("/")
                    (row,) = bench.graph.names.find(name)
                    entry = bench.graph.entry(row.instance)
                    if len(entry["outputs"]) > 1:
                        continue
                    turned = {p.rpartition("/")[2]: v for p, v in stop.by}
                    # A gate whose every other input is named: all its values are known.
                    others = [
                        p for p in entry["inputs"] if p != pin and p not in turned
                    ]
                    if others:
                        continue
                    for one in turned:
                        flipped = {**turned, one: 1 - turned[one]}
                        outs = {
                            _truth(bench, row.instance, {**flipped, pin: v})
                            for v in (0, 1)
                        }
                        assert (len(outs) == 2) == (not stop.together), stop
                        checked[stop.together] += 1
    assert checked[False]


def test_the_command_on_a_campaign(
    campaign: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    model, bench, where, _ = campaign

    def run(*command: str) -> str:
        capsys.readouterr()
        assert main([*command, *where]) == 0
        return capsys.readouterr().out

    listed = json.loads(run("list-faults", "--status", "detected", "--json"))["faults"]
    for fault in listed[::9]:
        given = ["show-block", "--fault", str(fault["id"])]
        every = json.loads(run(*given, "--json"))["result"]
        assert every["patterns"] == len(bench.patterns) and every["activated"]
        numbers = ",".join(str(n) for n in range(len(bench.patterns)))
        each = json.loads(run(*given, "--pattern", numbers, "--json"))["result"]
        assert any(one["detected"] for one in each)
        assert sum(one["active"] for one in each) == every["activated"]
        # The summary, made without the unloads, says what the single patterns do.
        reached = [
            one["pattern"]
            for one in each
            if any(stop["kind"] in SEEN for stop in one["stops"])
        ]
        assert every["reach_a_compared_place"] == reached
        text = run(*given, "--pattern", "0", "--limit", "1")
        assert "activated: " in text
    assert run(*given) == run(*given)
    proven = json.loads(run("list-faults", "--status", "redundant", "--json"))["faults"]
    for fault in proven[:2]:
        said = run("show-block", "--fault", str(fault["id"]))
        assert "proved that no pattern can detect" in said
