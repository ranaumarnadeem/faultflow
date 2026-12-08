"""The boundary register observes the clock and reset pins too: a BC_4 cell on the
clock, an input cell on the chip reset. The wire from each pin into its cell is the
register's, graded by ``ff.py jtag``; the pin itself stays the clock's or reset's.
The program only moves the clock while the reset holds the chip."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from boundary_chip import Sites, fault_rows, flow, shared_flow

pytestmark = pytest.mark.integration


@pytest.fixture(
    scope="module",
    params=["boundary.yml", "boundary_controls.yml"],
    ids=["bsr", "both"],
)
def flowed(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> tuple[Path, Any]:
    return shared_flow(tmp_path_factory, request.param)


def _cell_of(out: Path, port: str) -> dict[str, Any]:
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    cells = manifest["test_access"]["boundary_register"]["cells"]
    (cell,) = [c for c in cells if c["port"] == port]
    return dict(cell)


def _pin_net(sites: Sites, port: str) -> int:
    (net,) = sites.module["ports"][port]["bits"]
    return int(net)


def _into_cell(
    sites: Sites, rows: list[tuple[str, str, str, str]], net: int, instance: str
) -> list[tuple[str, str, str, str]]:
    """The faults on the branches from ``net`` into the boundary cell ``instance``."""
    prefix = f"net:{net}:branch:"
    return [
        r
        for r in rows
        if r[0].startswith(prefix) and sites.instance(r[0][len(prefix) :]) == instance
    ]


def _detections(cfg: Any, out: Path) -> set[tuple[str, str]]:
    db = cfg.db_path if cfg.db_path.is_absolute() else out / cfg.db_path
    with sqlite3.connect(db) as conn:
        (run,) = conn.execute("SELECT MAX(id) FROM jtag_runs").fetchone()
        return {
            (str(k), str(t).lower())
            for k, t in conn.execute(
                "SELECT f.fault_site_key, f.fault_type FROM jtag_detections d "
                "JOIN faults f ON f.id = d.fault_id WHERE d.run_id = ?",
                (run,),
            )
        }


def test_every_pin_has_a_cell(flowed: tuple[Path, Any]) -> None:
    out, _ = flowed
    report = json.loads((out / "insertion.json").read_text(encoding="utf-8"))
    assert report["boundary_scan"]["without_cell"] == []
    clock, reset = _cell_of(out, "clk"), _cell_of(out, "rst_n")
    assert (clock["cell_type"], clock["function"]) == ("BC_4", "clock")
    assert reset["function"] == "input"
    bsdl = (out / "access_top_mbist.bsd").read_text(encoding="utf-8")
    assert "(BC_4, clk, clock, X)" in bsdl


@pytest.mark.parametrize(("port", "stem"), [("clk", "clock"), ("rst_n", "reset")])
def test_the_wire_into_the_cell_is_jtags(
    flowed: tuple[Path, Any], port: str, stem: str
) -> None:
    out, cfg = flowed
    sites = Sites(cfg)
    rows = fault_rows(cfg, out)
    net = _pin_net(sites, port)
    branch = _into_cell(sites, rows, net, _cell_of(out, port)["instance"])
    assert {r[1] for r in branch} == {"sa0", "sa1"}, branch
    assert all(r[3] == "jtag" for r in branch), branch
    on_stem = [r for r in rows if r[0] == f"net:{net}:stem"]
    assert on_stem and all(r[3] == stem for r in on_stem), on_stem


@pytest.mark.parametrize("port", ["clk", "rst_n"])
def test_jtag_detects_both_stuck_ats_into_the_cell(
    flowed: tuple[Path, Any], port: str
) -> None:
    out, cfg = flowed
    sites = Sites(cfg)
    net = _pin_net(sites, port)
    branch = _into_cell(
        sites, fault_rows(cfg, out), net, _cell_of(out, port)["instance"]
    )
    detected = _detections(cfg, out)
    assert branch and {(r[0], r[1]) for r in branch} <= detected


def test_a_chip_whose_reset_is_excluded_still_grades(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """With no cell on the reset the program can't hold the chip while a clock moves,
    so the clock gets no cell, and ``ff.py jtag`` runs the program it generates."""
    out, _ = flow(tmp_path_factory, "boundary_reset_excluded.yml")
    report = json.loads((out / "insertion.json").read_text(encoding="utf-8"))
    assert sorted(report["boundary_scan"]["without_cell"]) == ["clk", "rst_n"]


def test_a_program_that_clocks_the_chip_out_of_reset_is_refused(
    flowed: tuple[Path, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from faultflow.jtag.command import run_jtag
    from faultflow.jtag.grade import JtagGradeError

    out, cfg = flowed
    monkeypatch.chdir(out)
    exported = tmp_path / "program.json"
    run_jtag(cfg, export=exported, force=True)
    data = json.loads(exported.read_text(encoding="utf-8"))
    columns = {p["port"]: p for p in data["pins"] if p["direction"] == "input"}
    reset = columns["rst_n"]["value"]
    # Pulse the clock in a period where the reset is released.
    period = next(k for k in range(len(reset) - 1) if reset[k : k + 2] == "11")
    clock = columns["clk"]["value"]
    columns["clk"]["value"] = clock[:period] + "1" + clock[period + 1 :]
    edited = tmp_path / "edited.json"
    edited.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(JtagGradeError, match="clk.*reset"):
        run_jtag(cfg, program_path=edited, force=True)
