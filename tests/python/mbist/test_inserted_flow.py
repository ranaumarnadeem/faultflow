"""The inserted chip through the whole flow: mbist-insert -c, then
init, scan, scan-check, sim --scan and ff.py jtag from the .ofs it wrote.

Scan settles each shell's reset synchronizer in a preamble, leaves the TAP and the
IJTAG network to JTAG, and credits nothing the full protocol doesn't reproduce;
ff.py jtag grades what scan left it. The scan step writes the SDC of the inserted
crossings, by pin of the scanned netlist."""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from faultflow.config import load_config
from mbist_chip import LIBERTY, ROOT, chip_copy
from scan_credit import compressed_credit_not_reproduced, credit_not_reproduced
from scan_replay import replay_on_cells
from warptap_helpers import skip_unless_warptap

CELL_MAP = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
TOP = "chip_top"
SHELLS = ("g_bank[0].u_mem", "u_core0.u_mem", "u_mem_top")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("yosys") is None, reason="needs Yosys on PATH"),
]


@pytest.fixture(scope="module")
def flowed(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Any]:
    from faultflow.cli import main
    from faultflow.mbist.insert import insert_command
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    skip_unless_warptap("warptap.tap_integrity")
    tmp = tmp_path_factory.mktemp("inserted_flow")
    spec = chip_copy(tmp, lambda t: t.replace("jtag: false", "jtag: {tck_max_mhz: 10}"))
    base = tmp / "chip.ofs"
    # Chains of about ten flops: every pattern replays fast.
    base.write_text(
        f"[design]\ncell_lib = {CELL_MAP}\nliberty = {LIBERTY}\n\n"
        "[scan]\nchains = 8\n",
        encoding="utf-8",
    )
    out = tmp / "out"
    insert_command(spec, TOP, out, base)
    ofs = out / f"{TOP}_mbist.ofs"
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(out)
        for step in (
            ["init"],
            ["scan"],
            ["scan-check"],
            ["sim", "--scan", "--export-patterns", str(out / "patterns.json")],
            ["jtag"],
        ):
            assert main([*step, "--top", TOP, "-c", str(ofs)]) == 0, step
    return out, load_config(ofs, TOP)


def _report(cfg: Any, out: Path) -> dict[str, Any]:
    path = cfg.coverage_json_path
    path = path if path.is_absolute() else out / path
    return dict(json.loads(path.read_text(encoding="utf-8")))


def _sdc_pins(path: Path) -> list[list[str]]:
    """The objects of each set_false_path of an SDC, unescaped."""
    return [
        [re.sub(r"\\(.)", r"\1", name) for name in objects.split()]
        for objects in re.findall(
            r"get_pins \{([^}]*)\}", path.read_text(encoding="utf-8")
        )
    ]


def test_scan_writes_the_sdc_of_the_crossings_by_pin_of_its_netlist(
    flowed: tuple[Path, Any],
) -> None:
    """Three reset synchronizers (both flops), six control synchronizers and six
    status ones (their first flop), and the TDRs' clear synchronizer: every pin
    is a pin of a cell the scanned netlist has, in the JSON and the Verilog."""
    out, cfg = flowed
    sdc = cfg.output_dir / f"{TOP}_scan.sdc"
    crossings = _sdc_pins(sdc)
    assert len(crossings) == 16
    assert sum(len(pins) for pins in crossings) == 3 * 2 + 6 + 6 + 2
    module = json.loads(cfg.scan_json_path.read_text(encoding="utf-8"))["modules"][TOP]
    verilog = cfg.scan_verilog_path.read_text(encoding="utf-8")
    for pins in crossings:
        for pin in pins:
            cell, name = pin.rsplit("/", 1)
            assert name in module["cells"][cell]["connections"], pin
            assert cell in verilog, pin


