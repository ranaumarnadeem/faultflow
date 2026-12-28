"""The short names of a netlist's cells (faultflow.netlist): C12 for _1234_.

- The numbers follow the instance names, a number in one counting as a number, and don't
  change when scan insertion, a wrapper, a decompressor or a compactor adds cells.
- What each added block is named comes from what its insertion recorded.
- The names are kept in the campaign database, made again when what they depend on has
  changed, and never raise its schema version."""

from __future__ import annotations

import json
import logging
import re
import shutil
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

import wrap_flow
from boundary_chip import shared_flow
from faultflow.cli import main
from faultflow.config import load_config
from faultflow.db.sqlite import EXPECTED_USER_VERSION, connect, init_schema
from faultflow.netlist.cell_names import (
    BLOCKS,
    KINDS,
    CellNames,
    basis_of,
    block_of_instances,
    changed_prefixes,
    load,
    name_cells,
    store,
)
from faultflow.runner.runner import Runner, RunnerError
from faultflow.scan.tester_program import chip_of

ROOT = Path(__file__).resolve().parents[3]
CELLS = ROOT / "cells/sky130"
MAP = json.loads((CELLS / "sky130_fd_sc_hd.json").read_text(encoding="utf-8"))
HD = "sky130_fd_sc_hd__"
RTL = """\
module acc(input clk, input rst_n, input en, input [7:0] d, output reg [7:0] q,
           output any);
  assign any = ^(q & d);
  always @(posedge clk or negedge rst_n)
    if (!rst_n) q <= 8'd0; else if (en) q <= q + d;
endmodule
"""
needs_yosys = pytest.mark.skipif(
    shutil.which("yosys") is None, reason="needs Yosys on PATH"
)


def module(cells: dict[str, str], **groups: Any) -> dict[str, Any]:
    return {"cells": {n: {"type": t} for n, t in cells.items()}, **groups}


def named(*args: Any, **kwargs: Any) -> dict[str, str]:
    return {row.instance: row.name for row in name_cells(*args, **kwargs)}


def test_kinds_and_number_order() -> None:
    cells = {
        "_10_": f"{HD}nand2_1",
        "_9_": f"{HD}inv_1",
        "_11_": f"{HD}conb_1",
        "_2_": f"{HD}dfxtp_1",
        "_3_": "\\$scanff_faultflow",
        "_4_": f"{HD}dlxtp_1",
        "_5_": f"{HD}dlclkp_1",
        "u_ram": "sram_8x16",
        "u_soft": f"{HD}buf_1",
        "$mux_1": "$_MUX_",
    }
    cell_map = {**MAP, "\\$scanff_faultflow": {"node_type": "FF"}}
    assert named(module(cells), cell_map, blackboxes={"u_soft"}) == {
        "$mux_1": "C1",
        "_9_": "C2",
        "_10_": "C3",
        "_11_": "C4",
        "_2_": "FF1",
        "_3_": "FF2",
        "_4_": "L1",
        "_5_": "CG1",
        "u_ram": "BB1",
        "u_soft": "BB2",
    }


def test_the_order_of_the_cells_in_the_file_does_not_matter() -> None:
    cells = {f"_{i}_": f"{HD}nand2_1" for i in range(1, 30)}
    turned = dict(reversed(cells.items()))
    assert named(module(cells), MAP) == named(module(turned), MAP)


def test_names_that_begin_alike() -> None:
    cells = {n: f"{HD}inv_1" for n in ("u10", "u", "u2", "2", "u2a", "u02", "")}
    assert list(
        dict(sorted(named(module(cells), MAP).items(), key=lambda i: i[1]))
    ) == [
        "",
        "2",
        "u",
        "u02",
        "u2",
        "u2a",
        "u10",
    ]


def test_added_cells_change_no_name() -> None:
    cells = {f"_{i}_": f"{HD}nand2_1" for i in (5, 7, 20)}
    before = named(module(cells), MAP)
    after = named(
        module({"$helper": f"{HD}mux2_1", "_6_": f"{HD}inv_1", **cells}),
        MAP,
        base=cells,
    )
    assert {n: after[n] for n in cells} == before
    assert {after["$helper"], after["_6_"]} == {"C4", "C5"}


def test_a_name_the_netlist_has_is_left_to_it() -> None:
    cells = {"_1_": f"{HD}nand2_1", "_2_": f"{HD}dfxtp_1", "C7": f"{HD}inv_1"}
    taken = module(cells, netnames={"C_3": {}}, ports={"FFT": {}})
    assert changed_prefixes(taken) == {"C": "C__"}
    names = CellNames(name_cells(taken, MAP))
    assert {r.name for r in names.rows} == {"C__1", "C__2", "FF1"}
    assert [r.instance for r in names.find("C7")] == ["C7"]
    assert [r.instance for r in names.find("C__2")] == ["_1_"]
    assert names.find("C1") == []


