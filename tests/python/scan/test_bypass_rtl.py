"""The compression bypass (faultflow.scan.compression, faultflow.scan.compaction): a
new input of the chip, ``comp_bypass``, that while 1 makes every chain load from a plain
input port of its own, and every chain's end is also a plain output port -- the chip
shifts the core's own plain patterns through its own pins, the decompressor and the
compactor out of the way. A chain that is also an EXTEST head shares its plain port,
and loads plain while either pin is 1. The generated RTL, its manifest entries and the
structural checks of the synthesized cells over every value of both pins."""

from __future__ import annotations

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

SELECT = "wbr_extest"
BYPASS = "comp_bypass"
CHAINS = [3, 2, 3, 1]  # chains 1 and 3 are a wrapper's
HEADS = {"scan_in_1": "scan_in_1_ext", "scan_in_3": "scan_in_3_ext"}
# Every chain has a plain head; the wrapper chains' is their EXTEST port.
BYPASS_HEADS = {
    "scan_in_0": "scan_in_0_byp",
    "scan_in_1": "scan_in_1_ext",
    "scan_in_2": "scan_in_2_byp",
    "scan_in_3": "scan_in_3_ext",
}
TAILS = {"scan_out_1": "scan_out_1_ext", "scan_out_3": "scan_out_3_ext"}
BYPASS_TAILS = {
    "scan_out_0": "scan_out_0_byp",
    "scan_out_1": "scan_out_1_ext",
    "scan_out_2": "scan_out_2_byp",
    "scan_out_3": "scan_out_3_ext",
}


def _core(select: str = SELECT) -> dict[str, Any]:
    return scanned_core(CHAINS, select=select)


def _decompressor(
    *,
    heads: dict[str, str] | None = None,
    select: str = SELECT,
    bypass_heads: dict[str, str] | None = None,
    bypass: str = BYPASS,
) -> ContinuousDecompressor:
    return build_continuous_decompressor(
        [f"scan_in_{k}" for k in range(len(CHAINS))],
        3,
        clock_port="CLK",
        scan_enable_port="scan_en",
        extest_select=select if (HEADS if heads is None else heads) else "",
        extest_heads=HEADS if heads is None else heads,
        bypass_select=bypass,
        bypass_heads=BYPASS_HEADS if bypass_heads is None else bypass_heads,
    )


def test_every_chain_head_muxes_its_plain_port_on_the_bypass_pin() -> None:
    rtl = decompressor_wrapper_verilog(_core(), TOP, _decompressor(), COMPOSED_TOP)
    # The chains that are only the bypass's.
    for chain in ("scan_in_0", "scan_in_2"):
        assert f"assign {chain} = {BYPASS} ? {chain}_byp : (" in rtl
    # The wrapper chains load plain while either pin is 1, from one port.
    for chain in ("scan_in_1", "scan_in_3"):
        assert f"assign {chain} = ({SELECT} | {BYPASS}) ? {chain}_ext : (" in rtl
        assert f"{chain}_byp" not in rtl
    # The pin and each plain port are new inputs of the chip, once.
    header = rtl.splitlines()[0]
    for name in (BYPASS, *BYPASS_HEADS.values()):
        assert f"input {name};" in rtl and header.count(name) == 1, name
    assert f"input {SELECT};" in rtl


def test_a_chip_with_only_a_bypass_has_no_extest_select_in_its_muxes() -> None:
    core = scanned_core(CHAINS)
    decompressor = build_continuous_decompressor(
        [f"scan_in_{k}" for k in range(len(CHAINS))],
        3,
        clock_port="CLK",
        scan_enable_port="scan_en",
        bypass_select=BYPASS,
        bypass_heads={f"scan_in_{k}": f"scan_in_{k}_byp" for k in range(len(CHAINS))},
    )
    rtl = decompressor_wrapper_verilog(core, TOP, decompressor, COMPOSED_TOP)
    assert rtl.count(f"{BYPASS} ?") == len(CHAINS) and "|" not in rtl.replace("||", "")
    assert SELECT not in rtl


def test_without_a_bypass_the_decompressor_is_what_it_was() -> None:
    plain = _decompressor(bypass="", bypass_heads={})
    assert "bypass" not in plain.manifest_entry()
    rtl = decompressor_wrapper_verilog(_core(), TOP, plain, COMPOSED_TOP)
    assert BYPASS not in rtl and "_byp" not in rtl
    assert plain.extra_ports == list(HEADS.values())


