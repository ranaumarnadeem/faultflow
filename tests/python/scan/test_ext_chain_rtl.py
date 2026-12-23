"""EXTEST's access to a compressed or compacted block's wrapper chains
(faultflow.scan.compression, faultflow.scan.compaction): each wrapper chain's head
takes the decompressor's bit or, while the EXTEST pin is 1, a plain port of its own,
and each wrapper chain's tail is also a plain port beside the compactor's channels.
The generated RTL, its manifest entries and its structural checks -- and the
tester program's view of a chip a tester reaches through plain pins alone."""

from __future__ import annotations

import dataclasses
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from continuous_chip import (
    COMPOSED_TOP,
    LIBERTY,
    TOP,
    cell_map,
    compose,
    scanned_core,
    top_module,
)
from faultflow.scan.compaction import (
    CompactionMap,
    compactor_wrapper_verilog,
    insert_compaction,
)
from faultflow.scan.compaction_checks import check_compaction_structure
from faultflow.scan.compression import (
    ContinuousDecompressor,
    build_continuous_decompressor,
    decompressor_wrapper_verilog,
)
from faultflow.scan.decompressor_check import check_continuous_decompressor
from faultflow.scan.errors import ScanError
from faultflow.scan.stil import write_stil
from faultflow.scan.tester_program import Chip, cycles

SELECT = "wbr_extest"
CHAINS = [3, 2, 3, 1]  # chains 1 and 3 are the wrapper's
HEADS = {"scan_in_1": "scan_in_1_ext", "scan_in_3": "scan_in_3_ext"}
TAILS = {"scan_out_1": "scan_out_1_ext", "scan_out_3": "scan_out_3_ext"}


def _core() -> dict[str, Any]:
    return scanned_core(CHAINS, select=SELECT)


def _decompressor(
    heads: dict[str, str] | None = None, select: str = SELECT
) -> ContinuousDecompressor:
    return build_continuous_decompressor(
        [f"scan_in_{k}" for k in range(len(CHAINS))],
        3,
        clock_port="CLK",
        scan_enable_port="scan_en",
        extest_select=select,
        extest_heads=HEADS if heads is None else heads,
    )


def test_the_wrapper_muxes_each_extest_head_and_adds_its_port() -> None:
    rtl = decompressor_wrapper_verilog(_core(), TOP, _decompressor(), COMPOSED_TOP)
    for chain, plain in HEADS.items():
        assert f"input {plain};" in rtl
        assert f"assign {chain} = {SELECT} ? {plain} : (" in rtl
    # The core's own heads stay the phase shifter's alone.
    for chain in ("scan_in_0", "scan_in_2"):
        assert f"assign {chain} = effective_state[" in rtl
        assert f"{chain}_ext" not in rtl
    header = rtl.splitlines()[0]
    assert all(plain in header for plain in HEADS.values())


def test_a_decompressor_without_extest_heads_is_what_it_was() -> None:
    decompressor = _decompressor(heads={}, select="")
    assert "extest" not in decompressor.manifest_entry()
    rtl = decompressor_wrapper_verilog(
        scanned_core(CHAINS), TOP, decompressor, COMPOSED_TOP
    )
    assert "_ext" not in rtl
    heads = [line for line in rtl.splitlines() if line.startswith("  assign scan_in_")]
    assert len(heads) == len(CHAINS) and not any("?" in line for line in heads)


def test_the_manifest_entry_records_the_heads_and_rebuilds_the_decompressor() -> None:
    decompressor = _decompressor()
    entry = decompressor.manifest_entry()
    assert entry["extest"] == {"select": SELECT, "heads": HEADS}
    assert ContinuousDecompressor.from_manifest(entry) == decompressor
    json.dumps(entry)  # a manifest entry: plain JSON


