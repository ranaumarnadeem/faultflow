"""ff.py jtag grades the BIST run too, with the X engine: the inserted fixture chip
through mbist-insert -c, init, scan, scan-check, sim --scan and jtag.

mbist-insert writes the run as a program with clock runs; the memories' outputs are
unknown in the grade, so the bist_fail checks can't be verified there and credit
nothing. Every fault the run credits that scan doesn't is injected into the gate-level
netlist and replayed with the memory's simulation model."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from faultflow.config import load_config
from faultflow.control_trace import Netlist
from faultflow.integrations.autombist import load_autombist_manifest
from faultflow.jtag.program import load_program
from mbist_chip import LIBERTY, MODEL, ROOT, SKY130_MODELS, chip_copy
from warptap_helpers import skip_unless_warptap

CELL_MAP = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
TOP = "chip_top"

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        any(shutil.which(t) is None for t in ("yosys", "iverilog", "vvp")),
        reason="needs Yosys and Icarus Verilog on PATH",
    ),
]


def test_insert_writes_the_run_as_a_program(synthesized_jtag: Any) -> None:
    """The same TCK periods and clock runs as the vectors, behind a TRST and one
    edge into Run-Test/Idle; each memory's fail bit is marked as the memory's."""
    result, _ = synthesized_jtag
    assert result.bist_program is not None and result.manifest is not None
    access = load_autombist_manifest(result.manifest).test_access
    assert access is not None and access.bist_program is not None
    assert access.bist_program.resolve() == result.bist_program.resolve()
    program = load_program(result.bist_program)

    vectors = [
        [int(x) for x in line.split()]
        for line in result.vectors.read_text(encoding="utf-8").splitlines()
    ]
    tck = [v for v in vectors if v[0] == 0]
    assert program.trst_n == "001" + "1" * len(tck)
    assert program.tms == "110" + "".join(str(v[1]) for v in tck)
    assert program.tdi == "000" + "".join(str(v[2]) for v in tck)
    assert program.tdo == "000" + "".join(str(v[3]) for v in tck)
    assert program.care == "000" + "".join("1" if v[4] else "0" for v in tck)
    runs, period = [], 3
    for v in vectors:
        if v[0] == 1:
            runs.append((period, "clk", v[1]))
        else:
            period += 1
    assert [(r.before, r.clock, r.count) for r in program.runs] == runs
    marked = [i for i, bit in enumerate(program.memory) if bit == "1"]
    assert len(marked) == len(result.memories)
    assert all(program.care[i] == "1" and program.tdo[i] == "0" for i in marked)


def _flow(tmp_path_factory: pytest.TempPathFactory, engine: str) -> tuple[Path, Any]:
    from faultflow.cli import main
    from faultflow.mbist.insert import insert_command
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    skip_unless_warptap("warptap.tap_integrity")
    tmp = tmp_path_factory.mktemp(f"bist_grade_{engine}")
    spec = chip_copy(tmp, lambda t: t.replace("jtag: false", "jtag: {tck_max_mhz: 10}"))
    base = tmp / "chip.ofs"
    base.write_text(
        f"[design]\ncell_lib = {CELL_MAP}\nliberty = {LIBERTY}\n\n"
        f"[scan]\nchains = 8\n\n[simulation]\nengine = {engine}\n",
        encoding="utf-8",
    )
    out = tmp / "out"
    insert_command(spec, TOP, out, base)
    ofs = out / f"{TOP}_mbist.ofs"
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(out)
        for step in (["init"], ["scan"], ["scan-check"], ["sim", "--scan"], ["jtag"]):
            assert main([*step, "--top", TOP, "-c", str(ofs)]) == 0, step
    return out, load_config(ofs, TOP)


@pytest.fixture(scope="module")
def flowed(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Any]:
    return _flow(tmp_path_factory, "x")


def _report(cfg: Any, out: Path) -> dict[str, Any]:
    path = cfg.coverage_json_path
    path = path if path.is_absolute() else out / path
    return dict(json.loads(path.read_text(encoding="utf-8")))


def _program(out: Path) -> Any:
    access = load_autombist_manifest(out / "manifest.json").test_access
    assert access is not None and access.bist_program is not None
    return load_program(access.bist_program)


def _newly_credited(cfg: Any, out: Path) -> list[tuple[str, str]]:
    """(site key, fault type) of the faults the BIST run detects and scan doesn't."""
    path = cfg.db_path if cfg.db_path.is_absolute() else out / cfg.db_path
    with sqlite3.connect(path) as conn:
        return [
            (str(key), str(kind).lower())
            for key, kind in conn.execute(
                "SELECT f.fault_site_key, f.fault_type FROM jtag_detections d "
                "JOIN faults f ON f.id = d.fault_id WHERE d.test = 'mbist_run' "
                "AND d.run_id = (SELECT MAX(id) FROM jtag_runs) "
                "AND f.status != 'detected' ORDER BY f.id"
            )
        ]


