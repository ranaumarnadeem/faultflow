"""Looking around a netlist (faultflow.netlist.graph, .show): what drives a signal, what
it drives, where it starts, and the commands that ask, in ff.py and in the Tcl shell.

A trace is checked against a plain fixed-point walk written here, on random netlists and
on the ISCAS circuits; a pin's role against each library's own Liberty or cell map."""

from __future__ import annotations

import json
import random
import shutil
from pathlib import Path
from typing import Any

import pytest

import wrap_flow
from faultflow.cli import main
from faultflow.config import load_config
from faultflow.db.sqlite import connect
from faultflow.netlist.cell_names import CellNames, name_cells
from faultflow.netlist.graph import NetlistGraph, NetlistLookupError, Place
from faultflow.runner.runner import Runner
from faultflow.shell.errors import ShellError
from faultflow.shell.session import ProjectSession
from faultflow.shell.tcl_bridge import TclBridge

ROOT = Path(__file__).resolve().parents[3]
CELLS = ROOT / "cells/sky130"
MAP = json.loads((CELLS / "sky130_fd_sc_hd.json").read_text(encoding="utf-8"))
OSU = json.loads((ROOT / "cells/osu/osu035.json").read_text(encoding="utf-8"))
MAP.update({k: v for k, v in OSU.items() if "faultflow" in k})
HD = "sky130_fd_sc_hd__"
SCAN_FLOP = "\\$scanff_faultflow"
needs_yosys = pytest.mark.skipif(
    shutil.which("yosys") is None, reason="needs Yosys on PATH"
)


def cell(kind: str, **conns: int | str) -> dict[str, Any]:
    name = kind if kind.startswith(("\\", "ram")) else f"{HD}{kind}"
    return {"type": name, "connections": {p: [n] for p, n in conns.items()}}


def graph(module: dict[str, Any], **options: Any) -> NetlistGraph:
    names = {k: v for k, v in options.items() if k in ("instances", "blackboxes")}
    rest = {k: v for k, v in options.items() if k not in names}
    return NetlistGraph(
        module, MAP, CellNames(name_cells(module, MAP, **names)), **rest
    )


def small() -> dict[str, Any]:
    """Two gates into FF1, whose output a third and FF2's scan input take."""
    return {
        "ports": {
            "clk": {"direction": "input", "bits": [2]},
            "a": {"direction": "input", "bits": [3]},
            "d": {"direction": "input", "bits": [4, 5]},
            "y": {"direction": "output", "bits": [10]},
        },
        "cells": {
            "_1_": cell("nand2_1", A=3, B=4, Y=6),
            "_2_": cell("inv_1", A=6, Y=7),
            "_3_": cell(SCAN_FLOP, CLK=2, D=7, SDI=5, SE="0", Q=8),
            "_4_": cell("nand2_1", A=8, B=3, Y=10),
            "_5_": cell(SCAN_FLOP, CLK=2, D=9, SDI=8, SE="0", Q=9),
        },
        "netnames": {"n6": {"bits": [6]}, "bus": {"bits": [7, 8], "offset": 4}},
    }


def reached(steps: Any) -> list[tuple[int, str]]:
    return [(s.depth, f"{s.name}/{s.pin}" if s.pin else s.name) for s in steps]


# --- naming a place -------------------------------------------------------------------


def test_every_way_to_name_a_place() -> None:
    g = graph(small())
    assert g.place("C1").cells == g.place("_1_").cells == ("_1_",)
    for text in ("C1/Y", "_1_/Y", "n6", "net:6:stem", "net:6:branch:_2_:A"):
        assert g.place(text).net == 6, text
    assert g.place("net:6:branch:_2_:A").pin == ("_2_", "A")
    assert g.place("a").net == 3 and g.place("d[1]").net == 5
    assert g.place("bus[4]").net == 7 and g.place("bus[5]").net == 8


def test_a_constant_has_fault_sites_too() -> None:
    g = graph(small())
    assert g.place("net:-1:stem").net == "0"
    place = g.place("net:-1:branch:_3_:SE")
    assert (place.net, place.pin) == ("0", ("_3_", "SE"))
    assert reached(g.fan_out(place)) == [(1, "FF1/SE")]


@pytest.mark.parametrize(
    "text, says",
    [
        ("d", r"d is a bus.*\{d\[0\]\}"),
        ("C9", "no cell, pin, net or port called C9"),
        ("C1/Z", "C1 has no pin Z: its pins are A, B, Y"),
        ("net:99:stem", "no fault site"),
        ("net:6:branch:_1_:A", "no fault site"),
    ],
)
def test_a_wrong_name_says_why(text: str, says: str) -> None:
    with pytest.raises(NetlistLookupError, match=says):
        graph(small()).place(text)


