"""diagnose and write-fail-log (faultflow.diagnosis).

- What a fault is said to fail is what the waveform simulator, a different one, sees.
- Every fault the patterns detect is in the best group of its own fail log, and explains
  all of it, also when the tester stopped early.
- A fault put into the sky130 netlist and run in Icarus Verilog is found from what our
  testbench prints.
- A broken chain is said to be one; a log that isn't of these patterns is refused."""

from __future__ import annotations

import argparse
import json
import random
import re
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from faultflow.cli import main
from faultflow.config import load_config
from faultflow.diagnosis import command as commands
from faultflow.diagnosis.fail_log import (
    CAPTURE,
    Bit,
    FailLog,
    FailLogError,
    read,
    write,
)
from faultflow.diagnosis.match import explain
from faultflow.netlist.show import Looker
from faultflow.patterns.grade import ProtocolGrader
from faultflow.scan.reports import load_manifest
from faultflow.wave.trace import TRANSITION
from netlist_fault import stuck_netlist
from wave_design import campaign_of

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("yosys") is None, reason="needs Yosys on PATH"),
]


class Case:
    def __init__(self, work: Path, model: str) -> None:
        self.work, self.model = work, model
        # The reset's faults left out, as by default.
        self.ofs, self.where = campaign_of(work, model, resets=False)
        self.cfg = load_config(self.ofs, "acc")
        given = argparse.Namespace(patterns=None, pattern=None)
        self.bench = commands._bench(self.cfg, given)
        self.compares = commands._compares(self.bench, given)
        self.candidates = commands._Candidates(
            self.bench, Looker(self.bench.graph, self.cfg.db_path)
        )
        self.grader = ProtocolGrader(
            self.bench, load_manifest(self.cfg.scan_manifest_path)
        )
        self.numbers = list(range(len(self.bench.patterns)))
        faults = self.candidates.faults
        self.table: list[list[set[Bit]]] = []  # by pattern, then fault
        for number in self.numbers:
            shown = self.grader.shows(self.bench.patterns[number], faults)
            self.table.append(
                [
                    commands._bits(number, shown[i]) if i in shown else set()
                    for i in range(len(faults))
                ]
            )

    def fails(self, index: int) -> set[Bit]:
        return set().union(*(row[index] for row in self.table))

    def explain(self, log: FailLog) -> Any:
        def predict(number: int, indices: Sequence[int]) -> list[set[Bit]]:
            return [self.table[number][i] for i in indices]

        return explain(
            log,
            self.numbers,
            len(self.candidates.faults),
            predict,
            self.compares.when,
        )

    def run(self, *command: str) -> None:
        assert main([*command, *self.where]) == 0, command


