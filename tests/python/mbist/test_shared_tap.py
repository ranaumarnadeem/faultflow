"""A memory's BIST, a static control and a boundary-scan register behind one TAP
(tests/fixtures/mbist_chip/shared_tap.yml).

- One insertion: the chip keeps its own pins and gains the TAP's; the memory's test
  ports and the control are TDRs of one network; one manifest, BSDL and report hold
  the shell, the network and the register.
- Both programs work in simulation: the BIST program tests the memory at TDO, and the
  test setup program writes the control and leaves the memory's BIST idle.
- The flow from the .ofs it wrote: scan credits nothing the full protocol doesn't
  reproduce, its patterns replay on the cells, and ff.py jtag grades the register and
  the network."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest

from boundary_chip import CELL_MAP, Sites, fault_rows, skip_unless_boundary_warptap
from faultflow.config import load_config
from faultflow.integrations.autombist import load_autombist_manifest
from faultflow.mbist.insert import InsertResult, insert_command, mbist_insert
from faultflow.mbist.spec import DesignSources
from faultflow.mbist.yosys import elaborate
from faultflow.scan.setup import load_setup
from mbist_chip import CHIP, LIBERTY, MODEL, chip_copy, play_jtag_program
from scan_credit import credit_not_reproduced
from scan_replay import replay_on_cells

TOP = "pad_top"
INSERTION = "shared_tap.yml"
PINS = {"clk", "rst_n", "en", "we", "addr", "wdata", "rdata"}
TAP = {"tck", "tms", "tdi", "tdo", "trst_n"}
MEMORY_PORTS = {
    "core_ram_test_mode",
    "core_ram_bist_start",
    "core_ram_bist_done",
    "core_ram_bist_fail",
}
# pad_top's signals and instance, as the program testbench wires it.
DUT = """\
    reg en = 1'b0;
    reg we = 1'b0;
    reg [3:0] addr = 4'b0;
    reg [7:0] wdata = 8'b0;
    wire [7:0] rdata;
    pad_top dut (
        .clk(clk), .rst_n(rst_n), .en(en), .we(we), .addr(addr), .wdata(wdata),
        .rdata(rdata), .tck(tck), .tms(tms), .tdi(tdi), .trst_n(trst_n), .tdo(tdo)
    );