def test_a_net_and_a_cell_of_one_name() -> None:
    module = small()
    module["netnames"]["_1_"] = {"bits": [6]}
    with pytest.raises(NetlistLookupError, match="net:6:stem"):
        graph(module).place("_1_")
    assert graph(module).place("_1_/A").net == 3


# --- tracing --------------------------------------------------------------------------


def test_fan_in_by_depth_and_past_flops() -> None:
    g = graph(small())
    y = g.place("y")
    assert reached(g.fan_in(y)) == [(1, "C3/Y")]
    assert reached(g.fan_in(y, depth=None)) == [(1, "C3/Y"), (2, "FF1/Q"), (2, "a")]
    past = reached(g.fan_in(y, depth=None, through_ffs=True))
    # By its data pin alone: not the clock, the scan input or the scan enable.
    assert past == [
        (1, "C3/Y"),
        (2, "FF1/Q"),
        (2, "a"),
        (3, "C2/Y"),
        (4, "C1/Y"),
        (5, "d[0]"),
    ]
    # Of the cell itself: every pin of it.
    assert {n for _, n in reached(g.fan_in(g.place("FF1")))} == {
        "clk",
        "C2/Y",
        "d[1]",
        "constant 0",
    }


def test_fan_out_of_a_net_and_of_one_branch() -> None:
    g = graph(small())
    assert reached(g.fan_out(g.place("a"))) == [(1, "C1/A"), (1, "C3/B")]
    assert reached(g.fan_out(g.place("C1/A"), depth=None)) == [
        (1, "C1/A"),
        (2, "C2/A"),
        (3, "FF1/D"),
    ]
    ends = [s for s in g.fan_out(g.place("FF1"), depth=None, through_ffs=True) if s.end]
    # FF2 takes FF1 by its scan input, which a trace doesn't go on by.
    assert reached(ends) == [(1, "FF2/SDI"), (2, "y")]


def test_a_trace_back_to_its_start_is_marked() -> None:
    g = graph(small())
    (step,) = g.fan_in(g.place("FF2/D"))
    assert step.name == "FF2" and not step.loop
    loops = [s.name for s in g.fan_in(g.place("FF2")) if s.loop]
    assert loops == ["FF2"]


def test_a_test_block_is_one_box_until_opened() -> None:
    module = small()
    module["cells"] = {
        f"tap__{n}" if n == "_2_" else n: c for n, c in module["cells"].items()
    }
    g = graph(module, instances={"tap": "TAP"})
    start = g.place("_3_")
    assert (1, "TAP") in reached(g.fan_in(start, depth=None))
    opened = reached(g.fan_in(start, depth=None, expand=["TAP"]))
    assert (1, "TAP_C1/Y") in opened and (2, "C1/Y") in opened
    # Starting inside it, it is open.
    assert (1, "C1/Y") in reached(g.fan_in(g.place("TAP_C1")))


def test_blackboxes_constants_and_undriven_nets() -> None:
    module = {
        "ports": {"y": {"direction": "output", "bits": [9]}},
        "cells": {
            "ram": {
                "type": "ram",
                "port_directions": {"q": "output", "a": "input"},
                "connections": {"q": [3], "a": [4]},
            },
            "_1_": cell("nand3_1", A=3, B=5, C=6, Y=9),
            "_2_": cell("conb_1", HI=5),
        },
    }
    g = graph(module)
    steps = {s.name: s for s in g.fan_in(g.place("y"), depth=None)}
    assert steps["BB1"].end and steps["C2"].what == "const"
    assert steps["net:6"].what == "undriven"


def test_tristate_bus_shows_every_driver() -> None:
    module = {
        "ports": {"y": {"direction": "output", "bits": [9]}},
        "cells": {
            "_1_": cell("ebufn_1", A=3, TE_B=4, Z=9),
            "_2_": cell("ebufn_1", A=5, TE_B=6, Z=9),
        },
    }
    g = graph(module)
    assert reached(g.fan_in(g.place("y"))) == [(1, "C1/Z"), (1, "C2/Z")]


