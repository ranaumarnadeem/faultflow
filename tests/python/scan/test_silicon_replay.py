"""Each scan flow's exported patterns, replayed on the scanned sky130 netlist with the
PDK's own cell models (scan_replay), unload what FaultFlow expects: what a tester
would see on a good chip. FaultFlow's simulators are the reference everywhere else;
this is where the patterns meet the real cells.

The chips are sky130 netlists before scan: clk 2, d0 4, d1 5 unless a test says
otherwise."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

import pytest

from faultflow.config import load_config
from faultflow.db import connect
from faultflow.scan import detection_pipeline as dp
from faultflow.scan.pattern_export import scan_pattern_from_dict
from scan_replay import parser_verdict, replay_on_cells
from stuck_at_campaign import Fault, campaign_in, detected_on_protocol, faults

ROOT = Path(__file__).resolve().parents[3]
CELL_MAP_PATH = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
LIBERTY = ROOT / "cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib"
TOP = "chip"
DFXTP = "sky130_fd_sc_hd__dfxtp_1"


def _cell(kind: str, **conns: int | str) -> dict[str, Any]:
    outputs = ("Q", "X", "Y", "dout")
    return {
        "hide_name": 0,
        "type": kind,
        "parameters": {},
        "attributes": {},
        "port_directions": {p: "output" if p in outputs else "input" for p in conns},
        "connections": {p: [n] for p, n in conns.items()},
    }


def _gate(kind: str, a: int, b: int, x: int) -> dict[str, Any]:
    return _cell(f"sky130_fd_sc_hd__{kind}_1", A=a, B=b, X=x)


def _chip(
    cells: dict[str, Any], inputs: dict[str, int], outputs: dict[str, int]
) -> dict[str, Any]:
    ports = {
        **{n: {"direction": "input", "bits": [b]} for n, b in inputs.items()},
        **{n: {"direction": "output", "bits": [b]} for n, b in outputs.items()},
    }
    module = {"attributes": {"top": "1"}, "ports": ports, "cells": cells}
    module["netnames"] = {}
    return {"modules": {TOP: module}}


def _ring() -> dict[str, Any]:
    """Three flops in a ring through logic: r0 = d0 ^ r2, r1 = r0 & d1,
    r2 = r1 | d0; y = r2 ^ r0."""
    cells = {
        "g_x": _gate("xor2", 4, 19, 14),
        "r0": _cell(DFXTP, CLK=2, D=14, Q=15),
        "g_a": _gate("and2", 15, 5, 16),
        "r1": _cell(DFXTP, CLK=2, D=16, Q=17),
        "g_o": _gate("or2", 17, 4, 18),
        "r2": _cell(DFXTP, CLK=2, D=18, Q=19),
        "g_y": _gate("xor2", 19, 15, 20),
    }
    return _chip(cells, {"clk": 2, "d0": 4, "d1": 5}, {"y": 20})


def _five_flops() -> dict[str, Any]:
    """_ring with two more flops, r3 = r2 ^ d1 and r4 = r3 & r0, each read by an
    output of its own."""
    chip = _ring()
    module = chip["modules"][TOP]
    module["cells"] |= {
        "g_p": _gate("xor2", 19, 5, 21),
        "r3": _cell(DFXTP, CLK=2, D=21, Q=22),
        "g_q": _gate("and2", 22, 15, 23),
        "r4": _cell(DFXTP, CLK=2, D=23, Q=24),
    }
    module["ports"]["z"] = {"direction": "output", "bits": [24]}
    return chip


def _four_flops_and_one() -> dict[str, Any]:
    """clk_a 2 clocks a0 to a3, a shift register from d0 through d1's gates; clk_b 3
    clocks b0 alone, which reads d1 and drives an output."""
    cells = {
        "g_0": _gate("xor2", 4, 21, 14),
        "a0": _cell(DFXTP, CLK=2, D=14, Q=15),
        "g_1": _gate("and2", 15, 5, 16),
        "a1": _cell(DFXTP, CLK=2, D=16, Q=17),
        "g_2": _gate("or2", 17, 5, 18),
        "a2": _cell(DFXTP, CLK=2, D=18, Q=19),
        "g_3": _gate("xor2", 19, 15, 20),
        "a3": _cell(DFXTP, CLK=2, D=20, Q=21),
        "g_b": _gate("xor2", 4, 5, 22),
        "b0": _cell(DFXTP, CLK=3, D=22, Q=23),
    }
    inputs = {"clk_a": 2, "clk_b": 3, "d0": 4, "d1": 5}
    return _chip(cells, inputs, {"y": 21, "z": 23})


def _core() -> Any:
    from faultflow.runner.runner import _load_core

    return _load_core()


def _seen(fault: Fault) -> bool:
    return fault.status == "detected"


def _two_domains() -> dict[str, Any]:
    """clk_a 2 clocks a0 and a1, clk_b 3 clocks b0 and b1; a1 feeds b0."""
    cells = {
        "g_x": _gate("xor2", 4, 5, 14),
        "a0": _cell(DFXTP, CLK=2, D=14, Q=15),
        "g_a": _gate("and2", 15, 5, 16),
        "a1": _cell(DFXTP, CLK=2, D=16, Q=17),
        "g_o": _gate("or2", 17, 4, 18),
        "b0": _cell(DFXTP, CLK=3, D=18, Q=19),
        "g_b": _gate("xor2", 19, 5, 20),
        "b1": _cell(DFXTP, CLK=3, D=20, Q=21),
        "g_y": _gate("and2", 21, 15, 22),
    }
    inputs = {"clk_a": 2, "clk_b": 3, "d0": 4, "d1": 5}
    return _chip(cells, inputs, {"y": 22})


def _with_memory() -> dict[str, Any]:
    """u_mem, a blackbox (din 6, dout 13), feeds r0: r0 = dout & d0,
    r1 = r0 ^ d1, r2 = d0 | d1; y = r1 & r2."""
    cells = {
        "u_mem": _cell("sram_like", din=6, dout=13),
        "g_m": _gate("and2", 13, 4, 14),
        "r0": _cell(DFXTP, CLK=2, D=14, Q=15),
        "g_x": _gate("xor2", 15, 5, 16),
        "r1": _cell(DFXTP, CLK=2, D=16, Q=17),
        "g_o": _gate("or2", 4, 5, 18),
        "r2": _cell(DFXTP, CLK=2, D=18, Q=19),
        "g_y": _gate("and2", 17, 19, 20),
    }
    inputs = {"clk": 2, "d0": 4, "d1": 5, "mdin": 6}
    return _chip(cells, inputs, {"y": 20})


def _with_enable() -> dict[str, Any]:
    """_ring with r1 an enable flop (sky130 edfxtp, DE = en 6): it loads r0 & d1
    only while en is 1."""
    chip = _ring()
    module = chip["modules"][TOP]
    module["cells"]["r1"] = _cell("sky130_fd_sc_hd__edfxtp_1", CLK=2, D=16, DE=6, Q=17)
    module["ports"]["en"] = {"direction": "input", "bits": [6]}
    return chip


def _bus_out() -> dict[str, Any]:
    """_ring with a two-bit output y = {r1 & d1, r2 ^ r0}, and no per-bit netnames
    (as Yosys writes a plain bus port)."""
    chip = _ring()
    module = chip["modules"][TOP]
    module["cells"]["g_z"] = _gate("and2", 17, 5, 21)
    module["ports"]["y"] = {"direction": "output", "bits": [20, 21]}
    return chip


def _one_data_input() -> dict[str, Any]:
    """_ring with d0 in place of d1: with the clock and the scan pins taken, one data
    input is left."""
    chip = _ring()
    module = chip["modules"][TOP]
    module["cells"]["g_a"] = _gate("and2", 15, 4, 16)
    del module["ports"]["d1"]
    return chip


@pytest.fixture
def flow_tools() -> None:
    from faultflow.runner.runner import _load_core

    if shutil.which("yosys") is None or _load_core() is None:
        pytest.skip("needs Yosys on PATH and the C++ core")
    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")


def _flow(
    work: Path, chip: dict[str, Any], sections: str, *, compose: tuple[str, ...] = ()
) -> Any:
    """init, scan, scan-check, the `compose` steps (scan-compress, scan-compact)
    and sim --scan on `chip` with `sections`; the config and the exported
    patterns' path. Run in `work`."""
    from faultflow.cli import main

    netlist = work / "chip.json"
    netlist.write_text(json.dumps(chip), encoding="utf-8")
    ofs = work / "chip.ofs"
    ofs.write_text(
        f"[design]\nnetlist = {netlist}\ncell_lib = {CELL_MAP_PATH}\n"
        f"liberty = {LIBERTY}\n\n{sections}",
        encoding="utf-8",
    )
    patterns = work / "patterns.json"
    steps = [["init"], ["scan"], ["scan-check"]]
    steps += [[step] for step in compose]
    steps.append(["sim", "--scan", "--export-patterns", str(patterns)])
    for step in steps:
        assert main([*step, "--top", TOP, "-c", str(ofs)]) == 0, step
    return load_config(ofs, TOP), patterns


