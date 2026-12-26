"""Stuck-at faults graded on launch-on-capture patterns (faultflow.scan.combined).

A stuck-at acts in the launch cycle too, so it can change the state the capture
starts from, which neither the single-capture grade nor the transition grade
models. The fast grade must equal the full scan protocol fault by fault, and the
protocol must equal the sky130 cells themselves with the net forced."""

from __future__ import annotations

import json
import random
import shutil
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from clock_designs import CELL_MAP_PATH, DFXTP, TOP
from clock_designs import cell, chip, crossing_domains, gate, ring, run_steps
from clock_designs import write_design
from faultflow.config import load_config
from faultflow.db import connect, latest_campaign_id

DFRTP = "sky130_fd_sc_hd__dfrtp_1"
DFSTP = "sky130_fd_sc_hd__dfstp_1"
CLOCKS_AB = "[clocks]\nports = clk_a, clk_b\n\n"
RESET_FAULTS = "include_reset_faults = true\n"


@pytest.fixture
def core() -> Any:
    from faultflow.runner.runner import _load_core

    found = _load_core()
    if found is None:
        pytest.skip("needs the C++ core")
    return found


def resets() -> dict[str, Any]:
    """ring with a reset flop and a set flop in the loop: rst_n 3 clears r1 and
    sets r2, whose outputs then change before the launch clock."""
    cells = {
        "g_x": gate("xor2", 4, 19, 14),
        "r0": cell(DFXTP, CLK=2, D=14, Q=15),
        "g_a": gate("and2", 15, 5, 16),
        "r1": cell(DFRTP, CLK=2, D=16, RESET_B=3, Q=17),
        "g_o": gate("or2", 17, 4, 18),
        "r2": cell(DFSTP, CLK=2, D=18, SET_B=3, Q=19),
        "g_y": gate("xor2", 19, 15, 20),
    }
    return chip(cells, {"clk": 2, "rst_n": 3, "d0": 4, "d1": 5}, {"y": 20})


def against_the_shift() -> dict[str, Any]:
    """One chain r0 to r3. r3 feeds r0, so what a stuck r3 does is captured
    upstream of it and must shift out through it; r1 takes r0 as a shift register
    does, its data and its scan in one net."""
    cells = {
        "g_i": cell("sky130_fd_sc_hd__inv_1", A=19, Y=14),
        "r0": cell(DFXTP, CLK=2, D=14, Q=15),
        "r1": cell(DFXTP, CLK=2, D=15, Q=16),
        "g_a": gate("and2", 16, 4, 17),
        "r2": cell(DFXTP, CLK=2, D=17, Q=18),
        "g_o": gate("or2", 18, 5, 20),
        "r3": cell(DFXTP, CLK=2, D=20, Q=19),
        "g_y": gate("and2", 15, 5, 21),
    }
    return chip(cells, {"clk": 2, "d0": 4, "d1": 5}, {"y": 21})


# Each design, its config's extra sections and [fault_model] lines, its chains.
DESIGNS = {
    "ring": (ring, "", "", 2),
    "resets": (resets, "", RESET_FAULTS, 2),
    "two clocks": (crossing_domains, CLOCKS_AB, "", 2),
    "one chain": (against_the_shift, "", "", 1),
}


class _Campaign(NamedTuple):
    cfg: Any
    ctx: Any  # the scan run's ScanPipelineContext
    view: str
    order: list[str]
    rows: list[Any]  # every gradable stuck-at
    sites: dict[str, int]  # the generic netlist's index of each site
    loads: list[dict[str, bool]]  # random launch vectors, as applied