def test_instances_of_added_blocks() -> None:
    categories = {
        "tap": "jtag_tap",
        "sib_a": "ijtag_sib",
        "bsr_1": "bscan_cell",
        "bsr_1_mode": "bscan_mux",
        "u_shell": "mbist_shell",
        "u_shell__u_collar.ctl": "mbist_controller",
        "u_shell__u_collar.mem": "memory",
        "later": "something_new",
    }
    blocks = block_of_instances(categories)
    assert "u_shell__u_collar.mem" not in blocks
    cells = {
        "tap___1_": f"{HD}dfxtp_1",
        "sib_a___1_": f"{HD}dfxtp_1",
        "sib_ab___1_": f"{HD}dfxtp_1",
        "bsr_1___1_": f"{HD}dfxtp_1",
        "bsr_1_mode___1_": f"{HD}mux2_1",
        "u_shell__u_collar.ctl___1_": f"{HD}nand2_1",
        "u_shell__u_collar.mem": "sram",
        "later___1_": f"{HD}inv_1",
    }
    assert named(module(cells), MAP, instances=blocks) == {
        "tap___1_": "TAP_FF1",
        "sib_a___1_": "IJ_FF1",
        "sib_ab___1_": "FF1",  # another instance's: only its name begins the same
        "bsr_1___1_": "BS_FF1",
        "bsr_1_mode___1_": "BS_C1",
        "u_shell__u_collar.ctl___1_": "MB_C2",
        "u_shell__u_collar.mem": "BB1",
        "later___1_": "MB_C1",
    }


# --- the table ------------------------------------------------------------------------


def test_store_and_load(tmp_path: Path) -> None:
    rows = name_cells(module({"_1_": f"{HD}nand2_1", "_2_": f"{HD}dfxtp_1"}), MAP)
    conn = connect(tmp_path / "f.sqlite")
    init_schema(conn)
    assert load(conn, "h", "b") is None
    store(conn, "h", "b", rows)
    store(conn, "other", "b", rows[:1])
    assert load(conn, "h", "b") == rows
    assert load(conn, "h", "changed") is None
    store(conn, "h", "changed", rows[1:])
    assert load(conn, "h", "changed") == rows[1:]
    assert load(conn, "other", "b") == rows[:1]
    conn.close()


def test_a_database_without_the_table_gets_it(tmp_path: Path) -> None:
    conn = connect(tmp_path / "f.sqlite")
    init_schema(conn)
    conn.execute("DROP TABLE cell_names")
    conn.commit()
    init_schema(conn)
    assert load(conn, "h", "b") is None
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    assert version == EXPECTED_USER_VERSION == 10
    conn.close()


def test_basis_tells_its_parts_apart() -> None:
    assert basis_of("a", "bc") != basis_of("ab", "c")
    assert basis_of(["x"]) == basis_of(["x"])


# --- on designs the flow made ---------------------------------------------------------


def _ofs(work: Path) -> Path:
    (work / "acc.v").write_text(RTL, encoding="utf-8")
    ofs = work / "acc.ofs"
    ofs.write_text(
        f"[design]\ntop = acc\nnetlist = {work / 'acc.v'}\n"
        f"cell_lib = {CELLS / 'sky130_fd_sc_hd.json'}\n"
        f"liberty = {CELLS / 'sky130_fd_sc_hd__tt_025C_1v80.lib'}\n\n"
        "[scan]\nchains = 4\n",
        encoding="utf-8",
    )
    return ofs


def _check(names: CellNames, cells: dict[str, Any]) -> None:
    """Every cell has one row, and no two cells one name but a boundary cell's."""
    assert {row.instance for row in names.rows} == set(cells)
    counts = Counter(row.name for row in names.rows if row.block != "WR")
    assert not [name for name, count in counts.items() if count > 1]
    assert {row.kind for row in names.rows} <= set(KINDS)
    assert {row.block for row in names.rows} <= {"", *BLOCKS}


@needs_yosys
@pytest.mark.integration
def test_names_through_scan_compression_and_compaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, require_cpp_core: Any
) -> None:
    monkeypatch.chdir(tmp_path)
    ofs = _ofs(tmp_path)

    def step(*command: str) -> None:
        assert main([*command, "--top", "acc", "-c", str(ofs)]) == 0, command

    runner = Runner(load_config(ofs, "acc"))
    with pytest.raises(RunnerError, match="synth"):
        runner.cell_names()
    step("init")
    step("synth")
    first = runner.cell_names()
    synthesized = {row.instance: row.name for row in first.rows}
    assert not any(row.block for row in first.rows)
    for command in ("scan", "scan-check"):
        step(command)
    scanned = {row.instance: row.name for row in runner.cell_names().rows}
    assert {n: scanned[n] for n in synthesized} == synthesized
    step("scan-compress", "--channels", "2")
    after = {row.instance: row for row in runner.cell_names(chip=True).rows}
    assert {after[f"core_inst__{n}"].name for n in scanned} == set(scanned.values())
    assert {r.block for n, r in after.items() if not n.startswith("core_inst__")} == {
        "DEC"
    }
    step("scan-compact", "--channels", "2")
    chip = runner.cell_names(chip=True)
    after = {row.instance: row for row in chip.rows}
    assert all(after[f"core_inst__{n}"].name == name for n, name in scanned.items())
    shell = [row for n, row in after.items() if not n.startswith("core_inst__")]
    # The compactor is the XORs of the chains' ends: no flop. The ring has them all.
    kinds = Counter((row.block, row.kind) for row in shell)
    assert kinds["CMP", "C"] and kinds["DEC", "C"] and kinds["DEC", "FF"]
    assert ("CMP", "FF") not in kinds
    manifest = json.loads(runner.cfg.scan_manifest_path.read_text(encoding="utf-8"))
    _check(chip, chip_of(manifest).module["cells"])


