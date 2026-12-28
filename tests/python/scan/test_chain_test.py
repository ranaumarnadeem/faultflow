"""The chain test (faultflow.scan.chain_test): 00110011 through every scan chain before
the patterns.

- A scan path stuck at either value, at any flop of any chain, fails it.
- It is the STIL's first block, under the patterns' own setup, and passes on the sky130
  cells; its expected values are the netlist's, so an inverting chain is compared so.
- A chip taken through a decompressor or compactor has none, and says why."""

from __future__ import annotations

import copy
import dataclasses
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from faultflow.cli import main
from faultflow.config import load_config
from faultflow.runner.runner import Runner, _load_core
from faultflow.scan.appending import Record
from faultflow.scan.cell_map import resolve_scan_cell_map
from faultflow.scan.chain_test import CHAIN_TEST, NoChainTest, chain_test, sequence_bit
from faultflow.scan.errors import ScanError
from faultflow.scan.stil import write_stil
from faultflow.scan.tester_program import chip_of, pattern_blocks
from faultflow.scan.timing import Timing
from faultflow.wave.trace import Fault, failures, simulate, steps_of
from scan_replay import bench, differences, run, stil_problems

ROOT = Path(__file__).resolve().parents[3]
CELLS = ROOT / "cells/sky130"
MODELS = CELLS / "sky130_fd_sc_hd.v"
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
    pytest.mark.skipif(shutil.which("yosys") is None, reason="needs Yosys on PATH"),
]


def _design(work: Path, *steps: list[str], extra: str = "") -> tuple[Path, list[str]]:
    (work / "acc.v").write_text(RTL, encoding="utf-8")
    ofs = work / "acc.ofs"
    ofs.write_text(
        f"[design]\ntop = acc\nnetlist = {work / 'acc.v'}\n"
        f"output_root = {work / 'output'}\n"
        f"cell_lib = {CELLS / 'sky130_fd_sc_hd.json'}\n"
        f"liberty = {CELLS / 'sky130_fd_sc_hd__tt_025C_1v80.lib'}\n"
        f"[scan]\nchains = 2\n{extra}",
        encoding="utf-8",
    )
    where = ["--top", "acc", "-c", str(ofs)]
    export = ["sim", "--scan", "--export-patterns", str(work / "p.json")]
    for step in (["init"], ["scan"], ["scan-check"], *steps, export):
        assert main([*step, *where]) == 0, step
    return ofs, where


@pytest.fixture(scope="module")
def plain(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Any, dict[str, Any], Any, Any]:
    core = _load_core()
    if core is None:
        pytest.skip("needs the C++ core")
    work = tmp_path_factory.mktemp("chains")
    ofs, _ = _design(work)
    cfg = load_config(ofs, "acc")
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    patterns = json.loads((work / "p.json").read_text(encoding="utf-8"))
    return cfg, manifest, patterns, core


def _test_of(plain: Any, chip: Any = None) -> tuple[Any, Any, list[Any]]:
    cfg, manifest, patterns, core = plain
    chip = chip or chip_of(manifest)
    cells = resolve_scan_cell_map(cfg)
    return chip, cells, chain_test(core, chip, patterns[0], cells)


def test_what_it_shifts_and_compares(plain: Any) -> None:
    chip, _, program = _test_of(plain)
    shifts = [cycle for cycle in program if cycle.phase == CHAIN_TEST]
    assert len(shifts) == chip.max_chain_length + 8
    assert len(set(chip.chain_lengths.values())) == 2  # 4 and 3 flops
    for t, cycle in enumerate(shifts):
        assert cycle.inputs[chip.scan_enable] == 1 and cycle.pulse
        assert [cycle.inputs[pin] for pin in chip.scan_ins] == [sequence_bit(t)] * 2
        for chain, out in enumerate(chip.scan_outs):
            length = chip.chain_lengths[chain]
            wanted = sequence_bit(t - length) if t >= length else None
            assert cycle.expect.get(out) == wanted
    assert [sequence_bit(t) for t in range(8)] == [0, 0, 1, 1, 0, 0, 1, 1]


def test_a_scan_path_stuck_anywhere_fails_it(plain: Any) -> None:
    cfg, manifest, _, core = plain
    chip, cells, program = _test_of(plain)
    rows = core.list_site_keys(str(chip.json_path), str(cells), "fail")
    site = {str(r["site_key"]): int(r["compiled_net_index"]) for r in rows}
    graph = Runner(cfg).netlist_graph()
    outs = [graph.place(out).net for out in chip.scan_outs]
    columns = {out: i for i, out in enumerate(chip.scan_outs)}
    checked = 0
    for chain in manifest["chains"]:
        for flop in chain["cells"]:
            for pin in ("SDI", "Q", "SE", "CLK"):
                (net,) = graph.nets_at(flop, pin)
                stem, branch = f"net:{net}:stem", f"net:{net}:branch:{flop}:{pin}"
                own = site.get(branch, site[stem])
                for kind in ("sa0", "sa1"):
                    if pin == "SE" and kind == "sa1":
                        continue  # it shifts all the same: a capture shows that one
                    fault = Fault(own, kind)
                    steps = steps_of(chip, program, Timing(), fault)
                    nets = [site[f"net:{n}:stem"] for n in outs]
                    values = simulate(core, chip, cells, steps, nets, fault, "fail")
                    seen = failures(program, steps, values, columns, fault)
                    assert seen, (flop, pin, kind)
                    # That chain's end shows it, whichever others do.
                    assert chain["scan_out"] in {s.output for s in seen}
                    checked += 1
    assert checked == 7 * 7