def test_inputs_wider_than_one_bit_get_no_constraint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A programmable controller loads its test through wide inputs. Both SDC files
    list each with its width and give it no command, and scan runs through."""
    from faultflow.cli import main
    from faultflow.mbist.insert import insert_command
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    yaml = pytest.importorskip("yaml")

    def one_programmable(text: str) -> str:
        spec = yaml.safe_load(text)
        spec["memories"] = spec["memories"][:1]
        spec["memories"][0]["autombist_config"] = "mbist/sram_demo_prog.yml"
        return str(yaml.safe_dump(spec))

    spec = chip_copy(tmp_path, one_programmable)
    base = tmp_path / "chip.ofs"
    base.write_text(
        f"[design]\ncell_lib = {CELL_MAP}\nliberty = {LIBERTY}\n\n"
        "[scan]\nchains = 8\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    insert_command(spec, TOP, out, base)
    ofs = out / f"{TOP}_mbist.ofs"
    monkeypatch.chdir(out)
    for step in ("init", "scan", "scan-check"):
        assert main([step, "--top", TOP, "-c", str(ofs)]) == 0, step
    cfg = load_config(ofs, TOP)
    wide = {"prog_data": 58, "prog_background": 8, "prog_pause_cycles": 16}
    for path in (out / f"{TOP}_mbist.sdc", cfg.output_dir / f"{TOP}_scan.sdc"):
        text = path.read_text(encoding="utf-8")
        commands = [x for x in text.splitlines() if x and not x.startswith("#")]
        for name, width in wide.items():
            listed = f"{name}, into clk ({width} bits): no constraint written."
            assert listed in text, path
            assert not any(name in command for command in commands), path
        for name in ("test_mode", "bist_start", "prog_en"):
            assert sum(f"u_sync_{name}" in c for c in commands) == 1, (path, name)


def test_scan_settles_the_synchronizers_and_leaves_the_tap_to_jtag(
    flowed: tuple[Path, Any],
) -> None:
    out, cfg = flowed
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    nonscan = {ff["instance"] for ff in manifest["ineligible_ffs"]}
    assert sum("__u_rst_sync__" in name for name in nonscan) == 2 * len(SHELLS)
    # Every TCK flop is non-scan; every chain is on clk.
    records = [r for chain in manifest["chains"] for r in chain["cell_records"]]
    assert not [r for r in records if r["instance"].startswith("warptap_")]
    assert {r["clock_net"] for r in records} == set(manifest["clock_nets"])
    patterns = json.loads((out / "patterns.json").read_text(encoding="utf-8"))
    assert patterns and {p["preamble_cycles"] for p in patterns} == {2}


def test_every_credited_fault_reproduces_in_the_full_protocol(
    flowed: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    out, cfg = flowed
    monkeypatch.chdir(out)
    assert credit_not_reproduced(cfg, out / "patterns.json") == []


def test_its_patterns_unload_on_real_cells(
    flowed: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replayed on the scanned chip's sky130 cells -- the memories stubbed, the
    synchronizers settled by the preamble, the TAP held in reset -- every pattern
    unloads what FaultFlow expects."""
    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")
    out, cfg = flowed
    monkeypatch.chdir(out)
    assert replay_on_cells(cfg, out / "patterns.json", out / "replay") == []


def test_the_categories_add_up_and_jtag_adds_its_credit(
    flowed: tuple[Path, Any],
) -> None:
    out, cfg = flowed
    report = _report(cfg, out)
    summary, categories = report["summary"], report["autombist_categories"]
    for key in ("denominator", "detected"):
        assert sum(c[key] for c in categories.values()) == summary[key], key
    assert categories["mbist_shell"]["detected"] > 0
    jtag, combined = report["jtag"], report["combined"]
    assert jtag["detected"] > 0
    assert combined["detected"] > summary["detected"]