def _replay(work: Path, chip: dict[str, Any], sections: str) -> list[dict[str, Any]]:
    """_flow, then every exported pattern must unload on the cells as expected; the
    exported patterns."""
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(work)
        cfg, patterns = _flow(work, chip, sections)
        assert replay_on_cells(cfg, patterns, work / "replay") == []
    return list(json.loads(patterns.read_text(encoding="utf-8")))


@pytest.mark.integration
def test_launch_on_capture_patterns_unload_on_real_cells(
    tmp_path: Path, flow_tools: None
) -> None:
    """A launch-on-capture pattern pulses the clock twice after the load -- the
    launch, then the capture -- and says so (launch = loc)."""
    exported = _replay(
        tmp_path,
        _ring(),
        "[fault_model]\nmodel = transition\nlaunch = loc\ncollapsing = false\n\n"
        "[scan]\nchains = 1\n",
    )
    assert exported and {p["launch"] for p in exported} == {"loc"}


@pytest.mark.integration
def test_launch_on_shift_patterns_unload_on_real_cells(
    tmp_path: Path, flow_tools: None
) -> None:
    """A launch-on-shift pattern shifts once more after the load, scan enable on,
    with its own scan-in bit per chain (launch_scan_in), then captures."""
    exported = _replay(
        tmp_path,
        _ring(),
        "[fault_model]\nmodel = transition\nlaunch = los\ncollapsing = false\n\n"
        "[scan]\nchains = 1\n",
    )
    assert exported and {p["launch"] for p in exported} == {"los"}
    assert all(set(p["launch_scan_in"]) == {"0"} for p in exported)


