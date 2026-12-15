"""An autoMBIST chip read from chip.json, build.json and the inserted netlist.

autoMBIST's spec flow (`autombist generate mbist.yml`, `autombist add_jtag
jtag.yml`) writes no `test_access` block: every controller's manifest.json has
`"test_access": null`. FaultFlow builds the same synthesis plan from the chip
record (chip.json), the build record (build.json), each controller's manifest
and the warptap attributes on the inserted netlist's cells.

The fixtures (tests/fixtures/autombist/chip_mbist, see its README) are two real
chips of two controllers and four memories, one with an IJTAG network and one
with plain JTAG and no IDCODE. Reading a netlist runs Yosys.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from faultflow.config import JtagConfig, load_config
from faultflow.integrations.autombist import (
    AutombistManifestError,
    AutombistTdrRegister,
    AutombistTestAccess,
    access_nonscan_settings,
    load_autombist_manifest,
    synthesize_from_manifest,
    wrapped_block_modules,
)
from faultflow.integrations.autombist_chip import (
    MISSING_ATTRIBUTES,
    load_autombist_chip,
)
from faultflow.integrations.autombist_coverage import (
    JTAG_CATEGORIES,
    instance_categories,
)

ROOT = Path(__file__).resolve().parents[3]
CHIPS = ROOT / "tests/fixtures/autombist/chip_mbist"
IJTAG_CHIP = CHIPS / "ijtag/jtag/chip.json"
JTAG_CHIP = CHIPS / "jtag/jtag/chip.json"
OLD_FIXTURE = ROOT / "tests/fixtures/autombist/input_demo_8x16_scn4m_jtag"
SKY130_LIBERTY = ROOT / "cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib"
SKY130_CELL_MAP = ROOT / "cells/sky130/sky130_fd_sc_hd.json"

pytestmark = pytest.mark.skipif(
    shutil.which("yosys") is None, reason="reading a chip's netlist needs yosys"
)

MEMORIES = {
    "u_mbist1.u_mem_ram0": "sram_1rw",
    "u_mbist1.u_mem_ram1": "sram_1rw",
    "u_mbist1.u_mem_ram2": "sram_1rw",
    "u_mbist2.u_sram": "sram_2rw_dut",
}
# Every port autoMBIST puts behind the network (build.json pins[].top): its
# role and width.
INSTRUMENTS = {
    "mbist1_test_mode": ("control", 1),
    "mbist1_bist_start": ("control", 1),
    "mbist1_bist_done": ("status", 1),
    "mbist1_bist_fail": ("status", 1),
    "mbist1_prog_en": ("control", 1),
    "mbist1_prog_data": ("control", 106),
    "mbist1_prog_background": ("control", 8),
    "mbist1_prog_pause_cycles": ("control", 8),
    "mbist1_bist_pausing": ("status", 1),
    "mbist2_test_mode": ("control", 1),
    "mbist2_bist_start": ("control", 1),
    "mbist2_bist_done": ("status", 1),
    "mbist2_bist_fail": ("status", 1),
}
BIT_CELLS = 127 + 5  # 127 control bits, 5 status bits


def _access(chip_json: Path) -> AutombistTestAccess:
    access = load_autombist_manifest(chip_json).test_access
    assert access is not None
    return access


def _by_path(access: AutombistTestAccess) -> dict[str, Any]:
    return {inst.hierarchical_path: inst for inst in access.instances}


def _netlist(chip_json: Path) -> Path:
    chip = json.loads(chip_json.read_text(encoding="utf-8"))
    return chip_json.parent / chip["files"]["verilog"]["path"]


def _copy(tmp_path: Path, case: str) -> Path:
    """A copy of a fixture chip to edit; its chip.json."""
    shutil.copytree(CHIPS / case, tmp_path / case)
    return tmp_path / case / "jtag/chip.json"


def _edit_json(path: Path, edit: Callable[[dict[str, Any]], None]) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    edit(data)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _edit_netlist(chip_json: Path, edit: Callable[[str], str], *, rehash: bool) -> None:
    """Edit the chip's netlist; with `rehash`, record its new SHA-256 in chip.json
    too, as if add_jtag had written it."""
    netlist = _netlist(chip_json)
    netlist.write_bytes(edit(netlist.read_bytes().decode("utf-8")).encode("utf-8"))
    if rehash:
        digest = hashlib.sha256(netlist.read_bytes()).hexdigest()
        _edit_json(
            chip_json,
            lambda chip: chip["files"]["verilog"].__setitem__("sha256", digest),
        )


def _strip_attributes(cell: str) -> Callable[[str], str]:
    """Drop the warptap attributes from one cell's instantiation."""

    def edit(text: str) -> str:
        lines = text.split("\n")
        at = next(
            i
            for i, line in enumerate(lines)
            if re.fullmatch(rf"\s+\w+ {re.escape(cell)} \(", line)
        )
        start = at
        while lines[start - 1].lstrip().startswith("(* warptap_"):
            start -= 1
        assert start < at, f"{cell} has no warptap attributes to strip"
        return "\n".join(lines[:start] + lines[at:])

    return edit