def random_module(seed: int, gates: int = 60, flops: int = 12) -> dict[str, Any]:
    """Gates and scan flops at random, combinational loops and all."""
    rng = random.Random(seed)
    nets = list(range(2, 2 + 8 + gates + flops))
    sources, driven = nets[:8], nets[8:]
    cells: dict[str, Any] = {}
    for i, out in enumerate(driven):
        pick = lambda: rng.choice(nets)  # noqa: E731
        if i < flops:
            cells[f"_{i}_"] = cell(SCAN_FLOP, CLK=2, D=pick(), SDI=pick(), SE=3, Q=out)
        else:
            kind, pins = rng.choice(
                [("inv_1", "A"), ("nand2_1", "AB"), ("a21o_1", ("A1", "A2", "B1"))]
            )
            out_pin = "X" if kind.startswith("a21o") else "Y"
            cells[f"_{i}_"] = cell(kind, **{p: pick() for p in pins}, **{out_pin: out})
    return {
        "ports": {
            "in": {"direction": "input", "bits": sources},
            "out": {"direction": "output", "bits": rng.sample(driven, 5)},
        },
        "cells": cells,
    }


def closure(
    module: dict[str, Any], start: set[int], outward: bool, ffs: bool
) -> set[str]:
    """The cells a trace from the nets reaches, by repeating one rule till nothing is
    new."""
    nets = set(start)
    cells: set[str] = set()
    while True:
        before = len(nets), len(cells)
        for name, c in module["cells"].items():
            conns = {p: b[0] for p, b in c["connections"].items()}
            outs = {p for p in conns if p in ("Q", "X", "Y")}
            flop = c["type"] == SCAN_FLOP
            near = outs if not outward else set(conns) - outs
            if not any(conns[p] in nets for p in near):
                continue
            cells.add(name)
            if flop and not ffs:
                continue
            if flop and outward and conns["D"] not in nets:
                continue
            far = outs if outward else ({"D"} if flop else set(conns) - outs)
            nets.update(conns[p] for p in far)
        if (len(nets), len(cells)) == before:
            return cells


@pytest.mark.parametrize("seed", range(12))
def test_traces_against_a_plain_walk(seed: int) -> None:
    module = random_module(seed)
    g = graph(module)
    for net in range(2, 82, 3):
        for outward in (False, True):
            for ffs in (False, True):
                trace = g.fan_out if outward else g.fan_in
                steps = trace(Place("", net=net), depth=None, through_ffs=ffs)
                found = [s.instance for s in steps if s.what == "cell"]
                assert len(found) == len(set(found))
                assert set(found) == closure(module, {net}, outward, ffs), (
                    net,
                    outward,
                )


@pytest.mark.parametrize("seed", range(12))
def test_paths_are_real_shortest_first_and_all_there(seed: int) -> None:
    module = random_module(seed, gates=14, flops=3)
    g = graph(module)
    readers: dict[int, list[tuple[str, str]]] = {}
    for name, c in module["cells"].items():
        for pin, bits in c["connections"].items():
            if pin not in ("Q", "X", "Y"):
                readers.setdefault(bits[0], []).append((name, pin))

    def every(net: int, goal: int, used: tuple[tuple[str, str], ...]) -> list[Any]:
        found = [used] if net == goal else []
        for name, pin in readers.get(net, []):
            c = module["cells"][name]
            if name in [n for n, _ in used] or c["type"] == SCAN_FLOP:
                continue
            out = next(b[0] for p, b in c["connections"].items() if p in ("X", "Y"))
            found += every(out, goal, (*used, (name, pin)))
        return found

    checked = 0
    for start in (2, 4, 6, 11, 14):
        for goal in range(12, 27, 2):
            if start == goal:
                continue
            wanted = every(start, goal, ())
            got = [
                tuple((h.instance, h.in_pin) for h in path)
                for path in g.paths(
                    Place("", net=start), Place("", net=goal), most=9999
                )
            ]
            assert sorted(got) == sorted(wanted)
            assert [len(p) for p in got] == sorted(len(p) for p in got)
            checked += len(got)
    assert checked


