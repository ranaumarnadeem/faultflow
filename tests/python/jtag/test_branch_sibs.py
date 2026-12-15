"""ff.py jtag on a chip autoMBIST's spec flow built (chip.json, access ijtag): its
IJTAG network has a SIB per controller branch, each over the SIBs of that branch's
ports. The network is traced through the inserted netlist's scan path, rebuilt with
warptap and tested by its integrity program, with no --program file.

The oracle for the structure is the chip's own ICL, which autoMBIST wrote from the
network it inserted: the traced one must be the one it describes, in the same order.
The end-to-end tests then play the program through the TAP of the scanned chip, where
the golden gate compares every expected TDO bit, and --verify replays it in Icarus
Verilog on the PDK's cell models.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import shutil
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from faultflow.config import JtagConfig, load_config
from faultflow.integrations.autombist import (
    AutombistTestAccess,
    load_autombist_manifest,
    synthesize_from_manifest,
)
from warptap_helpers import skip_unless_warptap

ROOT = Path(__file__).resolve().parents[3]
CHIP_DIR = ROOT / "tests/fixtures/autombist/chip_mbist/ijtag"
CHIP = CHIP_DIR / "jtag/chip.json"
ICL = CHIP_DIR / "jtag/chip_mbist_test_access.icl"
NETLIST = "jtag/chip_mbist_test_access.v"
SKY130_LIBERTY = ROOT / "cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib"
SKY130_CELL_MAP = ROOT / "cells/sky130/sky130_fd_sc_hd.json"

pytestmark = pytest.mark.skipif(
    shutil.which("yosys") is None, reason="reading a chip's netlist needs yosys"
)

# A network as nested (SIB name, what it holds): SIBs, or the port it wraps.
Network = list[tuple[str, Any]]


def _access(chip_json: Path = CHIP) -> AutombistTestAccess:
    access = load_autombist_manifest(chip_json).test_access
    assert access is not None
    return access


def _icl_network() -> Network:
    """The network the chip's ICL describes, read from its SIB instances: each
    names what feeds its SI and its fromSO; the AccessLink lists the top ones."""
    text = ICL.read_text(encoding="utf-8")
    feeds: dict[str, tuple[str | None, str]] = {}
    for name, si, from_so in re.findall(
        r"Instance (\w+) Of warptap_sib \{ (?:InputPort SI = ([\w.]+); )?"
        r"InputPort fromSO = (\w+)\.SO; \}",
        text,
    ):
        feeds[name] = (si or None, from_so)
    link = re.search(r"AccessLink .*?ScanInterface \{(.*?)\}", text, re.S)
    assert link is not None
    top = re.findall(r"(\w+)\.client;", link.group(1))

    def segment(sib: str) -> Any:
        last = feeds[sib][1]
        if last not in feeds:
            return last.removeprefix("warptap_instr_")
        chain = [last]
        while (before := feeds[chain[0]][0]) != f"{sib}.toSI":
            assert before is not None
            chain.insert(0, before.removesuffix(".SO"))
        return [(s.removeprefix("warptap_"), segment(s)) for s in chain]

    return [(s.removeprefix("warptap_"), segment(s)) for s in top]


def _edit_netlist(tmp_path: Path, edit: Callable[[str], str]) -> Path:
    """A copy of the chip with its netlist edited, its new SHA-256 recorded as if
    add_jtag had written it; its chip.json."""
    shutil.copytree(CHIP_DIR, tmp_path / "ijtag")
    netlist = tmp_path / "ijtag" / NETLIST
    text = netlist.read_bytes().decode("utf-8")
    edited = edit(text)
    assert edited != text
    netlist.write_bytes(edited.encode("utf-8"))
    chip_json = tmp_path / "ijtag/jtag/chip.json"
    chip = json.loads(chip_json.read_text(encoding="utf-8"))
    digest = hashlib.sha256(netlist.read_bytes()).hexdigest()
    chip["files"]["verilog"]["sha256"] = digest
    chip_json.write_text(json.dumps(chip), encoding="utf-8")
    return chip_json


def _rewire(cell: str, pin: str, net: str) -> Callable[[str], str]:
    """Connect `pin` of the instance `cell` to `net` instead."""

    def edit(text: str) -> str:
        at = text.index(f" {cell} (")
        end = text.index(");", at)
        body = re.sub(rf"\.{pin}\([^)]*\)", f".{pin}({net})", text[at:end])
        return text[:at] + body + text[end:]

    return edit


# 1. The network, traced through the netlist.


def test_the_icl_oracle_reads_two_branches() -> None:
    network = _icl_network()
    assert [name for name, _ in network] == ["sib_mbist1", "sib_mbist2"]
    assert [len(ports) for _, ports in network] == [9, 4]


def test_the_traced_network_is_the_one_the_chips_icl_describes() -> None:
    from faultflow.integrations.autombist_chip import NetworkSib, trace_network

    def shape(sibs: tuple[NetworkSib, ...]) -> Network:
        return [(s.name, shape(s.nested) if s.nested else s.instrument) for s in sibs]

    access = _access()
    sibs = trace_network(access.output_verilog, access.top_module)
    assert shape(sibs) == _icl_network()


@pytest.mark.parametrize(
    ("cell", "pin", "net", "said"),
    [
        # The second port of the branch is fed by nothing on the path.
        ("warptap_sib_mbist1_bist_start", "si", "clk", "scan path breaks"),
        # A port's SIB bypassed: the path goes around it.
        (
            "warptap_sib_mbist2_bist_start",
            "si",
            "warptap_sib_mbist2_nested_si",
            "more than one",
        ),
        # A register's bits swapped end for end would shift another value in.
        (
            "warptap_sib_mbist1_prog_background",
            "nested_so",
            "warptap_sib_mbist1_prog_background_inst_3_so",
            "not on the scan path",
        ),
    ],
)
def test_a_scan_path_that_is_no_chain_is_refused(
    tmp_path: Path, cell: str, pin: str, net: str, said: str
) -> None:
    from faultflow.integrations.autombist_chip import (
        AutombistChipError,
        trace_network,
    )

    access = _access(_edit_netlist(tmp_path, _rewire(cell, pin, net)))
    with pytest.raises(AutombistChipError, match=said):
        trace_network(access.output_verilog, access.top_module)


# 2. Rebuilt with warptap, and its integrity program.


def test_warptap_rebuilds_the_branches_bound_to_the_chips_ports() -> None:
    skip_unless_warptap()
    from warptap.icl_model import InstrumentDirection, SignalBinding

    from faultflow.integrations.autombist_jtag import rebuild_network

    def shape(chain: Any) -> Network:
        return [
            (s.sib_name, shape(s.nested) if s.nested else s.instrument.name)
            for s in chain
        ]

    access = _access()
    graph, root = rebuild_network(access)
    assert shape(graph.chain) == _icl_network()
    assert root.name == "chip_mbist"

    ports = {i.name: i for i in access.instruments}
    leaves = [s.instrument for branch in graph.chain for s in branch.nested]
    assert sorted(leaf.name for leaf in leaves) == sorted(ports)
    for leaf in leaves:
        port = ports[leaf.name]
        write = leaf.direction is InstrumentDirection.WRITE
        assert (leaf.width, write) == (port.width, port.role == "control")
        assert leaf.signal_bits == tuple(
            SignalBinding(leaf.name, b) for b in range(port.width)
        )
        assert leaf.capture_sync == port.capture_sync


def test_the_program_opens_every_branch_and_port_and_writes_every_control() -> None:
    skip_unless_warptap()
    from faultflow.jtag.command import manifest_program

    access = _access()
    program = manifest_program(access, JtagConfig())

    assert program.tap.ijtag_access_opcode == 0b1100
    assert (program.tap.ir_width, program.tap.idcode_value) == (4, 0x1A5A5003)
    tests = {name for name, *_ in program.tests}
    for branch, ports in _icl_network():
        assert f"open_{branch}" in tests
        for sib, _port in ports:
            assert f"open_{sib}" in tests
    controls = [i.name for i in access.instruments if i.role == "control"]
    assert controls
    for name in controls:
        assert f"write_readback_{name}" in tests


def test_the_taps_facts_are_the_chips(tmp_path: Path) -> None:
    """`idcode: off` in jtag.yml is recorded as null: the chip has no IDCODE, not
    the [jtag] default's. An idcode set against that is refused."""
    from faultflow.jtag.command import JtagError, tap_idcode

    access = _access()
    assert tap_idcode(JtagConfig(), access) == 0x1A5A5003
    off = dataclasses.replace(access, idcode_value=None)
    assert tap_idcode(JtagConfig(), off) is None
    with pytest.raises(JtagError, match="no IDCODE"):
        tap_idcode(JtagConfig(idcode=0x1A5A5003, idcode_given=True), off)