def _strip_all_attributes(text: str) -> str:
    stripped = re.sub(r"^\s*\(\* warptap_[^\n]*\*\)\n", "", text, flags=re.M)
    assert stripped != text
    return stripped


# 1. Two controllers, access ijtag.


def test_an_ijtag_chip_plans_two_branch_sibs_and_one_sib_per_wrapped_port() -> None:
    access = _access(IJTAG_CHIP)
    instances = _by_path(access)

    assert access.access == "ijtag"
    assert access.top_module == "chip_mbist"
    assert access.output_verilog == _netlist(IJTAG_CHIP).resolve()
    assert access.registers == ()
    # A branch SIB names no port; a port's SIB names the port it wraps.
    assert len(access.branch_sibs) == 2
    assert {instances[p].sib_name for p in access.branch_sibs} == {
        "sib_mbist1",
        "sib_mbist2",
    }
    sibs = [i for i in access.instances if i.category == "ijtag_sib"]
    assert len(sibs) == 2 + len(INSTRUMENTS)
    assert sorted(
        str(i.instrument) for i in sibs if i.hierarchical_path not in access.branch_sibs
    ) == sorted(INSTRUMENTS)
    for ins in access.instruments:
        assert ins.sib is not None and ins.register is None
        assert instances[ins.sib].module_type == "sib_cell"
        assert instances[ins.sib].instrument == ins.name


def test_an_ijtag_chip_puts_every_bit_cell_under_the_right_instrument() -> None:
    access = _access(IJTAG_CHIP)
    instances = _by_path(access)

    assert {ins.name: (ins.role, ins.width) for ins in access.instruments} == (
        INSTRUMENTS
    )
    bits: list[str] = []
    for ins in access.instruments:
        assert ins.sib is not None
        assert len(ins.tdr_bits) == ins.width
        for number, path in enumerate(ins.tdr_bits):
            cell = instances[path]
            assert (cell.instrument, cell.bit) == (ins.name, number)
            assert cell.sib_name == instances[ins.sib].sib_name
            assert cell.category == "ijtag_tdr"
            write = cell.module_type.startswith("instrument_write")
            assert write == (ins.role == "control")
        # A status bit crosses into TCK through a synchronizer.
        assert ins.capture_sync == (ins.role == "status")
        bits += ins.tdr_bits
    assert len(bits) == len(set(bits)) == BIT_CELLS


def test_an_ijtag_chip_blackboxes_its_four_memories_under_their_controllers() -> None:
    manifest = load_autombist_manifest(IJTAG_CHIP)
    access = manifest.test_access
    assert access is not None

    memories = {
        i.hierarchical_path: i for i in access.instances if i.category == "memory"
    }
    assert {p: i.module_type for p, i in memories.items()} == MEMORIES
    assert all(i.hierarchy_hint == "blackbox" for i in memories.values())
    # Each memory's stub is its manifest's, beside that manifest.
    stub1 = CHIPS / "ijtag/controllers/mbist1/chip_mbist_mbist1/sram_1rw_bbox.v"
    stub2 = CHIPS / "ijtag/controllers/mbist2/sram_2rw_dut/sram_2rw_dut_bbox.v"
    assert memories["u_mbist1.u_mem_ram0"].sources == (stub1.resolve(),)
    assert memories["u_mbist2.u_sram"].sources == (stub2.resolve(),)

    assert manifest.path == IJTAG_CHIP.resolve()
    assert manifest.top_module == "chip_mbist"