def test_it_passes_on_the_cells_and_reads_back_from_the_stil(
    plain: Any, tmp_path: Path
) -> None:
    cfg, manifest, patterns, _ = plain
    chip, _, program = _test_of(plain)
    blocks = {CHAIN_TEST: program, **pattern_blocks(chip, patterns, overlap=True)}
    everything = [cycle for block in blocks.values() for cycle in block]
    lines = run(chip, bench(chip, everything), tmp_path, set(), MODELS)
    assert differences(everything, lines) == []
    assert stil_problems(manifest, chip, blocks, tmp_path) == []


def test_an_inverting_chain_is_compared_inverted(plain: Any, tmp_path: Path) -> None:
    cfg, manifest, patterns, core = plain
    chip = chip_of(manifest)
    data = json.loads(Path(str(chip.json_path)).read_text(encoding="utf-8"))
    module = data["modules"][chip.top]
    second = module["cells"][manifest["chains"][0]["cells"][1]]
    (source,) = second["connections"]["SDI"]
    fresh = 1 + max(
        b for n in module["netnames"].values() for b in n["bits"] if type(b) is int
    )
    module["cells"]["turned"] = {
        "hide_name": 0,
        "type": "sky130_fd_sc_hd__inv_1",
        "parameters": {},
        "attributes": {},
        "port_directions": {"A": "input", "Y": "output"},
        "connections": {"A": [source], "Y": [fresh]},
    }
    module["netnames"]["turned_y"] = {"hide_name": 0, "bits": [fresh], "attributes": {}}
    second["connections"]["SDI"] = [fresh]
    path = tmp_path / "turned.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    turned = dataclasses.replace(chip, json_path=path, module=module)
    _, _, before = _test_of(plain)
    _, _, after = _test_of(plain, turned)
    first, other = chip.scan_outs
    for old, new in zip(before, after):
        was = old.expect.get(first)
        assert new.expect.get(first) == (None if was is None else 1 - was)
        assert new.expect.get(other) == old.expect.get(other)

    # Cut, the chain passes nothing on: that is no chain test, but an error.
    cut = copy.deepcopy(module)
    cut["cells"].pop("turned")
    cut["cells"][manifest["chains"][0]["cells"][1]]["connections"]["SDI"] = ["0"]
    data["modules"][chip.top] = cut
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ScanError, match="chain 0 doesn't pass the chain test on"):
        _test_of(plain, dataclasses.replace(chip, json_path=path, module=cut))


def test_write_patterns_puts_it_first(
    plain: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, manifest, patterns, _ = plain
    where = ["--top", "acc", "-c", str(cfg.path)]
    source = ["--patterns", str(cfg.path.parent / "p.json")]
    out = tmp_path / "w.stil"
    write = ["write-patterns", *source, "-o", str(out), *where]
    assert main(write) == 0
    assert "chain_test=yes" in capsys.readouterr().out
    with_it = out.read_text(encoding="utf-8")
    assert 'PatList { "chain_test"; "_pattern_"; }' in with_it
    assert "broken chain" in with_it
    again = ["--overwrite", "TRUE"]
    assert main([*write, "--no-chain-test", *again]) == 0
    assert "chain_test=no (off)" in capsys.readouterr().out
    without = out.read_text(encoding="utf-8")
    assert "chain_test" not in without
    chip = chip_of(manifest)
    blocks = pattern_blocks(chip, patterns, overlap=True)
    note = str(Record.of(patterns, [len(patterns)]))
    chains = manifest["chains"]
    assert without == write_stil(chip, blocks, chains=chains, note=note)
    # The patterns' own block is the same with it and without.
    start = 'Pattern "_pattern_" {'
    assert with_it[with_it.index(start) :] == without[without.index(start) :]


def test_a_waveform_of_it(
    plain: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, manifest, _, _ = plain
    where = ["--top", "acc", "-c", str(cfg.path)]
    out = tmp_path / "w.vcd"
    flop = manifest["chains"][1]["cells"][1]
    fault = ["--node", f"{flop}/SDI", "--sa1"]
    command = ["write-vcd", "--chain-test", *fault, "-o", str(out), *where]
    assert main(command) == 0
    said = capsys.readouterr().out
    assert "the chain test" in said and "the end of chain1" in said
    text = out.read_text(encoding="utf-8")
    assert "chain_test" in text and "scan_test" in text
    assert main([*command, "--pattern", "0"]) == 0
    assert "the chain test and pattern 0" in capsys.readouterr().out
    assert main(["write-vcd", "--chain-test", "--phase", "chain_test", *where]) == 0
    assert "chain_test.vcd" in capsys.readouterr().out


@pytest.mark.parametrize("kind", ["compress", "compact"])
def test_a_compressed_chip_has_none(
    kind: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    require_cpp_core: Any,
) -> None:
    ofs, where = _design(tmp_path, [f"scan-{kind}", "--channels", "1"])
    capsys.readouterr()
    out = tmp_path / "w.stil"
    write = ["write-patterns", "--patterns", str(tmp_path / "p.json"), "-o", str(out)]
    assert main([*write, *where]) == 0
    what = "decompressor" if kind == "compress" else "compactor"
    assert f"chain_test=no (a {what}" in capsys.readouterr().out
    assert "chain_test" not in out.read_text(encoding="utf-8")
    manifest = json.loads(load_config(ofs, "acc").scan_manifest_path.read_text("utf-8"))
    patterns = json.loads((tmp_path / "p.json").read_text(encoding="utf-8"))
    with pytest.raises(NoChainTest, match=what):
        chain_test(None, chip_of(manifest), patterns[0], "")
