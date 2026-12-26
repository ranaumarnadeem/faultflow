"""The cycles a tester applies (faultflow.scan.tester_program), on small manifests:
which phase each cycle is, what it drives, and what it compares. The real-cell
replay (test_silicon_replay) checks the same cycles on the cells of every flow."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from faultflow.scan.errors import ScanError
from faultflow.scan.setup import setup_from_list
from faultflow.scan.tester_program import chip_of, cycles, pattern_blocks

CORE_PORTS = {
    "clk": {"direction": "input", "bits": [2]},
    "rst": {"direction": "input", "bits": [3]},
    "d": {"direction": "input", "bits": [4]},
    "scan_en": {"direction": "input", "bits": [5]},
    "scan_in_0": {"direction": "input", "bits": [6]},
    "scan_in_1": {"direction": "input", "bits": [7]},
    "y": {"direction": "output", "bits": [8, 9]},
    "scan_out_0": {"direction": "output", "bits": [10]},
    "scan_out_1": {"direction": "output", "bits": [11]},
}


def _manifest(tmp_path: Path, cells: dict[str, Any] | None = None) -> dict[str, Any]:
    """Two chains, of two flops and one; clock net 2."""
    generic = tmp_path / "core.json"
    module = {"ports": CORE_PORTS, "cells": cells or {}, "netnames": {}}
    generic.write_text(json.dumps({"modules": {"core": module}}), encoding="utf-8")
    return {
        "top": "core",
        "generic_json": str(generic),
        "sky130_verilog": str(tmp_path / "core_scan.v"),
        "clock_nets": [2],
        "scan_enable": "scan_en",
        "scan_inputs": ["scan_in_0", "scan_in_1"],
        "scan_outputs": ["scan_out_0", "scan_out_1"],
        "chains": [{"index": 0, "length": 2}, {"index": 1, "length": 1}],
        "max_chain_length": 2,
    }


def _composed(tmp_path: Path, name: str, ports: dict[str, Any]) -> dict[str, Any]:
    path = tmp_path / f"{name}.json"
    module = {"ports": ports, "cells": {}, "netnames": {}}
    path.write_text(json.dumps({"modules": {name: module}}), encoding="utf-8")
    return {"enabled": True, "composed_json": str(path), "composed_top": name}


PATTERN: dict[str, Any] = {
    "load_seqs": {"0": [True, False], "1": [False, True]},
    "capture_pi_values": {"d": True, "rst": True, "y[0]": True, "y[1]": False},
    "expected_unload": {"0": [True, True], "1": [False, False]},
    "unload_mask": {"0": [True, False], "1": [True, True]},
    "shift_pi_values": {"rst": False},
}


def test_a_pattern_is_its_preamble_load_capture_and_unload_in_order(
    tmp_path: Path,
) -> None:
    chip = chip_of(_manifest(tmp_path))
    program = cycles(chip, [{**PATTERN, "preamble_cycles": 1}])
    assert [c.phase for c in program] == [
        "preamble",
        "load",
        "load",
        "capture",
        "unload",
        "unload",
    ]
    assert all(c.pulse and c.pattern == 0 for c in program)
    assert [c.inputs["scan_en"] for c in program] == [0, 1, 1, 0, 1, 1]
    assert [(c.inputs["scan_in_0"], c.inputs["scan_in_1"]) for c in program[1:3]] == [
        (1, 0),
        (0, 1),
    ]
    assert "clk" not in program[0].inputs
    capture = program[3]
    assert capture.expect == {"y[0]": 1, "y[1]": 0}
    # The masked bit -- a flop that captured an unknown value -- isn't compared.
    assert [dict(c.expect) for c in program[4:]] == [
        {"scan_out_0": 1, "scan_out_1": 0},
        {"scan_out_0": None, "scan_out_1": 0},
    ]


def test_shift_values_hold_everywhere_but_the_capture(tmp_path: Path) -> None:
    """Testing the reset, the capture sets it active; it stays inactive while the
    chains shift, and the launch on capture is a capture too."""
    chip = chip_of(_manifest(tmp_path))
    program = cycles(chip, [{**PATTERN, "launch": "loc", "preamble_cycles": 1}])
    assert {c.phase: c.inputs["rst"] for c in program} == {
        "preamble": 0,
        "load": 0,
        "launch": 1,
        "capture": 1,
        "unload": 0,
    }
    assert all(c.inputs["d"] == 1 for c in program)


def test_launch_on_shift_is_one_more_shift_with_its_scan_in_bits(
    tmp_path: Path,
) -> None:
    chip = chip_of(_manifest(tmp_path))
    los = {**PATTERN, "launch": "los", "launch_scan_in": {"0": True, "1": False}}
    (launch,) = [c for c in cycles(chip, [los]) if c.phase == "launch"]
    assert (launch.inputs["scan_en"], launch.inputs["scan_in_0"]) == (1, 1)
    assert (launch.inputs["scan_in_1"], launch.inputs["rst"]) == (0, 0)
    with pytest.raises(ScanError, match="unknown launch"):
        cycles(chip, [{**PATTERN, "launch": "lob"}])


def test_a_compressed_pattern_drives_its_channel_words_in_the_load(
    tmp_path: Path,
) -> None:
    """Channel k's bit t on tdi[k] in the load's t-th shift, 0 in every other
    cycle; the chain one flop long shows the decompressor's bits after its own,
    so they aren't compared."""
    manifest = _manifest(tmp_path)
    ports = {name: port for name, port in CORE_PORTS.items() if "scan_in" not in name}
    ports["tdi"] = {"direction": "input", "bits": list(range(20, 28))}
    manifest["compression"] = {
        **_composed(tmp_path, "core_compressed", ports),
        "architecture": "continuous",
        "num_channels": 8,
        "channel_port": "tdi",
        "warmup": 2,
    }
    chip = chip_of(manifest)
    assert (chip.top, chip.instance_prefix, chip.scan_ins) == (
        "core_compressed",
        "core_inst__",
        (),
    )
    assert chip.warmup == 2
    # A load is the warm-up's two shifts and the chain's two: four words, which
    # differ between shifts, as a continuous decompressor's do.
    words = [
        [1, 0, 1, 0, 0, 0, 0, 1],
        [0, 1, 1, 0, 1, 0, 0, 0],
        [1, 1, 0, 0, 0, 1, 0, 0],
        [0, 0, 0, 1, 1, 0, 1, 0],
    ]
    channel_seqs = {str(k): [bool(words[t][k]) for t in range(4)] for k in range(8)}
    program = cycles(chip, [{**PATTERN, "channel_seqs": channel_seqs}])
    loads = [c for c in program if c.phase == "load"]
    assert len(loads) == 4
    for t, cycle in enumerate(loads):
        assert [cycle.inputs[f"tdi[{k}]"] for k in range(8)] == words[t]
    for cycle in program:
        if cycle.phase != "load":
            assert [cycle.inputs[f"tdi[{k}]"] for k in range(8)] == [0] * 8
    # The unload is the longest chain's two shifts, not the load's four.
    assert [dict(c.expect) for c in program if c.phase == "unload"] == [
        {"scan_out_0": 1, "scan_out_1": 0},
        {"scan_out_0": None, "scan_out_1": None},
    ]
    # Loads pair with the unload before only where it has shifts: overlapped, the
    # warm-up's two compare nothing.
    second = {**PATTERN, "channel_seqs": channel_seqs}
    overlapped = cycles(chip, [second, second], overlap=True)
    loads = [c for c in overlapped if c.phase == "load"]
    assert len(loads) == 8
    paired = [c.unloading for c in loads[4:]]
    assert paired == [0, 0, None, None]
    with pytest.raises(ScanError, match="has no channel_seqs"):
        cycles(chip, [PATTERN])
    with pytest.raises(ScanError, match="channel 3"):
        short = {k: v for k, v in channel_seqs.items() if k != "3"}
        cycles(chip, [{**PATTERN, "channel_seqs": short}])