@pytest.mark.integration
def test_two_clock_domains_patterns_unload_on_real_cells(
    tmp_path: Path, flow_tools: None
) -> None:
    _replay(
        tmp_path,
        _two_domains(),
        "[clocks]\nports = clk_a, clk_b\n\n[scan]\nchains = 2\n",
    )


@pytest.mark.integration
def test_the_stil_of_a_chip_with_one_data_input_is_checked_too(
    tmp_path: Path, flow_tools: None
) -> None:
    """load_unload takes the input's value with a one-character `"_pi" = #`, valid
    STIL that Semi-ATE-STIL 0.3.2 crashes on (scan_replay.parser_verdict). It is
    parsed all the same, and what is wrong in such a file is still refused."""
    _replay(tmp_path, _one_data_input(), "[scan]\nchains = 1\n")
    text = (tmp_path / "replay/alone/patterns.stil").read_text(encoding="utf-8")
    assert '"_pi" = #;' in text
    wrong = tmp_path / "wrong.stil"
    wrong.write_text(text.replace('"_pi" = #;', '"_nope" = #;'), encoding="utf-8")
    assert parser_verdict(wrong)


@pytest.mark.integration
def test_every_bit_of_an_output_bus_is_compared(
    tmp_path: Path, flow_tools: None
) -> None:
    """Without per-bit netnames, the bus's bits are y[0] and y[1] by position: each
    pattern gives both their values, and both match on the cells."""
    exported = _replay(tmp_path, _bus_out(), "[scan]\nchains = 1\n")
    assert all({"y[0]", "y[1]"} <= set(p["capture_pi_values"]) for p in exported)