@pytest.fixture(scope="module", params=["stuck_at", "transition"])
def case(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Case:
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    return Case(tmp_path_factory.mktemp("diagnosis"), request.param)


def test_what_a_fault_fails_is_what_the_waveform_simulator_sees(case: Case) -> None:
    chosen = random.Random(1).sample(range(len(case.candidates.faults)), 60)
    compared = 0
    for index in chosen:
        fault = case.candidates.faults[index]
        for number in case.numbers:
            program, _, _, _, failed = case.bench.play(
                [number], (), fault, strobes=True
            )
            first = next(i for i, c in enumerate(program) if c.phase == "unload")
            seen = {
                Bit(
                    number,
                    s.output,
                    CAPTURE if s.cycle < first else s.cycle - first,
                )
                for s in failed
            }
            assert seen == case.table[number][index], case.candidates.name(index)
            compared += len(seen)
    assert compared > 100


def test_every_detected_fault_explains_its_own_log(case: Case) -> None:
    found = 0
    for index in range(len(case.candidates.faults)):
        bits = case.fails(index)
        if not bits:
            continue
        log = FailLog(frozenset(bits))
        best = case.explain(log)[0]
        assert index in best.members and best.exact(log), case.candidates.name(index)
        assert all(case.fails(i) == bits for i in best.members)
        found += 1
    assert found > 100


def test_a_tester_that_stops_early(case: Case, tmp_path: Path) -> None:
    for index in random.Random(2).sample(range(len(case.candidates.faults)), 60):
        bits = case.fails(index)
        if len(bits) < 4:
            continue
        text, count = write(case.compares, bits, max_fails=3)
        assert count == 3 and text.endswith("stopped\n")
        for log in (
            read(text, case.compares),
            read(text.removesuffix("stopped\n"), case.compares, 3),
        ):
            assert log.cut and len(log.bits) == 3
            best = case.explain(log)[0]
            assert index in best.members and best.exact(log)


def test_two_defects_are_not_passed_off_as_one(
    case: Case, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    detected = [i for i in range(len(case.candidates.faults)) if case.fails(i)]
    everything = {frozenset(case.fails(i)) for i in detected}
    chosen = random.Random(3)
    for _ in range(200):
        one, two = chosen.sample(detected, 2)
        both = frozenset(case.fails(one) | case.fails(two))
        if not any(both <= known for known in everything):
            break
    else:
        pytest.fail("no pair of faults that no third explains")
    groups = case.explain(FailLog(both))
    assert groups and groups[0].explained < both
    path = tmp_path / "two.csv"
    path.write_text(write(case.compares, both)[0], encoding="utf-8")
    capsys.readouterr()
    case.run("diagnose", "--fail-log", str(path))
    assert "no single fault explains them all" in capsys.readouterr().out


# --- the commands ---------------------------------------------------------------------


def _graded(case: Case) -> list[int]:
    """Faults of the campaign's own model that the patterns detect."""
    return [
        i
        for i, number in enumerate(case.candidates.numbers)
        if number is not None and case.fails(i)
    ]


def test_the_two_commands_find_a_fault_again(
    case: Case, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "fails.csv"
    broken = 0
    for index in random.Random(4).sample(_graded(case), 12):
        number = case.candidates.numbers[index]
        capsys.readouterr()
        case.run("write-fail-log", "--fault", str(number), "-o", str(path))
        said = capsys.readouterr().out
        case.run("diagnose", "--fail-log", str(path), "--json")
        data = json.loads(capsys.readouterr().out)
        if "breaks a scan chain" in said:
            assert data["chain_test"] == "failed" and data["broken_chains"]
            broken += 1
        else:
            assert data["explained"] and data["candidates"][0]["extra"] == 0
            assert number in [f["fault"] for f in data["candidates"][0]["faults"]]
            case.run("diagnose", "--fail-log", str(path))
            out = capsys.readouterr().out
            assert f"explains {data['failing_bits']} of" in out
        with pytest.raises(SystemExit):
            main(
                ["write-fail-log", "--fault", str(number), "-o", str(path), *case.where]
            )
        assert "choose a new filename" in capsys.readouterr().err
        path.unlink()
    assert broken < 12


def test_a_flop_by_its_place_in_the_chain(case: Case) -> None:
    """chain1:0 is the flop nearest the scan input: its bit comes out last."""
    index = next(
        i
        for i in range(len(case.candidates.faults))
        if any(b.shift != CAPTURE for b in case.fails(i))
    )
    bits = case.fails(index)
    text, _ = write(case.compares, bits)
    names = list(case.bench.graph.chains)

    def renamed(found: re.Match[str]) -> str:
        name = names[case.bench.chip.scan_outs.index(found[1])]
        place = len(case.bench.graph.chains[name]) - 1 - int(found[2])
        return f"{name}:{place}"

    by_flop = re.sub(r"(scan_out_\d+):(\d+)", renamed, text)
    assert by_flop != text and read(by_flop, case.compares).bits == bits


def test_logs_that_are_refused(case: Case) -> None:
    compares = case.compares
    pattern = case.bench.patterns[0]
    good = int(pattern["capture_pi_values"]["any"])
    for text, says in (
        ("", "no failures"),
        ("pattern,where,seen\n", "no failures"),
        (f"9999,any,{1 - good}", "no pattern 9999"),
        (f"0,any,{good}", "is no failure"),
        ("0,none,1", "no output"),
        ("0,scan_out_0:99,1", "doesn't compare scan_out_0:99"),
        ("0,scan_out_0,1", "doesn't compare scan_out_0"),
        ("0,chain0:99,1", "no chain0:99"),
        ("0,any,2", "seen is 0, 1 or x"),
        ("0", "isn't pattern,where,seen"),
        ("x,any,1", "no pattern number"),
        (f"stopped\n0,any,{1 - good}", "comes after"),
        ("chain_test,any,1", "compares scan outputs"),
        ("MISMATCH pattern 0 unload, cycle 9, scan_out_0: expected 1, got 0", "older"),
        ("MISMATCH what is this", "write the testbench again"),
    ):
        with pytest.raises(FailLogError, match=re.escape(says)):
            read(text, compares)
    assert read(f"# a note\n0,any\n0, any , {1 - good}", compares).bits == {
        Bit(0, "any")
    }


# --- not our own simulator ------------------------------------------------------------


@pytest.mark.skipif(shutil.which("iverilog") is None, reason="needs Icarus Verilog")
def test_a_fault_in_the_netlist_is_found_from_the_testbenchs_output(
    case: Case, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Stuck-at faults of the logic, permanent in every cycle as on a real chip: the
    diagnosis names the one that was put in."""
    tb = tmp_path / "tb.v"
    case.run("write-testbench", "--patterns", str(case.work / "p.json"), "-o", str(tb))
    script = tb.with_suffix(".sh").read_text(encoding="utf-8")
    netlist = next(w for w in re.findall(r"\S+\.v\b", script) if w.endswith("_scan.v"))
    (techmapped,) = (case.work / "output").rglob("scan_techmap_check.json")
    scanned = case.bench.chip.json_path
    assert scanned is not None
    stuck = [
        i
        for i, fault in enumerate(case.candidates.faults)
        if fault.kind not in TRANSITION and case.fails(i)
    ]
    found = chains = 0
    for index in random.Random(5).sample(stuck, 16):
        fault, key = case.candidates.faults[index], case.candidates.keys[index]
        stuck_netlist(techmapped, scanned, "acc", key, fault.stuck, tmp_path / "bad.v")
        run = tmp_path / "run.sh"
        run.write_text(script.replace(netlist, "bad.v"), encoding="utf-8")
        done = subprocess.run(["sh", str(run)], capture_output=True, text=True)
        assert done.returncode == 1, (key, done.stdout, done.stderr)
        log = tmp_path / "said.log"
        log.write_text(done.stdout, encoding="utf-8")
        capsys.readouterr()
        case.run("diagnose", "--fail-log", str(log), "--json")
        data = json.loads(capsys.readouterr().out)
        if data["chain_test"] == "failed":
            chains += 1
            continue
        best = data["candidates"][0]
        assert (key, fault.kind) in [(f["site"], f["type"]) for f in best["faults"]]
        assert data["explained"] and best["extra"] == 0, key
        found += 1
    assert found >= 8, (found, chains)


def test_many_faults_that_look_alike_are_all_kept() -> None:
    """500 faults alike on every failing pattern, among 500 that fail one bit too many:
    a passing pattern tells the one that was put in from the others."""
    failing = {n: {Bit(n, "y"), Bit(n, "z")} for n in range(4)}

    def predict(number: int, indices: Sequence[int]) -> list[set[Bit]]:
        if number == 4:
            return [set() if i == 499 else {Bit(4, "y")} for i in indices]
        more = Bit(number, "w")
        return [failing[number] | ({more} if i >= 500 else set()) for i in indices]

    log = FailLog(frozenset().union(*failing.values()))
    groups = explain(log, range(5), 1000, predict, lambda b: (b.pattern, 0, b.shift))
    assert groups[0].members == (499,) and groups[0].exact(log)
    assert groups[1].members == (*range(499),)


def test_the_shell_has_the_commands(tmp_path: Path) -> None:
    pytest.importorskip("tkinter")
    from faultflow.runner.runner import _load_core
    from faultflow.shell.session import ProjectSession
    from faultflow.shell.tcl_bridge import TclBridge
    from wave_design import RTL

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    (tmp_path / "acc.v").write_text(RTL, encoding="utf-8")
    bridge = TclBridge(ProjectSession(output_root=tmp_path / "output"))
    for line in (
        f"read_netlist {tmp_path / 'acc.v'} -top acc",
        "use_lib_cells sky130",
        "synth",
        "add_scan -chains 2",
        "check_scan",
        f"run_atpg -scan -export-patterns {tmp_path / 'p.json'}",
    ):
        bridge.eval(line)
    log = tmp_path / "fails.csv"
    bridge.eval(f"write_fail_log -node {{d[0]}} -sa0 -o {log}")
    found = bridge.decode_result(bridge.eval(f"diagnose -fail_log {log}"))
    assert found is not None and "predicts none that passed" in str(found["message"])
    said = bridge.eval(
        f"catch {{diagnose -fail_log {tmp_path / 'none'}}} said; set said"
    )
    assert "no fail log" in str(said)