def test_the_first_bit_shifted_into_a_shorter_chain_is_compared(tmp_path: Path) -> None:
    """Chains of two flops and one, the pattern shifting three. The decompressor clears
    its ring on the unload's first shift, so what a chain shows right past its own
    flops is a 0; what follows depends on the next load's words. Without the
    decompressor's clock in the manifest, nobody knows the ring is cleared."""
    ports = {**CORE_PORTS, "tdi": {"direction": "input", "bits": [12]}}
    ports = {k: v for k, v in ports.items() if not k.startswith("scan_in")}
    manifest = _manifest(tmp_path)
    manifest["max_chain_length"] = 3
    manifest["compression"] = {
        **_composed(tmp_path, "chip", ports),
        "architecture": "continuous",
        "num_channels": 1,
        "warmup": 1,
        "clock_port": "clk",
    }
    chip = chip_of(manifest)
    pattern = {
        **PATTERN,
        "expected_unload": {"0": [True, True, False], "1": [True, False, False]},
        "unload_mask": None,
        "channel_seqs": {"0": [False] * 4},
    }

    def unloads(chip: Any) -> list[dict[str, Any]]:
        return [
            {p: v for p, v in c.expect.items() if p.startswith("scan_out")}
            for c in cycles(chip, [pattern])
            if c.phase == "unload"
        ]

    own: list[dict[str, int | None]] = [
        {"scan_out_0": 1, "scan_out_1": 1},
        {"scan_out_0": 1, "scan_out_1": 0},
    ]
    assert unloads(chip) == [*own, {"scan_out_0": 0, "scan_out_1": None}]
    own[1]["scan_out_1"] = None
    other = replace(chip, reseed_clock="")
    assert unloads(other) == [*own, {"scan_out_0": None, "scan_out_1": None}]