def test_an_ijtag_chip_takes_its_controllers_and_warptap_cells_from_the_netlist() -> (
    None
):
    access = _access(IJTAG_CHIP)
    instances = _by_path(access)

    controllers = {
        i.hierarchical_path: i.module_type
        for i in access.instances
        if i.category == "mbist_controller"
    }
    assert set(controllers) == {"u_mbist1.u_algo_top", "u_mbist2.u_algo_top"}
    # Spelled as the netlist spells the parameter-specialized module.
    assert re.fullmatch(
        r"\\\$paramod\$[0-9a-f]+\\march_prog_top", controllers["u_mbist1.u_algo_top"]
    )
    assert controllers["u_mbist2.u_algo_top"].endswith("\\march_2rw_top")
    assert all(
        i.hierarchy_hint == "separate"
        for i in access.instances
        if i.category != "memory"
    )
    assert Counter(i.category for i in access.instances) == {
        "jtag_tap": 1,
        "ijtag_sib": 2 + len(INSTRUMENTS),
        "ijtag_tdr": BIT_CELLS + 1,  # and the chip reset's synchronizer
        "mbist_controller": 2,
        "memory": 4,
    }
    tap = [i for i in access.instances if i.category == "jtag_tap"]
    assert [i.module_type for i in tap] == ["tap_core"]
    reset_sync = [i for i in access.instances if i.module_type == "tck_reset_sync"]
    assert [i.category for i in reset_sync] == ["ijtag_tdr"]
    assert set(wrapped_block_modules(access)) == {
        "tap_core",
        "sib_cell",
        "instrument_write_clr",
        "bc1_shift_only_sync",
        "tck_reset_sync",
        controllers["u_mbist1.u_algo_top"],
        controllers["u_mbist2.u_algo_top"],
    }
    assert instances[tap[0].hierarchical_path].hierarchy_hint == "separate"


def test_an_ijtag_chip_records_its_tap() -> None:
    access = _access(IJTAG_CHIP)

    assert access.idcode_value == 0x1A5A5003
    assert access.instruction_length == 4
    assert (access.network_instruction, access.network_opcode) == (
        "IJTAG_ACCESS",
        0b1100,
    )
    # The control bits also clear on the chip reset the synchronizer reads.
    assert (access.chip_reset, access.chip_reset_active_low) == ("rst_n", True)
    assert access.boundary_ports == ("tck", "tms", "tdi", "trst_n", "tdo")
    assert (
        access.icl_path == (CHIPS / "ijtag/jtag/chip_mbist_test_access.icl").resolve()
    )
    assert (
        access.bsdl_path == (CHIPS / "ijtag/jtag/chip_mbist_test_access.bsd").resolve()
    )
    assert access.boundary is None and access.bist_program is None


def test_a_chip_is_loaded_directly_or_through_the_manifest_loader() -> None:
    assert load_autombist_chip(IJTAG_CHIP) == load_autombist_manifest(IJTAG_CHIP)


def test_the_coverage_categories_and_the_non_scan_instruments_come_from_the_plan() -> (
    None
):
    manifest = load_autombist_manifest(IJTAG_CHIP)
    access = manifest.test_access
    assert access is not None

    categories = instance_categories(manifest)
    assert categories == {i.hierarchical_path: i.category for i in access.instances}
    globs, holds = access_nonscan_settings(manifest)
    jtag = [i for i in access.instances if i.category in JTAG_CATEGORIES]
    assert len(globs) == len(jtag) and all(g.endswith("__*") for g in globs)
    assert holds == (("trst_n", 0), ("tck", 0))


# 2. The same with access jtag and idcode off.


def test_a_plain_jtag_chip_has_two_registers_and_no_sibs() -> None:
    access = _access(JTAG_CHIP)
    instances = _by_path(access)

    assert access.access == "jtag"
    assert access.branch_sibs == ()
    assert not [i for i in access.instances if i.module_type == "sib_cell"]
    assert access.registers == (
        AutombistTdrRegister("mbist1", "MBIST1", 0b0011),
        AutombistTdrRegister("mbist2", "MBIST2", 0b0100),
    )
    assert access.idcode_value is None
    assert access.instruction_length == 4
    tap = [i for i in access.instances if i.category == "jtag_tap"]
    assert [i.module_type for i in tap] == ["tap_core_tdr"]

    assert {ins.name: (ins.role, ins.width) for ins in access.instruments} == (
        INSTRUMENTS
    )
    for ins in access.instruments:
        assert ins.sib is None
        assert ins.register == ins.name.split("_", 1)[0]
        assert len(ins.tdr_bits) == ins.width
        for number, path in enumerate(ins.tdr_bits):
            cell = instances[path]
            assert (cell.instrument, cell.bit, cell.register) == (
                ins.name,
                number,
                ins.register,
            )
            assert cell.sib_name is None and cell.category == "ijtag_tdr"

    memories = {
        i.hierarchical_path: i.module_type
        for i in access.instances
        if i.category == "memory"
    }
    assert memories == MEMORIES


