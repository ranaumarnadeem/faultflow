"""One scan run for both fault models ([fault_model] model = stuck_at,transition;
faultflow.scan.combined): the transition campaign, then the stuck-at campaign on top of
its launch-on-capture patterns, each a campaign and a report of its own. Neither may
lose a fault its own plain campaign detects, and a run it doesn't model is refused
before it starts."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from clock_designs import TOP, run_steps
from faultflow.config import ConfigError, load_config
from faultflow.db import connect, init_schema, latest_campaign_id
from stuck_at_campaign import DESIGNS, campaign_in, faults, finished_campaign
from stuck_at_campaign import (
    not_shown,
    pattern_of,
    patterns,
    scanned,
    transitions_shown,
)

BOTH = "model = stuck_at,transition\n"
PLAIN = {
    "scan": "model = stuck_at\n",
    "scan_transition": "model = transition\ncollapsing = false\n",
}


@pytest.fixture
def core() -> Any:
    from faultflow.runner.runner import _load_core

    found = _load_core()
    if found is None:
        pytest.skip("needs the C++ core")
    return found


def _campaign_types(db: Path) -> list[str]:
    """The scan campaigns, oldest first (`ff.py init` starts a combinational one)."""
    with connect(db) as conn:
        rows = conn.execute(
            "SELECT campaign_type FROM campaigns WHERE campaign_type != 'comb' "
            "ORDER BY id"
        )
        return [str(r["campaign_type"]) for r in rows]


@pytest.mark.integration
@pytest.mark.parametrize("name", DESIGNS)
def test_neither_model_loses_a_fault_its_own_campaign_detects(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """GIVEN a design run once for both models, and once for each on its own
    THEN each model's faults, exclusions and collapsing are its own campaign's, every
    one gets the same verdict, and the patterns kept show every detected one."""
    (tmp_path / "both").mkdir()
    both = finished_campaign(tmp_path / "both", monkeypatch, core, name, BOTH)
    db = tmp_path / "both" / both.cfg.db_path
    assert _campaign_types(db) == ["scan_transition", "scan"]
    for campaign_type, model in PLAIN.items():
        work = tmp_path / campaign_type
        work.mkdir()
        plain = finished_campaign(work, monkeypatch, core, name, model)
        assert faults(db, campaign_type) == faults(work / plain.cfg.db_path, "scan")

    two_clock = patterns(db, "scan_transition")
    assert all(launch for launch, _ in two_clock)
    # Each campaign's own patterns show its faults, without the other's.
    for campaign_type in PLAIN:
        c = campaign_in(
            tmp_path / "both", core, name, both.cfg, both.ctx, campaign_type
        )
        kept = patterns(db, campaign_type)
        assert not_shown(core, c, db, campaign_type, kept) == []


@pytest.mark.integration
@pytest.mark.parametrize("compaction", ["none", "reverse", "dynamic"])
def test_every_compaction_setting_keeps_both_models_coverage(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch, compaction: str
) -> None:
    c = finished_campaign(
        tmp_path,
        monkeypatch,
        core,
        "resets",
        BOTH,
        ["--set", f"atpg.compaction={compaction}"],
    )
    for campaign_type in PLAIN:
        open_faults = [
            key
            for key, fault in faults(c.cfg.db_path, campaign_type).items()
            if fault.exclusion == "none"
            and not fault.collapsed
            and fault.status not in ("detected", "redundant")
        ]
        assert open_faults == []


@pytest.mark.integration
def test_each_model_gets_its_report(
    tmp_path: Path,
    core: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The stuck-at report is where a plain run writes it, the transition one beside
    it, each its own campaign's; the run and `status` name both models."""
    c = finished_campaign(tmp_path, monkeypatch, core, "ring", BOTH)
    said = capsys.readouterr().out
    stuck_at = json.loads(c.cfg.coverage_json_path.read_text("utf-8"))
    path = c.cfg.coverage_json_path.with_name("coverage_report_transition.json")
    transition = json.loads(path.read_text("utf-8"))
    text = c.cfg.coverage_report_path
    texts = [text, text.with_name("coverage_transition.rpt")]
    for report, where, model, campaign_type in (
        (stuck_at, texts[0], "stuck_at", "scan"),
        (transition, texts[1], "transition", "scan_transition"),
    ):
        assert report["summary"]["fault_model"] == model
        found = faults(c.cfg.db_path, campaign_type).values()
        detected = sum(f.status == "detected" and not f.collapsed for f in found)
        assert report["summary"]["detected"] == detected
        assert report["run"]["vector_count"] == len(
            patterns(c.cfg.db_path, campaign_type)
        )
        assert f"fault_model:         {model}\n" in where.read_text("utf-8")
        assert f"{report['summary']['coverage_percent']:.3f}%" in said
        assert str(where) in said
    kept = {
        *patterns(c.cfg.db_path, "scan"),
        *patterns(c.cfg.db_path, "scan_transition"),
    }
    singles = sum(not launch for launch, _ in kept)
    assert (
        f"patterns={len(kept)} two_clock={len(kept) - singles} " f"one_clock={singles}"
    ) in said

    assert run_steps(tmp_path / "chip.ofs", ["status", "--scan"]) == [0]
    said = capsys.readouterr().out
    assert "model=stuck_at " in said and "model=transition " in said