@pytest.mark.parametrize("name", ["s27", "s386", "s1238"])
def test_iscas_traces_against_a_plain_walk(name: str) -> None:
    source = ROOT / f"tests/benchmarks/iscas89/synth_sky130/{name}.json"
    if not source.exists():
        found = sorted(source.parent.glob(f"{name}*.json"))
        if not found:
            pytest.skip("the synthesized benchmark isn't in this checkout")
        source = found[0]
    modules = json.loads(source.read_text(encoding="utf-8"))["modules"]
    module = max(modules.values(), key=lambda m: len(m.get("cells", {})))
    g = graph(module)
    for instance in list(module["cells"])[::25]:
        start = g.place(instance)
        ins = {
            n for p in g.pins(instance, outputs=False) for n in g.nets_at(instance, p)
        }
        steps = g.fan_in(start, depth=None)
        cells: set[str] = set()
        nets = set(ins)
        grew = True
        while grew:
            grew = False
            for net in list(nets):
                for driver, _ in g.drivers.get(net, []) if type(net) is int else []:
                    if driver in cells:
                        continue
                    cells.add(driver)
                    grew = True
                    if g.kind(driver) == "C" and driver != instance:
                        for pin in g.pins(driver, outputs=False):
                            nets.update(g.nets_at(driver, pin))
        assert {s.instance for s in steps if s.instance in module["cells"]} == cells


# --- pin roles ------------------------------------------------------------------------


def test_pin_roles_on_sky130_cells() -> None:
    cells = {
        "f": cell("sdfrtp_1", CLK=2, D=3, SCD=4, SCE=5, RESET_B=6, Q=7),
        "p": cell("dfstp_1", CLK=2, D=3, SET_B=6, Q=8),
        "e": cell("edfxtp_1", CLK=2, D=3, DE=6, Q=9),
        "m": cell("mux2_1", A0=3, A1=4, S=5, X=10),
        "m4": cell("mux4_1", A0=3, A1=4, A2=5, A3=6, S0=2, S1=3, X=11),
        "g": cell("sdlclkp_1", CLK=2, GATE=3, SCE=4, GCLK=12),
        "l": cell("dlrtp_1", D=3, GATE=4, RESET_B=5, Q=13),
        "t": cell("ebufn_1", A=3, TE_B=4, Z=14),
    }
    g = graph({"cells": cells})
    roles = {n: {p: g.role(n, p) for p in c["connections"]} for n, c in cells.items()}
    assert roles == {
        "f": {
            "CLK": "clock",
            "D": "data",
            "SCD": "scan in",
            "SCE": "scan enable",
            "RESET_B": "clear",
            "Q": "output",
        },
        "p": {"CLK": "clock", "D": "data", "SET_B": "preset", "Q": "output"},
        "e": {"CLK": "clock", "D": "data", "DE": "enable", "Q": "output"},
        "m": {"A0": "data", "A1": "data", "S": "select", "X": "output"},
        "m4": {
            **dict.fromkeys(("A0", "A1", "A2", "A3"), "data"),
            "S0": "select",
            "S1": "select",
            "X": "output",
        },
        "g": {
            "CLK": "clock",
            "GATE": "enable",
            "SCE": "test enable",
            "GCLK": "output",
        },
        "l": {"D": "data", "GATE": "enable", "RESET_B": "clear", "Q": "output"},
        "t": {"A": "data", "TE_B": "enable", "Z": "output"},
    }


@pytest.mark.parametrize("cell_map", [MAP, OSU], ids=["sky130", "osu035"])
def test_every_modelled_cell_has_a_role_for_every_pin(cell_map: dict[str, Any]) -> None:
    for pattern, entry in cell_map.items():
        if entry.get("unsupported"):
            continue
        pins = [*entry.get("inputs", []), *(entry.get("outputs") or {}).values()]
        kind = pattern.replace("*", "1")
        module = {"cells": {"u": {"type": kind, "connections": {p: [2] for p in pins}}}}
        g = NetlistGraph(module, cell_map, CellNames(name_cells(module, cell_map)))
        assert all(g.role("u", p) for p in pins), pattern
        outputs = [p for p in pins if g.role("u", p) == "output"]
        assert outputs == list((entry.get("outputs") or {}).values()), pattern


# --- the commands ---------------------------------------------------------------------


def _json(capsys: pytest.CaptureFixture[str], *command: str) -> Any:
    capsys.readouterr()
    assert main([*command, "--json"]) == 0, command
    return json.loads(capsys.readouterr().out)


