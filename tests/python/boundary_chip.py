"""The access chip with a boundary-scan register (``boundary_scan`` in the insertion
file), run through the whole flow, for the boundary-scan tests: mbist-insert -c, init,
scan, scan-check, sim --scan and ff.py jtag. Helpers to classify its fault sites by the
instance they belong to."""

from __future__ import annotations

import inspect
import json
import os
import re
import shutil
import sqlite3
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
    ["jtag"],
)
# A mode mux's instance: the boundary register's one cell on the functional path.
MODE_MUX = re.compile(r"^warptap_bsr_\d+_mode$")


def skip_unless_boundary_warptap() -> None:
    """Skip unless warptap can build a two-state boundary register with cells on its
    clocks."""
    skip_unless_warptap("warptap.tap_integrity")
    from warptap.bsr_plan import build_bsr_plan  # type: ignore[import-not-found]

    if "observe_clocks" in inspect.signature(build_bsr_plan).parameters:
        return
    message = "needs warptap with two-state boundary registers and clock cells"
    if os.environ.get("FAULTFLOW_REQUIRE_BOUNDARY") == "1":
        pytest.fail(message)
    pytest.skip(message)


def skip_unless_inout_warptap() -> None:
    """Skip unless warptap's two-state register also serves an inout pad."""
    skip_unless_boundary_warptap()
    from warptap import bsr_model  # type: ignore[import-not-found]

    if hasattr(bsr_model.TwoStateBoundaryRegister, "set_pad"):
        return
    message = "needs warptap with inout pads in its two-state boundary register"
    if os.environ.get("FAULTFLOW_REQUIRE_BOUNDARY") == "1":
        pytest.fail(message)
    pytest.skip(message)


def skip_unless_tools() -> None:
    from faultflow.runner.runner import _load_core

    if shutil.which("yosys") is None:
        pytest.skip("needs Yosys on PATH")
    if _load_core() is None:
        pytest.skip("needs the C++ core")
    skip_unless_boundary_warptap()


def run(out: Path, ofs: Path, steps: tuple[list[str], ...]) -> None:
    from faultflow.cli import main

    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(out)
        for step in steps:
            assert main([*step, "--top", TOP, "-c", str(ofs)]) == 0, step


_SHARED: dict[str, tuple[Path, Any]] = {}


def shared_flow(
    tmp_path_factory: pytest.TempPathFactory, insertion: str
) -> tuple[Path, Any]:
    """:func:`flow` of ``insertion``, run once for the whole test session: the tests
    that share it read its results, and re-run only ``jtag`` on them."""
    if insertion not in _SHARED:
        _SHARED[insertion] = flow(tmp_path_factory, insertion)
    return _SHARED[insertion]


def flow(
    tmp_path_factory: pytest.TempPathFactory,
    insertion: str,
    steps=STEPS,
    extra: str = "",
) -> tuple[Path, Any]:
    """Insert ``insertion`` (a file of the access chip) and run ``steps``; returns the
    output directory and the chip's config. ``extra``: more of its base config."""
    from faultflow.mbist.insert import insert_command

    skip_unless_tools()
    tmp = tmp_path_factory.mktemp("boundary")
    shutil.copytree(CHIP, tmp / "chip")
    base = tmp / "chip.ofs"
    base.write_text(
        f"[design]\ncell_lib = {CELL_MAP}\nliberty = {LIBERTY}\n\n[scan]\nchains = 2\n"
        f"{extra}",
        encoding="utf-8",
    )
    out = tmp / "out"
    insert_command(tmp / "chip" / insertion, TOP, out, base)
    ofs = out / f"{TOP}_mbist.ofs"
    run(out, ofs, steps)
    return out, load_config(ofs, TOP)


def scanned_module(cfg: Any, top: str = TOP) -> dict[str, Any]:
    """The netlist the scan campaign's fault sites name."""
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    data = json.loads(Path(manifest["generic_json"]).read_text(encoding="utf-8"))
    return dict(data["modules"][top])


def fault_rows(cfg: Any, out: Path) -> list[tuple[str, str, str, str]]:
    """(site key, fault type, status, exclusion) of every uncollapsed fault of the
    latest scan campaign."""
    db = cfg.db_path if cfg.db_path.is_absolute() else out / cfg.db_path
    with sqlite3.connect(db) as conn:
        (campaign,) = conn.execute(
            "SELECT MAX(id) FROM campaigns WHERE campaign_type = 'scan'"
        ).fetchone()
        return [
            (str(k), str(t).lower(), str(s), str(e))
            for k, t, s, e in conn.execute(
                "SELECT fault_site_key, fault_type, status, exclusion FROM faults "
                "WHERE campaign_id = ? AND collapsed_into IS NULL",
                (campaign,),
            )
        ]


class Sites:
    """Which instance each fault site of the scanned netlist belongs to: a branch to its
    consumer, a stem to its net's driver."""

    def __init__(self, cfg: Any, top: str = TOP) -> None:
        from faultflow.control_trace import Netlist
        from faultflow.scan.cell_map import resolve_scan_cell_map

        self.module = scanned_module(cfg, top)
        cell_map = json.loads(
            Path(resolve_scan_cell_map(cfg)).read_text(encoding="utf-8")
        )
        self.netlist = Netlist(self.module, cell_map)

    def instance(self, cell: str) -> str:
        """``warptap_bsr_3__x`` -> ``warptap_bsr_3``."""
        return cell.split("__", 1)[0]

    def cell(self, site_key: str) -> str:
        """The cell a site is on: a branch's consumer, a stem's driver ("" for a
        port's)."""
        if ":branch:" in site_key:
            return site_key.split(":branch:", 1)[1].rsplit(":", 1)[0]
        driver = self.netlist.drivers.get(int(site_key.split(":")[1]))
        return "" if driver is None else str(driver[0])

    def owner(self, site_key: str) -> str | None:
        """The warptap instance a site belongs to, or None (the chip's own)."""
        consumer = self.cell(site_key)
        if not consumer.startswith("warptap_"):
            return None
        return self.instance(consumer)

    def net_of(self, site_key: str) -> int:
        return int(site_key.split(":")[1])
