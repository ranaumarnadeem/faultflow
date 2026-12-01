"""One capture domain per pattern (multi-clock stage 2).

A tester can't pulse two asynchronous clocks in one capture: a path from one's
flops into the other's would race. Every scan pattern pulses one capture set at
its launch and capture: a clock domain, the clocks a [clocks] group pulses
together, plus every other domain no data path joins to them (no path, no race).
The ATPG view picks the set with select inputs (`__cs_sel_<k>`); a flop of a set
not selected holds its loaded value; the pattern records the set's clocks
(`capture_clocks`), which the protocol, the golden gate, the tester program, the
STIL and the cell replay pulse alone. A design with one set is unchanged."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from clock_designs import TOP, crossing_domains, ring, run_steps, two_domains
from clock_designs import write_design
from faultflow.config import load_config
from faultflow.scan.capture_sets import (
    CAPTURE_SELECT_PREFIX,
    plan_capture_sets,
    select_ports,
    select_values,
    selected_set,
)
from faultflow.scan.errors import ScanError


@pytest.fixture
def core() -> Any:
    from faultflow.runner.runner import _load_core

    found = _load_core()
    if found is None:
        pytest.skip("needs the C++ core")
    return found


@pytest.fixture
def flow_tools(core: Any) -> None:
    if shutil.which("yosys") is None:
        pytest.skip("needs Yosys on PATH")
    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")


# --------------------------------------------------------------------------- #
# plan_capture_sets: the rule, on its own
# --------------------------------------------------------------------------- #

AB = ("clk_a", "clk_b")
ABC = ("clk_a", "clk_b", "clk_c")


def test_one_clock_is_one_capture_set() -> None:
    assert plan_capture_sets(("clk",), (0,), (), set()) == (("clk",),)


def test_domains_no_path_joins_capture_together() -> None:
    assert plan_capture_sets(AB, (0, 1), (), set()) == (AB,)


@pytest.mark.parametrize("path", [("clk_a", "clk_b"), ("clk_b", "clk_a")])
def test_domains_a_path_joins_capture_apart(path: tuple[str, str]) -> None:
    assert plan_capture_sets(AB, (0, 0), (), {path}) == (("clk_a",), ("clk_b",))


def test_a_path_within_a_domain_joins_nothing() -> None:
    assert plan_capture_sets(AB, (0, 0), (), {("clk_a", "clk_a")}) == (AB,)


def test_a_group_captures_together_whatever_its_paths() -> None:
    assert plan_capture_sets(AB, (0, 0), (AB,), {("clk_a", "clk_b")}) == (AB,)


def test_each_domain_joins_the_first_set_no_path_keeps_it_from() -> None:
    sets = plan_capture_sets(ABC, (0, 0, 0), (), {("clk_a", "clk_b")})
    assert sets == (("clk_a", "clk_c"), ("clk_b",))


def test_a_path_from_a_group_member_keeps_the_whole_group_apart() -> None:
    sets = plan_capture_sets(ABC, (0, 0, 0), (AB,), {("clk_b", "clk_c")})
    assert sets == (AB, ("clk_c",))


def test_a_group_whose_clocks_idle_at_different_levels_is_refused() -> None:
    """A clock idling high captures at its pulse's end, one idling low at its
    start: a group's clocks capture together, on one edge."""
    with pytest.raises(ScanError, match="clk_a.*clk_b.*off"):
        plan_capture_sets(AB, (0, 1), (AB,), set())


@pytest.mark.parametrize("count", [1, 2, 3, 4])
def test_the_select_inputs_pick_exactly_one_set(count: int) -> None:
    ports = select_ports(count)
    assert len(ports) == count - 1
    assert all(port.startswith(CAPTURE_SELECT_PREFIX) for port in ports)
    for index in range(count):
        assert selected_set(select_values(index, count), count) == index
    # Every assignment selects one set.
    for code in range(2 ** len(ports)):
        bits = {port: bool(code >> k & 1) for k, port in enumerate(ports)}
        assert 0 <= selected_set(bits, count) < count


# --------------------------------------------------------------------------- #
# The view: a flop of a set not selected holds
# --------------------------------------------------------------------------- #


def _scanned(tmp_path: Path, design: dict[str, Any], sections: str) -> Any:
    ofs = write_design(tmp_path, design, sections)
    assert run_steps(ofs, ["init"], ["scan"]) == [0, 0]
    return load_config(ofs, TOP)


