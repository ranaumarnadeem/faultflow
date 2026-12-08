"""Static controls behind a TAP, through the whole flow: mbist-insert -c with controls,
then init, scan, scan-check, sim --scan and ff.py jtag from the .ofs it wrote.

The test setup program loads the control TDRs (test_mode = 1, sel = 2) through the TAP
before every scan pattern; scan holds TRST inactive and TCK at 0, ties each TDR at its
value, and credits the chip's logic as if the controls were pins held at those values.
The TAP, the network and the TDRs are test instruments: ff.py jtag grades them."""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from faultflow.config import load_config
from mbist_chip import LIBERTY, ROOT
from warptap_helpers import skip_unless_warptap

CELL_MAP = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
CHIP = ROOT / "tests/fixtures/access_chip"
TOP = "access_top"
STEPS = (
    ["init"],
    ["scan"],
    ["scan-check"],
    ["sim", "--scan", "--export-patterns", "patterns.json"],
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("yosys") is None, reason="needs Yosys on PATH"),
]


def _run(out: Path, ofs: Path, steps: tuple[list[str], ...]) -> None:
    from faultflow.cli import main

    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(out)
        for step in steps:
            assert main([*step, "--top", TOP, "-c", str(ofs)]) == 0, step


@pytest.fixture(scope="module")
def flowed(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Any]:
    from faultflow.mbist.insert import insert_command
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    skip_unless_warptap("warptap.tap_integrity")
    tmp = tmp_path_factory.mktemp("static_control")
    shutil.copytree(CHIP, tmp / "chip")
    base = tmp / "chip.ofs"
    base.write_text(
        f"[design]\ncell_lib = {CELL_MAP}\nliberty = {LIBERTY}\n\n[scan]\nchains = 2\n",
        encoding="utf-8",
    )
    out = tmp / "out"
    insert_command(tmp / "chip/access.yml", TOP, out, base)
    ofs = out / f"{TOP}_mbist.ofs"
    _run(out, ofs, (*STEPS, ["jtag"]))
    return out, load_config(ofs, TOP)


@pytest.fixture(scope="module")
def reference(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Any]:
    """The same logic with the controls as chip pins, held at the values the program
    writes: the design synthesized as it is, nothing inserted."""
    from faultflow.mbist.synth import synthesize_inserted
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    tmp = tmp_path_factory.mktemp("static_control_ref")
    rtl = tmp / "access_all.v"
    # The top with sel's two bits as ports of their own: a hold names single bits.
    rtl.write_text(
        (CHIP / "rtl/access_core.v").read_text(encoding="utf-8") + """
module access_top (
    input clk, input rst_n, input test_mode, input sel0, input sel1,
    input a, input b, input [3:0] d, output y, output z, output [3:0] q
);
    access_core u_core (
        .clk(clk), .rst_n(rst_n), .test_mode(test_mode), .sel({sel1, sel0}),
        .a(a), .b(b), .d(d), .y(y), .z(z), .q(q)
    );
endmodule
""",
        encoding="utf-8",
    )
    chip = synthesize_inserted(
        rtl, TOP, {}, libs=[], liberty=LIBERTY, workdir=tmp / "synth"
    )
    ofs = tmp / "ref.ofs"
    ofs.write_text(
        f"[design]\ncell_lib = {CELL_MAP}\nliberty = {LIBERTY}\n"
        f"netlist = {chip.composed_json}\noutput_root = {tmp / 'output'}\n\n"
        "[scan]\nchains = 2\nhold = rst_n:1, test_mode:1, sel0:0, sel1:1\n\n"
        "[clocks]\nports = clk\n",
        encoding="utf-8",
    )
    _run(tmp, ofs, STEPS)
    return tmp, load_config(ofs, TOP)


def _report(cfg: Any, out: Path) -> dict[str, Any]:
    path = cfg.coverage_json_path
    path = path if path.is_absolute() else out / path
    return dict(json.loads(path.read_text(encoding="utf-8")))


def _rows(cfg: Any, out: Path) -> list[tuple[str, str, str, int, str]]:
    """(site key, fault type, status, hold_unresolved, exclusion) of every
    uncollapsed fault of the latest scan campaign."""
    db = cfg.db_path if cfg.db_path.is_absolute() else out / cfg.db_path
    with sqlite3.connect(db) as conn:
        (campaign,) = conn.execute(
            "SELECT MAX(id) FROM campaigns WHERE campaign_type = 'scan'"
        ).fetchone()
        return [
            (str(k), str(t).lower(), str(s), int(h), str(e))
            for k, t, s, h, e in conn.execute(
                "SELECT fault_site_key, fault_type, status, hold_unresolved, "
                "exclusion FROM faults WHERE campaign_id = ? "
                "AND collapsed_into IS NULL",
                (campaign,),
            )
        ]