@pytest.mark.parametrize(
    "select,heads,message",
    [
        ("", HEADS, "select"),
        ("nowhere", HEADS, "nowhere"),
        (SELECT, {"scan_in_9": "scan_in_9_ext"}, "scan_in_9"),
        (SELECT, {"scan_in_1": "D"}, "D"),
        (SELECT, {"scan_in_1": "x", "scan_in_3": "x"}, "twice"),
        (SELECT, {"scan_in_1": "tdi"}, "tdi"),
    ],
)
def test_heads_the_chip_cant_have_are_refused(
    select: str, heads: dict[str, str], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        decompressor_wrapper_verilog(
            _core(), TOP, _decompressor(heads=heads, select=select), COMPOSED_TOP
        )


def test_the_compactor_wrapper_taps_each_extest_tail() -> None:
    fanout = [[0, 1], [2, 3]]
    ports = [f"scan_out_{k}" for k in range(len(CHAINS))]
    rtl = compactor_wrapper_verilog(
        _core(), TOP, ports, fanout, f"{TOP}_compacted", extest_tails=TAILS
    )
    for chain, plain in TAILS.items():
        assert f"output {plain};" in rtl
        assert f"assign {plain} = {chain};" in rtl
    assert "scan_out_0_ext" not in rtl
    plain_rtl = compactor_wrapper_verilog(scanned_core(CHAINS), TOP, ports, fanout, "m")
    assert "_ext" not in plain_rtl


def test_a_tail_the_chip_cant_have_is_refused() -> None:
    ports = [f"scan_out_{k}" for k in range(len(CHAINS))]
    for tails, message in (
        ({"scan_out_9": "scan_out_9_ext"}, "scan_out_9"),
        ({"scan_out_1": "D"}, "D"),
        ({"scan_out_1": "tdo"}, "tdo"),
    ):
        with pytest.raises(ValueError, match=message):
            compactor_wrapper_verilog(
                _core(), TOP, ports, [[0, 1, 2, 3]], "m", extest_tails=tails
            )


def test_a_compaction_map_remembers_its_tails() -> None:
    assert CompactionMap(2, [[0], [1]]).extest_tails == {}
    assert CompactionMap(2, [[0], [1]], TAILS).extest_tails == TAILS


@pytest.mark.integration
@pytest.mark.parametrize("channels", [1, 3])
def test_the_check_passes_both_values_of_the_extest_pin(
    tmp_path: Path, require_cpp_core: None, channels: int
) -> None:
    if shutil.which("yosys") is None:
        pytest.skip("yosys is not available")
    composed, decompressor = compose(
        tmp_path, CHAINS, channels, select=SELECT, heads=HEADS
    )
    assert decompressor.extest_heads == HEADS
    module = top_module(composed)
    assert set(HEADS.values()) <= set(module["ports"])
    result = check_continuous_decompressor(
        module, cell_map(), decompressor, decompressor.warmup + max(CHAINS) + 1
    )
    assert result.passed, result.errors


@pytest.mark.integration
@pytest.mark.parametrize(
    "mutation,message",
    [
        # The heads swapped: the plain port reaches the chain through the ring's side.
        (
            lambda rtl: rtl.replace(
                f"assign scan_in_1 = {SELECT} ? scan_in_1_ext :",
                f"assign scan_in_1 = {SELECT} ? scan_in_3_ext :",
            ),
            "scan_in_1",
        ),
        # The select inverted: the ring drives the chain while EXTEST holds 1.
        (
            lambda rtl: rtl.replace(
                f"assign scan_in_3 = {SELECT} ?", f"assign scan_in_3 = ~{SELECT} ?"
            ),
            "scan_in_3",
        ),
        # A head the plain port never reaches.
        (
            lambda rtl: rtl.replace(
                f"assign scan_in_1 = {SELECT} ? scan_in_1_ext :",
                f"assign scan_in_1 = {SELECT} ? 1'b0 :",
            ),
            "scan_in_1",
        ),
    ],
)
def test_the_check_catches_a_wrong_extest_head(
    tmp_path: Path, require_cpp_core: None, mutation: Any, message: str
) -> None:
    if shutil.which("yosys") is None:
        pytest.skip("yosys is not available")
    composed, decompressor = compose(
        tmp_path, CHAINS, 3, select=SELECT, heads=HEADS, mutate=mutation
    )
    result = check_continuous_decompressor(
        top_module(composed),
        cell_map(),
        decompressor,
        decompressor.warmup + max(CHAINS) + 1,
    )
    assert not result.passed
    assert any(message in error for error in result.errors), result.errors


def _compacted(tmp_path: Path, tails: dict[str, str]) -> tuple[Path, dict[str, Any]]:
    core_json = tmp_path / "core.json"
    core_json.write_text(json.dumps(_core()), encoding="utf-8")
    ports = [f"scan_out_{k}" for k in range(len(CHAINS))]
    composed, compaction = insert_compaction(
        core_json,
        TOP,
        ports,
        2,
        LIBERTY,
        tmp_path / "compacted.json",
        workdir=tmp_path / "work",
        extest_tails=tails,
    )
    manifest = {
        "top": TOP,
        "compaction": {
            "enabled": True,
            "composed_json": str(composed),
            "composed_top": f"{TOP}_compacted",
            "num_outputs": compaction.num_outputs,
            "scan_out_ports": ports,
            "channel_port": "tdo",
            "fanout": compaction.fanout,
            "extest_tails": compaction.extest_tails,
        },
    }
    return composed, manifest


@pytest.mark.integration
def test_the_compaction_check_follows_each_extest_tail(
    tmp_path: Path, require_cpp_core: None
) -> None:
    if shutil.which("yosys") is None:
        pytest.skip("yosys is not available")
    composed, manifest = _compacted(tmp_path, TAILS)
    assert set(top_module(composed, f"{TOP}_compacted")["ports"]) >= set(TAILS.values())
    result = check_compaction_structure(manifest, Path(cell_map_path()))
    assert result.passed, result.errors
    # A tail that is another chain's end is not the chain's own.
    wrong = json.loads(json.dumps(manifest))
    wrong["compaction"]["extest_tails"] = {
        "scan_out_1": "scan_out_3_ext",
        "scan_out_3": "scan_out_1_ext",
    }
    broken = check_compaction_structure(wrong, Path(cell_map_path()))
    assert not broken.passed
    assert any("scan_out_1_ext" in error for error in broken.errors), broken.errors


def cell_map_path() -> str:
    from continuous_chip import CELL_MAP

    return str(CELL_MAP)


def _plain_chip(extra: dict[str, Any] | None = None) -> Chip:
    """A chip a tester reaches by plain pins alone on two of its three chains: the
    core's chain 0 has no pin (a decompressor drives it)."""
    module = {
        "ports": {
            "clk": {"direction": "input", "bits": [2]},
            "scan_en": {"direction": "input", "bits": [3]},
            "wbr_extest": {"direction": "input", "bits": [4]},
            "si_1": {"direction": "input", "bits": [5]},
            "si_2": {"direction": "input", "bits": [6]},
            "so_1": {"direction": "output", "bits": [7]},
            "so_2": {"direction": "output", "bits": [8]},
        }
    }
    chip = Chip(
        top="chip",
        module=module,
        netlist=None,
        instance_prefix="core_inst__",
        clocks=("clk",),
        scan_enable="scan_en",
        scan_ins=("", "si_1", "si_2"),
        scan_outs=("", "so_1", "so_2"),
        channel_ins=(),
        channel_bits=(),
        fanout=(),
        chain_lengths={0: 3, 1: 2, 2: 2},
        max_chain_length=3,
    )
    return dataclasses.replace(chip, **(extra or {}))


PATTERN = {
    "capture_pi_values": {"wbr_extest": 1},
    "shift_pi_values": {"wbr_extest": 1},
    "load_seqs": {"1": [1, 0], "2": [0, 1]},
    "expected_unload": {"1": [1, 0], "2": [0, 1]},
    "shift_length": 2,
}


def test_a_chain_without_a_pin_is_neither_driven_nor_compared() -> None:
    program = cycles(_plain_chip(), [PATTERN])
    loads = [c for c in program if c.phase == "load"]
    assert [(c.inputs["si_1"], c.inputs["si_2"]) for c in loads] == [(1, 0), (0, 1)]
    assert all("" not in c.inputs and "" not in c.expect for c in program)
    unloads = [c for c in program if c.phase == "unload"]
    assert [dict(c.expect) for c in unloads] == [
        {"so_1": 1, "so_2": 0},
        {"so_1": 0, "so_2": 1},
    ]
    # The mode pin holds through the shifts.
    assert all(c.inputs["wbr_extest"] == 1 for c in loads + unloads)


def test_the_stil_of_such_a_chip_names_the_pins_it_has() -> None:
    chip = _plain_chip()
    text = write_stil(
        chip,
        cycles(chip, [PATTERN]),
        chains=[
            {"index": 0, "length": 3, "cells": ["a"]},
            {"index": 1, "length": 2, "cells": ["b"]},
            {"index": 2, "length": 2, "cells": ["c"]},
        ],
    )
    assert '"_si" = \'"si_1" + "si_2"\';' in text
    assert '"_so" = \'"so_1" + "so_2"\';' in text
    assert 'ScanIn "si_1";' in text and 'ScanIn "";' not in text
    assert 'ScanChain "chain_0"' not in text
    # The cells by their names in the composed chip, not in the scanned core.
    assert 'ScanCells "core_inst__b";' in text and 'ScanCells "b";' not in text


def test_plain_pins_beside_channels_are_one_chips_two_accesses() -> None:
    # A chip with channel pins keeps refusing a load that shifts only some chains.
    chip = _plain_chip({"channel_ins": ("tdi",), "warmup": 4})
    with pytest.raises(ScanError, match="shift_length"):
        cycles(chip, [{**PATTERN, "channel_seqs": {"0": [0, 0]}}])
