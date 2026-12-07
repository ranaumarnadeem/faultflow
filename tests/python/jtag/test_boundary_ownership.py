"""A chip with a boundary-scan register through the scan flow: the register and the TAP
are test instruments scan ATPG never grades (``ff.py jtag`` does), while the mode muxes
on the output path -- the one part of the register the chip's own signals go through --
stay scan's. With the register alone, and with static controls as IJTAG TDRs on the
same TAP."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest

from boundary_chip import MODE_MUX, Sites, fault_rows, shared_flow

pytestmark = pytest.mark.integration


@pytest.fixture(
    scope="module",
    params=["boundary.yml", "boundary_controls.yml"],
    ids=["bsr", "both"],
)
def flowed(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> tuple[Path, Any, str]:
    out, cfg = shared_flow(tmp_path_factory, request.param)
    return out, cfg, request.param


def test_scan_never_grades_the_register_or_the_tap(
    flowed: tuple[Path, Any, str],
) -> None:
    out, cfg, _ = flowed
    sites = Sites(cfg)
    rows = fault_rows(cfg, out)
    owners = {sites.owner(r[0]) for r in rows}
    instruments = {o for o in owners if o is not None and not MODE_MUX.match(o)}
    assert {"warptap_tap_core", "warptap_bsr_decode", "warptap_bsr_0"} <= instruments
    # A fault of theirs is left to JTAG (or is the clock/reset policy's); the only ones
    # scan keeps are logic that reaches nothing at all, which it proves redundant.
    graded = [
        r
        for r in rows
        if sites.owner(r[0]) in instruments and r[3] == "none" and r[2] != "redundant"
    ]
    assert graded == []
    assert (
        sum(1 for r in rows if sites.owner(r[0]) in instruments and r[3] == "jtag") > 50
    )


def test_the_mode_muxes_functional_path_is_scans(flowed: tuple[Path, Any, str]) -> None:
    out, cfg, _ = flowed
    sites = Sites(cfg)
    rows = {(r[0], r[1]): r for r in fault_rows(cfg, out)}
    module = sites.module
    muxes = sorted(
        {
            sites.instance(name)
            for name in module["cells"]
            if MODE_MUX.match(sites.instance(name))
        }
    )
    outputs = {
        bit
        for port in module["ports"].values()
        if port["direction"] == "output"
        for bit in port["bits"]
    }
    # One mux per output bit of the chip as inserted: y, z and q[3:0].
    assert len(muxes) == 6
    for mux in muxes:
        cells = {n: c for n, c in module["cells"].items() if sites.instance(n) == mux}
        driven = {
            bit
            for name, cell in cells.items()
            for pin, bits in cell["connections"].items()
            if sites.netlist.direction(name, pin, sites.netlist.entry(name)) == "output"
            for bit in bits
        }
        pins = driven & outputs
        assert len(pins) == 1, mux
        (pin,) = pins
        # The pin's stem is observed by scan, and detected by it.
        stem = [r for key, r in rows.items() if key[0] == f"net:{pin}:stem"]
        assert stem and all(r[3] == "none" and r[2] == "detected" for r in stem), (
            mux,
            stem,
        )
        # The functional input is scan's too; what the TAP drives into the mux isn't.
        func: list[tuple[int, str, str]] = []
        test: list[tuple[int, str, str]] = []
        for name, cell in cells.items():
            for input_pin, bits in cell["connections"].items():
                if (
                    sites.netlist.direction(name, input_pin, sites.netlist.entry(name))
                    == "output"
                ):
                    continue
                for bit in bits:
                    if not isinstance(bit, int) or bit in driven:
                        continue
                    driver = sites.netlist.drivers.get(bit)
                    from_tap = driver is not None and driver[0].startswith("warptap_")
                    (test if from_tap else func).append((bit, name, input_pin))
        assert func and test, mux
        for bit, name, input_pin in func:
            keys = [k for k in rows if k[0] == f"net:{bit}:branch:{name}:{input_pin}"]
            keys = keys or [k for k in rows if k[0] == f"net:{bit}:stem"]
            assert keys and all(rows[k][3] == "none" for k in keys), (mux, input_pin)
        for bit, name, input_pin in test:
            keys = [k for k in rows if k[0] == f"net:{bit}:branch:{name}:{input_pin}"]
            assert all(rows[k][3] == "jtag" for k in keys), (mux, input_pin)


def test_scan_credits_nothing_the_full_protocol_does_not_reproduce(
    flowed: tuple[Path, Any, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from scan_credit import credit_not_reproduced

    out, cfg, _ = flowed
    monkeypatch.chdir(out)
    assert credit_not_reproduced(cfg, out / "patterns.json") == []


def test_its_patterns_replay_on_real_cells(
    flowed: tuple[Path, Any, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from scan_replay import replay_on_cells

    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")
    out, cfg, _ = flowed
    monkeypatch.chdir(out)
    assert replay_on_cells(cfg, out / "patterns.json", out / "replay") == []


def test_the_ofs_keeps_the_register_out_of_scan(flowed: tuple[Path, Any, str]) -> None:
    import json

    out, cfg, insertion = flowed
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    nonscan = {ff["instance"].split("__")[0] for ff in manifest["ineligible_ffs"]}
    assert {"warptap_bsr_0", "warptap_tap_core"} <= nonscan
    assert not any(MODE_MUX.match(i) for i in nonscan)
    scanned = {r["instance"] for c in manifest["chains"] for r in c["cell_records"]}
    assert scanned and not any("warptap" in c for c in scanned)
    text = (out / "access_top_mbist.ofs").read_text(encoding="utf-8")
    programmed = insertion == "boundary_controls.yml"
    assert f"trst_n:{int(programmed)}, tck:0" in text