@needs_yosys
@pytest.mark.integration
def test_the_commands_on_a_wrapped_scan_design(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    require_cpp_core: Any,
) -> None:
    monkeypatch.chdir(tmp_path)
    ofs = wrap_flow.scanned(tmp_path, wrap="control = wsp\n")
    where = ["--top", wrap_flow.TOP, "-c", str(ofs)]
    capsys.readouterr()
    with pytest.raises(SystemExit, match="2"):
        main(["list-faults", "--campaign", "scan_extest", *where])
    assert "run sim first" in capsys.readouterr().err
    assert main(["intest", *where]) == 0

    box = _json(capsys, "show-cell", "WI1", *where)
    assert set(box["pins"]) == {"CFI", "CFO", "CTI", "CTO"}
    assert {c["role"] for c in box["cells"]} == {"mux", "gate", "flop"}
    port = box["pins"]["CFI"]
    ends = _json(capsys, "get-fan-out", port, *where)["steps"]
    assert ends[0]["name"] == "WI1"
    # Its cells are one step, however the signal goes through them.
    onward = _json(capsys, "get-fan-out", port, "--depth", "2", *where)["steps"]
    assert [s["name"] for s in onward].count("WI1") == 1
    assert _json(capsys, "show-cell", "WI1/FF", *where)["cells"][0]["kind"] == "FF"

    assert _json(capsys, "show-cell", "WI1/mux", *where)["cells"][0]["role"] == "mux"

    chains = _json(capsys, "show-chain", *where)["chains"]
    assert any(name.startswith("wchain") for name in chains)
    name = next(iter(chains))
    flops = _json(capsys, "show-chain", name, *where)["flops"]
    at = _json(capsys, "show-cell", flops[1]["name"], *where)["cells"][0]
    assert (at["chain"], at["chain_place"]) == (name, 1)
    assert _json(capsys, "show-cell", "WSP", *where)["graded_by"] == "ff.py wsp"

    listed = _json(capsys, "list-faults", "--limit", "100000", *where)
    cfg = load_config(ofs, wrap_flow.TOP)
    with connect(cfg.db_path) as conn:
        rows = {
            int(r["id"]): r
            for r in conn.execute("SELECT * FROM faults WHERE collapsed_into IS NULL")
        }
    assert {f["id"] for f in listed["faults"]} == set(rows)
    graph = Runner(cfg).netlist_graph()
    for fault in listed["faults"]:
        key = str(rows[fault["id"]]["fault_site_key"])
        # The short place and the netlist's lead to the same net as the site key.
        net = graph.place(key).net
        assert graph.place(fault["place"]).net == net, fault
        assert graph.place(fault["netlist_place"]).net == net, fault
        assert fault["status"] == rows[fault["id"]]["status"]
    detected = _json(
        capsys,
        "list-faults",
        "--status",
        "detected",
        "--at",
        "WI*",
        "--type",
        "sa0",
        *where,
    )
    assert detected["faults"]
    for fault in detected["faults"]:
        assert fault["type"] == "sa0" and fault["status"] == "detected"
        shown = _json(capsys, "show-fault", str(fault["id"]), *where)
        assert shown["place"] == fault["place"] and shown["first_found"]
    by_number = _json(capsys, "get-fan-in", str(fault["id"]), *where)["steps"]
    by_place = _json(capsys, "get-fan-in", fault["place"], *where)["steps"]
    assert by_number == by_place
    with pytest.raises(SystemExit, match="2"):
        main(["show-fault", "999999", *where])
    assert "no fault 999999" in capsys.readouterr().err


@needs_yosys
@pytest.mark.integration
def test_the_shell_has_the_same_commands(tmp_path: Path) -> None:
    (tmp_path / "t.v").write_text(
        "module t(input clk, input [3:0] data, output reg q);\n"
        "always @(posedge clk) q <= ^data; endmodule\n",
        encoding="utf-8",
    )
    bridge = TclBridge(ProjectSession(output_root=tmp_path / "output"))
    with pytest.raises(ShellError):
        bridge.call("show_cell", "C1")
    for line in (
        f"read_netlist {tmp_path / 't.v'} -top t",
        "use_lib_cells sky130",
        "synth",
    ):
        bridge.eval(line)
    result = bridge.decode_result(bridge.eval("trace_root FF1/D -json"))
    assert result is not None
    roots = json.loads(str(result["message"]))["roots"]
    assert {r["name"] for r in roots} == {f"data[{i}]" for i in range(4)}
    text = str(bridge.eval("trace_path {data[3]} q -through_ffs"))
    assert "FF1" in text
    code = "catch {show_cell nope} said; list $said $errorCode"
    assert "FAULTFLOW INPUT NOT_FOUND" in str(bridge.eval(code))
    with pytest.raises(ShellError, match="depth"):
        bridge.call("get_fan_in", "FF1", "-depth", "0")
    with pytest.raises(ShellError, match="no block XYZ"):
        bridge.call("get_fan_in", "FF1", "-expand", "XYZ")