def test_jtag_grades_the_bist_run(flowed: tuple[Path, Any]) -> None:
    out, cfg = flowed
    jtag = _report(cfg, out)["jtag"]
    program = _program(out)
    assert "mbist_run" in jtag["tests"]
    assert jtag["detected_by_test"]["mbist_run"] > 0
    assert jtag["mbist"] == {
        "program_digest": program.digest(),
        "tck_periods": len(program),
        "clock_cycles": {"clk": sum(r.count for r in program.runs)},
        "unverified_checks": 3,
    }
    assert jtag["tck_periods"] > len(program)
    assert _newly_credited(cfg, out)


def test_the_grade_is_up_to_date_when_run_again(
    flowed: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from faultflow.jtag.command import run_jtag

    out, cfg = flowed
    monkeypatch.chdir(out)
    before = _report(cfg, out)["jtag"]
    assert run_jtag(cfg).up_to_date
    assert _report(cfg, out)["jtag"] == before


def _faulty(module: dict[str, Any], key: str, value: str) -> None:
    """Tie the fault site ``key`` of ``module`` to ``value``: a stem, every reader of
    the net; a branch, the one cell pin."""
    parts = key.split(":", 3)
    net = int(parts[1])
    if parts[2] == "branch":
        cell, pin = parts[3].rsplit(":", 1)
        connections = module["cells"][cell]["connections"]
        assert net in connections[pin], key
        connections[pin] = [value if b == net else b for b in connections[pin]]
        return
    # The netlist names no pin directions for library cells: the cell map does.
    netlist = Netlist(module, json.loads(CELL_MAP.read_text(encoding="utf-8")))
    for name, cell in module["cells"].items():
        entry = netlist.entry(name)
        for pin, bits in cell["connections"].items():
            if netlist.direction(name, pin, entry) != "output":
                cell["connections"][pin] = [value if b == net else b for b in bits]
    for name, port in module["ports"].items():
        if port["direction"] != "output" or net not in port["bits"]:
            continue
        port["bits"] = [value if b == net else b for b in port["bits"]]
        # The port's own net name must follow, or Yosys shorts it to the net.
        module["netnames"][name]["bits"] = list(port["bits"])


def test_each_new_credit_shows_at_tdo_with_the_memory_model(
    flowed: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The independent check: the gate-level netlist with the fault tied in, the
    memories their simulation model. TDO must differ from the fault-free chip's,
    both known, at some shift."""
    from faultflow.jtag.command import _build_setup, _test_access
    from faultflow.jtag.verify import play_on_gate_level, tdo_samples
    from faultflow.runner.runner import _load_core
    from faultflow.scan.cell_map import resolve_scan_cell_map
    from faultflow.scan.techmap import scan_techmap_config, write_scan_techmap
    from faultflow.scan.yosys import run_scan_techmap

    out, cfg = flowed
    monkeypatch.chdir(out)
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    netlist = Path(manifest["generic_json"])
    design = json.loads(netlist.read_text(encoding="utf-8"))
    program = _program(out)
    setup = _build_setup(_load_core(), cfg, netlist, _test_access(cfg), program)
    techmap = tmp_path / "techmap.v"
    write_scan_techmap(techmap, scan_techmap_config(resolve_scan_cell_map(cfg)))

    def tdo(data: dict[str, Any], name: str) -> list[tuple[int, str]]:
        faulty_json = tmp_path / f"{name}.json"
        faulty_json.write_text(json.dumps(data), encoding="utf-8")
        verilog = run_scan_techmap(
            generic_json=faulty_json,
            techmap_verilog=techmap,
            output_verilog=tmp_path / f"{name}.v",
            top=TOP,
            log_path=tmp_path / f"{name}.log",
            script_path=tmp_path / f"{name}.ys",
        )
        stdout = play_on_gate_level(
            verilog,
            data["modules"][TOP],
            TOP,
            program,
            setup,
            models=SKY130_MODELS,
            blackbox=set(),
            sources=[MODEL],
        )
        return tdo_samples(stdout)

    good = tdo(design, "good")
    assert [period for period, _ in good] == program.shift_periods()
    # The program passes on the chip with its memories: every check, fail bits too.
    expected = [program.tdo[p] for p, _ in good if program.care[p] == "1"]
    assert [v for p, v in good if program.care[p] == "1"] == expected

    unseen = []
    for number, (key, kind) in enumerate(_newly_credited(cfg, out)):
        data = json.loads(netlist.read_text(encoding="utf-8"))
        _faulty(data["modules"][TOP], key, "1" if kind == "sa1" else "0")
        seen = tdo(data, f"fault{number}")
        if not any(
            a in "01" and b in "01" and a != b for (_, a), (_, b) in zip(good, seen)
        ):
            unseen.append((key, kind))
    assert not unseen


def test_the_two_valued_engine_leaves_the_bist_run_out(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """Without unknown values the memories' data can't be held out of the grade."""
    out, cfg = _flow(tmp_path_factory, "two_valued")
    jtag = _report(cfg, out)["jtag"]
    assert "mbist" not in jtag and "mbist_run" not in jtag["tests"]