def _view(cfg: Any, sets: tuple[tuple[str, ...], ...]) -> tuple[Any, Any]:
    from faultflow.scan.atpg_view import build_scan_atpg_view

    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    generic = json.loads(Path(manifest["generic_json"]).read_text(encoding="utf-8"))
    return build_scan_atpg_view(generic, manifest, capture_sets=sets)


@pytest.mark.integration
def test_the_view_holds_the_flops_of_the_set_not_selected(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from faultflow.scan.cell_map import resolve_scan_cell_map

    monkeypatch.chdir(tmp_path)
    cfg = _scanned(
        tmp_path,
        crossing_domains(),
        "[clocks]\nports = clk_a, clk_b\n\n[scan]\nchains = 2\nrun_techmap = false\n",
    )
    sets = (("clk_a",), ("clk_b",))
    view, pseudo = _view(cfg, sets)
    module = view["modules"][TOP]
    assert json.loads(module["attributes"]["faultflow_capture_sets"]) == [
        ["clk_a"],
        ["clk_b"],
    ]
    assert {pseudo[f]["capture_set"] for f in ("a0", "a1")} == {0}
    assert {pseudo[f]["capture_set"] for f in ("b0", "b1")} == {1}
    path = tmp_path / "view.json"
    path.write_text(json.dumps(view), encoding="utf-8")
    inputs = [n for n, p in module["ports"].items() if p["direction"] == "input"]
    outputs = [n for n, p in module["ports"].items() if p["direction"] == "output"]
    assert set(select_ports(2)) <= set(inputs)
    load = {name: True for name in inputs if name.startswith("__ppi_")}
    for index, (held, captured) in enumerate((("b", "a"), ("a", "b"))):
        # Every flop loaded 1, d0 = 0: with d1 = 0, a1's D is 1 & 0; with
        # d1 = 1, b1's D is 1 ^ 1.
        vector = {
            **{name: False for name in inputs},
            **load,
            "d1": bool(index),
            **select_values(index, 2),
        }
        (got,) = core.fault_free_outputs(
            str(path), str(resolve_scan_cell_map(cfg)), [vector], inputs, outputs
        )
        for flop in (f"{held}0", f"{held}1"):
            assert bool(got[pseudo[flop]["ppo_port"]]), (index, flop)
        assert not bool(got[pseudo[f"{captured}1"]["ppo_port"]]), (index, captured)


@pytest.mark.integration
def test_one_capture_set_leaves_the_view_as_it_was(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = _scanned(tmp_path, ring(), "[scan]\nchains = 1\nrun_techmap = false\n")
    assert _view(cfg, (("clk",),)) == _view(cfg, ())


def test_a_vectors_select_inputs_become_its_capture_clocks() -> None:
    from faultflow.scan.protocol import serialize_vector

    manifest = {
        "max_chain_length": 1,
        "chains": [{"index": 0, "length": 1}, {"index": 1, "length": 1}],
    }
    pseudo = {
        "a0": {"ppi_port": "__ppi_a0", "ppo_port": "__ppo_a0", "chain_id": 0,
               "position_in_chain": 0, "capture_set": 0},
        "b0": {"ppi_port": "__ppi_b0", "ppo_port": "__ppo_b0", "chain_id": 1,
               "position_in_chain": 0, "capture_set": 1},
    }  # fmt: skip
    sets = (("clk_a",), ("clk_b",))
    for index, clocks in enumerate(sets):
        vector = {"d0": True, "__ppi_a0": True, **select_values(index, 2)}
        pattern = serialize_vector(vector, pseudo, manifest, capture_sets=sets)
        assert pattern.capture_clocks == clocks
        assert pattern.capture_pi_values == {"d0": True}
    one = serialize_vector({"d0": True}, pseudo, manifest, capture_sets=(AB,))
    assert one.capture_clocks is None


# --------------------------------------------------------------------------- #
# The flow: each pattern pulses one set, and holds on the cells
# --------------------------------------------------------------------------- #

DECLARED = "[clocks]\nports = clk_a, clk_b\n{off}\n"


def _campaign(
    tmp_path: Path, design: dict[str, Any], model: str, off: str = ""
) -> tuple[Any, list[dict[str, Any]], Path]:
    launch = "los" if model == "los" else "loc"
    fault_model = "stuck_at" if model == "stuck_at" else "transition"
    ofs = write_design(
        tmp_path,
        design,
        DECLARED.format(off=off)
        + f"\n[fault_model]\nmodel = {fault_model}\nlaunch = {launch}\n"
        "collapsing = false\n\n[scan]\nchains = 2\n",
    )
    patterns = tmp_path / "patterns.json"
    steps = (
        ["init"],
        ["scan"],
        ["scan-check"],
        ["sim", "--scan", "--export-patterns", str(patterns)],
    )
    assert run_steps(ofs, *steps) == [0] * len(steps)
    return load_config(ofs, TOP), json.loads(patterns.read_text("utf-8")), patterns


@pytest.mark.integration
@pytest.mark.parametrize("model", ["stuck_at", "loc", "los"])
def test_each_pattern_pulses_one_capture_set_and_replays_on_the_cells(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    from scan_credit import credit_not_reproduced
    from scan_replay import replay_on_cells

    monkeypatch.chdir(tmp_path)
    cfg, patterns, path = _campaign(tmp_path, crossing_domains(), model)
    assert patterns
    sets = {tuple(p["capture_clocks"]) for p in patterns}
    assert sets <= {("clk_a",), ("clk_b",)}
    if model == "stuck_at":
        assert sets == {("clk_a",), ("clk_b",)}
    if model != "los":
        assert credit_not_reproduced(cfg, path, loc=model == "loc") == []
    assert replay_on_cells(cfg, path, tmp_path / "replay") == []


@pytest.mark.integration
def test_a_clock_idling_high_captures_apart_from_the_domain_feeding_it(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """clk_b idles high: its flops capture at its pulse's end. Pulsed with clk_a,
    b0 would take a1's new value; apart, the run holds on the cells."""
    from scan_credit import credit_not_reproduced
    from scan_replay import replay_on_cells

    monkeypatch.chdir(tmp_path)
    cfg, patterns, path = _campaign(
        tmp_path, crossing_domains(), "stuck_at", off="off = clk_b:1"
    )
    assert {tuple(p["capture_clocks"]) for p in patterns} == {("clk_a",), ("clk_b",)}
    assert credit_not_reproduced(cfg, path) == []
    assert replay_on_cells(cfg, path, tmp_path / "replay") == []


@pytest.mark.integration
def test_domains_no_path_joins_keep_pulsing_together(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg, patterns, _ = _campaign(tmp_path, two_domains(), "stuck_at")
    assert patterns and all("capture_clocks" not in p for p in patterns)
    view = json.loads(
        (cfg.intermediate_dir / "scan_atpg_view.json").read_text(encoding="utf-8")
    )
    module = view["modules"][TOP]
    assert not [p for p in module["ports"] if p.startswith(CAPTURE_SELECT_PREFIX)]


# --------------------------------------------------------------------------- #
# rule_check CLK004: a group is one domain
# --------------------------------------------------------------------------- #


def test_clk004_names_the_paths_between_domains_a_group_doesnt_join(
    tmp_path: Path,
) -> None:
    from clock_designs import CELL_MAP_PATH
    from faultflow.rule_check.rules import run_rule_check

    netlist = tmp_path / "chip.json"
    netlist.write_text(json.dumps(crossing_domains()), encoding="utf-8")

    def clk004(groups: tuple[tuple[str, ...], ...]) -> list[Any]:
        report = run_rule_check(netlist, CELL_MAP_PATH, TOP, groups=groups)
        return [v for v in report.violations if v.rule_id == "CLK004"]

    (found,) = clk004(())
    assert "a1->b0" in found.message
    assert "capture in separate patterns" in found.message
    assert clk004((AB,)) == []


# --------------------------------------------------------------------------- #
# Transition faults: what no single domain tests is excluded_cross_domain
# --------------------------------------------------------------------------- #


def test_a_net_only_inputs_drive_is_not_cross_domain(tmp_path: Path) -> None:
    """d0 ^ d1 (net 14) reaches a0 alone: no domain launches a transition there
    (the inputs hold from launch to capture) -- untestable as in a one-clock
    design, so it stays in the denominator. a1's output (17) and the OR (18)
    reach b0 alone: clk_a launches there, clk_b captures."""
    from faultflow.scan.domain_reach import compute_cross_domain_net_ids

    path = tmp_path / "chip.json"
    path.write_text(json.dumps(crossing_domains()), encoding="utf-8")
    manifest = {
        "top": TOP,
        "clock_nets": [2, 3],
        "cells": [
            {"instance": name, "clock_net": clock}
            for name, clock in (("a0", 2), ("a1", 2), ("b0", 3), ("b1", 3))
        ],
    }
    cross = compute_cross_domain_net_ids(path, manifest)
    assert 14 not in cross
    assert {17, 18} <= cross
