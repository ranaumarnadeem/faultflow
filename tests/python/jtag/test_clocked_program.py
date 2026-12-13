"""A TCK program with clock runs (the BIST run): TCK stops and another clock is
pulsed. A start bit loaded on TCK, two flops on clk, and a status flop on TCK:
tdo shows 1 only if the run happened.

    tdi -> start(tck) -> q0(clk) -> q1(clk)
    done = q0 & q1 -> status(tck) -> tdo

With ``memory``, a blackbox's output (unknown) is ANDed into done."""

from __future__ import annotations

import dataclasses
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from faultflow.jtag.grade import (
    FaultRow,
    JtagGradeError,
    golden_gate,
    grade_faults,
    sim_cycles,
)
from faultflow.jtag.program import (
    ClockRun,
    JtagProgramError,
    PinColumn,
    TapParams,
    TckProgram,
)
from faultflow.jtag.xcheck import ChipReset, JtagPorts, JtagSetup, analyze
from faultflow.runner.runner import _load_core

ROOT = Path(__file__).resolve().parents[3]
CELL_MAP = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
TOP = "clocked"
MEM_Q = 20


def _cell(cell_type: str, **conns: int) -> dict[str, Any]:
    return {
        "type": f"sky130_fd_sc_hd__{cell_type}",
        "port_directions": {
            p: ("output" if p in ("Q", "X", "Y") else "input") for p in conns
        },
        "connections": {p: [n] for p, n in conns.items()},
    }


def _netlist(tmp_path: Path, *, memory: bool = False) -> Path:
    ports = {
        name: {"direction": "input", "bits": [net]}
        for name, net in {
            "tck": 2,
            "tms": 3,
            "tdi": 4,
            "trst_n": 5,
            "clk": 6,
            "rst_n": 7,
        }.items()
    }
    ports["tdo"] = {"direction": "output", "bits": [15]}
    cells = {
        "start": _cell("dfrtp_1", CLK=2, D=4, RESET_B=5, Q=8),
        "q0": _cell("dfrtp_1", CLK=6, D=8, RESET_B=7, Q=9),
        "q1": _cell("dfrtp_1", CLK=6, D=9, RESET_B=7, Q=10),
        "done": _cell("and2_1", A=9, B=10, X=11),
        "status": _cell("dfrtp_1", CLK=2, D=11, RESET_B=5, Q=14),
        "out": _cell("buf_1", A=14, X=15),
    }
    if memory:
        cells["mem"] = {
            "type": "the_memory",
            "port_directions": {"a": "input", "q": "output"},
            "connections": {"a": [9], "q": [MEM_Q]},
        }
        cells["data"] = _cell("and2_1", A=11, B=MEM_Q, X=21)
        cells["status"] = _cell("dfrtp_1", CLK=2, D=21, RESET_B=5, Q=14)
    design = {
        "modules": {
            TOP: {
                "attributes": {"top": "00000000000000000000000000000001"},
                "ports": ports,
                "cells": cells,
                "netnames": {n: {"bits": p["bits"]} for n, p in ports.items()},
            }
        }
    }
    if memory:
        design["modules"]["the_memory"] = {
            "attributes": {"blackbox": "00000000000000000000000000000001"},
            "ports": {
                "a": {"direction": "input", "bits": [2]},
                "q": {"direction": "output", "bits": [3]},
            },
            "cells": {},
            "netnames": {},
        }
    path = tmp_path / "netlist.json"
    path.write_text(json.dumps(design), encoding="utf-8")
    return path


def _program(*, runs: tuple[ClockRun, ...] | None = None) -> TckProgram:
    """Three TRST periods; one that loads the start bit; the run (two clk pulses,
    before period 4); one where status takes done; one that reads it at tdo."""
    runs = (ClockRun(before=4, clock="clk", count=2),) if runs is None else runs
    expected = "1" if runs and runs[0].count >= 2 else "0"
    return TckProgram(
        tap=TapParams(ir_width=4, has_idcode=False, idcode_value=0),
        tests=(("reset", 0, 3), ("mbist_run", 3, 6)),
        tms="000000",
        tdi="000111",
        trst_n="000111",
        shift="000001",
        tdo="00000" + expected,
        care="000001",
        runs=runs,
    )


