"""A resumed ``ff.py sim`` reports, and writes, the vectors its coverage needs: the
campaign's earlier ones with its own."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import faultflow.runner.runner as runner_mod
from faultflow.config import load_config
from faultflow.db import connect
from faultflow.db.run_vectors import earlier_vectors
from faultflow.runner import Runner

ROOT = Path(__file__).resolve().parents[3]
C17 = ROOT / "tests/benchmarks/iscas85/synth_sky130/c17.json"
C432 = ROOT / "tests/benchmarks/iscas85/synth_sky130/c432.json"


@pytest.fixture(autouse=True)
def _core() -> None:
    if runner_mod._load_core() is None:
        pytest.skip("C++ extension _faultflow_core is required")


def _cfg(tmp_path: Path, top: str, netlist: Path, compaction: str, **keys: Any) -> Any:
    model = keys.pop("model", "stuck_at")
    atpg = {"random_vectors": 4, "compaction": compaction, "workers": 1, **keys}
    path = tmp_path / "config.ofs"
    path.write_text(
        f"[design]\ntop = {top}\nnetlist = {netlist}\noutput_root = {tmp_path / 'o'}\n"
        f"[fault_model]\nmodel = {model}\ncollapsing = false\n[atpg]\n"
        + "".join(f"{key} = {value}\n" for key, value in atpg.items()),
        encoding="utf-8",
    )
    return load_config(path, top=top)


def _last_run(cfg: Any) -> dict[str, Any]:
    with connect(str(cfg.db_path)) as conn:
        run = dict(conn.execute("SELECT * FROM runs ORDER BY id DESC").fetchone())
        run["vectors"] = [
            (str(row["launch_pattern"]), str(row["pattern"]))
            for row in conn.execute(
                "SELECT launch_pattern, pattern FROM vectors WHERE run_id = ? "
                "ORDER BY vector_index",
                (run["id"],),
            )
        ]
    return run


def _missed(cfg: Any, netlist: Path, run: dict[str, Any]) -> set[int]:
    """The credited faults the run's own vectors don't detect, graded from nothing."""
    core = runner_mod._load_core()
    assert core is not None
    order = runner_mod._atpg_pi_names(netlist, cfg.top)
    with connect(str(cfg.db_path)) as conn:
        left = {
            int(row[0])
            for row in conn.execute(
                "SELECT id FROM faults WHERE status = 'detected' "
                "AND exclusion = 'none' AND collapsed_into IS NULL"
            )
        }
    assert left
    where = (str(netlist), str(cfg.cell_lib), str(cfg.db_path))
    for launch, pattern in run["vectors"]:
        vector = {name: pattern[i] == "1" for i, name in enumerate(order)}
        ids = sorted(left)
        if launch:
            first = {name: launch[i] == "1" for i, name in enumerate(order)}
            left -= set(
                core.compaction_pair_detections(*where, first, vector, order, ids)
            )
        else:
            left -= set(core.compaction_detections(*where, vector, order, ids))
    return left


@pytest.mark.parametrize("compaction", ["none", "reverse", "dynamic"])
def test_a_second_sim_reports_the_vectors_of_the_first(
    tmp_path: Path, compaction: str
) -> None:
    cfg = _cfg(tmp_path, "c17", C17, compaction)
    Runner(cfg).sim()
    first = _last_run(cfg)
    report = json.loads(cfg.coverage_json_path.read_text())
    assert first["vector_count"] == len(first["vectors"]) > 0

    message = Runner(cfg).sim()

    again = _last_run(cfg)
    assert again["vector_count"] == len(again["vectors"]) == first["vector_count"]
    assert again["id"] == first["id"]  # a finished campaign starts no run
    assert f"vectors={first['vector_count']} " in message
    assert (
        json.loads(cfg.coverage_json_path.read_text())["summary"] == report["summary"]
    )
    assert not _missed(cfg, C17, again)


@pytest.mark.parametrize("model", ["stuck_at", "transition"])
@pytest.mark.parametrize("compaction", ["none", "reverse"])
def test_a_resumed_runs_vectors_detect_everything_it_reports(
    tmp_path: Path, compaction: str, model: str
) -> None:
    # One conflict per solve (no part of the fingerprint) leaves the first run's
    # harder faults for the second.
    cfg = _cfg(
        tmp_path, "c432", C432, compaction, model=model, sat_conflict_schedule="1"
    )
    Runner(cfg).sim(max_rounds=1, target_coverage=100.0)
    first = _last_run(cfg)
    assert first["coverage"] < 100.0
    cfg = _cfg(tmp_path, "c432", C432, compaction, model=model)
    Runner(cfg).sim(max_rounds=4, target_coverage=100.0)
    second = _last_run(cfg)
    assert second["id"] != first["id"]
    assert second["coverage"] > first["coverage"]
    assert second["vector_count"] == len(second["vectors"])
    assert len(set(second["vectors"])) == len(second["vectors"])
    assert not _missed(cfg, C432, second)


def test_the_vectors_of_an_interrupted_run_are_carried_too(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, "c17", C17, "none")
    Runner(cfg).sim()
    with connect(str(cfg.db_path)) as conn:
        campaign = int(conn.execute("SELECT id FROM campaigns").fetchone()[0])
        done = [p for _, p in earlier_vectors(conn, campaign)]
        conn.execute(
            "INSERT INTO runs(campaign_id, status, vector_source) "
            "VALUES (?, 'running', 'native_sat_atpg')",
            (campaign,),
        )
        run = int(conn.execute("SELECT MAX(id) FROM runs").fetchone()[0])
        extra = next(p for p in (format(i, "05b") for i in range(32)) if p not in done)
        for index, pattern in enumerate([done[0], extra], 1):
            conn.execute(
                "INSERT INTO vectors(campaign_id, run_id, source, vector_index, "
                "pattern) VALUES (?, ?, 's', ?, ?)",
                (campaign, run, index, pattern),
            )
        conn.commit()
        assert [p for _, p in earlier_vectors(conn, campaign)] == [*done, extra]
