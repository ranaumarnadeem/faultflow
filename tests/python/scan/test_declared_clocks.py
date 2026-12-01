"""Declared clocks ([clocks] ports / off, add_clock) drive the scan flow.

Scan clocks are found from the netlist (each scan flop's clock pin traced to a
port). A design with more than one must declare every one in [clocks] ports; a
declared port must be an input; [clocks] groups name scan clocks. Each declared
clock's off level ([clocks] off) is recorded in the scan manifest by `ff.py scan`
and is the level the clock idles at in every scan test: graded, checked, written
as STIL and replayed on the cells. A design that declares nothing keeps today's
behaviour: every clock idles at 0, and its manifest is unchanged."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from faultflow.config import ClockSpec, load_config
from faultflow.scan.clocks import resolve_declared_clocks
from faultflow.scan.errors import ScanError
from faultflow.scan.manifest import manifest_clock_off_states

ROOT = Path(__file__).resolve().parents[3]
CELL_MAP_PATH = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
LIBERTY = ROOT / "cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib"
TOP = "chip"
DFXTP = "sky130_fd_sc_hd__dfxtp_1"


def _cell(kind: str, **conns: int) -> dict[str, Any]:
    outputs = ("Q", "X", "Y")
    return {
        "hide_name": 0,
        "type": kind,
        "parameters": {},
        "attributes": {},
        "port_directions": {p: "output" if p in outputs else "input" for p in conns},
        "connections": {p: [n] for p, n in conns.items()},
    }


def _gate(kind: str, a: int, b: int, x: int) -> dict[str, Any]:
    return _cell(f"sky130_fd_sc_hd__{kind}_1", A=a, B=b, X=x)


def _chip(
    cells: dict[str, Any], inputs: dict[str, int], outputs: dict[str, int]
) -> dict[str, Any]:
    ports = {
        **{n: {"direction": "input", "bits": [b]} for n, b in inputs.items()},
        **{n: {"direction": "output", "bits": [b]} for n, b in outputs.items()},
    }
    module = {"attributes": {"top": "1"}, "ports": ports, "cells": cells}
    module["netnames"] = {}
    return {"modules": {TOP: module}}


def _ring() -> dict[str, Any]:
    """One clock, clk 2: r0 = d0 ^ r2, r1 = r0 & d1, r2 = r1 | d0; y = r2 ^ r0."""
    cells = {
        "g_x": _gate("xor2", 4, 19, 14),
        "r0": _cell(DFXTP, CLK=2, D=14, Q=15),
        "g_a": _gate("and2", 15, 5, 16),
        "r1": _cell(DFXTP, CLK=2, D=16, Q=17),
        "g_o": _gate("or2", 17, 4, 18),
        "r2": _cell(DFXTP, CLK=2, D=18, Q=19),
        "g_y": _gate("xor2", 19, 15, 20),
    }
    return _chip(cells, {"clk": 2, "d0": 4, "d1": 5}, {"y": 20})


def _two_domains() -> dict[str, Any]:
    """clk_a 2 clocks a0 and a1, clk_b 3 clocks b0 and b1; no flop of one feeds a
    flop of the other (they meet at y only), so the two may capture together
    whatever their off levels: a clock idling high captures on its pulse's
    trailing edge, after the other's leading one."""
    cells = {
        "g_x": _gate("xor2", 4, 5, 14),
        "a0": _cell(DFXTP, CLK=2, D=14, Q=15),
        "g_a": _gate("and2", 15, 5, 16),
        "a1": _cell(DFXTP, CLK=2, D=16, Q=17),
        "g_o": _gate("or2", 21, 4, 18),
        "b0": _cell(DFXTP, CLK=3, D=18, Q=19),
        "g_b": _gate("xor2", 19, 5, 20),
        "b1": _cell(DFXTP, CLK=3, D=20, Q=21),
        "g_y": _gate("and2", 21, 17, 22),
    }
    return _chip(cells, {"clk_a": 2, "clk_b": 3, "d0": 4, "d1": 5}, {"y": 22})


