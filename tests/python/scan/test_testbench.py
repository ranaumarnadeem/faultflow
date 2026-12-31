"""write-testbench (faultflow.scan.testbench): the STIL's cycles as a testbench,
run here in Icarus Verilog on the sky130 cells.

- It passes on the chip, stuck-at and launch on capture, plain, compressed and
  compacted, and makes every compare the tester makes.
- One wrong expected bit fails it, named by pattern and pin; a broken scan chain fails
  its chain test.
- Its waveform has FaultFlow's values at every compare."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from faultflow.cli import main
from faultflow.config import load_config
from faultflow.scan.tester_program import chip_of, cycles

ROOT = Path(__file__).resolve().parents[3]
CELLS = ROOT / "cells/sky130"
RTL = """\
module acc(input clk, input rst_n, input en, input [6:0] d, output reg [6:0] q,
           output any);
  assign any = ^(q & d);
  always @(posedge clk or negedge rst_n)
    if (!rst_n) q <= 7'd0; else if (en) q <= q + d;
endmodule
"""
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        shutil.which("yosys") is None or shutil.which("iverilog") is None,
        reason="needs Yosys and Icarus Verilog on PATH",
    ),
]
COMPOSE = {
    "plain": (),
    "compressed": (["scan-compress", "--channels", "1"],),
    "compacted": (["scan-compact", "--channels", "1"],),
}
SHAPES = [("stuck_at", "plain"), ("transition", "plain")]
SHAPES += [("transition", "compressed"), ("stuck_at", "compacted")]


@pytest.fixture(scope="module", params=SHAPES, ids="-".join)
def design(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> tuple[str, str, Path, list[str]]:
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    model, shape = request.param
    work = tmp_path_factory.mktemp("bench")
    (work / "acc.v").write_text(RTL, encoding="utf-8")
    ofs = work / "acc.ofs"
    ofs.write_text(
        f"[design]\ntop = acc\nnetlist = {work / 'acc.v'}\n"
        f"output_root = {work / 'output'}\n"
        f"cell_lib = {CELLS / 'sky130_fd_sc_hd.json'}\n"
        f"liberty = {CELLS / 'sky130_fd_sc_hd__tt_025C_1v80.lib'}\n"
        f"[fault_model]\nmodel = {model}\ncollapsing = false\n[scan]\nchains = 2\n",
        encoding="utf-8",
    )
    where = ["--top", "acc", "-c", str(ofs)]
    export = ["sim", "--scan", "--export-patterns", str(work / "p.json")]
    steps = (["init"], ["scan"], ["scan-check"], *COMPOSE[shape], export)
    for step in steps:
        assert main([*step, *where]) == 0, step
    return model, shape, work, where


def _write(work: Path, where: list[str], out: Path, *more: str) -> None:
    given = ["--patterns", str(work / "p.json"), "-o", str(out)]
    given += ["--overwrite", "TRUE"]
    assert main(["write-testbench", *given, *more, *where]) == 0


def _run(out: Path, *plus: str) -> tuple[int, str]:
    done = subprocess.run(
        ["sh", str(out.with_suffix(".sh")), *plus], capture_output=True, text=True
    )
    assert not re.search(r"error", done.stderr, re.IGNORECASE), done.stderr
    return done.returncode, done.stdout


def _expected(work: Path, overlap: bool = True) -> int:
    cfg = load_config(work / "acc.ofs", "acc")
    chip = chip_of(json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8")))
    patterns = json.loads((work / "p.json").read_text(encoding="utf-8"))
    program = cycles(chip, patterns, overlap=overlap)
    return sum(v is not None for c in program for v in c.expect.values())


def test_it_passes_on_the_cells(
    design: tuple[str, str, Path, list[str]],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, shape, work, where = design
    out = tmp_path / "tb.v"
    for flags in (["--no-chain-test"], ["--no-chain-test", "--no-overlap"]):
        _write(work, where, out, *flags)
        code, said = _run(out)
        assert code == 0, said
        count = _expected(work, overlap=len(flags) == 1)
        assert f"PASS: {count} compares" in said
    capsys.readouterr()
    _write(work, where, out)
    assert (
        f"chain_test={'yes' if shape == 'plain' else 'no'}" in capsys.readouterr().out
    )
    code, said = _run(out)
    assert code == 0 and "PASS" in said


def test_one_wrong_bit_is_named(
    design: tuple[str, str, Path, list[str]], tmp_path: Path
) -> None:
    model, shape, work, where = design
    if shape != "plain":
        pytest.skip("the same comparison")
    out = tmp_path / "tb.v"
    patterns = json.loads((work / "p.json").read_text(encoding="utf-8"))
    last = len(patterns) - 1
    bits = patterns[last]["expected_unload"]["1"]
    bits[0] = not bits[0]
    pin = "any"
    value = patterns[0]["capture_pi_values"][pin]
    patterns[0]["capture_pi_values"][pin] = not value
    wrong = tmp_path / "wrong"
    wrong.mkdir()
    (wrong / "p.json").write_text(json.dumps(patterns), encoding="utf-8")
    _write(wrong, where, out)
    code, said = _run(out)
    assert code == 1
    found = re.findall(
        r"MISMATCH pattern (\d+) (\w+), cycle \d+, (?:shift 0, )?(\S+): (.*)", said
    )
    assert [(int(p), phase, name) for p, phase, name, _ in found] == [
        (0, "capture", "any"),
        (last, "unload", "scan_out_1"),
    ]
    assert found[0][3] == f"expected {int(not value)}, got {int(value)}"
    assert "FAIL: 2 of " in said


def test_a_broken_chain_fails_its_chain_test(
    design: tuple[str, str, Path, list[str]], tmp_path: Path
) -> None:
    _, shape, work, where = design
    if shape != "plain":
        pytest.skip("no chain test")
    out = tmp_path / "tb.v"
    _write(work, where, out)
    script = out.with_suffix(".sh")
    text = script.read_text(encoding="utf-8")
    found = re.search(r"\S+_scan\.v", text)
    assert found is not None
    netlist = Path(found[0]).read_text(encoding="utf-8")
    cut, count = re.subn(r"\.SCD\([^)]*\)", ".SCD(1'b1)", netlist, count=1)
    assert count == 1
    (tmp_path / "cut_scan.v").write_text(cut, encoding="utf-8")
    script.write_text(text.replace(found[0], "cut_scan.v"), encoding="utf-8")
    code, said = _run(out)
    assert code == 1
    first = next(line for line in said.splitlines() if line.startswith("MISMATCH"))
    assert first.startswith("MISMATCH pattern 0 chain_test, ")


def _values(
    path: Path, wanted: dict[str, str], times: list[int]
) -> list[dict[str, str]]:
    """Vars of a VCD (path in it -> our name) at each time, whatever its timescale."""
    head, _, body = path.read_text(encoding="utf-8").partition("$enddefinitions $end")
    scale = re.search(r"\$timescale\s+1\s*ps", head)
    assert scale
    scope: list[str] = []
    codes: dict[str, str] = {}
    width: dict[str, int] = {}
    for found in re.finditer(r"\$(scope|upscope|var)\b(.*?)\$end\b", head, re.DOTALL):
        words = found[2].split()
        if found[1] == "scope":
            scope.append(words[1])
        elif found[1] == "upscope":
            scope.pop()
        elif ".".join([*scope, words[3]]) in wanted:
            name = wanted[".".join([*scope, words[3]])]
            codes[words[2]] = name
            width[name] = int(words[1])
    assert set(codes.values()) == set(wanted.values())
    now: dict[str, str] = {}
    out: list[dict[str, str]] = []
    queue = list(times)
    for line in body.splitlines():
        if line.startswith("#"):
            while queue and int(line[1:]) > queue[0]:
                out.append(dict(now))
                queue.pop(0)
        elif line and not line.startswith("$"):
            value, code = line[1:].split() if line[0] == "b" else (line[0], line[1:])
            if code in codes:
                size = width[codes[code]]
                fill = value[0] if value[0] in "xz" else "0"
                now[codes[code]] = value.rjust(size, fill)
    return out + [dict(now)] * len(queue)


def test_its_waveform_is_faultflows_at_every_compare(
    design: tuple[str, str, Path, list[str]], tmp_path: Path
) -> None:
    model, shape, work, where = design
    if shape != "plain":
        pytest.skip("write-vcd shows plain scan")
    out, ours = tmp_path / "tb.v", tmp_path / "ours.vcd"
    _write(work, where, out, "--pattern", "2,1", "--no-chain-test")
    code, said = _run(out, "+dump")
    assert code == 0, said
    assert main(["write-vcd", "--pattern", "2,1", "-o", str(ours), *where]) == 0
    names = ["q", "any", "scan_out_0", "scan_out_1"]
    pins = ["d", "en", "scan_en", "scan_in_0", "scan_in_1", "rst_n"]
    text = ours.read_text(encoding="utf-8")
    end = int(re.findall(r"^#(\d+)$", text, re.MULTILINE)[-1])
    # The program's strobes, from FaultFlow's own cycle starts.
    cfg = load_config(work / "acc.ofs", "acc")
    chip = chip_of(json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8")))
    patterns = json.loads((work / "p.json").read_text(encoding="utf-8"))
    from faultflow.scan.timing import Timing

    program = cycles(chip, [patterns[2], patterns[1]], overlap=True)
    times, start = [], 0
    for at in Timing(clocks=chip.clocks).of_cycles(program):
        times.append(start + at.strobe)
        start += at.period
    assert start == end
    mine = _values(
        ours,
        {f"acc.good.outputs.{n}": n for n in names}
        | {f"acc.pins.{n}": n for n in pins},
        times,
    )
    cells = _values(
        out.with_suffix(".vcd"), {f"tb.dut.{n}": n for n in (*names, *pins)}, times
    )
    compared = 0
    for cycle, a, b in zip(program, mine, cells):
        assert {n: a[n] for n in pins} == {n: b[n] for n in pins}
        for name in names:
            for x, y in zip(a[name], b[name]):
                if "x" not in (x, y):
                    assert x == y, (cycle, name)
                    compared += 1
        for port, value in cycle.expect.items():
            bus, _, bit = port.partition("[")
            index = -1 - int(bit[:-1]) if bit else 0
            assert value is None or a[bus][index] == b[bus][index] == str(value)
    assert compared > 100


def test_patterns_keep_their_numbers_and_what_is_refused(
    design: tuple[str, str, Path, list[str]],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, _, work, where = design
    out = tmp_path / "tb.v"
    _write(work, where, out, "--pattern", "3", "--no-chain-test")
    first = int(out.with_suffix(".dat").read_text(encoding="utf-8").split()[0], 16)
    assert first & 0xFFFFFFFF == 3
    base = ["write-testbench", "--patterns", str(work / "p.json")]
    out = tmp_path / "new.v"
    for command, says in (
        ([*base, "-o", str(out), "--pattern", "999"], "no pattern 999"),
        ([*base, "-o", str(tmp_path / "tb.dat")], "name the Verilog file"),
        (["write-testbench", "--patterns", "none", "-o", str(out)], "not found"),
    ):
        capsys.readouterr()
        with pytest.raises(SystemExit):
            main([*command, *where])
        assert says in capsys.readouterr().err
