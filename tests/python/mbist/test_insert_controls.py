"""mbist-insert with controls and no memory: the chip's static test inputs behind a TAP.

- The chip gains the TAP's five pins and loses the control ports; their nets keep the
  names, driven by WRITE TDRs.
- The test setup program mbist-insert writes -- TRST and the chip reset, then the TCK
  periods of the IJTAG write of each control -- leaves every control at its value in
  simulation (Icarus Verilog); without it they stay 0.
- The manifest lists the network only, the ICL names the instruments, and the PDL
  writes the values."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from faultflow.integrations.autombist import load_autombist_manifest
from faultflow.integrations.autombist_jtag import rebuild_network
from faultflow.mbist.insert import InsertResult, mbist_insert
from faultflow.mbist.netlist import InsertError
from faultflow.mbist.spec import DesignSources
from faultflow.mbist.yosys import elaborate
from faultflow.scan.setup import load_setup
from warptap_helpers import skip_unless_warptap

ROOT = Path(__file__).resolve().parents[3]
CHIP = ROOT / "tests/fixtures/access_chip"
TOP = "access_top"

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        any(shutil.which(t) is None for t in ("yosys", "iverilog", "vvp")),
        reason="needs Yosys and Icarus Verilog on PATH",
    ),
]


def _chip(tmp: Path, edit: str | None = None) -> Path:
    shutil.copytree(CHIP, tmp / "chip")
    spec = tmp / "chip/access.yml"
    if edit is not None:
        spec.write_text(spec.read_text(encoding="utf-8") + edit, encoding="utf-8")
    return spec


@pytest.fixture(scope="module")
def inserted(tmp_path_factory: pytest.TempPathFactory) -> InsertResult:
    skip_unless_warptap()
    tmp = tmp_path_factory.mktemp("insert_controls")
    return mbist_insert(_chip(tmp), TOP, out=tmp / "out")


def test_the_chip_gains_the_tap_pins_and_loses_the_control_ports(
    inserted: InsertResult, tmp_path: Path
) -> None:
    again = elaborate(DesignSources(sources=(inserted.rtl,)), TOP, workdir=tmp_path)
    ports = tuple(again.netlist["modules"][TOP]["ports"])
    assert ports == (
        "clk",
        "rst_n",
        "a",
        "b",
        "d",
        "y",
        "z",
        "q",
        "tck",
        "tms",
        "tdi",
        "trst_n",
        "tdo",
    )
    assert inserted.memories == () and inserted.copies == {}
    assert [(c.port, c.value) for c in inserted.controls] == [
        ("test_mode", 1),
        ("sel", 2),
    ]


def test_the_manifest_lists_the_network_and_its_two_instruments(
    inserted: InsertResult,
) -> None:
    assert inserted.manifest is not None
    manifest = load_autombist_manifest(inserted.manifest)
    assert manifest.instances == ()
    access = manifest.test_access
    assert access is not None
    assert [(i.name, i.role, i.width) for i in access.instruments] == [
        ("test_mode", "control", 1),
        ("sel", "control", 2),
    ]
    categories = {i.hierarchical_path: i.category for i in access.instances}
    assert categories["warptap_tap_core"] == "jtag_tap"
    assert categories["warptap_chip_reset_sync"] == "ijtag_tdr"
    assert sorted(set(categories.values())) == ["ijtag_sib", "ijtag_tdr", "jtag_tap"]
    graph, _root = rebuild_network(access)
    assert len(graph.chain) == 2


def test_the_pdl_writes_each_control_and_the_icl_names_it(
    inserted: InsertResult,
) -> None:
    assert inserted.pdl is not None and inserted.icl is not None
    pdl = inserted.pdl.read_text(encoding="utf-8")
    assert "iProc set_controls {} {" in pdl
    assert pdl.count("iApply") == 2
    assert "test_mode.DR 0b1\n" in pdl and "sel.DR 0b10\n" in pdl
    assert "test_mode" in inserted.icl.read_text(encoding="utf-8")


# --- the setup program, in simulation ------------------------------------------------


def _testbench(cycles: tuple[object, ...], run: bool) -> str:
    """A testbench that plays the setup program's cycles (10 ns each) and prints the
    controls before the first cycle's resets release and after the last cycle."""
    lines = []
    if run:
        for cycle in cycles:
            values = dict(cycle.inputs)  # type: ignore[attr-defined]
            lines.append(
                " ".join(f"{name} = 1'b{value};" for name, value in values.items())
                + " #10;"
            )
    else:
        lines.append("rst_n = 1'b0; trst_n = 1'b0; #50; rst_n = 1'b1; trst_n = 1'b1;")
        lines.append("tms = 1'b1; #100; tms = 1'b0; #100;")
    body = "\n        ".join(lines)
    return f"""`timescale 1ns/1ps
module tb;
    reg clk = 1'b0;
    reg rst_n = 1'b1, trst_n = 1'b1, tck = 1'b0, tms = 1'b0, tdi = 1'b0;
    reg a = 1'b0, b = 1'b0;
    reg [3:0] d = 4'b0;
    wire y, z, tdo;
    wire [3:0] q;
    access_top dut (
        .clk(clk), .rst_n(rst_n), .a(a), .b(b), .d(d), .y(y), .z(z), .q(q),
        .tck(tck), .tms(tms), .tdi(tdi), .trst_n(trst_n), .tdo(tdo)
    );
    initial begin
        #1;
        {body}
        $display("controls %b %b", dut.test_mode, dut.sel);
        $finish;
    end
endmodule
"""