def _setup(netlist: Path, *, memory: bool = False) -> JtagSetup:
    return analyze(
        _load_core(),
        netlist,
        CELL_MAP,
        TOP,
        ports=JtagPorts(),
        holds={},
        unsupported="blackbox" if memory else "fail",
        blackbox_instances=["mem"] if memory else [],
        chip_reset=ChipReset("rst_n", 0),
        allow_unknown=memory,
    )


def _faults(netlist: Path) -> list[FaultRow]:
    core = _load_core()
    assert core is not None
    rows = core.list_site_keys(str(netlist), str(CELL_MAP), "fail")
    return [
        FaultRow(
            id=2 * index + (kind == "sa1"),
            site_key=str(row["site_key"]),
            fault_type=kind,
            compiled_net_index=int(row["compiled_net_index"]),
        )
        for index, row in enumerate(rows)
        for kind in ("sa0", "sa1")
    ]


def _golden(netlist: Path, setup: JtagSetup, program: TckProgram) -> list[int | None]:
    return golden_gate(
        _load_core(), netlist, CELL_MAP, program, setup, unsupported="fail"
    )


# --- the format ------------------------------------------------------------------


def test_a_program_with_runs_is_faultflows_own_format() -> None:
    """warptap's format has no clock runs: a program with them is written under
    FaultFlow's own tag, and reads back as it was."""
    program = _program()
    data = program.to_json()
    assert data["format"] == "faultflow-clocked-tck-program"
    assert data["runs"] == [{"before": 4, "clock": "clk", "count": 2}]
    assert TckProgram.from_json(data) == program


def test_a_program_without_runs_is_written_as_before() -> None:
    data = _program(runs=()).to_json()
    assert data["format"] == "warptap-tck-program"
    assert not {"runs", "memory"} & set(data)


@pytest.mark.parametrize(
    "change",
    [
        {"runs": [{"before": 7, "clock": "clk", "count": 1}]},
        {"runs": [{"before": 4, "clock": "clk", "count": 0}]},
        {"runs": [{"before": 4, "clock": "", "count": 1}]},
        {
            "runs": [
                {"before": 4, "clock": "clk", "count": 1},
                {"before": 3, "clock": "clk", "count": 1},
            ]
        },
        {"memory": "100000"},  # marks a period the program doesn't check
        {"memory": "01"},
    ],
)
def test_a_malformed_run_or_memory_mark_is_refused(change: dict[str, Any]) -> None:
    with pytest.raises(JtagProgramError):
        TckProgram.from_json({**_program().to_json(), **change})


# --- the rows --------------------------------------------------------------------


def test_a_run_pulses_its_clock_with_tck_stopped(tmp_path, require_cpp_core):
    setup = _setup(_netlist(tmp_path))
    program = _program()
    cycles, sample = sim_cycles(program, setup)
    names = setup.input_order
    assert len(cycles) == len(sample) == 2 * len(program) + 2 * 2
    run = [dict(zip(names, row)) for row in cycles[8:12]]
    assert [row["clk"] for row in run] == [False, True, False, True]
    assert not any(row["tck"] for row in run) and not any(sample[8:12])
    # Everything else stays as the period before left it.
    before = dict(zip(names, cycles[7]))
    assert all(
        row[n] == before[n] for row in run for n in names if n not in ("tck", "clk")
    )
    assert not dict(zip(names, cycles[12]))["clk"]


@pytest.mark.parametrize("clock", ["tck", "trst_n", "nope"])
def test_a_run_of_a_pin_the_tester_cant_pulse_is_refused(
    tmp_path, require_cpp_core, clock: str
):
    setup = _setup(_netlist(tmp_path))
    program = _program(runs=(ClockRun(before=4, clock=clock, count=2),))
    with pytest.raises(JtagGradeError, match="clock"):
        sim_cycles(program, setup)


# --- grading ---------------------------------------------------------------------


def test_the_golden_gate_needs_the_run(tmp_path, require_cpp_core):
    netlist = _netlist(tmp_path)
    setup = _setup(netlist)
    assert _golden(netlist, setup, _program()) == [1]
    without = dataclasses.replace(_program(), runs=())
    with pytest.raises(JtagGradeError, match="disagrees"):
        _golden(netlist, setup, without)