@needs_yosys
@pytest.mark.integration
def test_stored_names_are_used_until_something_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from faultflow.netlist import design

    monkeypatch.chdir(tmp_path)
    ofs = _ofs(tmp_path)
    assert main(["synth", "--top", "acc", "-c", str(ofs)]) == 0
    made: list[int] = []
    real = design.name_cells

    def counting(*args: Any, **kwargs: Any) -> Any:
        made.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(design, "name_cells", counting)
    rows = Runner(load_config(ofs, "acc")).cell_names().rows
    assert Runner(load_config(ofs, "acc")).cell_names().rows == rows
    assert len(made) == 1
    box = rows[0].instance
    text = ofs.read_text(encoding="utf-8")
    ofs.write_text(f"{text}\n[blackbox]\ninstances = {box}\n", encoding="utf-8")
    cfg = load_config(ofs, "acc")
    changed = Runner(cfg).cell_names().of(box)
    assert len(made) == 2 and changed is not None and changed.kind == "BB"
    with sqlite3.connect(cfg.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM cell_names").fetchone()[0] == len(
            rows
        )


@needs_yosys
@pytest.mark.integration
def test_a_clash_is_warned_of(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.chdir(tmp_path)
    ofs = _ofs(tmp_path)
    rtl = RTL.replace("any", "C12")
    (tmp_path / "acc.v").write_text(rtl, encoding="utf-8")
    assert main(["synth", "--top", "acc", "-c", str(ofs)]) == 0
    with caplog.at_level(logging.WARNING):
        names = Runner(load_config(ofs, "acc")).cell_names()
    assert names.find("C_1") and not names.find("C1") and names.find("FF1")
    assert "start with C_ instead" in caplog.text


@needs_yosys
@pytest.mark.integration
@pytest.mark.parametrize("control", ["pins", "wsp"])
def test_wrapper_cells(
    control: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, require_cpp_core: Any
) -> None:
    monkeypatch.chdir(tmp_path)
    ofs = wrap_flow.scanned(tmp_path, wrap=f"control = {control}\n")
    runner = Runner(load_config(ofs, wrap_flow.TOP))
    names = runner.cell_names()
    manifest = json.loads(runner.cfg.scan_manifest_path.read_text(encoding="utf-8"))
    record = manifest["wrapper"]["cells"]
    counts = Counter(cell["side"] for cell in record)
    seen: Counter[str] = Counter()
    for cell in sorted(record, key=lambda c: c["index"]):
        seen[cell["side"]] += 1
        short = f"{'WI' if cell['side'] == 'input' else 'WO'}{seen[cell['side']]}"
        found = {row.role: row for row in names.find(short)}
        assert {role: row.instance for role, row in found.items()} == {
            "mux": cell["mux"],
            "gate": cell["gate"],
            "flop": cell["ff"],
        }
        assert found["flop"].kind == "FF" and found["mux"].kind == "C"
        assert {row.block for row in found.values()} == {"WR"}
    assert counts == seen and len(counts) == 2
    assert any(row.block == "WSP" for row in names.rows) == (control == "wsp")
    data = json.loads(Path(manifest["generic_json"]).read_text(encoding="utf-8"))
    _check(names, data["modules"][wrap_flow.TOP]["cells"])


@needs_yosys
@pytest.mark.integration
def test_a_chip_with_a_tap_and_boundary_scan(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, cfg = shared_flow(tmp_path_factory, "boundary_controls.yml")
    monkeypatch.chdir(out)
    names = Runner(cfg).cell_names()
    kinds = Counter((row.block, row.kind) for row in names.rows)
    for block in ("TAP", "IJ", "BS"):
        assert kinds[block, "FF"] and kinds[block, "C"], (block, kinds)
    # What warptap named, and nothing of the design's, is in a block. The register's
    # instruction decode is the TAP's, as the manifest says.
    for row in names.rows:
        if re.match(r"warptap_bsr_\d", row.instance):
            assert row.block == "BS", row
        elif row.instance.startswith("warptap_"):
            assert row.block in ("TAP", "IJ"), row
        else:
            assert row.block in ("", "MB"), row