def test_graded_by_says_scan_grades_the_logic_and_jtag_the_instruments(
    flowed: tuple[Path, Any],
) -> None:
    """Scan grades the core and the MBIST logic; the TAP, the SIBs and the TDRs
    -- and the path from them into the shells -- are JTAG's, graded by ff.py jtag;
    the memories are MBIST's. Each category's split adds up to the report's."""
    from faultflow.integrations.autombist_coverage import JTAG_CATEGORIES

    out, cfg = flowed
    report = _report(cfg, out)
    summary, categories = report["summary"], report["autombist_categories"]
    graded = report["graded_by"]
    assert graded["jtag"]["faults"] == summary["excluded_jtag"] > 0
    assert graded["jtag"]["graded"] and graded["jtag"]["detected"] > 0
    assert graded["wsp"] == {"faults": 0, "detected": None, "graded": False}
    assert graded["scan"]["detected"] == summary["detected"]
    assert len(graded["memories"]["instances"]) == len(SHELLS)
    for test in ("scan", "jtag", "wsp"):
        split = sum(c["graded_by"][test] for c in categories.values())
        expected = (
            graded["scan"]["faults"] if test == "scan" else graded[test]["faults"]
        )
        assert split == expected, test
    # The instruments' own faults are not scan's; the logic they feed is.
    instruments = [categories[name] for name in JTAG_CATEGORIES if name in categories]
    assert instruments and all(c["graded_by"]["jtag"] > 0 for c in instruments)
    # The shells' logic is scan's -- bar the pin the TDR bit enters by: JTAG's.
    shell = categories["mbist_shell"]["graded_by"]
    assert shell["scan"] > 0 and shell["jtag"] > 0
    combined = graded["combined"]
    assert combined is not None and combined["detected"] > summary["detected"]
    text = cfg.coverage_report_path
    text = text if text.is_absolute() else out / text
    assert "graded by" in text.read_text(encoding="utf-8")


def test_a_control_tdr_bits_branch_into_its_synchronizer_is_jtags(
    flowed: tuple[Path, Any],
) -> None:
    """The TDR bit and the path from it to the MBIST shell are test access, which
    JTAG tests: the bit's own output, and its branch into the synchronizer's first
    flop, in both polarities -- not scan's, which would see the bit at its reset
    value (stuck at 1, detected; stuck at 0, hold_unresolved)."""
    out, cfg = flowed
    sdc = cfg.output_dir / f"{TOP}_scan.sdc"
    first = next(
        pins[0].rsplit("/", 1)[0]
        for pins in _sdc_pins(sdc)
        if pins[0].startswith("u_mem_top__u_sync_test_mode__")
    )
    module = json.loads(cfg.scan_json_path.read_text(encoding="utf-8"))["modules"][TOP]
    (net,) = module["cells"][first]["connections"]["D"]
    branch, stem = f"net:{net}:branch:{first}:D", f"net:{net}:stem"
    db = cfg.db_path if cfg.db_path.is_absolute() else out / cfg.db_path
    with sqlite3.connect(db) as conn:
        (campaign,) = conn.execute(
            "SELECT MAX(id) FROM campaigns WHERE campaign_type = 'scan'"
        ).fetchone()
        rows = {
            (key, kind.lower()): (status, held, exclusion)
            for key, kind, status, held, exclusion in conn.execute(
                "SELECT fault_site_key, fault_type, status, hold_unresolved, "
                "exclusion FROM faults WHERE campaign_id = ? "
                "AND fault_site_key IN (?, ?)",
                (campaign, branch, stem),
            )
        }
    for key in (branch, stem):
        for fault_type in ("sa0", "sa1"):
            status, held, exclusion = rows[(key, fault_type)]
            assert (status, held, exclusion) == ("excluded", 0, "jtag"), (
                key,
                fault_type,
            )