def test_a_compacted_unload_is_compared_on_the_channels(tmp_path: Path) -> None:
    """Each channel bit is the XOR of the bits it reads, compared only when every
    one is known."""
    manifest = _manifest(tmp_path)
    ports = {name: port for name, port in CORE_PORTS.items() if "scan_out" not in name}
    ports["tdo"] = {"direction": "output", "bits": [30, 31]}
    manifest["compaction"] = {
        **_composed(tmp_path, "core_compacted", ports),
        "channel_port": "tdo",
        "scan_out_ports": ["scan_out_1", "scan_out_0"],
        "fanout": [[0, 1], [1]],
    }
    chip = chip_of(manifest)
    assert chip.scan_outs == () and chip.fanout == ((1, 0), (0,))
    unloads = [dict(c.expect) for c in cycles(chip, [PATTERN]) if c.phase == "unload"]
    assert unloads == [{"tdo[0]": 1, "tdo[1]": 1}, {"tdo[0]": None, "tdo[1]": None}]


def test_overlapped_each_load_unloads_the_pattern_before(tmp_path: Path) -> None:
    """The preamble once, first; each load comparing the unload before, with its
    own pattern's inputs; a last unload ending the patterns."""
    chip = chip_of(_manifest(tmp_path))
    second = {**PATTERN, "load_seqs": {"0": [False, True], "1": [True, False]}}
    second["capture_pi_values"] = {**PATTERN["capture_pi_values"], "d": False}
    patterns = [{**PATTERN, "preamble_cycles": 1}, {**second, "preamble_cycles": 1}]
    alone = cycles(chip, patterns)
    program = cycles(chip, patterns, overlap=True)
    assert [(c.pattern, c.phase, c.unloading) for c in program] == [
        (0, "preamble", None),
        (0, "load", None),
        (0, "load", None),
        (0, "capture", None),
        (1, "load", 0),
        (1, "load", 0),
        (1, "capture", None),
        (1, "unload", 1),
        (1, "unload", 1),
    ]
    first_unload = [c.expect for c in alone if c.phase == "unload" and c.pattern == 0]
    assert [c.expect for c in program[4:6]] == first_unload
    second_loads = [c.inputs for c in alone if c.phase == "load" and c.pattern == 1]
    assert [c.inputs for c in program[4:6]] == second_loads
    assert program[4].inputs["d"] == 0  # pattern 1's own shift values
    assert [c.expect for c in program[7:]] == [
        c.expect for c in alone if c.phase == "unload" and c.pattern == 1
    ]
    assert cycles(chip, [], overlap=True) == []