# 3. End to end: the chip scanned, then its TAP and network tested over JTAG.


@pytest.fixture(scope="module")
def scanned(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str, Path]:
    """The chip synthesized from chip.json, then init -> scan -> scan-check ->
    sim --scan, its TAP and network non-scan (the default): (directory, top, .ofs)."""
    from faultflow.cli import main
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    work = tmp_path_factory.mktemp("branch_sibs")
    result = synthesize_from_manifest(
        load_autombist_manifest(CHIP),
        out=work / "synth",
        liberty=SKY130_LIBERTY,
        cell_lib=SKY130_CELL_MAP,
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(work)
        for step in (["init"], ["scan"], ["scan-check"], ["sim", "--scan"]):
            args = ["--top", result.top_module, "-c", str(result.ofs_path)]
            assert main([*step, *args]) == 0, step
    return work, result.top_module, result.ofs_path


def _jtag(scanned: tuple[Path, str, Path], *args: str) -> int:
    from faultflow.cli import main

    work, top, ofs = scanned
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(work)
        try:
            return main(["jtag", "--top", top, "-c", str(ofs), *args])
        except SystemExit as exc:  # parser.exit on a refusal
            return int(exc.code or 0)


def _runs(scanned: tuple[Path, str, Path]) -> int:
    work, top, ofs = scanned
    with sqlite3.connect(work / load_config(ofs, top).db_path) as conn:
        exists = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name = 'jtag_runs'"
        ).fetchone()[0]
        if not exists:
            return 0
        return int(conn.execute("SELECT COUNT(*) FROM jtag_runs").fetchone()[0])


