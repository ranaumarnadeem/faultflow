"""The compression bypass behind the TAP: an exported control.

``controls: [{port: comp_bypass, value: 0, export: true}]`` names a port the design
doesn't have. mbist-insert gives it a WRITE TDR like any control, and the inserted chip
an output port the TDR drives, for the wrapper scan-compress generates around it:
``[compression] bypass_port`` names it, the chains' head muxes read it, and the chip a
tester connects to has no bypass pin.

- Two setup programs: ``<top>_access_setup.json`` leaves it at its value (0, through the
  decompressor), ``<top>_access_setup_comp_bypass.json`` at 1; a run takes its own, and
  one that leaves the bit at the other value is refused.
- Compressed and bypass patterns replay on the composed chip after their program, every
  credit detected on the chip itself, and the bypass grades as with a pin.
- The TDR is a test instrument: ff.py jtag grades it, scan never does.
- The structural checks hold the decompressor to the very core cell that drives the
  port: any other driver of the muxes fails."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from faultflow.config import load_config
from mbist_chip import LIBERTY, ROOT
from scan_credit import (
    chip_credit_not_reproduced,
    compressed_credit_not_reproduced,
    credit_not_reproduced,
)
from scan_replay import replay_on_cells
from warptap_helpers import skip_unless_warptap

CELL_MAP = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
CHIP = ROOT / "tests/fixtures/access_chip"
TOP = "access_top"
PORT = "comp_bypass"
EXPORT = "  - {port: comp_bypass, value: 0, export: true}\n"

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("yosys") is None, reason="needs Yosys on PATH"),
]


def _main(directory: Path, ofs: Path, step: list[str]) -> int:
    from faultflow.cli import main

    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(directory)
        try:
            return main([*step, "--top", TOP, "-c", str(ofs)])
        except SystemExit as exit_:  # an error argparse reports
            return int(exit_.code or 0)


def _inserted(tmp: Path, control: str) -> tuple[Path, Path]:
    """The access chip with `control` beside its own controls, inserted: the output
    directory and the .ofs, its [compression] and [compaction] on."""
    from faultflow.mbist.insert import insert_command

    shutil.copytree(CHIP, tmp / "chip")
    spec = tmp / "chip/access.yml"
    spec.write_text(spec.read_text(encoding="utf-8") + control, encoding="utf-8")
    base = tmp / "chip.ofs"
    base.write_text(
        f"[design]\ncell_lib = {CELL_MAP}\nliberty = {LIBERTY}\n\n[scan]\nchains = 2\n"
        "\n[compression]\nenabled = true\nchannels = 2\nbypass = true\n"
        "\n[compaction]\nenabled = true\nchannels = 1\n",
        encoding="utf-8",
    )
    out = tmp / "out"
    insert_command(spec, TOP, out, base)
    return out, out / f"{TOP}_mbist.ofs"


class Flow:
    def __init__(self, tmp: Path, control: str) -> None:
        self.out, self.ofs = _inserted(tmp, control)
        self.patterns = {kind: self.out / f"{kind}.json" for kind in ("comp", "byp")}
        steps = [["init"], ["scan"], ["scan-check"], ["scan-compress"]]
        steps += [
            ["scan-compact"],
            ["sim", "--scan", "--export-patterns", str(self.patterns["comp"])],
            ["sim", "--scan", "--bypass", "--export-patterns"]
            + [str(self.patterns["byp"])],
            ["jtag"],
        ]
        for step in steps:
            assert _main(self.out, self.ofs, step) == 0, step
        with pytest.MonkeyPatch.context() as patch:
            patch.chdir(self.out)
            self.cfg = load_config(self.ofs, TOP)

    @property
    def manifest(self) -> dict[str, Any]:
        return dict(json.loads(self.cfg.scan_manifest_path.read_text("utf-8")))

    def module(self, key: str, top: str) -> dict[str, Any]:
        entry = self.manifest["compaction"] if key == "composed_json" else self.manifest
        data = json.loads(Path(str(entry[key])).read_text(encoding="utf-8"))
        return dict(data["modules"][top])

    def load(self, kind: str) -> list[dict[str, Any]]:
        return list(json.loads(self.patterns[kind].read_text(encoding="utf-8")))

    def totals(self, campaign: str) -> dict[tuple[str, str, int], int]:
        """(status, fault type, hold_unresolved) -> the uncollapsed faults the latest
        such campaign grades: detected or left undetected. (What it proves redundant
        is the network's dead logic, which one more TDR adds to.)"""
        with sqlite3.connect(self.cfg.db_path) as conn:
            return {
                (str(s), str(t), int(h)): int(n)
                for s, t, h, n in conn.execute(
                    "SELECT status, fault_type, hold_unresolved, COUNT(*) FROM faults "
                    "WHERE campaign_id = (SELECT MAX(id) FROM campaigns WHERE "
                    "campaign_type = ?) AND exclusion = 'none' AND collapsed_into IS "
                    "NULL AND status IN ('detected', 'undetected') "
                    "GROUP BY status, fault_type, hold_unresolved",
                    (campaign,),
                )
            }


@pytest.fixture(scope="module")
def flow(tmp_path_factory: pytest.TempPathFactory) -> Flow:
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    skip_unless_warptap("warptap.tap_integrity")
    return Flow(tmp_path_factory.mktemp("bypass_control"), EXPORT)


@pytest.fixture(scope="module")
def pinned(tmp_path_factory: pytest.TempPathFactory) -> Flow:
    """The same chip with the bypass as a pin of the composed chip."""
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    skip_unless_warptap("warptap.tap_integrity")
    return Flow(tmp_path_factory.mktemp("bypass_pin"), "")


def test_the_chip_has_no_bypass_pin(flow: Flow) -> None:
    manifest = flow.manifest
    core = flow.module("generic_json", TOP)
    assert core["ports"][PORT]["direction"] == "output"
    composed = flow.module("composed_json", f"{TOP}_compacted")
    assert PORT not in composed["ports"]
    assert {"tck", "tms", "tdi", "trst_n", "tdo"} <= set(composed["ports"])
    compression = manifest["compression"]
    assert compression["bypass"]["select"] == PORT
    driver = compression["core_select"]
    assert core["cells"][driver["cell"]]["connections"][driver["pin"]] == (
        core["ports"][PORT]["bits"]
    )
    for entry in (compression, manifest["compaction"]):
        assert entry["structural_check"]["status"] == "PASS", entry


def test_the_insertion_wires_the_config_and_writes_both_programs(flow: Flow) -> None:
    report = json.loads((flow.out / "insertion.json").read_text(encoding="utf-8"))
    assert report["controls"][-1] == {"port": PORT, "value": 0, "export": True}
    setup = Path(report["jtag"]["setup"])
    bypass = Path(report["jtag"]["mode_setups"][PORT])
    assert bypass.name == f"{TOP}_access_setup_{PORT}.json"
    cfg = flow.cfg
    assert cfg.compression.bypass and cfg.compression.bypass_port == PORT
    assert cfg.scan.test_setup == setup.resolve()
    assert cfg.compression.bypass_setup == bypass.resolve()
    assert setup.read_text("utf-8") != bypass.read_text("utf-8")
    pdl = Path(report["jtag"]["access_pdl"]).read_text(encoding="utf-8")
    assert "iProc set_controls {}" in pdl
    assert f"iProc set_controls_{PORT} {{}}" in pdl


def test_both_kinds_of_pattern_replay_after_their_own_program(
    flow: Flow, tmp_path: Path
) -> None:
    from faultflow.runner.runner import _load_core
    from faultflow.scan.cell_map import resolve_scan_cell_map
    from faultflow.scan.chip_replay import replay_patterns

    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")
    comp, byp = flow.load("comp"), flow.load("byp")
    assert comp and byp
    assert all(p["channel_seqs"] and not p.get("access") for p in comp)
    assert all(p["access"] == "bypass" for p in byp)
    assert comp[0]["setup"] != byp[0]["setup"]
    for kind in ("comp", "byp"):
        assert replay_on_cells(flow.cfg, flow.patterns[kind], tmp_path / kind) == []
        for overlap in (False, True):
            assert (
                replay_patterns(
                    _load_core(),
                    flow.manifest,
                    flow.load(kind),
                    resolve_scan_cell_map(flow.cfg),
                    overlap=overlap,
                )
                == []
            ), (kind, overlap)
    # The program is what opens the bypass: with the other one they don't replay.
    wrong = tmp_path / "wrong.json"
    wrong.write_text(
        json.dumps([{**p, "setup": comp[0]["setup"]} for p in byp]), encoding="utf-8"
    )
    assert replay_on_cells(flow.cfg, wrong, tmp_path / "wrong") != []


def test_every_credit_holds_on_the_chip_itself(flow: Flow) -> None:
    comp, byp = flow.patterns["comp"], flow.patterns["byp"]
    assert credit_not_reproduced(flow.cfg, comp) == []
    assert compressed_credit_not_reproduced(flow.cfg, comp) == {
        "not_reproduced": [],
        "golden": [],
    }
    assert credit_not_reproduced(flow.cfg, byp, campaign_type="scan_bypass") == []
    assert chip_credit_not_reproduced(flow.cfg, byp, "scan_bypass") == []


def test_the_logic_grades_as_with_a_bypass_pin(flow: Flow, pinned: Flow) -> None:
    """Both runs: scan detects and leaves the same faults, type by type, as when the
    bypass is a pin; only test-access faults are added."""
    composed = pinned.module("composed_json", f"{TOP}_compacted")
    assert composed["ports"][PORT]["direction"] == "input"
    for campaign in ("scan", "scan_bypass"):
        totals = flow.totals(campaign)
        assert totals == pinned.totals(campaign), campaign
        assert any(status == "detected" for status, _, _ in totals)


def test_jtag_grades_the_bit_scan_leaves_it(flow: Flow) -> None:
    """Every fault on the port's net is JTAG's, and the integrity program -- which
    writes the TDR and reads it back -- detects both stuck-ats of the bit."""
    (net,) = flow.module("generic_json", TOP)["ports"][PORT]["bits"]
    with sqlite3.connect(flow.cfg.db_path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, fault_site_key, exclusion FROM faults WHERE campaign_id = "
            "(SELECT MAX(id) FROM campaigns WHERE campaign_type = 'scan') "
            "AND collapsed_into IS NULL AND fault_site_key LIKE ?",
            (f"net:{net}:%",),
        ).fetchall()
        assert rows and {str(r["exclusion"]) for r in rows} == {"jtag"}
        from faultflow.jtag.store import detected_fault_ids, latest_run

        campaign = conn.execute(
            "SELECT MAX(id) FROM campaigns WHERE campaign_type = 'scan'"
        ).fetchone()[0]
        run = latest_run(conn, campaign)
        assert run is not None
        found = detected_fault_ids(conn, int(run["id"]))
    stem = {int(r["id"]) for r in rows if str(r["fault_site_key"]).endswith(":stem")}
    assert len(stem) == 2 and stem <= set(found)


@pytest.mark.parametrize(
    "swap,flags,said",
    [
        # The compressed run with the program that opens the bypass.
        ("test_setup", [], "leaves comp_bypass at 1"),
        # The bypass run with the one that leaves it closed, and with none.
        ("bypass_setup", ["--bypass"], "leaves comp_bypass at 0"),
        ("", ["--bypass"], "[compression] bypass_setup"),
    ],
)
def test_a_program_for_the_other_mode_is_refused(
    flow: Flow,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    swap: str,
    flags: list[str],
    said: str,
) -> None:
    cfg = flow.cfg
    closed, opened = str(cfg.scan.test_setup), str(cfg.compression.bypass_setup)
    text = flow.ofs.read_text(encoding="utf-8")
    if swap == "test_setup":
        text = text.replace(closed, opened)
    elif swap == "bypass_setup":
        text = text.replace(f"bypass_setup = {opened}", f"bypass_setup = {closed}")
    else:
        text = text.replace(f"bypass_setup = {opened}\n", "")
    ofs = tmp_path / "wrong.ofs"
    ofs.write_text(text, encoding="utf-8")
    capsys.readouterr()
    assert _main(flow.out, ofs, ["sim", "--scan", *flags]) != 0
    assert said in capsys.readouterr().err


def test_the_check_wants_the_tdr_itself_at_the_muxes(
    flow: Flow, tmp_path: Path
) -> None:
    """A composed netlist whose muxes read another core net -- a functional output,
    say -- fails both checks, though the core drives that net too."""
    from faultflow.scan.cell_map import resolve_scan_cell_map
    from faultflow.scan.compaction_checks import check_compaction_structure
    from faultflow.scan.decompressor_check import check_composed_decompressor

    manifest = flow.manifest
    entry = manifest["compaction"]
    data = json.loads(Path(str(entry["composed_json"])).read_text(encoding="utf-8"))
    module = data["modules"][entry["composed_top"]]
    (select,) = module["netnames"][PORT]["bits"]
    (other,) = module["ports"]["y"]["bits"]
    changed = 0
    for name, cell in module["cells"].items():
        if name.startswith("core_inst__"):
            continue
        for pin, bits in cell["connections"].items():
            if bits == [select] and pin not in ("X", "Y"):  # the glue's inputs
                cell["connections"][pin] = [other]
                changed += 1
    assert changed
    tampered = tmp_path / "tampered.json"
    tampered.write_text(json.dumps(data), encoding="utf-8")
    compression = {
        **manifest["compression"],
        "composed_json": str(tampered),
        "composed_top": entry["composed_top"],
    }
    broken = {
        **manifest,
        "compression": compression,
        "compaction": {**entry, "composed_json": str(tampered)},
    }
    cells = resolve_scan_cell_map(flow.cfg)
    assert check_composed_decompressor(broken, cells).errors
    assert not check_compaction_structure(manifest, cells).errors


def test_an_exported_control_is_one_new_bit(tmp_path: Path) -> None:
    """Refused: a port the design has, and a value wider than the bit."""
    from faultflow.mbist.netlist import InsertError
    from faultflow.mbist.spec import MbistSpecError

    skip_unless_warptap("warptap.tap_integrity")
    with pytest.raises(InsertError, match="already has a port 'd'"):
        _inserted(tmp_path / "taken", "  - {port: d, value: 0, export: true}\n")
    with pytest.raises(MbistSpecError, match="one bit"):
        _inserted(tmp_path / "wide", "  - {port: byp, value: 2, export: true}\n")
    with pytest.raises(MbistSpecError, match="export must be true or false"):
        _inserted(tmp_path / "odd", "  - {port: byp, value: 0, export: 3}\n")


def test_an_ordinary_output_is_no_bypass(
    flow: Flow, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """bypass_port naming a functional output: refused, or the chip would lose it."""
    work = tmp_path / "out"
    shutil.copytree(flow.out, work)
    text = flow.ofs.read_text(encoding="utf-8").replace(str(flow.out), str(work))
    ofs = work / "wrong.ofs"
    ofs.write_text(text.replace(f"bypass_port = {PORT}", "bypass_port = y"), "utf-8")
    manifest = work / flow.cfg.scan_manifest_path.relative_to(flow.out)
    manifest.write_text(
        manifest.read_text("utf-8").replace(str(flow.out), str(work)), "utf-8"
    )
    capsys.readouterr()
    assert _main(work, ofs, ["scan-compress"]) != 0
    said = capsys.readouterr().err
    assert "y is an output of the design, but no control behind its TAP" in said


def test_the_exported_bypass_starts_closed(tmp_path: Path) -> None:
    """Its value is what the ordinary program writes: 1 would open the bypass for the
    compressed patterns."""
    from faultflow.mbist.netlist import InsertError

    skip_unless_warptap("warptap.tap_integrity")
    with pytest.raises(InsertError, match="comp_bypass is the compression bypass"):
        _inserted(tmp_path, "  - {port: comp_bypass, value: 1, export: true}\n")


def test_an_exported_control_beside_a_boundary_register(tmp_path: Path) -> None:
    """It is no pin of the chip: the BSDL doesn't list it, the register has no cell."""
    skip_unless_warptap("warptap.tap_integrity")
    out, _ = _inserted(tmp_path, EXPORT + "boundary_scan: {clocks: [clk]}\n")
    bsdl = (out / f"{TOP}_mbist.bsd").read_text(encoding="utf-8")
    assert "BOUNDARY_REGISTER" in bsdl and PORT not in bsdl
    rtl = (out / f"{TOP}_mbist.v").read_text(encoding="utf-8")
    assert f"output {PORT};" in rtl


def test_insert_tap_takes_an_exported_control(tmp_path: Path) -> None:
    from faultflow.cli import _parser
    from faultflow.mbist.tap import insertion_file

    args = _parser().parse_args(
        ["insert-tap", "--top", TOP, "--source", "chip.v", "--reset", "rst_n"]
        + ["--tck-max-mhz", "10", "--control", "test_mode=1"]
        + ["--export-control", "comp_bypass=0"]
    )
    assert insertion_file(args)["controls"] == [
        {"port": "test_mode", "value": "1"},
        {"port": PORT, "value": "0", "export": True},
    ]