def test_overlapped_a_capture_without_the_decompressors_clock_arms_nothing(
    tmp_path: Path,
) -> None:
    """The decompressor clears its ring on a pulse of its own clock with scan enable
    low. A capture that pulses another capture set's clock alone leaves it out: that
    pattern's unload is given alone, a preamble cycle follows, and the next load
    starts from a cleared ring -- it isn't overlapped with the unload."""
    from dataclasses import replace

    manifest = _manifest(tmp_path)
    ports = {name: port for name, port in CORE_PORTS.items() if "scan_in" not in name}
    ports["tdi"] = {"direction": "input", "bits": list(range(20, 28))}
    manifest["compression"] = {
        **_composed(tmp_path, "core_compressed", ports),
        "architecture": "continuous",
        "num_channels": 8,
        "channel_port": "tdi",
        "warmup": 2,
        "clock_port": "clk",
    }
    chip = chip_of(manifest)
    assert chip.reseed_clock == "clk"
    chip = replace(chip, clocks=("clk", "clk2"))
    channel_seqs = {str(k): [False] * 4 for k in range(8)}
    base = {**PATTERN, "channel_seqs": channel_seqs, "preamble_cycles": 1}
    patterns = [
        {**base, "capture_clocks": ["clk2"]},
        {**base, "capture_clocks": ["clk"]},
        {**base, "capture_clocks": ["clk2"]},
    ]
    program = cycles(chip, patterns, overlap=True)
    assert [(c.pattern, c.phase, c.unloading) for c in program] == [
        (0, "preamble", None),
        *[(0, "load", None)] * 4,
        (0, "capture", None),
        # clk2 alone: no arm. Pattern 0 unloads alone; a preamble re-arms.
        (0, "unload", 0),
        (0, "unload", 0),
        (1, "preamble", None),
        *[(1, "load", None)] * 4,
        (1, "capture", None),
        # clk pulsed: armed. Pattern 2 loads while pattern 1 unloads.
        (2, "load", 1),
        (2, "load", 1),
        (2, "load", None),
        (2, "load", None),
        (2, "capture", None),
        (2, "unload", 2),
        (2, "unload", 2),
    ]
    assert program[-2].clocks is None and program[0].clocks is None
    # Without a decompressor the same patterns overlap as before.
    plain = replace(chip, reseed_clock="")
    overlapped = cycles(plain, patterns, overlap=True)
    assert [c.phase for c in overlapped].count("preamble") == 1


@pytest.mark.parametrize("overlap", [False, True])
def test_a_run_for_both_models_gives_a_block_per_kind_of_pattern(
    tmp_path: Path, overlap: bool
) -> None:
    """The two-clock patterns' block, then the one-clock ones', whatever order the file
    has them in: each a program of its own, a pattern keeping its number in the file."""
    chip = chip_of(_manifest(tmp_path))
    one = {**PATTERN, "models": ["stuck_at"]}
    two = {**PATTERN, "launch": "loc", "models": ["stuck_at", "transition"]}
    blocks = pattern_blocks(chip, [one, two, two, one], overlap=overlap)
    assert list(blocks) == ["two_clock", "one_clock"]
    for name, alike, numbers in (
        ("two_clock", two, (1, 2)),
        ("one_clock", one, (0, 3)),
    ):
        block = blocks[name]
        assert list(dict.fromkeys(c.pattern for c in block)) == list(numbers)
        own = cycles(chip, [alike, alike], overlap=overlap)
        assert [(c.phase, c.inputs, c.expect) for c in block] == [
            (c.phase, c.inputs, c.expect) for c in own
        ]
        assert [c.unloading for c in block] == [
            None if c.unloading is None else numbers[c.unloading] for c in own
        ]
    assert list(pattern_blocks(chip, [two, two])) == ["two_clock"]
    # A plain run's patterns, all of one kind and not tagged, are one block.
    plain = pattern_blocks(chip, [PATTERN, PATTERN], overlap=overlap)
    assert plain == {"_pattern_": cycles(chip, [PATTERN, PATTERN], overlap=overlap)}


def test_a_pattern_loading_one_chain_shifts_its_length(tmp_path: Path) -> None:
    """shift_length: an EXTEST pattern loads the wrapper chain alone, here chain 1
    (one flop). It shifts once to load and once to unload; chain 0 shifts that
    one bit too, and nothing of it is compared."""
    chip = chip_of(_manifest(tmp_path))
    pattern = {
        "load_seqs": {"1": [True]},
        "capture_pi_values": {"d": True},
        "expected_unload": {"1": [False]},
        "shift_length": 1,
    }
    program = cycles(chip, [pattern])
    assert [c.phase for c in program] == ["load", "capture", "unload"]
    assert (program[0].inputs["scan_in_1"], program[0].inputs["scan_in_0"]) == (1, 0)
    assert program[2].expect == {"scan_out_0": None, "scan_out_1": 0}
    with pytest.raises(ScanError, match="must shift as long"):
        cycles(chip, [pattern, PATTERN], overlap=True)
    assert len(cycles(chip, [pattern, pattern], overlap=True)) == 5
    with pytest.raises(ScanError, match="isn't between 1 and"):
        cycles(chip, [{**pattern, "shift_length": 3}])