@pytest.mark.integration
def test_an_enable_flops_hold_gates_are_sky130_cells_too(
    tmp_path: Path, flow_tools: None
) -> None:
    """Scan stitching folds an enable flop's DE into gates ahead of its scan flop's
    D. The scanned netlist the techmap writes makes them sky130 cells as well, so
    the chip builds from the PDK's cell models and its patterns unload on them."""
    exported = _replay(tmp_path, _with_enable(), "[scan]\nchains = 1\n")
    assert exported
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        cfg = load_config(tmp_path / "chip.ofs", TOP)
        manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
        verilog = Path(manifest["sky130_verilog"]).read_text(encoding="utf-8")
    instances = re.findall(r"^[ \t]*(\S+)[ \t]+\S+[ \t]*\($", verilog, re.M)
    cells = set(instances) - {"module"}
    assert cells and all(cell.startswith("sky130_fd_sc_hd__") for cell in cells)


@pytest.mark.integration
def test_a_wrapped_blocks_functional_patterns_unload_on_real_cells(
    tmp_path: Path, flow_tools: None
) -> None:
    """With [wrap] enabled, ff.py scan puts the IEEE 1500 wrapper on first: a
    boundary cell on d0, d1 and y, their flops on a chain of their own after the
    core's. The functional scan test holds both mode pins at 0, and its patterns
    unload on the cells -- the wrapper's sky130 cells among them."""
    exported = _replay(
        tmp_path, _ring(), "[wrap]\nenabled = true\n\n[scan]\nchains = 1\n"
    )
    assert exported
    for pattern in exported:
        assert pattern["capture_pi_values"]["wbr_intest"] is False
        assert pattern["capture_pi_values"]["wbr_extest"] is False
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        cfg = load_config(tmp_path / "chip.ofs", TOP)
        manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
        verilog = Path(manifest["sky130_verilog"]).read_text(encoding="utf-8")
    assert [(c["kind"], c["length"]) for c in manifest["chains"]] == [
        ("core", 3),
        ("wrapper", 3),
    ]
    wrapper = manifest["wrapper"]
    assert (wrapper["intest"]["port"], wrapper["extest"]["port"]) == (
        "wbr_intest",
        "wbr_extest",
    )
    assert [(c["label"], c["side"], c["position"]) for c in wrapper["cells"]] == [
        ("d0", "input", 0),
        ("d1", "input", 1),
        ("y", "output", 2),
    ]
    instances = re.findall(r"^[ \t]*(\S+)[ \t]+\S+[ \t]*\($", verilog, re.M)
    cells = set(instances) - {"module"}
    assert "sky130_fd_sc_hd__and2b_1" in cells
    assert all(cell.startswith("sky130_fd_sc_hd__") for cell in cells)


COMPRESSION = "[compression]\nenabled = true\nchannels = 8\n"
COMPACTION = "[compaction]\nenabled = true\nchannels = 2\n"


@pytest.mark.integration
def test_compressed_patterns_load_through_the_decompressor_cells(
    tmp_path: Path, flow_tools: None
) -> None:
    """With scan compression a pattern is one set of channel words' load: the
    words it carries on the channel bus of the composed chip every shift, the
    decompressor's own cells load the three chains, and every pattern unloads and
    strobes what FaultFlow expects."""
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        cfg, patterns = _flow(
            tmp_path,
            _ring(),
            f"[scan]\nchains = 3\n\n{COMPRESSION}",
            compose=("scan-compress",),
        )
        assert json.loads(patterns.read_text(encoding="utf-8"))
        assert replay_on_cells(cfg, patterns, tmp_path / "replay") == []