def test_a_clk_domain_fault_is_detected_only_through_the_run(
    tmp_path, require_cpp_core
):
    netlist = _netlist(tmp_path)
    setup = _setup(netlist)
    faults = _faults(netlist)

    def detected(program: TckProgram, **options: Any) -> set[tuple[str, str]]:
        grade = grade_faults(
            _load_core(),
            netlist,
            CELL_MAP,
            program,
            setup,
            faults,
            unsupported="fail",
            **options,
        )
        by_id = {f.id: (f.site_key, f.fault_type) for f in faults}
        return {by_id[i] for i in grade.detected}

    with_run = detected(_program())
    assert ("net:9:stem", "sa0") in with_run  # q0's output
    assert ("net:9:stem", "sa0") not in detected(_program(runs=()))
    assert detected(_program(), reference=True) == with_run


def test_a_memory_dependent_check_may_be_unknown(tmp_path, require_cpp_core):
    """Where the expected value comes from a memory's contents the simulator has
    no value to check: such a bit is marked, left unknown and credits nothing.
    Unmarked, it refuses the program."""
    netlist = _netlist(tmp_path, memory=True)
    setup = _setup(netlist, memory=True)

    def golden(program: TckProgram) -> list[int | None]:
        return golden_gate(
            _load_core(),
            netlist,
            CELL_MAP,
            program,
            setup,
            unsupported="blackbox",
            blackbox=["mem"],
            unknowns=True,
            unknown_nets=[MEM_Q],
        )

    # Every flop is reset: the unknown is the memory's, and the refusal says so.
    with pytest.raises(JtagGradeError, match="an unknown blackbox output") as refused:
        golden(_program())
    assert "initial state" not in str(refused.value)
    marked = dataclasses.replace(_program(), memory="000001")
    assert golden(marked) == [None]


def test_a_checked_pin_the_memory_drives_is_refused_naming_it(
    tmp_path, require_cpp_core
):
    """A checked output pin the memory's output reaches is unknown where the
    program checks it: the refusal names the unknown blackbox output, not the
    flops' power-up (every flop is reset)."""
    netlist = _netlist(tmp_path, memory=True)
    design = json.loads(netlist.read_text(encoding="utf-8"))
    module = design["modules"][TOP]
    module["ports"]["mq"] = {"direction": "output", "bits": [22]}
    module["netnames"]["mq"] = {"bits": [22]}
    module["cells"]["mqb"] = _cell("buf_1", A=MEM_Q, X=22)
    netlist.write_text(json.dumps(design), encoding="utf-8")
    core = _load_core()
    setup = analyze(
        core,
        netlist,
        CELL_MAP,
        TOP,
        ports=JtagPorts(),
        holds={},
        unsupported="blackbox",
        blackbox_instances=["mem"],
        chip_reset=ChipReset("rst_n", 0),
        observe=[("mq", "mq")],
        allow_unknown=True,
    )
    program = dataclasses.replace(
        _program(),
        memory="000001",
        pins=(PinColumn("mq", None, "output", "000000", care="000001"),),
    )
    with pytest.raises(JtagGradeError, match="pin mq .*an unknown blackbox output"):
        golden_gate(
            core,
            netlist,
            CELL_MAP,
            program,
            setup,
            unsupported="blackbox",
            blackbox=["mem"],
            unknowns=True,
            unknown_nets=[MEM_Q],
        )


def test_the_gate_level_replay_runs_the_clock(tmp_path, require_cpp_core):
    if any(shutil.which(t) is None for t in ("yosys", "iverilog", "vvp")):
        pytest.skip("needs Yosys and Icarus Verilog")
    from faultflow.jtag.verify import JtagVerifyError, replay_on_gate_level
    from mbist_chip import SKY130_MODELS, gate_verilog

    netlist = _netlist(tmp_path)
    setup = _setup(netlist)
    module = json.loads(netlist.read_text(encoding="utf-8"))["modules"][TOP]
    gate = gate_verilog(netlist, tmp_path / "gate")
    replay_on_gate_level(
        gate, module, TOP, _program(), setup, [1], models=SKY130_MODELS, blackbox=set()
    )
    without = dataclasses.replace(_program(), runs=())
    with pytest.raises(JtagVerifyError, match="gate-level TDO is 0"):
        replay_on_gate_level(
            gate, module, TOP, without, setup, [1], models=SKY130_MODELS, blackbox=set()
        )
