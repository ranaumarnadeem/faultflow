"""A scan test holds the resets inactive, and the SAT solve is told: a fault that a
pattern with the reset active would show, but one with it inactive shows too, is
detected rather than tried until the rounds run out, and one that only a pattern with
the reset active shows is hold_unresolved, not redundant."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from clock_designs import DFXTP, cell, chip, gate, run_steps, write_design
from faultflow.config import load_config
from faultflow.db import connect, latest_campaign_id, summary
from scan_credit import credit_not_reproduced
from stuck_at_campaign import DFRTP

# Flops q0 to q9 (nets 10 to 19), and the nets the test below names.
FLOPS = 10
N0, B, C = 90, 91, 92


def _reset_as_data() -> dict[str, Any]:
    """Flops q0 to q9 take d0 to d9; r, cleared by the active-high rst (net 3), makes
    rst a held input, and the logic reads rst too:

    y = n0 & rst | n0 & q0 & ... & q8, n0 a buffer of q9: with rst at 0 one load of
    q0 to q8 in 512 shows n0's faults, with rst at 1 every load.
    z = b & rst, b a buffer of q0: only rst at 1 shows b's.
    w = c | 1, c a buffer of q1: nothing shows c's."""
    data = [20 + i for i in range(FLOPS)]
    cells = {f"f{i}": cell(DFXTP, CLK=2, D=d, Q=10 + i) for i, d in enumerate(data)}
    cells["g_n0"] = cell("sky130_fd_sc_hd__buf_1", A=19, X=N0)
    chain = N0
    for i in range(FLOPS - 1):
        cells[f"g_{i}"] = gate("and2", chain, 10 + i, 50 + i)
        chain = 50 + i
    cells |= {
        "g_a": gate("and2", N0, 3, 60),
        "g_y": gate("or2", 60, chain, 61),
        "g_b": cell("sky130_fd_sc_hd__buf_1", A=10, X=B),
        "g_z": gate("and2", B, 3, 62),
        "g_c": cell("sky130_fd_sc_hd__buf_1", A=11, X=C),
        "g_w": cell("sky130_fd_sc_hd__or2_1", A=C, B="1", X=63),
        "g_r": cell("sky130_fd_sc_hd__inv_1", A=3, Y=70),
        "r": cell(DFRTP, CLK=2, D=20, RESET_B=70, Q=71),
    }
    inputs = {"clk": 2, "rst": 3, **{f"d{i}": d for i, d in enumerate(data)}}
    return chip(cells, inputs, {"y": 61, "z": 62, "w": 63, "v": 71})


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("model", ["stuck_at", "loc", "los"])
def test_sat_knows_the_resets_are_held(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    require_cpp_core: Any,
    model: str,
    workers: int,
) -> None:
    monkeypatch.chdir(tmp_path)
    kind = "stuck_at" if model == "stuck_at" else f"transition\nlaunch = {model}"
    ofs = write_design(
        tmp_path,
        _reset_as_data(),
        f"[fault_model]\nmodel = {kind}\ncollapsing = false\n"
        f"[atpg]\nrandom_vectors = 0\nworkers = {workers}\n[scan]\nchains = 1\n",
    )
    exported = tmp_path / "patterns.json"
    sim = ["sim", "--scan", "--export-patterns", str(exported)]
    assert run_steps(ofs, ["init"], ["scan"], ["scan-check"], sim) == [0, 0, 0, 0]

    cfg = load_config(ofs, "chip")
    with connect(cfg.db_path) as conn:
        campaign = latest_campaign_id(conn, "scan")
        rows = conn.execute(
            "SELECT fault_site_key AS site, status, hold_unresolved AS hold "
            "FROM faults WHERE campaign_id = ? AND collapsed_into IS NULL",
            (campaign,),
        ).fetchall()
        data = summary(conn, campaign_id=campaign)
        reason, rejected = conn.execute(
            "SELECT atpg_terminal_reason, atpg_rejected_candidates FROM runs "
            "WHERE atpg_terminal_reason IS NOT NULL ORDER BY id DESC"
        ).fetchone()

    def verdicts(net: int) -> set[tuple[str, int]]:
        stem = f"net:{net}:stem"
        found = [(r["status"], r["hold"]) for r in rows if r["site"] == stem]
        assert len(found) == 2
        return set(found)

    assert verdicts(N0) == {("detected", 0)}
    assert verdicts(B) == {("undetected", 1)}
    assert verdicts(C) == {("redundant", 0)}
    assert data["hold_unresolved"] == sum(r["hold"] for r in rows) >= 2
    # Every candidate SAT returned is one the scan test applies.
    assert (reason, rejected) == ("COMPLETE", 0)
    patterns = json.loads(exported.read_text(encoding="utf-8"))
    assert patterns and all(p["capture_pi_values"]["rst"] is False for p in patterns)
    if model == "stuck_at":
        assert credit_not_reproduced(cfg, exported) == []
