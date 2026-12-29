"""New patterns for a finished scan campaign (faultflow.patterns).

- After commit-patterns, every fault the campaign credits is one its exported patterns
  detect in the full scan protocol, none is lost, and the patterns replay on the sky130
  cells; the campaign can be resumed, and its other commands go on.
- A dry run, a refusal and a failure half way change nothing.
- What the database keeps of a pattern is what the campaign itself would have."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from faultflow.cli import main
from faultflow.config import load_config
from faultflow.patterns import commit as commit_module
from faultflow.patterns.campaign import Campaign
from faultflow.runner.runner import _load_core
from scan_credit import credit_not_reproduced
from scan_replay import replay_on_cells
from wave_design import campaign_of

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("yosys") is None, reason="needs Yosys on PATH"),
]
# A campaign whose ATPG gives up at once, which leaves faults to make patterns for with
# the limit raised.
LOW = "[atpg]\nrandom_vectors = 2\nsat_conflict_schedule = 1\n"
RAISED = ("--set", "atpg.sat_conflict_schedule=10000")


class Work:
    def __init__(self, work: Path, model: str, capsys: Any, low: bool) -> None:
        self.model = model
        more = ("--max", "1") if low else ()
        extra = LOW if low else ""
        self.ofs, self.where = campaign_of(work, model, *more, extra=extra)
        self.cfg = load_config(self.ofs, "acc")
        self.export = work / "p.json"
        self._capsys = capsys

    def run(self, *command: str) -> str:
        self._capsys.readouterr()
        assert main([*command, *self.where]) == 0, command
        return str(self._capsys.readouterr().out)

    def refused(self, *command: str) -> str:
        self._capsys.readouterr()
        with pytest.raises(SystemExit):
            main([*command, *self.where])
        return str(self._capsys.readouterr().err)

    def json(self, *command: str) -> Any:
        return json.loads(self.run(*command, "--json"))

    def patterns(self) -> list[Any]:
        return list(json.loads(self.export.read_text(encoding="utf-8")))

    def faults(self, status: str) -> dict[int, dict[str, Any]]:
        listed = self.json("list-faults", "--status", status, "--limit", "99999")
        return {fault["id"]: fault for fault in listed["faults"]}

    def state(self) -> tuple[str, list[Any]]:
        """The exported file and every table but the cells' names."""
        rows: list[Any] = []
        with sqlite3.connect(self.cfg.db_path) as conn:
            for (name,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            ).fetchall():
                if name != "cell_names":
                    rows.append(
                        (name, conn.execute(f"SELECT * FROM {name}").fetchall())
                    )
        return hashlib.sha256(self.export.read_bytes()).hexdigest(), rows

    def credits_hold(self) -> None:
        loc = self.model == "transition"
        assert credit_not_reproduced(self.cfg, self.export, loc=loc) == []