def _campaign(
    work: Path, monkeypatch: pytest.MonkeyPatch, core: Any, name: str
) -> _Campaign:
    from faultflow.runner.runner import _atpg_pi_names
    from faultflow.scan import detection_pipeline as pipeline
    from faultflow.scan.site_resolution import build_site_key_index

    monkeypatch.chdir(work)
    design, sections, faults, chains = DESIGNS[name]
    ofs = write_design(
        work,
        design(),
        f"{sections}[fault_model]\nmodel = stuck_at\ncollapsing = false\n{faults}"
        f"\n[scan]\nchains = {chains}\n",
    )
    contexts: list[Any] = []
    build = pipeline.build_scan_pipeline_context

    def recorded(*args: Any, **kwargs: Any) -> Any:
        contexts.append(build(*args, **kwargs))
        return contexts[-1]

    monkeypatch.setattr(pipeline, "build_scan_pipeline_context", recorded)
    steps = (["init"], ["scan"], ["scan-check"], ["sim", "--scan"])
    assert run_steps(ofs, *steps) == [0] * len(steps)
    cfg = load_config(ofs, TOP)
    ctx = contexts[-1]
    view = cfg.intermediate_dir / "scan_atpg_view.json"
    order = _atpg_pi_names(view, TOP)
    with connect(cfg.db_path) as conn:
        found = conn.execute(
            "SELECT id, fault_site_key, fault_type, net_id, "
            "COALESCE(atpg_compiled_net_index, compiled_net_index) AS net "
            "FROM faults WHERE campaign_id = ? AND exclusion = 'none'",
            (latest_campaign_id(conn, "scan"),),
        ).fetchall()
    rows = [
        pipeline._FaultRow(
            int(r["id"]),
            str(r["fault_site_key"]),
            str(r["fault_type"]),
            int(r["net"]),
            int(r["net_id"]),
        )
        for r in found
    ]
    sites = build_site_key_index(core, ctx.generic_json, str(CELL_MAP_PATH), "fail", ())
    rng = random.Random(14)
    loads = [
        pipeline._applied_vector(ctx, {pi: rng.random() < 0.5 for pi in order}, order)
        for _ in range(24)
    ]
    return _Campaign(cfg, ctx, str(view), order, rows, sites, loads)


def _flop_pin(row: Any) -> bool:
    """Whether the fault is on a pin of a scan flop (each named r<n>)."""
    return ":branch:r" in row.fault_site_key


def _on_protocol(
    core: Any, c: _Campaign, load: dict[str, bool]
) -> tuple[Any, set[int]]:
    """The launch-on-capture pattern of `load`, and the stuck-ats it detects by the
    full scan protocol. One on a scan flop's data (or control) pin doesn't act in
    the unload, where the flop reads its scan in."""
    from faultflow.scan import detection_pipeline as pipeline
    from faultflow.scan.site_resolution import fault_type_to_sa_code

    pattern, _ = pipeline._launch_scan_pattern(
        core, c.ctx, c.view, str(CELL_MAP_PATH), load, c.order, "fail", "loc", {}
    )
    passed: set[int] = set()
    for at_flop in (False, True):
        rows = [r for r in c.rows if _flop_pin(r) == at_flop]
        result = core.simulate_scan_protocol_faults(
            str(c.ctx.generic_json),
            str(CELL_MAP_PATH),
            faults=[
                (c.sites[r.fault_site_key], fault_type_to_sa_code(r.fault_type))
                for r in rows
            ],
            unsupported_policy="fail",
            loc_two_capture=True,
            stuck_at=True,
            fault_free_unload=at_flop,
            **pipeline._protocol_fault_sim_kwargs(c.ctx, pattern),
        )
        passed |= {
            rows[lane["fault_index"]].fault_id
            for batch in result["batches"]
            for lane in batch["lanes"]
            if lane["outcome"] == "pass"
        }
    return pattern, passed