@pytest.mark.integration
def test_a_second_run_asks_for_clean(
    tmp_path: Path,
    core: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Nothing resumes a run for both models: not itself, finished or interrupted, nor
    a plain run its stuck-at campaign; nor does it take over a plain run's."""
    ofs = scanned(tmp_path, monkeypatch, "ring", BOTH)
    db = load_config(ofs, TOP).db_path
    sim = ["sim", "--scan"]
    assert run_steps(ofs, [*sim, "--model", "stuck-at"]) == [0]

    def refused(*options: str) -> None:
        before = _campaign_types(db), faults(db, "scan")
        capsys.readouterr()
        assert run_steps(ofs, [*sim, *options]) != [0]
        assert "--clean" in capsys.readouterr().err
        assert (_campaign_types(db), faults(db, "scan")) == before

    refused()  # a plain campaign is there
    assert run_steps(ofs, [*sim, "--clean"]) == [0]
    assert _campaign_types(db) == ["scan_transition", "scan"]
    refused()
    refused("--model", "stuck-at")
    with connect(db) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("DELETE FROM campaigns WHERE campaign_type = 'scan'")
        conn.commit()
    refused()  # interrupted after its transition campaign
    assert run_steps(ofs, [*sim, "--clean"]) == [0]


@pytest.mark.integration
def test_what_it_does_not_model_is_refused_before_it_starts(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from faultflow.runner.runner import Runner, RunnerError

    ofs = scanned(tmp_path, monkeypatch, "resets", BOTH)
    cfg = load_config(ofs, TOP)
    assert cfg.fault_model.model == "stuck_at,transition"
    configs = {
        "los": replace(cfg, fault_model=replace(cfg.fault_model, launch="los")),
        "X engine": replace(cfg, simulation=replace(cfg.simulation, engine="x")),
        "compression": replace(cfg, compression=replace(cfg.compression, enabled=True)),
        "response compaction": replace(
            cfg, compaction=replace(cfg.compaction, enabled=True)
        ),
        "compression bypass": replace(cfg, scan_bypass=True),
        "INTEST": replace(cfg, test_mode="intest"),
        "EXTEST": replace(cfg, test_mode="extest"),
        "blackboxes": replace(cfg, blackbox_instances=("u_ram",)),
        "non-scan cells": replace(cfg, scan=replace(cfg.scan, nonscan_cells=("r0",))),
        "held inputs": replace(cfg, scan=replace(cfg.scan, hold=(("d0", 0),))),
        "random_only": replace(cfg, atpg=replace(cfg.atpg, random_only=True)),
    }
    for what, config in configs.items():
        with pytest.raises(RunnerError, match=what):
            Runner(config).sim(scan=True)
    with pytest.raises(RunnerError, match="--scan"):
        Runner(cfg).sim()
    with pytest.raises(RunnerError, match="--export-patterns"):
        Runner(cfg).sim(scan=True, export_patterns=tmp_path / "patterns.json")
    with pytest.raises(RunnerError, match="write-cnf"):
        Runner(cfg).write_cnf("net", "sa0", tmp_path / "out.cnf")
    assert _campaign_types(cfg.db_path) == []


@pytest.mark.integration
def test_an_unknown_value_only_the_scanned_netlist_shows_is_refused_too(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the config doesn't say is refused once the ATPG view is built, before the
    transition campaign that would run first."""
    from faultflow.runner.runner import Runner, RunnerError
    from faultflow.scan import detection_pipeline as pipeline

    ofs = scanned(tmp_path, monkeypatch, "ring", BOTH)
    cfg = load_config(ofs, TOP)
    build = pipeline.build_scan_pipeline_context
    some_map: Any = object()

    def compacted(*args: Any, **kwargs: Any) -> Any:
        return replace(build(*args, **kwargs), compaction_map=some_map)

    monkeypatch.setattr(pipeline, "build_scan_pipeline_context", compacted)
    with pytest.raises(RunnerError, match="response compaction"):
        Runner(cfg).sim(scan=True)
    assert _campaign_types(cfg.db_path) == []


@pytest.mark.integration
@pytest.mark.parametrize("compaction", ["none", "reverse"])
def test_an_added_two_clock_pattern_is_credited_for_open_transition_faults(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch, compaction: str
) -> None:
    """GIVEN a transition campaign with every detected fault open again, half of them
    as unresolved, and patterns the stuck-at ATPG added
    THEN exactly the faults the scan protocol shows on those patterns are detected,
    each pattern that detects one joins the campaign's, and a redundant fault stays
    one."""
    from faultflow.scan import combined

    runs: list[Any] = []
    credit = combined.credit_transitions

    def recorded(run: Any, loads: Any) -> Any:
        runs.append(run)
        return credit(run, loads)

    monkeypatch.setattr(combined, "credit_transitions", recorded)
    options = ["--set", f"atpg.compaction={compaction}"]
    both = finished_campaign(tmp_path, monkeypatch, core, "resets", BOTH, options)
    with connect(both.cfg.db_path) as conn:
        (newest,) = conn.execute(
            "SELECT MAX(id) FROM runs WHERE campaign_id = ?", (runs[0].campaign_id,)
        ).fetchone()
    run = runs[0]._replace(run_id=newest)  # compacted since, unless there is none
    c = campaign_in(tmp_path, core, "resets", both.cfg, both.ctx, "scan_transition")
    before = patterns(both.cfg.db_path, "scan_transition")
    with connect(both.cfg.db_path) as conn:
        conn.execute(
            "UPDATE faults SET status = 'undetected' "
            "WHERE campaign_id = ? AND status = 'detected'",
            (run.campaign_id,),
        )
        conn.execute(
            "UPDATE faults SET protocol_unresolved = 1 "
            "WHERE campaign_id = ? AND status = 'undetected' AND id % 2",
            (run.campaign_id,),
        )
        conn.commit()
    verdicts = faults(both.cfg.db_path, "scan_transition")
    left = [
        r
        for r in c.rows
        if verdicts[r.fault_site_key, r.fault_type].status == "undetected"
    ]
    added: list[tuple[str, str]] = []
    expected: set[int] = set()
    loads = [{pi: False for pi in c.order}, *c.loads[:4]]
    for load in loads:
        key = "".join("1" if load[pi] else "0" for pi in c.order)
        shown = transitions_shown(core, c, pattern_of(core, c, key, ""), left)
        left = [r for r in left if r.fault_id not in shown]
        expected |= shown
        if shown:
            added.append((key, ""))
    assert left and len(added) < len(loads)
    assert {fault_id % 2 for fault_id in expected} == {0, 1}

    assert credit(run, loads) == len(expected)
    with connect(both.cfg.db_path) as conn:
        detected = conn.execute(
            "SELECT id FROM faults WHERE campaign_id = ? AND status = 'detected'",
            (run.campaign_id,),
        ).fetchall()
        (count,) = conn.execute(
            "SELECT vector_count FROM runs WHERE id = ?", (run.run_id,)
        ).fetchone()
    assert {int(r["id"]) for r in detected} == expected
    after = patterns(both.cfg.db_path, "scan_transition")
    assert after[: len(before)] == before and count == len(after)
    assert [launch for launch, _ in after[len(before) :]] == [k for k, _ in added]
    redundant = {k for k, f in verdicts.items() if f.status == "redundant"}
    now = faults(both.cfg.db_path, "scan_transition")
    assert redundant == {k for k, f in now.items() if f.status == "redundant"}


def _with_model(tmp_path: Path, lines: str) -> Path:
    ofs = tmp_path / "model.ofs"
    ofs.write_text(
        f"[design]\nnetlist = chip.v\ntop = chip\n\n[fault_model]\n{lines}\n",
        encoding="utf-8",
    )
    return ofs


@pytest.mark.parametrize(
    "value", ["stuck_at,transition", "transition, stuck_at", " stuck_at , transition"]
)
def test_the_config_takes_both_models_in_any_order(tmp_path: Path, value: str) -> None:
    """Collapsing, on by default, is the stuck-at list's alone."""
    cfg = load_config(_with_model(tmp_path, f"model = {value}"), "chip")
    assert cfg.fault_model.model == "stuck_at,transition"
    assert cfg.fault_model.collapsing


@pytest.mark.parametrize("value", ["stuck_at,", "stuck_at,stuck_at", "both", ""])
def test_the_config_refuses_another_list_of_models(tmp_path: Path, value: str) -> None:
    with pytest.raises(ConfigError, match="stuck_at,transition"):
        load_config(_with_model(tmp_path, f"model = {value}"), "chip")


def test_the_command_line_takes_both_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from faultflow import cli

    seen: list[Any] = []

    class Service:
        def __init__(self, **_: Any) -> None: ...

        def run_atpg(self, cfg: Any, **_: Any) -> Any:
            seen.append(cfg)
            return type("Result", (), {"message": "done"})()

    monkeypatch.setattr(cli, "FlowService", Service)
    ofs = _with_model(tmp_path, "model = stuck_at")
    options = ["--scan", "--model", "stuck-at,transition"]
    assert cli.main(["sim", "--top", "chip", "-c", str(ofs), *options]) == 0
    assert seen[0].fault_model.model == "stuck_at,transition"
    assert seen[0].fault_model.collapsing


def test_a_project_takes_one_model(tmp_path: Path) -> None:
    from faultflow.project.manifest import ProjectError
    from faultflow.project.soc_flow import run_soc_project

    base = load_config(_with_model(tmp_path, BOTH), "chip")
    never: Any = None
    with pytest.raises(ProjectError, match="one fault model"):
        run_soc_project(never, base, run_atpg=never, check_scan=never, out=tmp_path)


def test_an_older_database_takes_the_new_campaign_type(tmp_path: Path) -> None:
    """GIVEN a database whose campaigns table predates the transition half's type
    THEN opening it keeps its campaigns and what refers to them, and takes the type."""
    from faultflow.db import sqlite as schema

    newest = ", 'scan_transition'"
    assert newest in schema.SCHEMA_V3
    db = tmp_path / "old.sqlite"
    with sqlite3.connect(db) as raw:
        raw.executescript(schema.SCHEMA_V3.replace(newest, ""))
        raw.execute("PRAGMA user_version = 10")
    insert = (
        "INSERT INTO campaigns (campaign_type, top, netlist_hash, cell_lib_hash, "
        "config_hash, template_hash, yosys_version, faultflow_version, collapsing, "
        "unsupported_cells, include_clock_faults, include_reset_faults) "
        "VALUES (?, 'chip', '', '', '', '', '', '', 1, 'fail', 0, 0)"
    )
    with connect(db) as conn:
        for kind in ("scan", "scan_bypass"):
            conn.execute(insert, (kind,))
        conn.execute("INSERT INTO runs (campaign_id, status) VALUES (2, 'complete')")
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, ("scan_transition",))
        conn.rollback()
        init_schema(conn)
        conn.execute(insert, ("scan_transition",))
        conn.commit()
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert latest_campaign_id(conn, "scan_transition") == 3
        assert [r["campaign_id"] for r in conn.execute("SELECT * FROM runs")] == [2]
    assert _campaign_types(db) == ["scan", "scan_bypass", "scan_transition"]