# 3. A bit cell without its attributes; 4. a changed byte.


@pytest.mark.parametrize(
    ("case", "cell"),
    [
        ("ijtag", "warptap_sib_mbist1_prog_data_inst_5"),
        ("jtag", "warptap_tdr_mbist1_mbist1_prog_data_inst_5"),
    ],
)
def test_a_bit_cell_without_its_warptap_attributes_is_refused(
    tmp_path: Path, case: str, cell: str
) -> None:
    chip_json = _copy(tmp_path, case)
    _edit_netlist(chip_json, _strip_attributes(cell), rehash=True)

    with pytest.raises(AutombistManifestError) as exc:
        load_autombist_manifest(chip_json)
    assert MISSING_ATTRIBUTES in str(exc.value)
    assert cell in str(exc.value)


@pytest.mark.parametrize(
    ("case", "cell"),
    [
        ("ijtag", "warptap_sib_mbist1_prog_data_inst_5"),
        ("jtag", "warptap_tdr_mbist1_mbist1_prog_data_inst_5"),
    ],
)
def test_the_sha256_check_refuses_a_stripped_netlist_first(
    tmp_path: Path, case: str, cell: str
) -> None:
    chip_json = _copy(tmp_path, case)
    _edit_netlist(chip_json, _strip_attributes(cell), rehash=False)

    with pytest.raises(AutombistManifestError) as exc:
        load_autombist_manifest(chip_json)
    assert "SHA-256" in str(exc.value) and "after add_jtag" in str(exc.value)
    assert MISSING_ATTRIBUTES not in str(exc.value)


def test_a_netlist_a_tool_stripped_of_every_warptap_attribute_is_refused(
    tmp_path: Path,
) -> None:
    chip_json = _copy(tmp_path, "ijtag")
    _edit_netlist(chip_json, _strip_all_attributes, rehash=True)

    with pytest.raises(AutombistManifestError, match=re.escape(MISSING_ATTRIBUTES)):
        load_autombist_manifest(chip_json)


@pytest.mark.parametrize("case", ["ijtag", "jtag"])
def test_one_changed_byte_in_the_netlist_is_refused(tmp_path: Path, case: str) -> None:
    chip_json = _copy(tmp_path, case)
    netlist = _netlist(chip_json)
    data = bytearray(netlist.read_bytes())
    at = data.index(b"Generated by Yosys")
    data[at] = ord("g")
    netlist.write_bytes(bytes(data))

    with pytest.raises(AutombistManifestError) as exc:
        load_autombist_manifest(chip_json)
    assert "SHA-256" in str(exc.value) and "after add_jtag" in str(exc.value)


# Further refusals: the chip record and the netlist must agree.


def test_an_instrument_with_a_gap_in_its_bits_is_refused(tmp_path: Path) -> None:
    chip_json = _copy(tmp_path, "ijtag")

    def renumber(text: str) -> str:
        old = (
            "  (* warptap_instrument_bit = 32'd5 *)\n"
            '  (* warptap_sib_name = "sib_mbist1_prog_data" *)\n'
        )
        assert text.count(old) == 1
        return text.replace(old, old.replace("32'd5", "32'd200"))

    _edit_netlist(chip_json, renumber, rehash=True)

    with pytest.raises(AutombistManifestError, match="mbist1_prog_data.*contiguous"):
        load_autombist_manifest(chip_json)


def test_a_chip_whose_access_contradicts_its_tap_is_refused(tmp_path: Path) -> None:
    chip_json = _copy(tmp_path, "ijtag")

    def plain(chip: dict[str, Any]) -> None:
        chip["jtag"]["access"] = "jtag"
        chip["tap"]["access"] = "jtag"

    _edit_json(chip_json, plain)

    with pytest.raises(AutombistManifestError, match="tap_core"):
        load_autombist_manifest(chip_json)


