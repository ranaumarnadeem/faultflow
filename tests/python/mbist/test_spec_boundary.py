"""``boundary_scan`` in the insertion file: what it takes, what it refuses, and what the
insertion refuses."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

import pytest

from faultflow.mbist.netlist import InsertError
from faultflow.mbist.spec import BoundarySpec, MbistSpecError, load_mbist_spec
from mbist_chip import ROOT

CHIP = ROOT / "tests/fixtures/access_chip"
BASE = {
    "design": {"sources": ["rtl/access_core.v", "rtl/access_top.v"]},
    "reset": {"port": "rst_n", "active": "low"},
    "jtag": {"tck_max_mhz": 10},
}


def _spec(tmp_path: Path, extra: dict[str, Any]) -> Path:
    if not (tmp_path / "rtl").exists():
        shutil.copytree(CHIP / "rtl", tmp_path / "rtl")
    path = tmp_path / "spec.json"
    path.write_text(json.dumps({**BASE, **extra}), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, BoundarySpec()),
        ({"clocks": ["clk"]}, BoundarySpec(clocks=("clk",))),
        ({"clocks": ["clk"], "exclude": ["a"]}, BoundarySpec(("clk",), ("a",))),
        (False, None),
        (None, None),
    ],
)
def test_it_reads_the_key(tmp_path: Path, value: Any, expected: Any) -> None:
    spec = load_mbist_spec(_spec(tmp_path, {"boundary_scan": value}))
    assert spec.boundary_scan == expected


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"boundary_scan": True, "jtag": False}, "needs jtag"),
        ({"boundary_scan": {"pins": ["a"]}}, "unknown key"),
        ({"boundary_scan": {"clocks": "clk"}}, "list of strings"),
        ({"boundary_scan": {"clocks": ["clk[0]"]}}, "must name ports"),
        (
            {"boundary_scan": {"clocks": ["clk"], "exclude": ["clk"]}},
            "a clock and excl",
        ),
    ],
)
def test_it_refuses_a_bad_file(
    tmp_path: Path, extra: dict[str, Any], message: str
) -> None:
    with pytest.raises(MbistSpecError, match=message):
        load_mbist_spec(_spec(tmp_path, extra))


def test_one_file_takes_memories_controls_and_the_register(tmp_path: Path) -> None:
    (tmp_path / "sram.yml").write_text("{}\n", encoding="utf-8")
    memory = {"name": "m", "instance": "u", "autombist_config": "sram.yml"}
    spec = load_mbist_spec(
        _spec(
            tmp_path,
            {
                "boundary_scan": {"clocks": ["clk"]},
                "controls": [{"port": "test_mode", "value": 1}],
                "memories": [memory],
            },
        )
    )
    assert [m.name for m in spec.memories] == ["m"]
    assert [c.port for c in spec.controls] == ["test_mode"]
    assert spec.boundary_scan == BoundarySpec(clocks=("clk",))


def _insert(tmp_path: Path, extra: dict[str, Any]) -> None:
    from boundary_chip import skip_unless_boundary_warptap
    from faultflow.mbist.insert import mbist_insert

    if shutil.which("yosys") is None:
        pytest.skip("needs Yosys on PATH")
    skip_unless_boundary_warptap()
    mbist_insert(_spec(tmp_path, extra), "access_top", out=tmp_path / "out")


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ({"clocks": ["nope"]}, "doesn't have"),
        ({"clocks": ["clk", "rst_n"]}, "chip reset"),
        (
            {
                "exclude": [
                    *("clk", "rst_n", "test_mode", "sel", "a", "b", "d", "y"),
                    *("z", "q"),
                ]
            },
            "no pin to scan",
        ),
    ],
)
def test_the_insertion_refuses(
    tmp_path: Path, value: dict[str, Any], message: str
) -> None:
    with pytest.raises(InsertError, match=message):
        _insert(tmp_path, {"boundary_scan": value})


def test_a_clock_with_a_cell_is_refused_once_synthesized(tmp_path: Path) -> None:
    from boundary_chip import CELL_MAP, skip_unless_tools
    from faultflow.mbist.insert import insert_command
    from mbist_chip import LIBERTY

    skip_unless_tools()
    base = tmp_path / "chip.ofs"
    base.write_text(
        f"[design]\ncell_lib = {CELL_MAP}\nliberty = {LIBERTY}\n", encoding="utf-8"
    )
    spec = _spec(tmp_path, {"boundary_scan": True})
    with pytest.raises(InsertError, match="clk.*boundary_scan.clocks"):
        insert_command(spec, "access_top", tmp_path / "out", base)


def test_the_bsdl_declares_no_control_pin(tmp_path: Path) -> None:
    """The controls become TDRs and their pins leave the chip: the BSDL of the chip
    declares neither, and the manifest's register knows only the chip's ports."""
    _insert(
        tmp_path,
        {
            "boundary_scan": {"clocks": ["clk"]},
            "controls": [
                {"port": "test_mode", "value": 1},
                {"port": "sel", "value": 2},
            ],
        },
    )
    out = tmp_path / "out"
    bsdl = (out / "access_top_mbist.bsd").read_text(encoding="utf-8")
    ports = bsdl.split("port (", 1)[1].split("\n  );", 1)[0]
    declared = {s.split(":")[0].strip() for s in ports.splitlines() if ":" in s}
    chip = {"clk", "rst_n", "a", "b", "d", "y", "z", "q"}
    assert declared == chip | {"tck", "tms", "tdi", "trst_n", "tdo"}
    assert "test_mode" not in bsdl and not re.search(r"\bsel\b", bsdl)
    report = json.loads((out / "insertion.json").read_text(encoding="utf-8"))
    assert report["boundary_scan"]["without_cell"] == []
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    register = manifest["test_access"]["boundary_register"]
    assert {p["name"] for p in register["ports"]} == chip


def test_a_boundary_register_alone_writes_no_icl_or_setup(tmp_path: Path) -> None:
    _insert(tmp_path, {"boundary_scan": {"clocks": ["clk"]}})
    out = tmp_path / "out"
    report = json.loads((out / "insertion.json").read_text(encoding="utf-8"))
    assert report["jtag"]["icl"] is None and report["jtag"]["setup"] is None
    assert report["jtag"]["network_instruction"] == "none"
    assert report["boundary_scan"]["without_cell"] == []
    assert not list(out.glob("*.icl"))
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    access = manifest["test_access"]
    categories = {i["category"] for i in access["instances"]}
    assert categories == {"jtag_tap", "bscan_cell", "bscan_mux"}
    assert access["boundary_register"]["output_style"] == "two_state"
    sdc = (out / "access_top_mbist.sdc").read_text(encoding="utf-8")
    assert "# a pin, into TCK" in sdc and "onto a pin" in sdc
