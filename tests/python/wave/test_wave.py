"""Waveforms (faultflow.wave) and the tester's two clock speeds (faultflow.scan.timing).

- A VCD holds what the simulator has at each compare, and its ``fail`` and ``diff`` are
  the fault grader's own differences, on every fault and pattern of a small design,
  stuck-at and launch on capture.
- The STIL runs a transition pattern's launch and capture at functional speed, each
  clock at its own; a stuck-at set's is as it was."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from faultflow.cli import main
from faultflow.config import ClockSpeeds, ConfigError, load_config
from faultflow.runner.runner import Runner, _load_core
from faultflow.scan.errors import ScanError
from faultflow.scan.stil import write_stil
from faultflow.scan.tester_program import chip_of, cycles
from faultflow.scan.timing import Timing, in_ns
from faultflow.shell.errors import ShellError
from faultflow.shell.session import ProjectSession
from faultflow.shell.tcl_bridge import TclBridge
from faultflow.wave.command import _ScanBench
from faultflow.wave.trace import TRANSITION, Fault
from faultflow.wave.vcd import Signal, write_gtkw, write_vcd

ROOT = Path(__file__).resolve().parents[3]
CELLS = ROOT / "cells/sky130"
RTL = """\
module acc(input clk, input rst_n, input en, input [3:0] d, output reg [3:0] q,
           output any, output high);
  assign any = ^(q & d);
  assign high = 1'b1;
  always @(posedge clk or negedge rst_n)
    if (!rst_n) q <= 4'd0; else if (en) q <= q + d;