def test_a_chip_compacted_before_compression_is_refused(tmp_path: Path) -> None:
    manifest = _manifest(tmp_path)
    manifest["compression"] = {"enabled": True}
    manifest["compaction"] = {"enabled": True, "with_decompressor": False}
    with pytest.raises(ScanError, match="run scan-compact again"):
        chip_of(manifest)


def _compressed_chip(tmp_path: Path, *, compacted: bool = False) -> Any:
    """The two-chain core behind a 4-channel decompressor (warm-up 1) on `clk`, and
    with `compacted` a two-channel compactor too."""
    manifest = _manifest(tmp_path)
    ports = {n: p for n, p in CORE_PORTS.items() if "scan_in" not in n}
    ports["tdi"] = {"direction": "input", "bits": list(range(20, 24))}
    manifest["compression"] = {
        **_composed(tmp_path, "core_compressed", ports),
        "architecture": "continuous",
        "num_channels": 4,
        "channel_port": "tdi",
        "warmup": 1,
        "clock_port": "clk",
    }
    if compacted:
        out = {n: p for n, p in ports.items() if "scan_out" not in n}
        out["tdo"] = {"direction": "output", "bits": [30, 31]}
        manifest["compaction"] = {
            **_composed(tmp_path, "core_both", {**out, "tdi": ports["tdi"]}),
            "with_decompressor": True,
            "channel_port": "tdo",
            "scan_out_ports": ["scan_out_0", "scan_out_1"],
            "fanout": [[0], [1]],
        }
    return chip_of(manifest)


WORDS = {str(k): [bool(t % 2 == k % 2) for t in range(3)] for k in range(4)}


def _setup_pattern(*cycles_of_setup: dict[str, Any]) -> dict[str, Any]:
    return {**PATTERN, "channel_seqs": WORDS, "setup": list(cycles_of_setup)}


@pytest.mark.parametrize("compacted", [False, True])
def test_a_setup_program_on_a_compressed_chip_drives_the_channels_low(
    tmp_path: Path, compacted: bool
) -> None:
    """The program's cycles are the chip's own cycles, first: its inputs as it
    names them, the scan enable and every channel at 0, its pulse the clocks it
    names; the decompressor takes no word until the load."""
    chip = _compressed_chip(tmp_path, compacted=compacted)
    program = {"inputs": {"d": 1, "rst": 1}, "pulse": ["clk"]}
    pattern = _setup_pattern(program)
    for overlap in (False, True):
        got = cycles(chip, [pattern, pattern], overlap=overlap)
        setups = [c for c in got if c.phase == "setup"]
        assert len(setups) == (1 if overlap else 2), overlap
        assert got[0].phase == "setup"
        first = setups[0]
        assert (first.inputs["d"], first.inputs["rst"], first.inputs["scan_en"]) == (
            1,
            1,
            0,
        )
        assert [first.inputs[f"tdi[{k}]"] for k in range(4)] == [0] * 4
        assert first.pulse and first.clocks is None
        assert not first.expect


def test_a_setup_that_shifts_the_chains_is_refused_with_a_decompressor(
    tmp_path: Path,
) -> None:
    """With the scan enable at 1 a pulse shifts the chains, which the decompressor
    would drive with its ring and the grade of the core with 0s."""
    from faultflow.scan.tester_program import check_chip_setup

    shifting = {"inputs": {"scan_en": 1}, "pulse": ["clk"]}
    plain = chip_of(_manifest(tmp_path))
    check_chip_setup(plain, setup_from_list([shifting]), "test setup")
    chip = _compressed_chip(tmp_path)
    with pytest.raises(ScanError, match=r"scan_en at 1.*decompressor"):
        check_chip_setup(chip, setup_from_list([shifting]), "test setup")
    with pytest.raises(ScanError, match="decompressor"):
        cycles(chip, [_setup_pattern(shifting)])
    # Held up with no pulse, nothing shifts; at 0 it pulses freely.
    check_chip_setup(
        chip,
        setup_from_list([{"inputs": {"scan_en": 1}}, {"pulse": ["clk"]}]),
        "test setup",
    )


def test_a_setup_naming_a_pin_the_compressed_chip_lacks_is_refused(
    tmp_path: Path,
) -> None:
    """The core's scan-in ports are the decompressor's outputs on this chip."""
    chip = _compressed_chip(tmp_path)
    with pytest.raises(ScanError, match="scan_in_0.*not an input of the chip"):
        cycles(chip, [_setup_pattern({"inputs": {"scan_in_0": 1}})])