def _write(work: Path, chip: dict[str, Any], sections: str) -> Path:
    netlist = work / "chip.json"
    netlist.write_text(json.dumps(chip), encoding="utf-8")
    ofs = work / "chip.ofs"
    ofs.write_text(
        f"[design]\nnetlist = {netlist}\ntop = {TOP}\ncell_lib = {CELL_MAP_PATH}\n"
        f"liberty = {LIBERTY}\n\n{sections}",
        encoding="utf-8",
    )
    return ofs


def _run(ofs: Path, *steps: list[str]) -> list[int]:
    """Each step's exit status, stopping at the first that fails (an error
    exits instead of returning)."""
    from faultflow.cli import main

    codes: list[int] = []
    for step in steps:
        try:
            codes.append(main([*step, "--top", TOP, "-c", str(ofs)]))
        except SystemExit as exc:
            codes.append(int(exc.code or 0))
        if codes[-1]:
            break
    return codes


@pytest.fixture
def core() -> None:
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")


@pytest.fixture
def flow_tools(core: None) -> None:
    if shutil.which("yosys") is None:
        pytest.skip("needs Yosys on PATH")
    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")


# --------------------------------------------------------------------------- #
# resolve_declared_clocks: the rule, on its own
# --------------------------------------------------------------------------- #

INPUTS = ("clk_a", "clk_b", "d0", "d1", "tck")


def test_one_scan_clock_needs_no_declaration() -> None:
    assert resolve_declared_clocks(["clk_a"], INPUTS, (), ()) == (0,)


def test_one_scan_clock_takes_its_declared_off_level() -> None:
    declared = (ClockSpec("clk_a", 1),)
    assert resolve_declared_clocks(["clk_a"], INPUTS, declared, ()) == (1,)


def test_several_scan_clocks_must_each_be_declared() -> None:
    with pytest.raises(ScanError, match=r"clk_a.*clk_b") as none:
        resolve_declared_clocks(["clk_a", "clk_b"], INPUTS, (), ())
    assert "[clocks] ports" in str(none.value)
    with pytest.raises(ScanError, match="clk_b"):
        resolve_declared_clocks(["clk_a", "clk_b"], INPUTS, (ClockSpec("clk_a"),), ())


def test_off_levels_follow_the_scan_clocks_order() -> None:
    declared = (ClockSpec("clk_b", 1), ClockSpec("clk_a", 0))
    assert resolve_declared_clocks(["clk_a", "clk_b"], INPUTS, declared, ()) == (0, 1)


def test_a_declared_clock_must_be_an_input() -> None:
    declared = (ClockSpec("clk_a"), ClockSpec("nope"))
    with pytest.raises(ScanError, match="nope"):
        resolve_declared_clocks(["clk_a"], INPUTS, declared, ())


def test_a_declared_input_without_scan_flops_is_allowed() -> None:
    """tck clocking only non-scan flops (a JTAG TAP left out of scan): declared,
    not a scan clock, nothing to pulse."""
    declared = (ClockSpec("clk_a"), ClockSpec("tck", 0))
    assert resolve_declared_clocks(["clk_a"], INPUTS, declared, ()) == (0,)


def test_a_group_must_name_scan_clocks() -> None:
    declared = (ClockSpec("clk_a"), ClockSpec("clk_b"))
    assert resolve_declared_clocks(
        ["clk_a", "clk_b"], INPUTS, declared, (("clk_a", "clk_b"),)
    ) == (0, 0)
    with pytest.raises(ScanError, match="d0"):
        resolve_declared_clocks(
            ["clk_a", "clk_b"], INPUTS, declared, (("clk_a", "d0"),)
        )


def test_a_bus_declared_by_name_declares_each_bit() -> None:
    inputs = ("clk[0]", "clk[1]", "d0")
    assert resolve_declared_clocks(
        ["clk[0]", "clk[1]"], inputs, (ClockSpec("clk", 1),), ()
    ) == (1, 1)
    # A bit's own declaration wins over its bus's.
    declared = (ClockSpec("clk", 1), ClockSpec("clk[0]", 0))
    assert resolve_declared_clocks(["clk[0]", "clk[1]"], inputs, declared, ()) == (
        0,
        1,
    )