def _nets(cfg: Any, ports: tuple[str, ...]) -> set[int]:
    """The nets of `ports` in the scanned netlist."""
    module = json.loads(cfg.scan_json_path.read_text(encoding="utf-8"))["modules"][TOP]
    nets = set()
    for name in ports:
        entry = module["ports"].get(name)
        bits = entry["bits"] if entry else module["netnames"][name]["bits"]
        nets |= {b for b in bits if isinstance(b, int)}
    return nets


def _on(rows: list[tuple[str, str, str, int, str]], nets: set[int]) -> list[Any]:
    """The rows of faults on `nets`: their stems and every branch."""
    return [
        row
        for row in rows
        if any(row[0].startswith((f"net:{n}:stem", f"net:{n}:branch:")) for n in nets)
    ]


def test_scan_credits_nothing_the_full_protocol_does_not_reproduce(
    flowed: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from scan_credit import credit_not_reproduced

    out, cfg = flowed
    monkeypatch.chdir(out)
    assert credit_not_reproduced(cfg, out / "patterns.json") == []


def test_its_patterns_replay_on_real_cells_after_the_program(
    flowed: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replayed on the scanned chip's sky130 cells -- the TAP and the TDRs among
    them, the setup program played through the TAP's pins before the patterns -- every
    pattern unloads what FaultFlow expects, which it does only if each TDR holds the
    value the program wrote (the controls steer the logic the patterns test)."""
    from scan_replay import replay_on_cells

    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")
    out, cfg = flowed
    monkeypatch.chdir(out)
    assert replay_on_cells(cfg, out / "patterns.json", out / "replay") == []


def test_the_logic_is_graded_as_with_the_controls_held_as_pins(
    flowed: tuple[Path, Any], reference: tuple[Path, Any]
) -> None:
    """The same chip with test_mode, sel[0] and sel[1] as pins held at the program's
    values: every fault scan grades in the logic gets the same verdict -- the chip with
    TDRs grades exactly what the pin-held one does, bar the control nets' own faults
    (stems and branches), which are test access: the reference grades them, JTAG does
    here. What else scan keeps is the TAP's dead logic, redundant."""
    out, cfg = flowed
    ref_out, ref_cfg = reference
    ours, theirs = _rows(cfg, out), _rows(ref_cfg, ref_out)
    control = _nets(ref_cfg, ("test_mode", "sel0", "sel1"))
    assert control
    mine = [r for r in ours if r[4] == "none"]
    graded = [r for r in theirs if r[4] == "none"]
    rest = [r for r in graded if r not in _on(graded, control)]
    # Detected and hold-unresolved faults: the same count, fault type by fault type.
    for status in ("detected", "undetected"):
        assert Counter(r[1] for r in mine if r[2] == status) == Counter(
            r[1] for r in rest if r[2] == status
        ), status
    assert sum(r[3] for r in mine) == sum(r[3] for r in rest) > 0
    assert not [r for r in theirs if r[2] == "redundant"]
    # The redundant ones: logic inside the network that reads nothing.
    redundant = [r for r in mine if r[2] == "redundant"]
    assert redundant
    assert all(
        "warptap_" in r[0] or r[0].endswith(":stem") for r in redundant
    ), redundant
    # The control nets' faults are the reference's own, graded there and JTAG's here.
    ours_control = _on(ours, _nets(cfg, ("test_mode", "sel")))
    assert ours_control and {r[4] for r in ours_control} == {"jtag"}
    assert len(_on(graded, control)) > 0


def test_scan_holds_the_tap_inactive_and_the_setup_program_is_the_chips(
    flowed: tuple[Path, Any],
) -> None:
    out, cfg = flowed
    text = (out / f"{TOP}_mbist.ofs").read_text(encoding="utf-8")
    assert "hold = rst_n:1, trst_n:1, tck:0" in text
    assert f"test_setup = {out / f'{TOP}_access_setup.json'}" in text
    assert cfg.scan.test_setup == out / f"{TOP}_access_setup.json"
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    nonscan = {ff["instance"] for ff in manifest["ineligible_ffs"]}
    assert nonscan and all(n.startswith("warptap_") for n in nonscan)
    scan_cells = {r["instance"] for c in manifest["chains"] for r in c["cell_records"]}
    assert len(scan_cells) == 5 and not any("warptap" in c for c in scan_cells)


def test_jtag_grades_the_network_scan_left_it(flowed: tuple[Path, Any]) -> None:
    out, cfg = flowed
    report = _report(cfg, out)
    summary, graded = report["summary"], report["graded_by"]
    assert graded["jtag"]["faults"] == summary["excluded_jtag"] > 0
    assert graded["jtag"]["graded"] and graded["jtag"]["detected"] > 0
    assert graded["scan"]["detected"] == summary["detected"]
    assert report["combined"]["detected"] > summary["detected"]