def test_a_chip_without_an_access_field_is_ijtag(tmp_path: Path) -> None:
    chip_json = _copy(tmp_path, "ijtag")

    def older(chip: dict[str, Any]) -> None:
        del chip["jtag"]["access"]
        del chip["tap"]["access"]

    _edit_json(chip_json, older)

    assert _access(chip_json).access == "ijtag"


def test_an_instrument_no_build_pin_names_is_refused(tmp_path: Path) -> None:
    chip_json = _copy(tmp_path, "ijtag")

    def drop_pin(build: dict[str, Any]) -> None:
        ctrl = build["controllers"][1]
        ctrl["pins"] = [p for p in ctrl["pins"] if p["top"] != "mbist2_bist_fail"]

    _edit_json(chip_json.parent.parent / "build.json", drop_pin)

    with pytest.raises(AutombistManifestError, match="mbist2_bist_fail"):
        load_autombist_manifest(chip_json)


def test_a_controller_wrapper_the_netlist_does_not_instantiate_is_refused(
    tmp_path: Path,
) -> None:
    chip_json = _copy(tmp_path, "ijtag")
    _edit_json(
        chip_json.parent.parent / "build.json",
        lambda build: build["controllers"][1].__setitem__("wrapper", "nowhere"),
    )

    with pytest.raises(AutombistManifestError, match="nowhere"):
        load_autombist_manifest(chip_json)


def test_a_manifest_instance_missing_from_the_netlist_is_refused(
    tmp_path: Path,
) -> None:
    chip_json = _copy(tmp_path, "ijtag")
    manifest = (
        chip_json.parent.parent / "controllers/mbist1/chip_mbist_mbist1/manifest.json"
    )

    def rename(data: dict[str, Any]) -> None:
        data["instances"][2]["hierarchical_path"] = "u_mem_elsewhere"

    _edit_json(manifest, rename)

    with pytest.raises(AutombistManifestError, match="u_mem_elsewhere"):
        load_autombist_manifest(chip_json)


@pytest.mark.parametrize(
    ("field", "value"), [("format", "autombist-something"), ("schema_version", 2)]
)
def test_an_unknown_chip_record_is_refused(
    tmp_path: Path, field: str, value: Any
) -> None:
    chip_json = _copy(tmp_path, "ijtag")
    _edit_json(chip_json, lambda chip: chip.__setitem__(field, value))

    with pytest.raises(AutombistManifestError):
        load_autombist_chip(chip_json)


# 5. The old path.


def test_an_old_manifest_with_a_test_access_block_still_loads() -> None:
    manifest = load_autombist_manifest(OLD_FIXTURE / "manifest.json")
    access = manifest.test_access

    assert access is not None
    assert access.top_module == "input_demo_8x16_scn4m_mbist"
    assert access.access == "ijtag"
    assert access.branch_sibs == () and access.registers == ()
    assert access.instruction_length is None
    assert [i.name for i in access.instruments] == [
        "test_mode",
        "bist_start",
        "bist_done",
        "bist_fail",
    ]
    assert all(i.sib is not None and i.register is None for i in access.instruments)
    assert manifest.path == (OLD_FIXTURE / "manifest.json").resolve()


def test_a_controller_manifest_of_a_chip_loads_with_no_test_access() -> None:
    manifest = load_autombist_manifest(
        CHIPS / "ijtag/controllers/mbist1/chip_mbist_mbist1/manifest.json"
    )

    assert manifest.test_access is None
    assert manifest.top_module == "chip_mbist_mbist1"
    assert [i.hierarchical_path for i in manifest.instances] == [
        "u_mem_ram0",
        "u_mem_ram1",
        "u_mem_ram2",
        "u_algo_top",
    ]


# ff.py jtag rebuilds a flat network behind EXTEST or IJTAG_ACCESS: a chip's
# network has branch SIBs, or no network at all, so it refuses one.


@pytest.mark.parametrize(
    ("chip_json", "said"),
    [(IJTAG_CHIP, "branch SIB"), (JTAG_CHIP, "plain JTAG")],
)
def test_ff_jtag_refuses_to_rebuild_a_chips_network(chip_json: Path, said: str) -> None:
    from faultflow.jtag.command import JtagError, manifest_program

    with pytest.raises(JtagError, match=said):
        manifest_program(_access(chip_json), JtagConfig())


# The synthesis the plan drives, end to end on real Yosys.