@pytest.mark.integration
def test_every_channel_word_of_a_load_reaches_the_chains(
    tmp_path: Path, flow_tools: None
) -> None:
    """The continuous decompressor takes a word on every shift, so a pattern's words
    are all its load: with the words of the later shifts flipped, the chains load
    something else and the replay on the cells reports it -- which also proves the
    replay would."""
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        cfg, patterns = _flow(
            tmp_path,
            _ring(),
            f"[scan]\nchains = 2\n\n{COMPRESSION}",
            compose=("scan-compress",),
        )
        exported = json.loads(patterns.read_text(encoding="utf-8"))
        assert replay_on_cells(cfg, patterns, tmp_path / "replay") == []
        flipped = 0
        for pattern in exported:
            for seq in pattern["channel_seqs"].values():
                for t in range(1, len(seq)):
                    seq[t] = not seq[t]
                    flipped += 1
        assert flipped
        varied = tmp_path / "varied_patterns.json"
        varied.write_text(json.dumps(exported), encoding="utf-8")
        assert replay_on_cells(cfg, varied, tmp_path / "replay_varied") != []


@pytest.mark.integration
def test_compressed_and_compacted_patterns_replay_on_the_whole_chip(
    tmp_path: Path, flow_tools: None
) -> None:
    """With both, scan-compact composes the decompressor, the core and the
    compactor into one netlist, the core still core_inst: each seed held on the
    compression channels, every pattern's unload, read on the compactor's
    channels, matches on its cells."""
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        cfg, patterns = _flow(
            tmp_path,
            _ring(),
            f"[scan]\nchains = 3\n\n{COMPRESSION}\n{COMPACTION}",
            compose=("scan-compress", "scan-compact"),
        )
        manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
        compaction = manifest["compaction"]
        assert compaction["with_decompressor"] is True
        chip = json.loads(Path(compaction["composed_json"]).read_text("utf-8"))
        module = chip["modules"][compaction["composed_top"]]
        assert {"tdi", "tdo"} <= set(module["ports"])
        assert "lfsr_reg" in module["netnames"]
        assert {f"core_inst__{flop}" for flop in ("r0", "r1", "r2")} <= set(
            module["cells"]
        )
        assert json.loads(patterns.read_text(encoding="utf-8"))
        assert replay_on_cells(cfg, patterns, tmp_path / "replay") == []


@pytest.mark.integration
@pytest.mark.parametrize("compacted", [False, True], ids=["compressed", "both"])
@pytest.mark.parametrize("name", ["one clock", "two clocks"])
def test_each_pattern_shows_on_the_chip_what_it_is_credited_for(
    tmp_path: Path, flow_tools: None, name: str, compacted: bool
) -> None:
    """Behind a decompressor, chains of three flops and two, or of four and one, a clock
    each. A shorter chain ends its unload with what the decompressor shifts into it:
    first a 0, then bits no tester compares. Every fault the full protocol credits to a
    pattern, taken alone, must show on the composed chip by what a tester compares of
    that pattern -- a stuck flop output shows in those bits -- and the campaign misses
    no fault it finds without compression."""
    from scan_credit import chip_credit_not_reproduced

    design, clocks, clock = {
        "one clock": (_five_flops(), "", ""),
        "two clocks": (
            _four_flops_and_one(),
            "[clocks]\nports = clk_a, clk_b\n\n",
            "clock = clk_a\n",
        ),
    }[name]
    plain = f"{clocks}[atpg]\ncompaction = none\n\n[scan]\nchains = 2\n\n"
    steps = ["scan-compress"] + (["scan-compact"] if compacted else [])
    extra = "[compaction]\nenabled = true\nchannels = 1\n" if compacted else ""
    built: list[Any] = []
    build = dp.build_scan_pipeline_context

    def recorded(*args: Any, **kwargs: Any) -> Any:
        built.append(build(*args, **kwargs))
        return built[-1]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(dp, "build_scan_pipeline_context", recorded)
        (tmp_path / "plain").mkdir()
        patch.chdir(tmp_path / "plain")
        cfg, _ = _flow(tmp_path / "plain", design, plain)
        found = {k for k, f in faults(cfg.db_path, "scan").items() if _seen(f)}
        (tmp_path / "chip").mkdir()
        patch.chdir(tmp_path / "chip")
        cfg, patterns = _flow(
            tmp_path / "chip",
            design,
            f"{plain}{COMPRESSION}{clock}\n{extra}",
            compose=tuple(steps),
        )
        c = campaign_in(tmp_path / "chip", _core(), name, cfg, built[-1], "scan")
        assert replay_on_cells(cfg, patterns, tmp_path / "replay") == []
        assert chip_credit_not_reproduced(cfg, patterns) == []
        verdicts = faults(cfg.db_path, "scan")
        lost = {k for k, f in verdicts.items() if k in found and not _seen(f)}
        if name == "one clock":
            assert not lost
        exported = json.loads(patterns.read_text(encoding="utf-8"))
        alone = tmp_path / "alone.json"
        for raw in exported:
            alone.write_text(json.dumps([raw]), encoding="utf-8")
            pattern = scan_pattern_from_dict(raw)
            credited, _, _ = dp._seen_through_compactor(
                _core(),
                c.ctx,
                pattern,
                str(CELL_MAP_PATH),
                "fail",
                c.rows,
                c.sites,
                sorted(detected_on_protocol(_core(), c, pattern, c.rows)),
            )
            assert credited
            with connect(cfg.db_path) as conn:
                conn.execute("UPDATE faults SET status = 'undetected'")
                conn.executemany(
                    "UPDATE faults SET status = 'detected' WHERE id = ?",
                    [(fault_id,) for fault_id in credited],
                )
                conn.commit()
            assert chip_credit_not_reproduced(cfg, alone) == []


