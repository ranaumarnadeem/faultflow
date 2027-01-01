"""What needs no simulator: the netlists, the connection check, the files."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from faultflow.celldefects import tables
from faultflow.celldefects.defects import list_defects, undriven
from faultflow.celldefects.errors import CellDefectError, Skipped
from faultflow.celldefects.library import entry_for, pick
from faultflow.celldefects.netlist import read_subckt
from faultflow.celldefects.pdks import conditions, family
from faultflow.celldefects.spice import Defect
from faultflow.celldefects.tables import Row
from faultflow.cli import main
from faultflow.command_args import farads
from toy import CELL_MAP, write_library

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def netlist(tmp_path: Path) -> Path:
    write_library(tmp_path)
    return tmp_path / "toy.spice"


def test_reads_continued_lines_and_quoted_expressions(tmp_path: Path) -> None:
    path = tmp_path / "x.spice"
    path.write_text(
        ".subckt c A VDD Y\n"
        "XM1 Y A VDD VDD pfet_03v3 W=2u nf=2 ad='int((nf+1)/2) * W/nf * 0.18u'\n"
        "+ m=1\n.ends\n",
        encoding="utf-8",
    )
    (t,) = read_subckt(path, "c").transistors
    assert t.nets == ("Y", "A", "VDD", "VDD") and t.p_type
    assert t.params == "W=2u nf=2 ad='int((nf+1)/2) * W/nf * 0.18u' m=1"


def test_a_cell_with_another_part_is_skipped(netlist: Path) -> None:
    with pytest.raises(Skipped, match="R0"):
        read_subckt(netlist, "toy__tie_1")
    with pytest.raises(Skipped, match="no transistor netlist"):
        read_subckt(netlist, "toy__nothing")


def test_each_net_pair_is_one_short(netlist: Path) -> None:
    found = [
        str(d) for d in list_defects(read_subckt(netlist, "toy__nand2_1"), ("A", "B"))
    ]
    assert len(found) == len(set(found))
    assert "short:A,B" in found and "short:VPWR,Y" in found
    assert "short:VGND,VPWR" not in found
    assert [d for d in found if d.startswith("open")] == ["open:A", "open:B"]


@pytest.mark.parametrize(
    "defect, state",
    [
        # Patterns 00, A only, B only, 11 (input i is bit i).
        (Defect("on", "M2"), ["", "", "", ""]),
        (Defect("off", "M0"), ["", "", "U", ""]),
        (Defect("off", "M2"), ["", "", "", "U"]),
        (Defect("open", "A"), ["U", "U", "U", "U"]),
        (Defect("short", "VPWR", "Y"), ["", "", "", ""]),
    ],
)
def test_which_patterns_float(netlist: Path, defect: Defect, state: list[str]) -> None:
    cell = read_subckt(netlist, "toy__nand2_1")
    assert undriven(cell, ("A", "B"), ("Y",), defect) == state


def test_an_inverter_shorted_to_itself_may_float(netlist: Path) -> None:
    """The output inverter's input on its output: a loop, settled by no pattern."""
    cell = read_subckt(netlist, "toy__and2_1")
    state = undriven(cell, ("A", "B"), ("X",), Defect("short", "X", "n"))
    assert set(state) == {"M"}


@pytest.mark.parametrize("text", ["01>0", "11,01>0", "01>-X?", "1>1"])
def test_a_row_reads_back(text: str) -> None:
    assert str(Row.read(text)) == text


@pytest.mark.parametrize("text", ["", "01", "01>", "2>0", "01>0??", "01,>0"])
def test_a_bad_row_is_refused(text: str) -> None:
    with pytest.raises(CellDefectError):
        Row.read(text)


def _folder(tmp_path: Path, rows: list[str]) -> Path:
    cell = {
        "cell": "toy__inv_1",
        "inputs": ["A"],
        "outputs": ["Y"],
        "key": "0" * 64,
        "behaviours": [
            {
                "defects": ["on:M0"],
                "one": rows,
                "two": [],
                "shows": "output",
                "supply_amps": 0.0,
            }
        ],
    }
    folder = tmp_path / "t"
    digest = tables.write(folder / "toy__inv_1.json", cell)
    about = dict.fromkeys(("method", "pdk", "library", "simulator", "corner"), "x")
    about |= dict.fromkeys(("input_driver", "models"), "x")
    numbers = dict.fromkeys(("load_farads", "short_ohms", "slot_seconds"), 1.0)
    limits = {"volts": 1.8, "celsius": 25, "low_below": 0.5, "high_above": 1.2}
    entry = {"file": "toy__inv_1.json", "sha256": digest, "defects": 1, "rows": 1}
    index = {
        "format": tables.FORMAT,
        "provenance": {**about, **numbers, **limits, "defect_source": "schematic"},
        "library": ["toy__inv_1"],
        "cells": {"toy__inv_1": entry},
        "skipped": {},
        "failed": {},
    }
    tables.write(folder / "index.json", index)
    return folder