@pytest.mark.integration
def test_a_program_for_the_branches_in_another_order_is_refused(
    scanned: tuple[Path, str, Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The golden gate holds the rebuilt network to the netlist's: the same SIBs
    with the two branches swapped make a program the chip doesn't answer."""
    skip_unless_warptap()
    from warptap.icl_model import PhysicalGraph
    from warptap.tap_integrity import TapConfig, build_integrity_program

    from faultflow.integrations.autombist_jtag import rebuild_network

    graph, root = rebuild_network(_access())
    swapped = PhysicalGraph(chain=tuple(reversed(graph.chain)))
    tap = TapConfig(ijtag_access_opcode=0b1100, idcode_value=0x1A5A5003)
    program = tmp_path / "swapped.json"
    program.write_text(
        json.dumps(build_integrity_program(swapped, root, tap=tap).to_json()),
        encoding="utf-8",
    )

    runs = _runs(scanned)
    assert _jtag(scanned, "--program", str(program)) != 0
    assert "TDO" in capsys.readouterr().err
    assert _runs(scanned) == runs


@pytest.mark.integration
@pytest.mark.skipif(
    any(shutil.which(t) is None for t in ("iverilog", "vvp")),
    reason="--verify needs Icarus Verilog",
)
def test_ff_jtag_tests_the_chips_network_without_a_program_file(
    scanned: tuple[Path, str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    skip_unless_warptap()
    from faultflow.cli import main

    work, top, ofs = scanned
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(work)
        assert main(["scan-techmap", "--top", top, "-c", str(ofs)]) == 0
    assert _jtag(scanned, "--verify") == 0
    assert "verified=true" in capsys.readouterr().out

    cfg = load_config(ofs, top)
    report = json.loads((work / cfg.coverage_json_path).read_text(encoding="utf-8"))
    by_test = report["jtag"]["detected_by_test"]
    for branch, _ports in _icl_network():
        assert by_test.get(f"open_{branch}", 0) > 0, branch
    # Every fault scan left to JTAG is graded, and the network's are mostly found.
    categories = report["autombist_categories"]
    for name, least in (("jtag_tap", 0.90), ("ijtag_sib", 0.85), ("ijtag_tdr", 0.85)):
        entry = categories[name]
        assert entry["graded_by"]["jtag"] > 0, name
        assert entry["combined_detected"] >= least * entry["combined_denominator"], name