@pytest.mark.integration
def test_compacted_patterns_unload_through_the_compactor_cells(
    tmp_path: Path, flow_tools: None
) -> None:
    """With scan compaction a tester sees only the channels: the compactor's own
    cells XOR three chains onto two, and every channel bit is the XOR of the
    expected unload bits it reads."""
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        cfg, patterns = _flow(
            tmp_path,
            _ring(),
            f"[scan]\nchains = 3\n\n{COMPACTION}",
            compose=("scan-compact",),
        )
        manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
        assert len(manifest["compaction"]["fanout"]) == 2
        assert json.loads(patterns.read_text(encoding="utf-8"))
        assert replay_on_cells(cfg, patterns, tmp_path / "replay") == []


@pytest.mark.integration
def test_blackbox_patterns_unload_on_real_cells(
    tmp_path: Path, flow_tools: None
) -> None:
    """u_mem's output is unknown on the cells (a port-only stub): every unload bit
    it can reach is masked, and every other one matches."""
    exported = _replay(
        tmp_path,
        _with_memory(),
        "[blackbox]\ninstances = u_mem\n\n[scan]\nchains = 1\n",
    )
    assert any(p.get("unload_mask") for p in exported)


@pytest.mark.integration
def test_write_patterns_writes_the_exported_patterns_as_stil(
    tmp_path: Path, flow_tools: None
) -> None:
    """ff.py write-patterns writes the export as STIL -- each chain's cells in
    ScanStructures, a load_unload call per pattern and a last one for the last
    unload, or with --no-overlap a load and an unload call per pattern, the chain
    test's call before them -- whose
    cycles every replay here checks (replay_on_cells); an export that isn't there
    is an error."""
    from faultflow.cli import main

    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        _, patterns = _flow(tmp_path, _ring(), "[scan]\nchains = 3\n")
        common = ["write-patterns", "--top", TOP, "-c", str(tmp_path / "chip.ofs")]
        exported = json.loads(patterns.read_text(encoding="utf-8"))
        calls = {}
        for flags in ([], ["--no-overlap"]):
            stil = tmp_path / f"chip{len(flags)}.stil"
            written = ["--patterns", str(patterns), "-o", str(stil), *flags]
            assert main([*common, *written]) == 0
            text = stil.read_text(encoding="utf-8")
            assert text.startswith("STIL 1.0;")
            cells = set(re.findall(r'ScanCells "([^"]+)";', text))
            assert cells == {"r0", "r1", "r2"}
            calls[len(flags)] = text.count('Call "load_unload"')
        # And one for the chain test.
        assert calls == {0: len(exported) + 2, 1: 2 * len(exported) + 1}
        missing = ["--patterns", str(tmp_path / "none.json"), "-o", str(stil)]
        with pytest.raises(SystemExit) as exc:
            main([*common, *missing])
        assert exc.value.code == 2