"""

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        any(shutil.which(t) is None for t in ("yosys", "iverilog", "vvp")),
        reason="needs Yosys and Icarus Verilog on PATH",
    ),
]


@pytest.fixture(scope="module")
def inserted(tmp_path_factory: pytest.TempPathFactory) -> InsertResult:
    skip_unless_boundary_warptap()
    tmp = tmp_path_factory.mktemp("shared_tap")
    spec = chip_copy(tmp, insertion=INSERTION)
    return mbist_insert(spec, TOP, out=tmp / "out")


def _report(result: InsertResult) -> dict[str, Any]:
    return dict(json.loads(result.report.read_text(encoding="utf-8")))


# The file with one of the two left out: what it drops, and what it still has.
REGISTER = "boundary_scan: {clocks: [clk]}\n"
CONTROLS = "controls:\n  - {port: test_mode, value: 1}\n"


def _without(text: str):
    def edit(spec: str) -> str:
        assert text in spec
        return spec.replace(text, "")

    return edit


@pytest.mark.parametrize(
    ("dropped", "has_register", "has_controls"),
    [(REGISTER, False, True), (CONTROLS, True, False)],
    ids=["memory+controls", "memory+register"],
)
def test_either_one_alone_shares_the_memorys_tap(
    tmp_path: Path, dropped: str, has_register: bool, has_controls: bool
) -> None:
    skip_unless_boundary_warptap()
    spec = chip_copy(tmp_path, _without(dropped), insertion=INSERTION)
    result = mbist_insert(spec, TOP, out=tmp_path / "out")
    report = _report(result)
    assert ("boundary_scan" in report, "controls" in report) == (
        has_register,
        has_controls,
    )
    assert (result.setup is not None) == has_controls
    assert result.vectors is not None
    # Without the control, test_mode stays a pin of the chip.
    dut = DUT
    if not has_controls:
        dut = "    reg test_mode = 1'b0;\n" + DUT.replace(
            ".en(en)", ".test_mode(test_mode), .en(en)"
        )
    played = play_jtag_program(
        [result.rtl, MODEL],
        result.vectors.read_text(encoding="utf-8"),
        tmp_path / "play",
        dut=dut,
    )
    assert played.failures == 0, played.out


# --- one insertion ----------------------------------------------------------------


def test_the_chip_keeps_its_pins_and_gains_the_taps(
    inserted: InsertResult, tmp_path: Path
) -> None:
    again = elaborate(
        DesignSources(
            sources=(inserted.rtl,),
            libs=(CHIP / "macros/input_demo_8x16_scn4m.v",),
        ),
        TOP,
        workdir=tmp_path,
    )
    assert set(again.netlist["modules"][TOP]["ports"]) == PINS | TAP
    assert [m.memory for m in inserted.memories] == ["core_ram"]
    assert [(c.port, c.value) for c in inserted.controls] == [("test_mode", 1)]


def test_one_manifest_holds_the_shell_the_network_and_the_register(
    inserted: InsertResult,
) -> None:
    assert inserted.manifest is not None
    manifest = load_autombist_manifest(inserted.manifest)
    access = manifest.test_access
    assert access is not None
    roles = {i.name: i.role for i in access.instruments}
    assert MEMORY_PORTS | {"test_mode"} <= set(roles)
    assert roles["test_mode"] == roles["core_ram_bist_start"] == "control"
    assert roles["core_ram_bist_done"] == "status"
    categories = {i.category for i in access.instances}
    assert categories >= {
        "mbist_shell",
        "memory",
        "jtag_tap",
        "ijtag_sib",
        "ijtag_tdr",
        "bscan_cell",
        "bscan_mux",
    }
    data = json.loads(inserted.manifest.read_text(encoding="utf-8"))
    register = data["test_access"]["boundary_register"]
    assert {p["name"] for p in register["ports"]} == PINS


def test_the_report_names_both_programs(inserted: InsertResult) -> None:
    report = _report(inserted)
    assert [m["name"] for m in report["memories"]] == ["core_ram"]
    assert report["controls"] == [{"port": "test_mode", "value": 1}]
    assert report["boundary_scan"]["without_cell"] == []
    jtag = report["jtag"]
    for key in ("icl", "bsdl", "bist_pdl", "bist_vectors", "access_pdl", "setup"):
        assert jtag[key] and Path(jtag[key]).is_file(), key
    assert jtag["network_instruction"] == "IJTAG_ACCESS"


def test_the_bsdl_declares_the_chips_pins_only(inserted: InsertResult) -> None:
    assert inserted.bsdl is not None
    bsdl = inserted.bsdl.read_text(encoding="utf-8")
    ports = bsdl.split("port (", 1)[1].split("\n  );", 1)[0]
    declared = {s.split(":")[0].strip() for s in ports.splitlines() if ":" in s}
    assert declared == PINS | TAP


# --- the programs, in simulation ----------------------------------------------------


def test_the_bist_program_passes_and_catches_a_stuck_bit(
    inserted: InsertResult, tmp_path: Path
) -> None:
    assert inserted.vectors is not None
    vectors = inserted.vectors.read_text(encoding="utf-8")
    sources = [inserted.rtl, MODEL]
    good = play_jtag_program(sources, vectors, tmp_path / "good", dut=DUT)
    assert good.failures == 0, good.out
    stuck = "".join(
        f"    defparam dut.u_core.u_mem.u_collar.u_sram.{name} = {value};\n"
        for name, value in (("STUCK_ADDR", 7), ("STUCK_BIT", 2), ("STUCK_VALUE", 1))
    )
    bad = play_jtag_program(
        sources, vectors, tmp_path / "bad", dut=DUT, defparams=stuck
    )
    assert bad.failures, bad.out


def test_the_setup_program_writes_the_control_and_leaves_the_bist_idle(
    inserted: InsertResult, tmp_path: Path
) -> None:
    assert inserted.setup is not None
    cycles = []
    for cycle in load_setup(inserted.setup):
        sets = " ".join(f"{name} = 1'b{value};" for name, value in cycle.inputs)
        cycles.append(f"        {sets} #10;")
    tb = f"""`timescale 1ns/1ps
module tb;
    reg clk = 1'b0;
    reg rst_n = 1'b1, trst_n = 1'b1, tck = 1'b0, tms = 1'b0, tdi = 1'b0;
    wire tdo;
{DUT}
    initial begin
        #1;
{chr(10).join(cycles)}
        $display("left %b %b %b", dut.test_mode, dut.core_ram_test_mode,
                 dut.core_ram_bist_start);
        $finish;
    end
endmodule
"""
    (tmp_path / "tb.v").write_text(tb, encoding="utf-8")
    binary = tmp_path / "sim.vvp"
    sources = [str(tmp_path / "tb.v"), str(inserted.rtl), str(MODEL)]
    compiled = subprocess.run(
        ["iverilog", "-g2012", "-o", str(binary), "-s", "tb", *sources],
        capture_output=True,
        text=True,
    )
    assert compiled.returncode == 0, compiled.stderr
    out = subprocess.run(
        ["vvp", "-n", str(binary)], check=True, capture_output=True, text=True
    ).stdout
    assert "left 1 0 0" in out, out


# --- the flow ----------------------------------------------------------------------


@pytest.fixture(scope="module", params=["", CONTROLS], ids=["all", "memory+register"])
def flowed(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> tuple[Path, Any]:
    """The whole file, and without the controls (no setup program, TRST held
    active in the scan test)."""
    from faultflow.cli import main
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    skip_unless_boundary_warptap()
    tmp = tmp_path_factory.mktemp("shared_tap_flow")
    edit = _without(request.param) if request.param else (lambda text: text)
    spec = chip_copy(tmp, edit, insertion=INSERTION)
    base = tmp / "chip.ofs"
    base.write_text(
        f"[design]\ncell_lib = {CELL_MAP}\nliberty = {LIBERTY}\n\n[scan]\nchains = 4\n",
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


def _unregistered(tmp: Path) -> None:
    """The memory's read data reaches core's output through logic alone."""
    path = tmp / "rtl" / "core.v"
    text = path.read_text(encoding="utf-8")
    register = (
        "    always @(posedge clk or negedge rst_n)\n"
        "        if (!rst_n) rdata_q <= 8'h00;\n"
        "        else        rdata_q <= dout;\n"
    )
    declared = "output reg  [7:0] rdata_q"
    assert register in text and declared in text
    text = text.replace(register, "    assign rdata_q = dout & {8{rst_n}};\n")
    path.write_text(text.replace(declared, "output wire [7:0] rdata_q"), "utf-8")


def test_on_the_x_engine_jtag_grades_a_memory_output_on_a_pin(
    tmp_path: Path,
) -> None:
    """Two-valued, a memory output reaching a pin through logic is refused. On the
    X engine it is unknown there: SAMPLE's bits of it are compared nowhere, and the
    register is graded."""
    from faultflow.cli import main
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    skip_unless_boundary_warptap()
    spec = chip_copy(tmp_path, rtl_edit=_unregistered, insertion=INSERTION)
    base = tmp_path / "chip.ofs"
    base.write_text(
        f"[design]\ncell_lib = {CELL_MAP}\nliberty = {LIBERTY}\n\n[scan]\nchains = 4\n"
        "\n[simulation]\nengine = x\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    insert_command(spec, TOP, out, base)
    ofs = out / f"{TOP}_mbist.ofs"
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(out)
        for step in (["init"], ["scan"], ["scan-check"], ["sim", "--scan"], ["jtag"]):
            assert main([*step, "--top", TOP, "-c", str(ofs)]) == 0, step
        cfg = load_config(ofs, TOP)
        report = json.loads(cfg.coverage_json_path.read_text(encoding="utf-8"))
    assert report["jtag"]["detected"] > 0
    assert report["combined"]["detected"] > report["summary"]["detected"]
    # The memory's read data is unknown, not 0: some faults only possibly show.
    assert report["jtag"]["possible"] > 0


def test_every_credited_fault_reproduces_in_the_full_protocol(
    flowed: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    out, cfg = flowed
    monkeypatch.chdir(out)
    assert credit_not_reproduced(cfg, out / "patterns.json") == []


def test_its_patterns_unload_on_real_cells(
    flowed: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    out, cfg = flowed
    monkeypatch.chdir(out)
    assert replay_on_cells(cfg, out / "patterns.json", out / "replay") == []


def test_jtag_grades_the_register_and_the_network(
    flowed: tuple[Path, Any],
) -> None:
    out, cfg = flowed
    path = cfg.coverage_json_path
    report = json.loads(
        (path if path.is_absolute() else out / path).read_text(encoding="utf-8")
    )
    graded = report["graded_by"]["jtag"]
    assert graded["graded"] and graded["faults"] == report["summary"]["excluded_jtag"]
    db = cfg.db_path if cfg.db_path.is_absolute() else out / cfg.db_path
    with sqlite3.connect(db) as conn:
        (run,) = conn.execute("SELECT MAX(id) FROM jtag_runs").fetchone()
        detected = {
            (str(k), str(t).lower())
            for k, t in conn.execute(
                "SELECT f.fault_site_key, f.fault_type FROM jtag_detections d "
                "JOIN faults f ON f.id = d.fault_id WHERE d.run_id = ?",
                (run,),
            )
        }
    sites = Sites(cfg, TOP)
    owners = {
        sites.owner(k) or ""
        for k, t, _, exclusion in fault_rows(cfg, out)
        if exclusion == "jtag" and (k, t) in detected
    }
    assert any(o.startswith("warptap_bsr_") for o in owners), owners
    assert any(o.startswith("warptap_instr_") or "sib" in o for o in owners), owners


def test_the_collar_and_the_core_are_scan_graded(flowed: tuple[Path, Any]) -> None:
    """The shell's logic and the design's own are scan's, not the TAP's."""
    out, cfg = flowed
    sites = Sites(cfg, TOP)
    kept = [
        sites.cell(k)
        for k, _, status, exclusion in fault_rows(cfg, out)
        if exclusion == "none" and status.lower() == "detected"
    ]
    assert any("u_collar" in c for c in kept), sorted(set(kept))[:20]