@pytest.fixture(params=["stuck_at", "transition"])
def short(
    request: pytest.FixtureRequest, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> Work:
    if _load_core() is None:
        pytest.skip("needs the C++ core")
    return Work(tmp_path, request.param, capsys, low=True)


def _make(work: Work, count: int) -> list[int]:
    """New patterns for faults the campaign misses, as many as ATPG has tests for."""
    made: list[int] = []
    for fault in work.faults("undetected"):
        if len(made) == count:
            break
        try:
            given = ["new-pattern", "--fault", str(fault), *RAISED]
            assert main([*given, *work.where]) == 0
            made.append(fault)
        except SystemExit:
            continue  # untestable, or a pattern that is there already
    assert len(made) == count
    return made


@pytest.mark.parametrize("keep_all", [False, True])
def test_commit_gains_what_it_was_made_for_and_loses_nothing(
    short: Work, keep_all: bool, tmp_path: Path
) -> None:
    old, before = short.patterns(), short.faults("detected")
    made = _make(short, 3)
    listed = short.json("list-new-patterns")["waiting"]
    assert [row["number"] for row in listed] == [1, 2, 3]
    assert all(f in row["detects_undetected"] for f, row in zip(made, listed))
    flags = ["--keep-all"] if keep_all else []

    state = short.state()
    dry = short.json("commit-patterns", "--dry-run", *flags)
    assert short.state() == state
    said = short.json("commit-patterns", *flags)
    assert {k: v for k, v in said.items() if k != "backup"} == {**dry, "dry_run": False}

    after, patterns = short.faults("detected"), short.patterns()
    assert set(before) <= set(after) and set(made) <= set(after)
    assert set(after) - set(before) == set(said["faults_gained"])
    assert len(patterns) == said["patterns_after"]
    assert json.loads(Path(said["backup"]).read_text(encoding="utf-8")) == old
    if keep_all:
        assert patterns[: len(old)] == old and len(patterns) == len(old) + 3
    else:
        kept = [p for p in patterns if p in old]
        assert kept == [p for p in old if p in kept]  # in their old order
        assert said["old_dropped"] == len(old) - len(kept)
    short.credits_hold()
    if shutil.which("iverilog"):
        assert replay_on_cells(short.cfg, short.export, tmp_path / "cells") == []
    assert short.json("list-new-patterns")["waiting"] == []

    report = json.loads(short.cfg.coverage_json_path.read_text(encoding="utf-8"))
    assert report["summary"]["detected"] == len(after)
    # The campaign's other commands take the new file as its own.
    assert "waveform written" in short.run("write-vcd", "--fault", str(made[0]))
    # Resumed, it goes on from here.
    export = ["--export-patterns", str(short.export)]
    assert main(["sim", "--scan", *export, *short.where]) == 0
    assert set(after) <= set(short.faults("detected"))
    short.credits_hold()


def test_the_database_has_the_patterns_as_the_campaign_writes_them(short: Work) -> None:
    campaign = Campaign(short.cfg)
    with sqlite3.connect(short.cfg.db_path) as conn:
        run = "(SELECT MAX(run_id) FROM vectors WHERE campaign_id = ?)"
        rows = conn.execute(
            "SELECT vector_index, pattern, launch_pattern FROM vectors "
            f"WHERE run_id = {run} ORDER BY vector_index",
            (campaign.id,),
        ).fetchall()
    assert rows and commit_module._vector_rows(campaign, campaign.patterns) == rows


def test_a_failure_half_way_changes_nothing(
    short: Work, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make(short, 2)
    state = short.state()

    def broken(path: Path, data: Any) -> None:
        path.write_text("[]", encoding="utf-8")
        raise OSError("disk full")

    monkeypatch.setattr("faultflow.runner.runner._replace_json", broken)
    with pytest.raises(OSError):
        main(["commit-patterns", *short.where])
    assert short.state() == state


def test_patterns_of_a_file_and_the_waiting_list(short: Work, tmp_path: Path) -> None:
    assert "no new patterns are waiting" in short.refused("commit-patterns")
    assert "no new patterns" in short.run("list-new-patterns")
    out = tmp_path / "one.vcd"
    fault = next(iter(short.faults("detected")))
    short.run("write-vcd", "--fault", str(fault), "--new", *RAISED, "-o", str(out))
    mine = out.with_suffix(".json")
    assert "1 waiting" in short.run("new-pattern", "--patterns", str(mine))
    assert "there already" in short.refused("new-pattern", "--patterns", str(mine))
    given = json.loads(mine.read_text(encoding="utf-8"))
    given[0]["expected_unload"]["0"][0] ^= True
    mine.write_text(json.dumps(given), encoding="utf-8")
    assert "expects another value" in short.refused(
        "new-pattern", "--patterns", str(mine)
    )
    del given[0]["load_seqs"]["0"]
    mine.write_text(json.dumps(given), encoding="utf-8")
    assert "no exported scan pattern" in short.refused(
        "new-pattern", "--patterns", str(mine)
    )
    good = short.patterns()[0]
    for key in ("load_seqs", "expected_unload"):
        # A bit too few, or none: nothing would compare what the fault changes.
        for cut in ({**good[key], "0": good[key]["0"][1:]}, {}):
            mine.write_text(json.dumps([{**good, key: cut}]), encoding="utf-8")
            said = short.refused("new-pattern", "--patterns", str(mine))
            assert "every chain with" in said or "no exported scan pattern" in said
    mine.write_text("not JSON", encoding="utf-8")
    assert "isn't JSON" in short.refused("new-pattern", "--patterns", str(mine))
    assert "give a fault" in short.refused("new-pattern")
    assert "no new pattern 7" in short.refused("drop-new-pattern", "7")
    assert "or -all" in short.refused("drop-new-pattern")
    assert "dropped 1" in short.run("drop-new-pattern", "1")
    _make(short, 2)
    assert "dropped 2" in short.run("drop-new-pattern", "--all")


def test_a_changed_or_missing_export_is_refused(short: Work) -> None:
    _make(short, 1)
    text = short.export.read_text(encoding="utf-8")
    short.export.write_text(text + " ", encoding="utf-8")
    assert "changed since they were exported" in short.refused("commit-patterns")
    short.export.unlink()
    assert "is gone" in short.refused("commit-patterns")


def test_a_pattern_that_adds_nothing_is_left_out(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], require_cpp_core: Any
) -> None:
    work = Work(tmp_path, "stuck_at", capsys, low=False)
    fault = next(iter(work.faults("detected")))
    work.run("new-pattern", "--fault", str(fault))
    detected, count = work.faults("detected"), len(work.patterns())
    said = work.json("commit-patterns")
    assert said["patterns_after"] <= count + 1 and said["faults_gained"] == []
    assert set(work.faults("detected")) == set(detected)
    work.credits_hold()


def test_the_shell_commands(tmp_path: Path, require_cpp_core: Any) -> None:
    from faultflow.shell.session import ProjectSession
    from faultflow.shell.tcl_bridge import TclBridge
    from wave_design import RTL

    (tmp_path / "acc.v").write_text(RTL, encoding="utf-8")
    bridge = TclBridge(ProjectSession(output_root=tmp_path / "output"))
    for line in (
        f"read_netlist {tmp_path / 'acc.v'} -top acc",
        "use_lib_cells sky130",
        "synth",
        "add_scan -chains 2",
        "check_scan",
        "set_option atpg.random_vectors 2",
        "set_option atpg.sat_conflict_schedule 1",
        f"run_atpg -scan -max 1 -export-patterns {tmp_path / 'p.json'}",
        "set_option atpg.sat_conflict_schedule 10000",
    ):
        bridge.eval(line)
    listed = bridge.decode_result(bridge.eval("list_faults -status undetected -json"))
    assert listed is not None
    faults = json.loads(str(listed["message"]))["faults"]
    code = "catch {new_pattern -fault %d} said; set said"
    for fault in faults[:6]:
        bridge.eval(code % fault["id"])
    text = bridge.decode_result(bridge.eval("commit_patterns"))
    assert text is not None and "run write_patterns" in str(text["message"])


@pytest.mark.parametrize("says", ["everything", "nothing"])
def test_only_the_protocol_credits(
    short: Work, monkeypatch: pytest.MonkeyPatch, says: str
) -> None:
    """The ATPG view chooses the patterns, but isn't believed: with one that says a
    pattern detects every fault, or none, no credit is lost and none is made up."""

    def detects(self: Any, index: int, faults: set[int]) -> set[int]:
        return set(faults) if says == "everything" else set()

    monkeypatch.setattr(commit_module._View, "detects", detects)
    before = set(short.faults("detected"))
    for fault in list(short.faults("undetected"))[:6]:
        try:
            main(["new-pattern", "--fault", str(fault), *RAISED, *short.where])
        except SystemExit:
            continue  # no pattern can show it
    said = short.json("commit-patterns")
    after = set(short.faults("detected"))
    assert after == before | set(said["faults_gained"])
    short.credits_hold()