@pytest.mark.integration
def test_an_ijtag_chip_is_synthesized_from_its_plan(
    tmp_path: Path, require_cpp_core: None
) -> None:
    """Each distinct separate module is synthesized once from the inserted netlist
    and spliced into every instance of it; the controller wrappers flatten into the
    glue, so the memories are blackbox cells named `u_<controller>.<instance>`. The
    TAP and the network run non-scan by default: one clock, one chain."""
    manifest = load_autombist_manifest(IJTAG_CHIP)
    access = manifest.test_access
    assert access is not None

    result = synthesize_from_manifest(
        manifest, out=tmp_path, liberty=SKY130_LIBERTY, cell_lib=SKY130_CELL_MAP
    )

    assert result.top_module == "chip_mbist"
    assert set(result.blackbox_instances) == set(MEMORIES)
    assert result.block_count == len(wrapped_block_modules(access))
    assert result.instance_counts == dict(Counter(i.category for i in access.instances))
    composed = json.loads(result.composed_json_path.read_text(encoding="utf-8"))
    top = composed["modules"]["chip_mbist"]
    for path, module in MEMORIES.items():
        assert top["cells"][path]["type"] == module
    for inst in access.instances:
        if inst.hierarchy_hint == "separate":
            assert inst.hierarchical_path not in top["cells"]
            assert any(
                c.startswith(inst.hierarchical_path + "__") for c in top["cells"]
            )

    cfg = load_config(result.ofs_path, result.top_module)
    assert cfg.autombist_manifest == IJTAG_CHIP.resolve()
    assert set(cfg.blackbox_instances) == set(MEMORIES)
    assert [c.port for c in cfg.clocks] == ["clk"]
    assert cfg.scan.chains == 1
    assert (cfg.scan.nonscan_cells, cfg.scan.hold) == access_nonscan_settings(manifest)


# ff.py autombist-generate --chip: the chip as add_jtag wrote it, no autoMBIST run.


def test_autombist_generate_chip_synthesizes_the_chip_it_is_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import faultflow.integrations.autombist as autombist
    from faultflow.cli import main

    seen: dict[str, Any] = {}

    def fake_synthesize(manifest: Any, **kwargs: Any) -> Any:
        seen["manifest"] = manifest
        seen.update(kwargs)
        return autombist.AutombistSynthesisResult(
            ofs_path=tmp_path / "chip_mbist.ofs",
            composed_json_path=tmp_path / "chip_mbist_composed.json",
            top_module="chip_mbist",
            blackbox_instances=tuple(MEMORIES),
            instance_counts={"memory": 4},
            block_count=7,
        )

    def no_autombist(*_: Any, **__: Any) -> Any:
        raise AssertionError("--chip runs no autoMBIST")

    monkeypatch.setattr(autombist, "synthesize_from_manifest", fake_synthesize)
    monkeypatch.setattr(autombist, "invoke_autombist_spec_generate", no_autombist)
    monkeypatch.setattr(autombist, "invoke_autombist_add_jtag", no_autombist)
    rc = main(
        [
            "autombist-generate",
            "--chip",
            str(IJTAG_CHIP),
            "--out",
            str(tmp_path / "out"),
            "--liberty",
            str(SKY130_LIBERTY),
            "--cell-lib",
            str(SKY130_CELL_MAP),
            "--scan-tap",
        ]
    )

    assert rc == 0
    assert seen["manifest"] == load_autombist_manifest(IJTAG_CHIP)
    assert seen["out"] == tmp_path / "out"
    assert seen["scan_tap"] is True


@pytest.mark.parametrize(
    ("flags", "said"),
    [
        (["--config", "x.yml", "--chip", str(IJTAG_CHIP)], ["not allowed with"]),
        ([], ["--config", "--chip", "required"]),
        (["--chip", str(IJTAG_CHIP), "--test-access"], ["--test-access", "--chip"]),
        (["--chip", str(IJTAG_CHIP), "--algo", "march-c"], ["--algo", "mbist.yml"]),
    ],
)
def test_autombist_generate_takes_a_config_or_a_chip(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    said: list[str],
) -> None:
    from faultflow.cli import main

    with pytest.raises(SystemExit) as exc:
        main(
            [
                "autombist-generate",
                *flags,
                "--out",
                str(tmp_path / "out"),
                "--liberty",
                str(SKY130_LIBERTY),
                "--cell-lib",
                str(SKY130_CELL_MAP),
            ]
        )
    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert all(text in error for text in said), error