@pytest.mark.integration
@pytest.mark.parametrize("name", DESIGNS)
def test_the_fast_grade_is_the_full_protocol_fault_by_fault(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    from faultflow.scan import combined

    c = _campaign(tmp_path, monkeypatch, core, name)
    q_stems = {r.fault_id for r in c.rows if r.fault_site_key in c.ctx.q_stem_site_keys}
    assert q_stems
    seen: set[int] = set()
    for load in c.loads:
        _, wanted = _on_protocol(core, c, load)
        found = combined.stuck_at_on_launch(
            core,
            scan_ctx=c.ctx,
            reduced_json_path=c.view,
            reduced_cell_map=str(CELL_MAP_PATH),
            generic_cell_map=str(CELL_MAP_PATH),
            vector=load,
            input_order=c.order,
            rows=c.rows,
            generic_site_index=c.sites,
            unsupported="fail",
        )
        assert found == wanted
        seen |= found
    assert seen & q_stems and seen - q_stems


@pytest.mark.integration
@pytest.mark.parametrize("name", DESIGNS)
def test_the_protocol_grade_is_what_the_cells_show_with_the_net_forced(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Every stuck net, held in the netlist from the launch through the unload, and
    every scan flop's stuck data pin, held behind the flop's scan mux (while the
    mux takes it: not in the unload). The simulators switch a scan flop's clear and
    preset off while the chains shift, so the protocol may miss what a stuck reset
    does to the unload, and only that."""
    from faultflow.scan import detection_pipeline as pipeline
    from faultflow.scan.pattern_export import scan_pattern_to_dict
    from faultflow.scan.tester_program import chip_of, cycles
    from scan_replay import bench, differences, run

    if shutil.which("iverilog") is None:
        pytest.skip("needs iverilog")
    c = _campaign(tmp_path, monkeypatch, core, name)
    chip_ = chip_of(json.loads(c.cfg.scan_manifest_path.read_text(encoding="utf-8")))
    pins = {
        bits[0]: f"dut.\\{instance} .{pin}"
        for instance, found in chip_.module["cells"].items()
        for pin, bits in found["connections"].items()
        if found["port_directions"][pin] == "output"
    }
    pins |= {
        port["bits"][0]: f"dut.\\{port_name} "
        for port_name, port in chip_.module["ports"].items()
        if port["direction"] == "input"
    }
    forced: list[tuple[Any, str]] = []
    for row in c.rows:
        site = row.fault_site_key
        if site.endswith(":stem"):
            forced.append((row, pins[row.net_id]))
        elif _flop_pin(row) and site.endswith(":D"):
            flop = site.split(":")[-2]
            forced.append((row, f"dut.\\{flop} .base.mux_out"))
    assert forced
    resets = {
        r.fault_id
        for r, _ in forced
        for found in chip_.module["cells"].values()
        for pin in ("RESET_B", "SET_B")
        if found["connections"].get(pin) == [r.net_id]
    }
    observed = pipeline._observed_outputs(c.ctx)
    at_outputs = 0
    for number, load in enumerate(c.loads[:8]):
        pattern, wanted = _on_protocol(core, c, load)
        exported = scan_pattern_to_dict(pattern)
        # As an export carries them: the outputs' values at the capture too.
        frame = load
        for _ in range(2):
            values, _ = pipeline._vector_outputs(
                core, c.ctx, c.view, str(CELL_MAP_PATH), frame, c.order, "fail"
            )
            frame = pipeline._derive_loc_capture(values, frame, c.ctx.pseudo_port_map)
        exported["capture_pi_values"] |= {name: values[name] for name in observed}
        # One copy of the pattern per fault, and one fault-free after them.
        program = cycles(chip_, [exported] * (len(forced) + 1))
        before: dict[int, str] = {}
        for i, cycle in enumerate(program[1:], 1):
            previous = program[i - 1]
            if cycle.phase == "launch":
                if cycle.pattern < len(forced):
                    row, net = forced[cycle.pattern]
                    before[i] = f"force {net}= {int(row.fault_type == 'sa1')};"
            elif previous.pattern < len(forced):
                row, net = forced[previous.pattern]
                released = "load" if not _flop_pin(row) else "unload"
                if cycle.phase == released != previous.phase:
                    before[i] = f"release {net};"
        lines = run(
            chip_, bench(chip_, program, before=before), tmp_path / f"p{number}", set()
        )
        found = differences(program, lines)
        shown = {int(d.split()[1]) for d in found}
        assert len(forced) not in shown
        on_cells = {forced[i][0].fault_id for i in shown}
        graded = wanted & {r.fault_id for r, _ in forced}
        assert graded - on_cells == set()
        assert on_cells - graded <= resets
        at_outputs += sum(" capture, " in d for d in found)
    assert at_outputs


@pytest.mark.integration
def test_what_the_fast_grade_does_not_model_is_refused(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from faultflow.runner.runner import RunnerError
    from faultflow.scan import combined

    c = _campaign(tmp_path, monkeypatch, core, "ring")
    refused = {
        "X engine": replace(c.cfg, simulation=replace(c.cfg.simulation, engine="x")),
        "blackboxes": replace(c.cfg, blackbox_instances=("u_ram",)),
    }
    for what, cfg in refused.items():
        with pytest.raises(RunnerError, match=what):
            combined.stuck_at_on_launch(
                core,
                scan_ctx=replace(c.ctx, cfg=cfg),
                reduced_json_path=c.view,
                reduced_cell_map=str(CELL_MAP_PATH),
                generic_cell_map=str(CELL_MAP_PATH),
                vector=c.loads[0],
                input_order=c.order,
                rows=c.rows,
                generic_site_index=c.sites,
                unsupported="fail",
            )
