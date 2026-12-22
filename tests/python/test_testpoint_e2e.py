"""add_tp / reject_tp end to end, through OpenTestability itself.

Each test-point iteration is another design to the campaign fingerprint, so its
campaign runs in a workspace of its own; the session then works in the active
version's workspace, the next add_tp builds on the active netlist, and reject_tp
goes back to the one before. Skipped unless OpenTestability's ``opentest`` is
found: ``FAULTFLOW_OPENTEST`` (a path) or ``opentest`` on PATH.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
C432 = ROOT / "tests/benchmarks/iscas85/synth_sky130/c432.json"


def _opentest() -> str | None:
    given = os.environ.get("FAULTFLOW_OPENTEST")
    if given:
        return given if Path(given).exists() else None
    return shutil.which("opentest")


@pytest.mark.unit
def test_inserted_points_are_counted_from_the_netlists(tmp_path: Path) -> None:
    """analyze_and_add_tp prints no JSON report: the new tp_obs_* and tp_ctrl_*
    cells are the points (a second iteration's earlier ones aren't counted)."""
    from faultflow.testpoint.opentest_driver import _count_inserted

    def netlist(path: Path, cells: list[str]) -> Path:
        top = {"attributes": {"top": "00000000000000000000000000000001"}}
        module = {**top, "cells": {name: {} for name in cells}}
        path.write_text(json.dumps({"modules": {"d": module}}), encoding="utf-8")
        return path

    before = netlist(tmp_path / "a.json", ["g1", "tp_obs_x_buf", "tp_ctrl_y_or"])
    after = netlist(
        tmp_path / "b.json",
        ["g1", "tp_obs_x_buf", "tp_ctrl_y_or", "tp_obs_z_buf", "tp_ctrl_w_and"]
        + ["tp_ctrl_v_or", "tp_force0_inv"],
    )
    assert _count_inserted(before, after) == (1, 2)
    assert _count_inserted(before, tmp_path / "missing.json") == (0, 0)


@pytest.mark.integration
def test_add_tp_runs_each_iteration_in_its_own_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opentest = _opentest()
    if opentest is None:
        pytest.skip("OpenTestability (opentest) isn't available")
    if not C432.exists():
        pytest.skip("c432 netlist missing")
    from faultflow.db import connect, latest_campaign_id
    from faultflow.shell.session import ProjectSession
    from faultflow.testpoint import opentest_driver

    # The sky130 profile names its cell map from the checkout's root.
    monkeypatch.chdir(ROOT)
    source = tmp_path / "c432.json"
    shutil.copy(C432, source)
    session = ProjectSession(output_root=tmp_path / "output")
    session.read_netlist(source, "c432")
    session.use_lib_cells("sky130")
    session.set_option("testpoint.opentest", opentest)
    session.set_option("testpoint.max_points", "4")
    session.run_atpg()
    design = tmp_path / "output" / "c432"
    baseline_db = session.materialize_config().db_path

    comparison = session.add_tp()
    tp_inserted = comparison["tp_inserted"]
    assert isinstance(tp_inserted, dict) and tp_inserted["total"] > 0
    state = json.loads((design / "tp/state.json").read_text(encoding="utf-8"))
    iter1 = state["versions"][1]
    assert iter1["output_root"] == str(design / "tp/iter1")
    assert session.source == Path(iter1["netlist_path"])
    # The active version's workspace: its campaign resumes, not a mismatch.
    cfg = session.materialize_config()
    assert cfg.output_root == design / "tp/iter1"
    assert cfg.db_path != baseline_db
    session.run_atpg()
    with connect(cfg.db_path) as conn:
        assert latest_campaign_id(conn, "comb") == iter1["campaign_id"]
    with connect(baseline_db) as conn:
        assert latest_campaign_id(conn, "comb") == state["versions"][0]["campaign_id"]

    # The next add_tp puts its points into the active netlist, iteration 1's.
    inputs: list[Path] = []
    real_insert = opentest_driver.insert_test_points

    def recording_insert(binary, input_netlist, *args, **kwargs):  # type: ignore
        inputs.append(Path(input_netlist))
        return real_insert(binary, input_netlist, *args, **kwargs)

    monkeypatch.setattr(opentest_driver, "insert_test_points", recording_insert)
    try:
        session.add_tp()
    except RuntimeError:
        # OpenTestability can't yet insert into a netlist that already has its
        # test points (it re-adds tp_force0/tp_force1). The failed iteration
        # leaves no directory and the active version stays iteration 1.
        assert not (design / "tp/iter2").exists()
        assert session.source == Path(iter1["netlist_path"])
    else:
        assert session.source == design / "tp/iter2/c432_tp.json"
        assert session.reject_tp().startswith("rejected")
    assert inputs == [Path(iter1["netlist_path"])]

    # reject_tp: back to the baseline netlist and the design's own workspace; the
    # rejected iteration's files stay, and a new one takes the next free name.
    assert session.reject_tp() == "rejected tp_iter1; restored to baseline"
    assert session.source == source
    assert session.materialize_config().output_root == tmp_path / "output"
    assert (design / "tp/iter1/c432_tp.json").exists()
    monkeypatch.setattr(opentest_driver, "insert_test_points", real_insert)
    session.add_tp()
    state = json.loads((design / "tp/state.json").read_text(encoding="utf-8"))
    assert len(state["versions"]) == 2
    assert state["versions"][1]["output_root"] != str(design / "tp/iter1")