endmodule
"""
needs_yosys = pytest.mark.skipif(
    shutil.which("yosys") is None, reason="needs Yosys on PATH"
)


# --- reading a VCD --------------------------------------------------------------------


class Vcd:
    """A VCD read back: each var by its path, and its value at a time."""

    def __init__(self, path: Path) -> None:
        self.changes: dict[str, list[tuple[int, str]]] = {}
        self.width: dict[str, int] = {}
        codes: dict[str, str] = {}
        scope: list[str] = []
        head, _, body = path.read_text(encoding="utf-8").partition(
            "$enddefinitions $end\n"
        )
        for line in head.splitlines():
            words = line.split()
            if words[0] == "$scope":
                scope.append(words[2])
            elif words[0] == "$upscope":
                scope.pop()
            elif words[0] == "$var":
                name = ".".join([*scope, words[4]])
                assert words[3] not in codes and name not in self.changes, name
                codes[words[3]] = name
                self.width[name] = int(words[2])
                self.changes[name] = []
        assert not scope
        now = -1
        self.times: list[int] = []
        for line in body.splitlines():
            if line.startswith("#"):
                assert int(line[1:]) > now
                now = int(line[1:])
                self.times.append(now)
            elif not line.startswith("$"):
                if line[0] in "bs":
                    value, code = line[1:].split()
                else:
                    value, code = line[0], line[1:]
                self.changes[codes[code]].append((now, value))

    def at(self, name: str, time: int) -> str:
        found = ""
        for when, value in self.changes[name]:
            if when > time:
                break
            found = value
        return found

    def under(self, prefix: str) -> list[str]:
        return [name for name in self.changes if name.startswith(prefix)]


def test_a_vcd_reads_back(tmp_path: Path) -> None:
    phase = Signal(("top", "info"), "phase", kind="string")
    count = Signal(("top", "info"), "count", kind="integer")
    bus = Signal(("top", "good", "out"), "q", 3, "[2:0]")
    odd = Signal(("top", "good", "path"), "a b.c[1]", label="C1/Y")
    for time, value in ((0, "load"), (50, "capture")):
        phase.at(time, value)
    for time in range(0, 100, 10):
        count.at(time, str(time // 20))
    bus.at(0, "x01")
    bus.at(30, "x01")  # no change
    bus.at(40, "111")
    odd.at(0, "0")
    odd.at(60, "1")
    odd.at(60, "0")  # the later one wins, and is no change
    signals = [phase, bus, count, odd]
    write_vcd(tmp_path / "w.vcd", signals, end=100)
    read = Vcd(tmp_path / "w.vcd")
    assert read.changes["top.info.phase"] == [(0, "load"), (50, "capture")]
    assert read.changes["top.good.out.q"] == [(0, "x01"), (40, "111")]
    assert read.at("top.info.count", 45) == "10"
    assert read.changes["top.good.path.a_b.c[1]"] == [(0, "0")]
    assert read.times[0] == 0 and read.times[-1] == 100
    # A part of it: what every signal is at its start, then the changes to its end.
    write_vcd(tmp_path / "p.vcd", signals, start=45, end=60)
    part = Vcd(tmp_path / "p.vcd")
    assert part.changes["top.good.out.q"] == [(45, "111")]
    assert part.changes["top.info.phase"] == [(45, "load"), (50, "capture")]
    write_gtkw(tmp_path / "w.gtkw", tmp_path / "w.vcd", signals, marker=40)
    save = (tmp_path / "w.gtkw").read_text(encoding="utf-8")
    assert "top.good.out.q[2:0]" in save and "+{a b.c[1]  C1/Y}" in save


def test_many_vars_have_codes_of_their_own(tmp_path: Path) -> None:
    signals = [Signal(("t",), f"n{i}") for i in range(20_000)]
    write_vcd(tmp_path / "w.vcd", signals, end=1)
    assert len(Vcd(tmp_path / "w.vcd").changes) == 20_000


@pytest.mark.skipif(shutil.which("vcd2fst") is None, reason="needs GTKWave's vcd2fst")
def test_gtkwave_reads_it(tmp_path: Path) -> None:
    signals = [
        Signal(("t", "info"), "phase", kind="string", changes=[(0, "load")]),
        Signal(("t", "good"), "q", 2, "[0:1]", changes=[(0, "0x"), (5, "11")]),
    ]
    write_vcd(tmp_path / "w.vcd", signals, end=9)
    for tool in (["vcd2fst", "-v", "w.vcd", "-f", "w.fst"], ["fst2vcd", "w.fst"]):
        done = subprocess.run(tool, cwd=tmp_path, capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
    assert "sload" in done.stdout and "b11" in done.stdout


# --- the clocks' speeds ---------------------------------------------------------------


def _config(tmp_path: Path, clocks: str) -> ClockSpeeds:
    ofs = tmp_path / "c.ofs"
    ofs.write_text(f"[design]\nnetlist = x.json\n[clocks]\n{clocks}", encoding="utf-8")
    return load_config(ofs, "top").clock_speeds


def test_speeds_in_the_config(tmp_path: Path) -> None:
    assert _config(tmp_path, "") == ClockSpeeds(10.0, 100.0, ())
    given = "test_mhz = 20\nfunctional_mhz = clk_a:200, 50, clk_b[1]:33.3\n"
    assert _config(tmp_path, given) == ClockSpeeds(
        20.0, 50.0, (("clk_a", 200.0), ("clk_b[1]", 33.3))
    )


@pytest.mark.parametrize(
    "line",
    [
        "test_mhz = 0",
        "test_mhz = fast",
        "functional_mhz = clk:-1",
        "functional_mhz = clk:5, clk:6",
        "functional_mhz = 5, 6",
        "functional_mhz = :5",
        "functional_mhz = nan",
    ],
)
def test_a_wrong_speed_is_refused(tmp_path: Path, line: str) -> None:
    with pytest.raises(ConfigError, match=line.split(" ")[0]):
        _config(tmp_path, line + "\n")


def test_a_speed_changes_no_campaign(tmp_path: Path) -> None:
    ofs = tmp_path / "c.ofs"
    hashes = set()
    for clocks in ("", "test_mhz = 25\nfunctional_mhz = clk:400\n"):
        ofs.write_text(f"[design]\nnetlist = x.json\n[clocks]\n{clocks}", "utf-8")
        hashes.add(Runner(load_config(ofs, "top")).config_hash())
    assert len(hashes) == 1


def test_edges_of_one_speed_and_of_two() -> None:
    timing = Timing(ClockSpeeds(per_clock=(("a", 200.0), ("b", 50.0))), ("a", "b", "c"))
    test = timing.test
    assert (test.period, test.strobe, test.rise, test.fall) == (
        100_000,
        40_000,
        50_000,
        80_000,
    )
    alone = timing.at_speed("launch", ["c"])
    assert alone == timing.at_speed("capture", ["c"])
    assert (alone.period, alone.strobe, alone.of("c")) == (
        10_000,
        4_000,
        (5_000, 8_000),
    )
    launch, capture = (timing.at_speed(p, ["a", "b"]) for p in ("launch", "capture"))
    assert launch.period == capture.period == 20_000
    for clock, period in (("a", 5_000), ("b", 20_000)):
        gap = launch.period - launch.of(clock)[0] + capture.of(clock)[0]
        assert gap == period
    assert capture.strobe < capture.of("a")[0]
    assert in_ns(2_500) == "2.5ns" and in_ns(100_000) == "100ns"


def test_a_group_has_one_speed_and_a_speed_a_clock() -> None:
    speeds = ClockSpeeds(per_clock=(("a", 200.0),))
    Timing(speeds, ("a", "b"))
    with pytest.raises(ScanError, match="a at 200, b at 100"):
        Timing(speeds, ("a", "b"), (("a", "b"),))
    with pytest.raises(ScanError, match="z is not a scan clock"):
        Timing(ClockSpeeds(per_clock=(("z", 1.0),)), ("a",))
    Timing(ClockSpeeds(per_clock=(("clk", 200.0),)), ("clk[0]", "clk[1]"))


def test_speeds_from_the_shell_and_add_clock(tmp_path: Path) -> None:
    session = ProjectSession(output_root=tmp_path / "output")
    bridge = TclBridge(session)
    bridge.eval("add_clock clk_a -mhz 200")
    bridge.eval("add_clock clk_b -mhz 50 -off 1")
    bridge.eval("add_clock clk_a -mhz 250")
    bridge.eval("set_option clocks.test_mhz 20")
    assert session.options["clocks.functional_mhz"] == "clk_b:50, clk_a:250"
    with pytest.raises(ShellError, match="unsupported option"):
        bridge.call("set_option", "clocks.ports", "clk")
    with pytest.raises(ShellError, match="no speed"):
        bridge.call("set_option", "clocks.test_mhz", "-1")
    ofs = tmp_path / "c.ofs"
    ofs.write_text("[design]\nnetlist = x.json\n", encoding="utf-8")
    assert main(["add-clock", "clk_a", "--mhz", "200", "-c", str(ofs)]) == 0
    assert main(["add-clock", "clk_b", "-c", str(ofs)]) == 0
    cfg = load_config(ofs, "top")
    assert cfg.clock_speeds.per_clock == (("clk_a", 200.0),)
    assert [c.port for c in cfg.clocks] == ["clk_a", "clk_b"]


# --- on a design ----------------------------------------------------------------------


def _campaign(work: Path, model: str) -> tuple[Path, list[str]]:
    work.mkdir(parents=True, exist_ok=True)
    (work / "acc.v").write_text(RTL, encoding="utf-8")
    ofs = work / "acc.ofs"
    ofs.write_text(
        f"[design]\ntop = acc\nnetlist = {work / 'acc.v'}\n"
        f"output_root = {work / 'output'}\n"
        f"cell_lib = {CELLS / 'sky130_fd_sc_hd.json'}\n"
        f"liberty = {CELLS / 'sky130_fd_sc_hd__tt_025C_1v80.lib'}\n\n"
        f"[fault_model]\nmodel = {model}\ncollapsing = false\n"
        "include_reset_faults = true\n[scan]\nchains = 2\n",
        encoding="utf-8",
    )
    where = ["--top", "acc", "-c", str(ofs)]
    for step in (["init"], ["scan"], ["scan-check"]):
        assert main([*step, *where]) == 0
    export = ["--export-patterns", str(work / "p.json")]
    assert main(["sim", "--scan", *export, *where]) == 0
    return ofs, where


@pytest.fixture(scope="module", params=["stuck_at", "transition"])
def campaign(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> tuple[str, Path, list[str]]:
    if shutil.which("yosys") is None or _load_core() is None:
        pytest.skip("needs Yosys on PATH and the C++ core")
    work = tmp_path_factory.mktemp(request.param)
    ofs, where = _campaign(work, request.param)
    return request.param, ofs, where


def _bench(ofs: Path) -> tuple[Any, _ScanBench, dict[str, Any]]:
    cfg = load_config(ofs, "acc")
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    core = _load_core()
    path = ofs.parent / "p.json"
    return (
        core,
        _ScanBench(cfg, core, Runner(cfg).netlist_graph(), manifest, path),
        manifest,
    )


def _graded(
    core: Any, bench: _ScanBench, manifest: Any, number: int, faults: list[Fault]
) -> list[tuple[bool, set[tuple[int, int]], bool]]:
    """What simulate_scan_protocol_faults, which credits the campaign, says of each
    fault: credited, the unload bits that differ (chain, shift), an output does."""
    pattern = bench.patterns[number]
    chip = bench.chip
    launch = pattern.get("launch") == "loc"
    answer = core.simulate_scan_protocol_faults(
        str(chip.json_path),
        str(bench.cell_map),
        clock_ports=list(chip.clocks),
        clock_off_states=[False for _ in chip.clocks],
        scan_enable_port=chip.scan_enable,
        scan_input_ports=manifest["scan_inputs"],
        scan_output_ports=manifest["scan_outputs"],
        functional_output_ports=[
            p for p in chip.outputs if p not in manifest["scan_outputs"]
        ],
        max_chain_length=manifest["max_chain_length"],
        load_seqs={int(k): v for k, v in pattern["load_seqs"].items()},
        capture_pi_values=pattern["capture_pi_values"],
        shift_pi_values=pattern.get("shift_pi_values", {}),
        preamble_cycles=pattern.get("preamble_cycles", 0),
        unload_mask={int(k): v for k, v in (pattern["unload_mask"] or {}).items()},
        faults=[(f.net, f.stuck) for f in faults],
        loc_two_capture=launch,
        stuck_at=launch and faults[0].kind not in TRANSITION,
        fault_free_unload=launch
        and faults[0].kind not in TRANSITION
        and faults[0].at_flop_data,
        capture_diffs=True,
    )
    out: list[Any] = [None] * len(faults)
    for batch in answer["batches"]:
        for lane in batch["lanes"]:
            diffs = {
                (int(chain), t)
                for chain, bits in lane["diff_unload_seqs"].items()
                for t, bit in enumerate(bits)
                if bit
            }
            passed = lane["outcome"] == "pass"
            out[int(lane["fault_index"])] = (passed, diffs, bool(lane["po_differs"]))
    return out


@needs_yosys
@pytest.mark.integration
@pytest.mark.parametrize("kinds", [("sa0", "sa1"), ("str", "stf")])
def test_what_fails_is_what_the_grader_says(
    campaign: tuple[str, Path, list[str]], kinds: tuple[str, str]
) -> None:
    model, ofs, _ = campaign
    if model == "stuck_at" and kinds[0] == "str":
        pytest.skip("a single capture tests no transition")
    core, bench, manifest = _bench(ofs)
    skip = {bench.chip.scan_enable, *bench.chip.scan_ins, *bench.chip.clocks}
    kept = {bench.nets[n] for p in skip if type(n := bench.graph.place(p).net) is int}
    lengths = bench.chip.chain_lengths
    checked = 0
    for at_flop in (False, True):
        faults = [
            Fault(net, kind, at_flop)
            for key, net in bench.sites.items()
            if key.startswith("net:")
            and net not in kept
            and not key.startswith("net:-")
            for reader in [key.split(":", 2)[2].removeprefix("branch:").rpartition(":")]
            if (reader[0] in bench.flops) == at_flop and reader[2] not in ("CLK", "SE")
            for kind in kinds
        ]
        for number in range(len(bench.patterns)):
            graded = _graded(core, bench, manifest, number, faults)
            for fault, (passed, diffs, po) in zip(faults, graded):
                program, _, _, _, failed = bench.play([number], (), fault)
                assert bool(failed) == passed, (number, fault)
                if not passed:
                    continue
                first = next(i for i, c in enumerate(program) if c.phase == "unload")
                seen = {
                    (bench.chip.scan_outs.index(f.output), f.cycle - first)
                    for f in failed
                    if program[f.cycle].phase == "unload"
                }
                assert seen == {(c, t) for c, t in diffs if t < lengths[c]}
                at_capture = [f for f in failed if program[f.cycle].phase == "capture"]
                assert bool(at_capture) == po
                checked += 1
    assert checked > 100


@needs_yosys
@pytest.mark.integration
def test_the_commands_write_it(
    campaign: tuple[str, Path, list[str]],
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    model, ofs, where = campaign

    def run(*command: str) -> str:
        capsys.readouterr()
        assert main([*command, *where]) == 0
        return capsys.readouterr().out

    faults = json.loads(run("list-faults", "--status", "detected", "--json"))["faults"]
    kinds = {"str", "stf"} if model == "transition" else {"sa0", "sa1"}
    assert {fault["type"] for fault in faults} == kinds
    for kind in kinds:
        some = json.loads(run("list-faults", "--type", kind, "--json"))
        assert some["total"] and {f["type"] for f in some["faults"]} == {kind}
    _, bench, _ = _bench(ofs)
    for fault in faults[::7]:
        out = tmp_path / f"{fault['id']}.vcd"
        said = run("write-vcd", "--fault", str(fault["id"]), "-o", str(out))
        found = re.search(r"pattern (\d+), the first of", said)
        assert found is not None
        number = int(found[1])
        wave = Vcd(out)
        assert wave.at("acc.info.pattern", 0) == f"{number:b}"
        fails = [t for t, v in wave.changes["acc.info.fail"] if v == "1"]
        assert fails and f"at {in_ns(fails[0])}," in said
        site = bench.sites[
            json.loads(run("show-fault", str(fault["id"]), "--json"))["site_key"]
        ]
        shown = bench.play([number], (), Fault(site, fault["type"]))
        program, steps = shown[0], shown[1]
        for number_, cycle in enumerate(program):
            strobe = steps.start[number_] + steps.timing[number_].strobe
            assert wave.at("acc.info.phase", strobe) == cycle.phase
            for port, value in cycle.expect.items():
                if value is None:
                    continue
                bus, _, bit = port.partition("[")
                column = -1 - int(bit[:-1]) if bit else 0
                got = wave.at(f"acc.expected.{bus}", strobe)
                assert got[column] == str(value), (port, cycle)
                assert wave.at(f"acc.good.outputs.{bus}", strobe)[column] == str(value)
            diff = "".join(
                wave.at(name, strobe) for name in wave.under("acc.diff.outputs.")
            )
            if wave.at("acc.info.fail", strobe) == "1":
                assert "1" in diff
        # The good, the faulty and the difference agree wherever all are known.
        for name in wave.under("acc.good."):
            other, both = (name.replace("good", w, 1) for w in ("faulty", "diff"))
            for time in wave.times:
                for a, b, d in zip(*(wave.at(n, time) for n in (name, other, both))):
                    if "x" not in (a, b):
                        assert d == str(int(a != b))
    rows = json.loads(run("list-faults", "--status", "redundant", "--json"))["faults"]
    for fault in rows:
        site = json.loads(run("show-fault", str(fault["id"]), "--json"))["site_key"]
        assert bench.first_showing(Fault(bench.sites[site], fault["type"])) is None
        capsys.readouterr()
        with pytest.raises(SystemExit):
            main(["write-vcd", "--fault", str(fault["id"]), *where])
        assert "none of the" in capsys.readouterr().err
    fast = model == "transition"
    phases = [v for _, v in wave.changes["acc.info.phase"]]
    assert ("launch" in phases) == fast
    rises = [t for t, v in wave.changes["acc.pins.clk"] if v == "1"]
    captured = wave.changes["acc.info.phase"][phases.index("capture")][0]
    after = next(t for t in rises if t > captured)
    before = rises[rises.index(after) - 1]
    assert after - before == (10_000 if fast else 100_000)


@needs_yosys
@pytest.mark.integration
def test_a_flop_changes_with_its_clock_edge(
    campaign: tuple[str, Path, list[str]], tmp_path: Path
) -> None:
    _, _, where = campaign
    out = tmp_path / "w.vcd"
    assert main(["write-vcd", "--pattern", "1,2", "-o", str(out), *where]) == 0
    wave = Vcd(out)
    assert not wave.under("acc.faulty.") and "acc.info.unloading" in wave.changes
    rises = {t for t, v in wave.changes["acc.pins.clk"] if v == "1"}
    resets = {t for t, _ in wave.changes["acc.pins.rst_n"]}
    for chain in wave.under("acc.good.chains."):
        changes = wave.changes[chain]
        # Unknown before the load reaches it, then never again.
        assert set(changes[0][1]) == {"x"} and "x" not in changes[-1][1]
        assert {t for t, _ in changes[1:]} <= rises | resets
        # In shift order: what one place holds, the next has a clock later.
        loading = [
            (wave.at(chain, t - 1), wave.at(chain, t))
            for t in sorted(rises)
            if wave.at("acc.info.phase", t) == "load"
        ]
        for old, new in loading:
            assert new[1:] == old[:-1]


@needs_yosys
@pytest.mark.integration
def test_options_and_refusals(
    campaign: tuple[str, Path, list[str]],
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model, ofs, where = campaign
    out = str(tmp_path / "w.vcd")

    def refused(*command: str) -> str:
        capsys.readouterr()
        with pytest.raises(SystemExit):
            main([*command, "-o", out, *where])
        return capsys.readouterr().err

    base = ["write-vcd", "--node", "FF1/Q", "--sa0", "--pattern", "0"]
    assert main([*base, "-o", out, "--phase", "capture", *where]) == 0
    part = Vcd(Path(out))
    assert {v for _, v in part.changes["acc.info.phase"]} == {"capture"}
    assert main([*base, "-o", out, "--signals", "FF2", "--all-nets", *where]) == 0
    whole = Vcd(Path(out))
    assert len(whole.under("acc.good.signals.")) == 1
    assert len(whole.under("acc.good.nets.")) > 20

    assert "no pattern 9999" in refused("write-vcd", "--pattern", "9999")
    assert "name one of the cell's pins" in refused("write-vcd", "--node", "FF1")
    assert "needs the node" in refused("write-vcd", "--sa0")
    assert "no net or cell matches zz*" in refused("write-vcd", "--signals", "zz*")
    assert "has no setup" in refused("write-vcd", "--phase", "setup")
    # A constant 1 stuck at 1.
    said = refused("write-vcd", "--node", "high", "--sa1")
    assert "none of the" in said or "transition" in said
    if model == "stuck_at":
        assert "none of the" in refused("write-vcd", "--node", "FF1/Q", "--str")
    patterns = ofs.parent / "p.json"
    text = patterns.read_text(encoding="utf-8")
    try:
        patterns.write_text(text + " ", encoding="utf-8")
        assert "changed since" in refused("write-vcd")
    finally:
        patterns.write_text(text, encoding="utf-8")

    monkeypatch.setenv("PATH", str(tmp_path))
    capsys.readouterr()
    assert main(["view-wave", "--pattern", "0", "-o", out, *where]) == 0
    assert "no gtkwave or surfer on PATH" in capsys.readouterr().out
    viewer = tmp_path / "myviewer"
    viewer.write_text(f"#!/bin/sh\necho \"$1\" > {tmp_path / 'opened'}\n", "utf-8")
    viewer.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    opened = ["view-wave", "--pattern", "0", "--viewer", "myviewer", "-o", out]
    assert main([*opened, *where]) == 0
    for _ in range(100):
        if (tmp_path / "opened").exists() and (tmp_path / "opened").read_text("utf-8"):
            break
        subprocess.run(["sleep", "0.05"], check=True)
    assert (tmp_path / "opened").read_text("utf-8").strip() == out


@needs_yosys
@pytest.mark.integration
def test_the_stil_runs_a_transition_at_speed(
    campaign: tuple[str, Path, list[str]],
) -> None:
    model, ofs, _ = campaign
    _, bench, manifest = _bench(ofs)
    chip = chip_of(manifest)
    program = cycles(chip, bench.patterns, overlap=True)
    text = write_stil(chip, program)
    periods = re.findall(r"WaveformTable \"(\w+)\" \{\n\s+Period '([\d.]+ns)'", text)
    if model == "stuck_at":
        assert periods == [("_wft_", "100ns")]
        assert "_at_speed_" not in text
        return
    assert periods == [("_wft_", "100ns"), ("_at_speed_", "10ns")]
    # Each launch and capture, and only they, at speed.
    table, vectors = "_wft_", []
    for line in text[text.index("Pattern ") :].splitlines():
        if found := re.match(r'\s+W "(\w+)";', line):
            table = found[1]
        elif re.match(r"\s+V \{", line):
            vectors.append(table)
        elif re.match(r"\s+(Call|Loop|Macro) ", line):
            assert table == "_wft_", line
    assert vectors == ["_at_speed_"] * 2 * len(bench.patterns)
    faster = write_stil(
        chip, program, timing=Timing(ClockSpeeds(20.0, 400.0), chip.clocks)
    )
    assert "Period '50ns'" in faster and "Period '2.5ns'" in faster
    assert "'1.25ns' D/U; '2ns' D;" in faster


@needs_yosys
@pytest.mark.integration
@pytest.mark.parametrize("model", ["stuck_at", "transition"])
def test_a_combinational_campaign(
    model: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    require_cpp_core: Any,
) -> None:
    (tmp_path / "m.v").write_text(
        "module m(input [2:0] a, input s, output y, output z);\n"
        "assign y = s ? ^a : &a; assign z = a[0] | s; endmodule\n",
        encoding="utf-8",
    )
    ofs = tmp_path / "m.ofs"
    ofs.write_text(
        f"[design]\nnetlist = {tmp_path / 'm.v'}\noutput_root = {tmp_path / 'out'}\n"
        f"cell_lib = {CELLS / 'sky130_fd_sc_hd.json'}\n"
        f"liberty = {CELLS / 'sky130_fd_sc_hd__tt_025C_1v80.lib'}\n"
        f"[fault_model]\nmodel = {model}\ncollapsing = false\n"
        "[simulation]\nverify = false\n",
        encoding="utf-8",
    )
    where = ["--top", "m", "-c", str(ofs)]
    assert main(["sim", *where]) == 0
    capsys.readouterr()
    assert main(["list-faults", "--status", "detected", "--json", *where]) == 0
    faults = json.loads(capsys.readouterr().out)["faults"]
    assert faults
    for fault in faults:
        out = tmp_path / "w.vcd"
        assert (
            main(["write-vcd", "--fault", str(fault["id"]), "-o", str(out), *where])
            == 0
        )
        said = capsys.readouterr().out
        assert "first seen in the capture" in said
        wave = Vcd(out)
        assert "1" in {v for _, v in wave.changes["m.info.fail"]}
        phases = [v for _, v in wave.changes["m.info.phase"]]
        assert phases == (
            ["launch", "capture"] if model == "transition" else ["capture"]
        )
