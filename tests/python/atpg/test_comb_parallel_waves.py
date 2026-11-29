"""Combinational progressive ATPG with workers > 1 releases every wave result.

run_progressive_native_atpg and run_progressive_transition_atpg solve a round in
waves of workers * SAT_WAVE_FACTOR still-undetected faults. A fault a wave solved
can be detected by an earlier fault's pattern before its own turn (fault_drop_sat);
its result is then never read. It must be dropped, not kept until the round ends:
a SAT result holds the fault's whole vector, so kept results grow with the round.
The scan loop's twin is tests/python/scan/test_scan_parallel_waves.py.
"""

from __future__ import annotations

import gc
import json
import weakref
from pathlib import Path
from typing import Any

import pytest
from campaign_fixtures import campaign_id_for_cfg  # type: ignore[import]

from faultflow.config import load_config
from faultflow.runner.progressive_atpg import (
    SAT_WAVE_FACTOR,
    redundancy_model_id,
    run_progressive_native_atpg,
    run_progressive_transition_atpg,
)

ROOT = Path(__file__).resolve().parents[3]
CELL_LIB = ROOT / "cells" / "sky130" / "sky130_fd_sc_hd.json"
TOP = "inv_bank"
BITS = 24
WORKERS = 2


def _inv_bank_json(n: int) -> dict[str, object]:
    """`n` independent bits, A_i -> inverter -> Y_i: four faults a bit, so
    several waves at a small worker count, and a vector that tests one bit's
    faults tests other bits' faults too (their wave results go unread)."""
    ports: dict[str, Any] = {}
    cells: dict[str, Any] = {}
    netnames: dict[str, Any] = {}
    for i in range(n):
        a, y = 2 * i + 2, 2 * i + 3
        ports[f"A{i}"] = {"direction": "input", "bits": [a]}
        ports[f"Y{i}"] = {"direction": "output", "bits": [y]}
        cells[f"u_inv{i}"] = {
            "hide_name": 0,
            "type": "sky130_fd_sc_hd__inv_1",
            "parameters": {},
            "attributes": {},
            "port_directions": {"A": "input", "Y": "output"},
            "connections": {"A": [a], "Y": [y]},
        }
        for name, bit in ((f"A{i}", a), (f"Y{i}", y)):
            netnames[name] = {"hide_name": 0, "bits": [bit], "attributes": {}}
    return {
        "modules": {
            TOP: {
                "attributes": {"top": "1"},
                "ports": ports,
                "cells": cells,
                "netnames": netnames,
            }
        }
    }


def _core() -> Any:
    from faultflow.runner import runner as runner_mod

    core = runner_mod._load_core()
    if core is None:
        pytest.skip("C++ extension _faultflow_core is required")
    return core


def _cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transition: bool) -> Any:
    netlist = tmp_path / f"{TOP}.json"
    netlist.write_text(json.dumps(_inv_bank_json(BITS)) + "\n", encoding="utf-8")
    model = "model = transition\nlaunch = loc\n" if transition else ""
    cfg_path = tmp_path / "config.ofs"
    cfg_path.write_text(
        f"""
[design]
netlist = {netlist}
cell_lib = {CELL_LIB}

[fault_model]
{model}collapsing = false

[simulation]
unsupported_cells = fail

[atpg]
random_vectors = 0
max_rounds = 1
compaction = none
workers = {WORKERS}
fault_drop_sat = true

[report]
threshold = 100.0
""".strip() + "\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    cfg = load_config(cfg_path, top=TOP)
    cfg.output_dir.mkdir(parents=True, exist_ok=True)
    return cfg


def _model_id(fault_model: str) -> str:
    return redundancy_model_id(
        {
            "netlist_hash": "x",
            "cell_lib_hash": "y",
            "collapsing": 0,
            "unsupported_cells": "fail",
            "include_clock_faults": 0,
            "include_reset_faults": 0,
            "fault_model": fault_model,
        }
    )


class _Marker:
    pass


class _MarkingPool:
    """Stands in for ProcessPoolExecutor: solves each wave in this process with
    the real worker and tags every result with a marker. At each dispatch after
    the first it counts the markers still reachable (recorded, not asserted:
    the loop's `except Exception` around a wave would swallow an assertion)."""

    markers: list[weakref.ReferenceType[_Marker]] = []
    alive_at_dispatch: list[int] = []
    wave_sizes: list[int] = []

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def map(self, fn: Any, wave: Any) -> list[tuple[int, str, dict[str, Any]]]:
        tasks = list(wave)
        if _MarkingPool.markers:
            gc.collect()
            _MarkingPool.alive_at_dispatch.append(
                sum(ref() is not None for ref in _MarkingPool.markers)
            )
        _MarkingPool.wave_sizes.append(len(tasks))
        out = []
        for task in tasks:
            fid, result, solved = fn(task)
            marker = _Marker()
            _MarkingPool.markers.append(weakref.ref(marker))
            out.append((int(fid), result, {**solved, "_marker": marker}))
        return out

    def shutdown(self, *_args: Any, **_kwargs: Any) -> None:
        pass


@pytest.mark.unit
@pytest.mark.parametrize("transition", [False, True], ids=["stuck_at", "transition"])
def test_comb_parallel_releases_each_result_once_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transition: bool
) -> None:
    """GIVEN a round of more faults than one wave holds, with fault dropping on
    WHEN a later wave is dispatched
    THEN no earlier wave's result is still reachable, read or skipped (a fault
    detected before its turn), except two: the working copy of the fault
    processed last, and the previous wave's last result, which the wave loop's
    variable still names. The old loop kept every skipped fault's result
    (9, 17, 25, ... reachable, one wave's skips more at every dispatch)."""
    import faultflow.runner.progressive_atpg as progressive

    _core()
    cfg = _cfg(tmp_path, monkeypatch, transition)
    netlist = tmp_path / f"{TOP}.json"
    _MarkingPool.markers = []
    _MarkingPool.alive_at_dispatch = []
    _MarkingPool.wave_sizes = []
    monkeypatch.setattr(progressive, "ProcessPoolExecutor", _MarkingPool)

    run = run_progressive_transition_atpg if transition else run_progressive_native_atpg
    run(
        cfg,
        netlist,
        _model_id("transition" if transition else "stuck_at"),
        campaign_id=campaign_id_for_cfg(cfg, netlist),
    )

    assert _MarkingPool.alive_at_dispatch, "the round never took a second wave"
    assert max(_MarkingPool.wave_sizes) <= WORKERS * SAT_WAVE_FACTOR
    assert max(_MarkingPool.alive_at_dispatch) <= 2, (
        "earlier waves' results still reachable at a dispatch: "
        f"{_MarkingPool.alive_at_dispatch}"
    )