def test_the_manifest_entry_records_the_bypass_and_rebuilds_the_decompressor() -> None:
    decompressor = _decompressor()
    entry = decompressor.manifest_entry()
    assert entry["bypass"] == {"select": BYPASS, "heads": BYPASS_HEADS}
    assert entry["extest"] == {"select": SELECT, "heads": HEADS}
    assert ContinuousDecompressor.from_manifest(entry) == decompressor
    json.dumps(entry)
    # Every plain port once, in chain order, then the pin.
    assert decompressor.plain_ports == [
        "scan_in_0_byp",
        "scan_in_1_ext",
        "scan_in_2_byp",
        "scan_in_3_ext",
    ]
    assert decompressor.extra_ports == [*decompressor.plain_ports, BYPASS]


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"bypass_heads": {}}, "bypass heads"),
        ({"bypass": ""}, "bypass pin"),
        ({"bypass_heads": {"scan_in_9": "x"}}, "scan_in_9"),
        ({"bypass_heads": {"scan_in_0": "scan_in_1_ext"}}, "used twice"),
        (
            {"bypass_heads": {**BYPASS_HEADS, "scan_in_1": "other"}},
            "EXTEST head scan_in_1_ext",
        ),
        ({"bypass": "scan_in_0_byp"}, "scan_in_0_byp"),
    ],
)
def test_a_bypass_the_chip_cant_have_is_refused(
    kwargs: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        decompressor_wrapper_verilog(
            _core(), TOP, _decompressor(**kwargs), COMPOSED_TOP
        )


def test_the_bypass_pin_cant_be_a_port_of_the_core() -> None:
    with pytest.raises(ValueError, match="D"):
        decompressor_wrapper_verilog(
            _core(), TOP, _decompressor(bypass="D"), COMPOSED_TOP
        )


def test_the_compactor_wrapper_taps_every_bypass_tail_once() -> None:
    fanout = [[0, 1], [2, 3]]
    ports = [f"scan_out_{k}" for k in range(len(CHAINS))]
    rtl = compactor_wrapper_verilog(
        _core(),
        TOP,
        ports,
        fanout,
        f"{TOP}_compacted",
        extest_tails=TAILS,
        bypass_tails=BYPASS_TAILS,
    )
    for chain, plain in BYPASS_TAILS.items():
        assert rtl.count(f"output {plain};") == 1, plain
        assert f"assign {plain} = {chain};" in rtl
    assert rtl.splitlines()[0].count("scan_out_1_ext") == 1


def test_a_bypass_tail_the_chip_cant_have_is_refused() -> None:
    ports = [f"scan_out_{k}" for k in range(len(CHAINS))]
    for tails, message in (
        ({"scan_out_9": "scan_out_9_byp"}, "scan_out_9"),
        ({"scan_out_0": "D"}, "D"),
        ({"scan_out_1": "other"}, "scan_out_1_ext"),
    ):
        with pytest.raises(ValueError, match=message):
            compactor_wrapper_verilog(
                _core(),
                TOP,
                ports,
                [[0, 1, 2, 3]],
                "m",
                extest_tails=TAILS,
                bypass_tails=tails,
            )


def test_a_compaction_map_remembers_its_bypass_tails() -> None:
    assert CompactionMap(2, [[0], [1]]).bypass_tails == {}
    assert (
        CompactionMap(2, [[0], [1]], TAILS, BYPASS_TAILS).bypass_tails == BYPASS_TAILS
    )


# --- the synthesized cells -------------------------------------------------------


@pytest.mark.integration
@pytest.mark.parametrize("channels", [1, 3])
def test_the_check_passes_every_value_of_both_pins(
    tmp_path: Path, require_cpp_core: None, channels: int
) -> None:
    if shutil.which("yosys") is None:
        pytest.skip("yosys is not available")
    composed, decompressor = compose(
        tmp_path,
        CHAINS,
        channels,
        select=SELECT,
        heads=HEADS,
        bypass_select=BYPASS,
        bypass_heads=BYPASS_HEADS,
    )
    module = top_module(composed)
    assert {BYPASS, *BYPASS_HEADS.values()} <= set(module["ports"])
    result = check_continuous_decompressor(
        module, cell_map(), decompressor, decompressor.warmup + max(CHAINS) + 1
    )
    assert result.passed, result.errors


@pytest.mark.integration
def test_the_check_passes_a_bypass_without_extest_heads(
    tmp_path: Path, require_cpp_core: None
) -> None:
    if shutil.which("yosys") is None:
        pytest.skip("yosys is not available")
    heads = {f"scan_in_{k}": f"scan_in_{k}_byp" for k in range(len(CHAINS))}
    composed, decompressor = compose(
        tmp_path, CHAINS, 2, bypass_select=BYPASS, bypass_heads=heads
    )
    result = check_continuous_decompressor(
        top_module(composed),
        cell_map(),
        decompressor,
        decompressor.warmup + max(CHAINS) + 1,
    )
    assert result.passed, result.errors


@pytest.mark.integration
@pytest.mark.parametrize(
    "mutation,message",
    [
        # A chain only the bypass owns: its plain port swapped for another chain's.
        (
            lambda rtl: rtl.replace(
                f"assign scan_in_0 = {BYPASS} ? scan_in_0_byp :",
                f"assign scan_in_0 = {BYPASS} ? scan_in_2_byp :",
            ),
            "scan_in_0",
        ),
        # The bypass select inverted on a chain.
        (
            lambda rtl: rtl.replace(
                f"assign scan_in_2 = {BYPASS} ?", f"assign scan_in_2 = ~{BYPASS} ?"
            ),
            "scan_in_2",
        ),
        # The wrapper chain forgets the bypass: only EXTEST switches it.
        (
            lambda rtl: rtl.replace(
                f"assign scan_in_1 = ({SELECT} | {BYPASS}) ?",
                f"assign scan_in_1 = {SELECT} ?",
            ),
            "scan_in_1",
        ),
        # The wrapper chain forgets EXTEST: only the bypass switches it.
        (
            lambda rtl: rtl.replace(
                f"assign scan_in_3 = ({SELECT} | {BYPASS}) ?",
                f"assign scan_in_3 = {BYPASS} ?",
            ),
            "scan_in_3",
        ),
    ],
)
def test_the_check_catches_a_wrong_bypass_head(
    tmp_path: Path, require_cpp_core: None, mutation: Any, message: str
) -> None:
    if shutil.which("yosys") is None:
        pytest.skip("yosys is not available")
    composed, decompressor = compose(
        tmp_path,
        CHAINS,
        3,
        select=SELECT,
        heads=HEADS,
        bypass_select=BYPASS,
        bypass_heads=BYPASS_HEADS,
        mutate=mutation,
    )
    result = check_continuous_decompressor(
        top_module(composed),
        cell_map(),
        decompressor,
        decompressor.warmup + max(CHAINS) + 1,
    )
    assert not result.passed
    assert any(message in error for error in result.errors), result.errors


def _compacted(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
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
        extest_tails=TAILS,
        bypass_tails=BYPASS_TAILS,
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
            "bypass_tails": compaction.bypass_tails,
        },
    }
    return composed, manifest


@pytest.mark.integration
def test_the_compaction_check_follows_every_bypass_tail(
    tmp_path: Path, require_cpp_core: None
) -> None:
    from continuous_chip import CELL_MAP

    if shutil.which("yosys") is None:
        pytest.skip("yosys is not available")
    composed, manifest = _compacted(tmp_path)
    assert set(top_module(composed, f"{TOP}_compacted")["ports"]) >= set(
        BYPASS_TAILS.values()
    )
    result = check_compaction_structure(manifest, Path(str(CELL_MAP)))
    assert result.passed, result.errors
    # A tail that is another chain's end is not the chain's own.
    wrong = json.loads(json.dumps(manifest))
    wrong["compaction"]["bypass_tails"] = {
        **BYPASS_TAILS,
        "scan_out_0": "scan_out_2_byp",
        "scan_out_2": "scan_out_0_byp",
    }
    broken = check_compaction_structure(wrong, Path(str(CELL_MAP)))
    assert not broken.passed
    assert any("scan_out_0_byp" in error for error in broken.errors), broken.errors
