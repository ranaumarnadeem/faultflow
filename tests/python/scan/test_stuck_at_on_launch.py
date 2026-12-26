"""Stuck-at faults graded on launch-on-capture patterns (faultflow.scan.combined).

A stuck-at acts in the launch cycle too, so it can change the state the capture
starts from, which neither the single-capture grade nor the transition grade
models. The fast grade must equal the full scan protocol fault by fault, and the
protocol must equal the sky130 cells themselves with the net forced."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from clock_designs import CELL_MAP_PATH
from stuck_at_campaign import DESIGNS, detected_on_protocol, finished_campaign
from stuck_at_campaign import flop_pin, launch_pattern


@pytest.fixture
def core() -> Any:
    from faultflow.runner.runner import _load_core

    found = _load_core()
    if found is None:
        pytest.skip("needs the C++ core")
    return found


@pytest.mark.integration
@pytest.mark.parametrize("name", DESIGNS)
def test_the_fast_grade_is_the_full_protocol_fault_by_fault(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    from faultflow.scan import combined

    c = finished_campaign(tmp_path, monkeypatch, core, name)
    q_stems = {r.fault_id for r in c.rows if r.fault_site_key in c.ctx.q_stem_site_keys}
    assert q_stems
    seen: set[int] = set()
    for load in c.loads:
        wanted = detected_on_protocol(core, c, launch_pattern(core, c, load), c.rows)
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
    c = finished_campaign(tmp_path, monkeypatch, core, name)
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
        elif flop_pin(row) and site.endswith(":D"):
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
        pattern = launch_pattern(core, c, load)
        wanted = detected_on_protocol(core, c, pattern, c.rows)
        exported = scan_pattern_to_dict(pattern)
        # And the outputs' values at the capture, to compare them there.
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
                released = "load" if not flop_pin(row) else "unload"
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

    c = finished_campaign(tmp_path, monkeypatch, core, "ring")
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