def _change(folder: Path, **parts: object) -> None:
    index = json.loads((folder / "index.json").read_text(encoding="utf-8"))
    tables.write(folder / "index.json", {**index, **parts})


def test_check_finds_what_is_wrong(tmp_path: Path) -> None:
    folder = _folder(tmp_path, ["1>1"])
    assert tables.problems(folder) == []
    _change(folder, library=["toy__inv_1", "toy__lost_1"])
    assert tables.problems(folder) == ["toy__lost_1: neither built nor skipped"]
    path = folder / "toy__inv_1.json"
    path.write_text(path.read_text().replace("1>1", "0>1"), encoding="utf-8")
    assert "isn't the file that was built" in tables.problems(folder)[0]
    path.unlink()
    assert "is missing" in tables.problems(folder)[0]
    wide = _folder(tmp_path / "wide", ["10>1"])
    assert tables.problems(wide) == ["toy__inv_1: bad row '10>1'"]


def test_another_format_is_refused(tmp_path: Path) -> None:
    folder = _folder(tmp_path, ["1>1"])
    _change(folder, format="2-0-0")
    with pytest.raises(CellDefectError, match="2-0-0"):
        tables.load_index(folder)


def test_compare_counts_rows_and_labels(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = _folder(tmp_path / "a", ["1>1"]), _folder(tmp_path / "b", ["0>0", "1>1?"])
    assert main(["compare-cell-defects", str(a), str(b)]) == 0
    text = capsys.readouterr().out
    assert "1 of 2 rows differ (50.00%), 1 of them not close" in text
    assert "on:M0" in text


def test_picks_cells_by_glob_and_by_size() -> None:
    names = ["l__nand2_1", "l__nand2_2", "l__inv_lp", "l__inv_4", "l__mux2_1"]
    assert pick(names, ["nand2_*"], False) == ["l__nand2_1", "l__nand2_2"]
    assert pick(names, [], True) == ["l__inv_4", "l__mux2_1", "l__nand2_1"]
    with pytest.raises(CellDefectError, match="xor"):
        pick(names, ["xor*"], False)


def test_a_cells_own_entry_wins_over_a_pattern() -> None:
    exact = {"variants": ["toy__inv_1"], "node_type": "GATE"}
    assert entry_for({**CELL_MAP, "inv": exact}, "toy__inv_1") is exact
    assert entry_for(CELL_MAP, "toy__inv_1") is CELL_MAP["toy__inv_*"]
    assert entry_for(CELL_MAP, "other") is None


@pytest.mark.parametrize(
    "name, said",
    [
        ("sky130_fd_sc_hd__tt_025C_1v80", (1.8, 25.0)),
        ("gf180mcu_fd_sc_mcu7t5v0__tt_025C_5v00", (5.0, 25.0)),
        ("sg13g2_stdcell_typ_1p20V_25C", (1.2, 25.0)),
        ("sky130_fd_sc_hd__ff_n40C_1v95", (1.95, -40.0)),
    ],
)
def test_the_libertys_name_gives_the_conditions(
    name: str, said: tuple[float, float]
) -> None:
    assert conditions(Path(f"{name}.lib")) == said


def test_an_unknown_pdk_says_what_to_give() -> None:
    with pytest.raises(CellDefectError, match="--netlist"):
        family("asap7")


def test_loads() -> None:
    assert [farads(t) for t in ("20f", "0.02p", "2e-14")] == [2e-14] * 3
    with pytest.raises(ValueError):
        farads("-1f")


def test_the_builder_imports_no_campaign_code() -> None:
    for path in (ROOT / "faultflow/celldefects").glob("*.py"):
        text = path.read_text(encoding="utf-8")
        for package in ("runner", "scan", "db"):
            assert f"faultflow.{package}" not in text, path.name
