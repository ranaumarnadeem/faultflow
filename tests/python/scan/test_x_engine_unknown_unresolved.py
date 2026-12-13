"""A fault that some value of an unknown would show, and no twin settles, is
reported as such (unknown_unresolved), not as blocked by a blackbox.

On the X engine a SAT solve can find a test only for some value of an unknown --
a latch's or loop's state, a floating bus, an x bit (POSSIBLE). When its candidate
earns nothing and neither twin (holds free, blackboxes transparent) settles the
fault, what blocks it is an unknown no scan test sets. The bus design (a two-driver
tristate bus, no blackbox) has such transition faults; they used to be flagged
blackbox_unresolved (Tessent's AU.BB: a test only if a blackbox could be driven or
observed), which is about blackboxes."""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest
from scan.test_x_engine_loop_bus_scan import BS
from x_scan_replay import campaign

from faultflow.reporter.coverage import _undetected_reason


@pytest.fixture
def flow_tools() -> None:
    from faultflow.runner.runner import _load_core

    if shutil.which("yosys") is None or _load_core() is None:
        pytest.skip("needs Yosys on PATH and the C++ core")


@pytest.mark.unit
def test_a_possible_sat_outcome_is_its_own_reason() -> None:
    assert _undetected_reason(False, False, False, "possible") == "unknown_unresolved"
    # The flags say more where they're set.
    assert _undetected_reason(False, False, False, "possible", True) == (
        "blackbox_unresolved"
    )


@pytest.mark.integration
def test_no_blackbox_no_fault_blocked_by_one(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg, _ = campaign(tmp_path, BS, "transition", "loc")
    conn = sqlite3.connect(cfg.db_path)
    try:
        (campaign_id,) = conn.execute(
            "SELECT MAX(id) FROM campaigns WHERE campaign_type = 'scan'"
        ).fetchone()
        flagged = conn.execute(
            "SELECT COUNT(*) FROM faults WHERE campaign_id = ? "
            "AND blackbox_unresolved = 1",
            (campaign_id,),
        ).fetchone()[0]
        unknown = conn.execute(
            "SELECT COUNT(*) FROM faults f JOIN fault_sat_outcome o "
            "ON o.fault_id = f.id AND o.campaign_id = f.campaign_id "
            "WHERE f.campaign_id = ? AND f.status = 'undetected' "
            "AND o.outcome = 'possible'",
            (campaign_id,),
        ).fetchone()[0]
    finally:
        conn.close()
    assert flagged == 0
    assert unknown > 0