@pytest.fixture(scope="module")
def compressed(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Any]:
    """The same flow with scan compression: init, scan, scan-check, scan-compress,
    sim --scan and ff.py jtag. The .ofs names the channels away from the TAP. Eight
    channels over a 16-stage ring load the 81 cells of 16 chains: ATPG makes only
    loads it can."""
    from faultflow.cli import main
    from faultflow.mbist.insert import insert_command
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    skip_unless_warptap("warptap.tap_integrity")
    tmp = tmp_path_factory.mktemp("compressed_flow")
    spec = chip_copy(tmp, lambda t: t.replace("jtag: false", "jtag: {tck_max_mhz: 10}"))
    base = tmp / "chip.ofs"
    base.write_text(
        f"[design]\ncell_lib = {CELL_MAP}\nliberty = {LIBERTY}\n\n"
        "[scan]\nchains = 16\n\n[compression]\nenabled = true\nchannels = 8\n",
        encoding="utf-8",
    )
    out = tmp / "out"
    insert_command(spec, TOP, out, base)
    ofs = out / f"{TOP}_mbist.ofs"
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(out)
        for step in (
            ["init"],
            ["scan"],
            ["scan-check"],
            ["scan-compress"],
            ["sim", "--scan", "--export-patterns", str(out / "patterns.json")],
            ["jtag"],
        ):
            assert main([*step, "--top", TOP, "-c", str(ofs)]) == 0, step
    return out, load_config(ofs, TOP)


def test_with_compression_the_sdc_names_the_core_and_jtag_still_grades(
    compressed: tuple[Path, Any],
) -> None:
    """The compressed netlist holds the chip as core_inst: its SDC names the same
    crossings there. The channel bus is comp_si, beside the TAP's tdi and tdo,
    and ff.py jtag grades the chip as before."""
    out, cfg = compressed
    assert cfg.compression.channel_port == "comp_si"
    composed = json.loads(
        (cfg.output_dir / f"{TOP}_compressed.json").read_text(encoding="utf-8")
    )
    module = composed["modules"][f"{TOP}_compressed"]
    assert {"comp_si", "tdi", "tdo"} <= set(module["ports"])
    crossings = _sdc_pins(cfg.output_dir / f"{TOP}_compressed.sdc")
    assert len(crossings) == 16
    for pins in crossings:
        for pin in pins:
            cell, name = pin.rsplit("/", 1)
            assert cell.startswith("core_inst__"), pin
            assert name in module["cells"][cell]["connections"], pin
    assert _report(cfg, out)["jtag"]["detected"] > 0


def test_with_compression_every_credit_holds_on_the_compressed_chip(
    compressed: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every exported pattern is one set of channel words' whole load -- warptap's
    strictest read solves it -- and every credited fault is detected in the full
    protocol on the core and on the compressed chip itself, those words on comp_si
    every shift and the synthesized decompressor loading the chains. What only a
    load the decompressor can't make would test is compression_unresolved."""
    skip_unless_warptap("warptap.faultflow_continuous")
    from warptap.faultflow_continuous import (
        continuous_from_manifest,
        solve_pattern_channels,
    )

    out, cfg = compressed
    monkeypatch.chdir(out)
    patterns = out / "patterns.json"
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    decompressor = continuous_from_manifest(manifest["compression"])
    max_chain_length = int(manifest["max_chain_length"])

    def words_of(number: int, raw: dict[str, Any]) -> dict[int, list[bool]]:
        # Every load position a hard constraint (no load_care).
        words: dict[int, list[bool]] = solve_pattern_channels(
            raw["load_seqs"], decompressor, max_chain_length, number
        )
        return words

    exported = json.loads(patterns.read_text(encoding="utf-8"))
    assert exported
    for number, raw in enumerate(exported):
        words_of(number, raw)
    assert credit_not_reproduced(cfg, patterns) == []
    assert compressed_credit_not_reproduced(cfg, patterns, words_of) == {
        "not_reproduced": [],
        "golden": [],
    }
    # Back to back on the composed chip's sky130 cells, from power-up, each
    # pattern's own words on comp_si: each pattern's pulse arms the ring's clear,
    # and every unload and output matches.
    if shutil.which("iverilog") is not None and shutil.which("vvp") is not None:
        assert replay_on_cells(cfg, patterns, out / "replay") == []
    # The continuous decompressor's 8 channels x 8 shifts load this chip's 81
    # cells with every care bit the ATPG asks for; the one-shot decompressor's 8
    # seed bits left 275 faults here only a load it couldn't make would test.
    assert _report(cfg, out)["summary"]["compression_unresolved"] == 0