def test_the_wrappers_own_clock_is_declared_already() -> None:
    """WRCK, the clock FaultFlow's IEEE 1500 wrapper brings: off at 0 unless
    declared, and not one of the clocks a design must declare -- a wrapped
    one-clock core still declares nothing; a wrapped two-clock core declares its
    two."""
    assert resolve_declared_clocks(
        ["clk_a", "wrck"], (*INPUTS, "wrck"), (), (), implicit=("wrck",)
    ) == (0, 0)
    declared = (ClockSpec("wrck", 1),)
    assert resolve_declared_clocks(
        ["clk_a", "wrck"], (*INPUTS, "wrck"), declared, (), implicit=("wrck",)
    ) == (0, 1)
    with pytest.raises(ScanError, match="not declared: clk_a, clk_b"):
        resolve_declared_clocks(
            ["clk_a", "clk_b", "wrck"], (*INPUTS, "wrck"), (), (), implicit=("wrck",)
        )


def test_a_manifest_without_off_levels_reads_every_clock_at_zero() -> None:
    assert manifest_clock_off_states({"clock_nets": [2, 3]}) == [0, 0]
    assert manifest_clock_off_states(
        {"clock_nets": [2, 3], "clock_off_states": [0, 1]}
    ) == [0, 1]


# --------------------------------------------------------------------------- #
# ff.py scan, scan-check, the shell and the fingerprint
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_scan_refuses_an_undeclared_second_clock(
    tmp_path: Path, core: None, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    monkeypatch.chdir(tmp_path)
    ofs = _write(tmp_path, _two_domains(), "[scan]\nchains = 2\nrun_techmap = false\n")
    assert _run(ofs, ["init"], ["scan"])[1] != 0
    err = capsys.readouterr()
    assert "clk_a" in err.err + err.out and "clk_b" in err.err + err.out


@pytest.mark.integration
def test_scan_records_the_declared_off_levels(
    tmp_path: Path, core: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    ofs = _write(
        tmp_path,
        _two_domains(),
        "[clocks]\nports = clk_a, clk_b\noff = clk_b:1\n\n"
        "[scan]\nchains = 2\nrun_techmap = false\n",
    )
    assert _run(ofs, ["init"], ["scan"]) == [0, 0]
    cfg = load_config(ofs, TOP)
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    by_port = dict(zip(manifest["clock_ports"], manifest["clock_off_states"]))
    assert by_port == {"clk_a": 0, "clk_b": 1}


@pytest.mark.integration
def test_an_undeclared_single_clock_manifest_is_unchanged(
    tmp_path: Path, core: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    ofs = _write(tmp_path, _ring(), "[scan]\nchains = 1\nrun_techmap = false\n")
    assert _run(ofs, ["init"], ["scan"]) == [0, 0]
    cfg = load_config(ofs, TOP)
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    assert "clock_off_states" not in manifest


@pytest.mark.integration
def test_scan_check_refuses_clocks_changed_after_scan(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    monkeypatch.chdir(tmp_path)
    ofs = _write(tmp_path, _ring(), "[clocks]\nports = clk\n\n[scan]\nchains = 1\n")
    assert _run(ofs, ["init"], ["scan"], ["scan-check"]) == [0, 0, 0]
    ofs.write_text(
        ofs.read_text(encoding="utf-8").replace(
            "ports = clk\n", "ports = clk\noff = clk:1\n"
        ),
        encoding="utf-8",
    )
    capsys.readouterr()
    assert _run(ofs, ["scan-check"]) != [0]
    err = capsys.readouterr()
    assert "ff.py scan" in err.err + err.out


@pytest.mark.integration
def test_a_manifest_recording_no_levels_reads_every_clock_at_0(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scan manifest written before off levels were recorded still checks
    against clocks declared at 0 (it reads every clock at 0)."""
    monkeypatch.chdir(tmp_path)
    ofs = _write(
        tmp_path,
        _two_domains(),
        "[clocks]\nports = clk_a, clk_b\n\n[scan]\nchains = 2\n",
    )
    assert _run(ofs, ["init"], ["scan"]) == [0, 0]
    path = load_config(ofs, TOP).scan_manifest_path
    manifest = json.loads(path.read_text(encoding="utf-8"))
    assert manifest.pop("clock_off_states") == [0, 0]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    assert _run(ofs, ["scan-check"]) == [0]


def test_the_shell_keeps_the_configs_clocks(tmp_path: Path) -> None:
    """`ff.py shell -c config.ofs`: the session starts with [clocks]."""
    from faultflow.shell.repl import _session_from_config

    ofs = _write(
        tmp_path,
        _two_domains(),
        "[clocks]\nports = clk_a, clk_b\noff = clk_b:1\ngroups = clk_a clk_b\n",
    )
    session = _session_from_config(ofs, tmp_path / "output")
    cfg = session.materialize_config()
    assert cfg.clocks == (ClockSpec("clk_a", 0), ClockSpec("clk_b", 1))
    assert cfg.clock_groups == (("clk_a", "clk_b"),)


def test_declared_clocks_are_fingerprinted_only_when_set(tmp_path: Path) -> None:
    from faultflow.runner.runner import Runner

    plain = Runner(load_config(_write(tmp_path, _ring(), ""), TOP))
    assert "clocks" not in plain._config_fingerprint_payload()
    assert "clock_groups" not in plain._config_fingerprint_payload()
    declared = Runner(
        load_config(
            _write(
                tmp_path,
                _two_domains(),
                "[clocks]\nports = clk_a, clk_b\noff = clk_b:1\ngroups = clk_a clk_b\n",
            ),
            TOP,
        )
    )
    payload = declared._config_fingerprint_payload()
    assert payload["clocks"] == [["clk_a", 0], ["clk_b", 1]]
    assert payload["clock_groups"] == [["clk_a", "clk_b"]]


# --------------------------------------------------------------------------- #
# A clock that idles at 1, graded and replayed on the cells
# --------------------------------------------------------------------------- #


def _replay(work: Path, chip: dict[str, Any], sections: str) -> tuple[Any, Path]:
    from scan_replay import replay_on_cells

    ofs = _write(work, chip, sections)
    patterns = work / "patterns.json"
    steps = [["init"], ["scan"], ["scan-check"]]
    steps.append(["sim", "--scan", "--export-patterns", str(patterns)])
    assert _run(ofs, *steps) == [0] * len(steps)
    cfg = load_config(ofs, TOP)
    assert replay_on_cells(cfg, patterns, work / "replay") == []
    return cfg, patterns


@pytest.mark.integration
def test_a_clock_idling_at_one_replays_on_the_cells(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """clk idles at 1: each pulse falls and rises again, the flops capture on the
    rise at its end. The patterns unload on the cells as graded, and the STIL
    says the clock idles high."""
    from faultflow.scan.stil import write_stil
    from faultflow.scan.tester_program import chip_of, cycles

    monkeypatch.chdir(tmp_path)
    cfg, patterns = _replay(
        tmp_path,
        _ring(),
        "[clocks]\nports = clk\noff = clk:1\n\n[scan]\nchains = 1\n",
    )
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    chip = chip_of(manifest)
    assert chip.clock_off == {"clk": 1}
    stil = write_stil(chip, cycles(chip, json.loads(patterns.read_text("utf-8"))))
    assert "0P1N" in stil


@pytest.mark.integration
def test_two_domains_one_idling_at_one_replay_on_the_cells(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _replay(
        tmp_path,
        _two_domains(),
        "[clocks]\nports = clk_a, clk_b\noff = clk_b:1\n\n[scan]\nchains = 2\n",
    )


@pytest.mark.integration
def test_the_grade_gives_the_simulator_the_off_levels(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every protocol request the grade makes carries the manifest's off levels."""
    import faultflow.runner.runner as runner_mod

    monkeypatch.chdir(tmp_path)
    core = runner_mod._load_core()
    seen: list[Any] = []
    for name in ("simulate_scan_protocol_faults", "simulate_scan_pattern_bit_parallel"):
        real = getattr(core, name)

        def spy(*args: Any, _real: Any = real, **kwargs: Any) -> Any:
            seen.append(kwargs.get("clock_off_states"))
            return _real(*args, **kwargs)

        monkeypatch.setattr(core, name, spy)
    ofs = _write(
        tmp_path,
        _two_domains(),
        "[clocks]\nports = clk_a, clk_b\noff = clk_b:1\n\n[scan]\nchains = 2\n",
    )
    steps = (["init"], ["scan"], ["scan-check"], ["sim", "--scan"])
    assert _run(ofs, *steps) == [0, 0, 0, 0]
    assert seen and all(off == [False, True] for off in seen)