def _controls(result: InsertResult, workdir: Path, *, run: bool) -> str:
    assert result.setup is not None
    workdir.mkdir()
    (workdir / "tb.v").write_text(
        _testbench(load_setup(result.setup), run), encoding="utf-8"
    )
    binary = workdir / "sim.vvp"
    compiled = subprocess.run(
        [
            "iverilog",
            "-g2012",
            "-o",
            str(binary),
            "-s",
            "tb",
            str(workdir / "tb.v"),
            str(result.rtl),
        ],
        capture_output=True,
        text=True,
    )
    assert compiled.returncode == 0, compiled.stderr
    out = subprocess.run(
        ["vvp", "-n", str(binary)], check=True, capture_output=True, text=True
    ).stdout
    return next(line for line in out.splitlines() if line.startswith("controls"))


def test_the_setup_program_leaves_every_control_at_its_value(
    inserted: InsertResult, tmp_path: Path
) -> None:
    assert _controls(inserted, tmp_path / "run", run=True) == "controls 1 10"


def test_without_the_program_the_controls_stay_zero(
    inserted: InsertResult, tmp_path: Path
) -> None:
    assert _controls(inserted, tmp_path / "idle", run=False) == "controls 0 00"


def test_the_setup_program_is_a_plain_test_setup_file(
    inserted: InsertResult,
) -> None:
    assert inserted.setup is not None
    cycles = load_setup(inserted.setup)
    # Every cycle gives the TAP's inputs and the chip reset, nothing else; none
    # pulses a scan clock (TCK is a level).
    names = {name for cycle in cycles for name, _ in cycle.inputs}
    assert names == {"tck", "tms", "tdi", "trst_n", "rst_n"}
    assert not any(cycle.pulse for cycle in cycles)
    # TRST and the chip reset start asserted, and the program ends at rest.
    first, last = dict(cycles[0].inputs), dict(cycles[-1].inputs)
    assert (first["trst_n"], first["rst_n"]) == (0, 0)
    assert last == {"tck": 0, "tms": 0, "tdi": 0, "trst_n": 1, "rst_n": 1}
    json.loads(inserted.setup.read_text(encoding="utf-8"))


# --- what it refuses ---------------------------------------------------------------


@pytest.mark.parametrize(
    "controls, message",
    [
        ("  - {port: nope, value: 1}\n", "no port 'nope'"),
        ("  - {port: y, value: 1}\n", "an output"),
        ("  - {port: rst_n, value: 1}\n", "the chip reset"),
        ("  - {port: test_mode, value: 2}\n", "doesn't fit"),
    ],
)
def test_a_control_that_cant_be_a_tdr_is_refused(
    tmp_path: Path, controls: str, message: str
) -> None:
    skip_unless_warptap()
    spec = _chip(tmp_path)
    text = spec.read_text(encoding="utf-8")
    head = text.split("controls:")[0] + "controls:\n"
    spec.write_text(head + controls, encoding="utf-8")
    with pytest.raises(InsertError, match=message):
        mbist_insert(spec, TOP, out=tmp_path / "out")
