"""``ff.py jtag``: grade the scan campaign's stuck-at faults with a JTAG
network-integrity program played through the TAP of the stitched netlist.

The grade runs on the scan campaign's own netlist (the scan manifest's
``generic_json``), cell map, blackboxes and engine (``sim --engine`` picks one for a
run: the campaign's config hash says which). Its fault rows' ids are used as they
are, each found by site key in the graph graded. In order: the X-isolation proof
(:mod:`faultflow.jtag.xcheck`), the golden gate
(:func:`faultflow.jtag.grade.golden_gate`), then the faults; the credit lands in side
tables (:mod:`faultflow.jtag.store`) and the coverage report is rewritten with ``jtag``
and ``combined`` blocks. A refusal writes nothing.

A design built from an autoMBIST manifest with a ``test_access`` block says how its
TAP reaches the network (EXTEST, or a dedicated IJTAG_ACCESS instruction), its
IDCODE, and the chip reset its control TDRs also clear on: the program is built for
that TAP, and that reset is pulsed during the program's TRST lead-in. A
``boundary_register`` in it makes the program a version 2 one, which drives the
chip's inputs and checks its outputs too.

A SoC a project composed (``ff.py project``) has the TAP of ``soc.test_access``: its
program is the one the build wrote for it, its chip reset the project's, and the
campaign graded is the SoC's EXTEST.

With [simulation] engine = x, the BIST run mbist-insert wrote (the manifest's
``bist_program``, or [jtag] mbist_program) is graded as well, on the faults the
integrity program doesn't detect, the memories' outputs unknown. The two-valued
engine leaves it out: it can't hold the memories' data out of the grade.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from faultflow.external_tools import need_tool
from faultflow.config import FaultflowConfig, JtagConfig
from faultflow.jtag.grade import (
    FaultRow,
    JtagGrade,
    golden_gate,
    grade_faults,
    merge_grades,
)
from faultflow.jtag.program import (
    JtagProgramError,
    TckProgram,
    load_program,
    program_from_warptap,
)
from faultflow.jtag.store import latest_run, record_run, run_key
from faultflow.jtag.xcheck import ChipReset, JtagPorts, JtagSetup, analyze

if TYPE_CHECKING:
    from faultflow.integrations.autombist import AutombistTestAccess

EXTEST_OPCODE = 0  # IEEE 1149.1: all zeros


class JtagError(RuntimeError):
    """``ff.py jtag`` can't run as asked; the message says why."""


class _Run(NamedTuple):
    """A program to grade: its setup, graph policy and fault-free TDO."""

    program: TckProgram
    setup: JtagSetup
    policy: str
    golden: list[int | None]


@dataclass(frozen=True)
class JtagOutcome:
    graded: int
    detected: int
    reset_path: int
    periods: int
    seconds: float
    up_to_date: bool
    verified: bool
    combined_coverage: float | None = None  # scan + jtag test coverage, percent
    possible: int = 0  # only possibly detected (the X engine)
    # The BIST run: graded (its checks the simulation couldn't verify), or there but
    # left out by the two-valued engine.
    mbist_unverified: int | None = None
    mbist_left_out: bool = False

    def message(self, top: str) -> str:
        combined = (
            "n/a"
            if self.combined_coverage is None
            else f"{self.combined_coverage:.3f}%"
        )
        return (
            f"jtag top={top} periods={self.periods} graded={self.graded} "
            f"detected={self.detected} reset_path_ungraded={self.reset_path} "
            + (f"possible={self.possible} " if self.possible else "")
            + (
                ""
                if self.mbist_unverified is None
                else f"mbist=graded unverified_checks={self.mbist_unverified} "
            )
            + ("mbist=not_graded(needs engine=x) " if self.mbist_left_out else "")
            + f"combined_coverage={combined}"
            + (" verified=true" if self.verified else "")
            + (
                " up_to_date=true"
                if self.up_to_date
                else f" seconds={self.seconds:.2f}"
            )
        )


def _combined_coverage(
    conn: Any, campaign_id: int, possible_credit: float
) -> float | None:
    from faultflow.db import summary
    from faultflow.jtag.store import report_blocks

    data = summary(conn, campaign_id=campaign_id, possible_credit=possible_credit)
    blocks = report_blocks(conn, campaign_id, data)
    return None if blocks is None else blocks[1]["test_coverage_percent"]


def _possible_count(conn: Any, run_id: int) -> int:
    from faultflow.jtag.store import ensure_tables

    ensure_tables(conn)  # a run recorded before possible detections were
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM jtag_possible WHERE run_id = ?", (run_id,)
        ).fetchone()[0]
    )


def _unknown_nets(cfg: FaultflowConfig, netlist: Path, top: str) -> list[int]:
    """With [simulation] engine = x, the nets an unknown blackbox drives: unknown in
    every cycle, as the scan protocol holds them."""
    if cfg.simulation.engine != "x" or not cfg.blackbox_x_instances:
        return []
    from faultflow.scan.x_mask import instance_output_nets

    module = json.loads(netlist.read_text(encoding="utf-8"))["modules"][top]
    return list(instance_output_nets(module, cfg.blackbox_x_instances))


class _SocTap(NamedTuple):
    """The TAP a project put into its SoC (faultflow.project.tap_access): the program
    that tests it, and the chip reset its registers also clear on."""

    program: Path
    reset: ChipReset
    # The blocks' IEEE 1500 WSPs are behind it: their boundary cells run on TCK
    # with nothing resetting them, unknown until a test loads them.
    wsp: bool = False


def _soc_tap(manifest: Mapping[str, Any]) -> _SocTap | None:
    """The scan manifest's SoC TAP (its wrapper's ``access``), if it has one."""
    access = (manifest.get("wrapper") or {}).get("access")
    if not isinstance(access, dict):
        return None
    if "program" not in access:
        raise JtagError(
            "the SoC was built before its TAP had a test program: run ff.py project "
            "again"
        )
    reset = access["reset"]
    return _SocTap(
        Path(str(access["program"])),
        ChipReset(str(reset["port"]), 0 if reset["active_low"] else 1),
        isinstance(access.get("wsp"), dict),
    )


def _require_scan_campaign(conn: Any, campaign_type: str) -> int:
    from faultflow.db.campaign import latest_campaign_id

    campaign_id = latest_campaign_id(conn, campaign_type)
    if campaign_id is None:
        raise JtagError("no scan campaign: run 'ff.py sim --scan' first")
    run = conn.execute(
        "SELECT completed_at FROM runs WHERE campaign_id = ? ORDER BY id DESC LIMIT 1",
        (campaign_id,),
    ).fetchone()
    if run is None or run["completed_at"] is None:
        raise JtagError(
            "the scan campaign has no completed run: finish 'ff.py sim --scan'"
        )
    return int(campaign_id)


def _on_campaign_engine(
    conn: Any, campaign_id: int, cfg: FaultflowConfig
) -> FaultflowConfig:
    """``cfg`` on the engine the scan campaign was graded on: ``sim --engine``
    overrides [simulation] engine for one run, and the campaign's faults, credits and
    report are that engine's. Found by its config hash; ``cfg`` as it is when
    neither engine's matches (the graph is then checked site by site)."""
    from faultflow.config import ENGINES
    from faultflow.runner.runner import Runner

    row = conn.execute(
        "SELECT config_hash FROM campaigns WHERE id = ?", (campaign_id,)
    ).fetchone()
    stored = str(row["config_hash"])
    if Runner(cfg).config_hash() == stored:
        return cfg
    for engine in ENGINES:
        if engine == cfg.simulation.engine:
            continue
        other = dataclasses.replace(
            cfg, simulation=dataclasses.replace(cfg.simulation, engine=engine)
        )
        if Runner(other).config_hash() == stored:
            return other
    return cfg


def _test_access(cfg: FaultflowConfig) -> AutombistTestAccess | None:
    """The [autombist] manifest's test_access block, if there is one and it has a
    TAP (a spec build synthesized without add_jtag has none)."""
    if cfg.autombist_manifest is None:
        return None
    from faultflow.integrations.autombist import load_autombist_manifest

    access = load_autombist_manifest(cfg.autombist_manifest).test_access
    return access if access is not None and access.has_tap else None


def network_access_opcode(access: AutombistTestAccess) -> int | None:
    """The opcode of the IJTAG_ACCESS instruction the manifest's network is behind, or
    None for EXTEST -- which a manifest without the field means -- and for a boundary
    register without a network ("none"). A plain-JTAG chip (autombist_chip) has no
    network instruction: a data register per branch, each behind its own."""
    if access.access == "jtag":
        raise JtagError(
            "the chip is plain JTAG (a data register per branch, each behind an "
            "instruction of its own); ff.py jtag programs an IJTAG network reached "
            "through EXTEST or IJTAG_ACCESS"
        )
    name = access.network_instruction
    if name == "none" and access.boundary is not None and not access.instruments:
        return None
    if name == "EXTEST":
        if access.network_opcode != EXTEST_OPCODE:
            raise JtagError(
                f"the manifest's network is behind EXTEST at opcode "
                f"{access.network_opcode:b}; EXTEST is all zeros"
            )
        return None
    if name == "IJTAG_ACCESS":
        return access.network_opcode
    raise JtagError(
        f"the manifest's network is behind {name}; ff.py jtag programs EXTEST and "
        "IJTAG_ACCESS"
    )


def chip_reset_of(access: AutombistTestAccess | None) -> ChipReset | None:
    """The chip reset the program pulses: the one the manifest's control TDRs also
    clear on, if any."""
    if access is None or access.chip_reset is None:
        return None
    return ChipReset(access.chip_reset, 0 if access.chip_reset_active_low else 1)


def tap_idcode(jtag: JtagConfig, access: AutombistTestAccess | None) -> int | None:
    """The IDCODE the program reads: the manifest's when it records the TAP's, else
    [jtag] idcode. A chip's record (it gives the instruction length) without an IDCODE
    is a TAP that has none. A [jtag] idcode set against the manifest's is refused."""
    if access is None or (
        access.idcode_value is None and access.instruction_length is None
    ):
        return jtag.idcode
    if jtag.idcode_given and jtag.idcode != access.idcode_value:
        given = "none" if jtag.idcode is None else f"0x{jtag.idcode:08X}"
        has = (
            "no IDCODE"
            if access.idcode_value is None
            else f"IDCODE 0x{access.idcode_value:08X}"
        )
        raise JtagError(
            f"[jtag] idcode {given} contradicts the manifest, whose TAP has {has}"
        )
    return access.idcode_value


def manifest_program(access: AutombistTestAccess, jtag: JtagConfig) -> TckProgram:
    """warptap's integrity program for the network the manifest describes, reached the
    way its TAP reaches it, and for its boundary register."""
    from faultflow.integrations.autombist import AutombistManifestError
    from faultflow.integrations.autombist_jtag import (
        AutombistJtagError,
        boundary_plan,
        rebuild_network,
    )

    opcode = network_access_opcode(access)
    idcode = tap_idcode(jtag, access)
    try:
        graph, root = rebuild_network(access)
        plan = None if access.boundary is None else boundary_plan(access.boundary)
    except (AutombistJtagError, AutombistManifestError) as exc:
        raise JtagError(f"{exc}; or pass --program") from exc
    reset = chip_reset_of(access)
    reset_pins = None
    if reset is not None and access.boundary is not None:
        cells = access.boundary.cells
        if any(c.port == reset.port and c.function == "input" for c in cells):
            reset_pins = {reset.port: reset.active}
    return program_from_warptap(
        graph,
        root,
        ir_width=access.instruction_length or jtag.ir_width,
        has_idcode=idcode is not None,
        idcode_value=idcode if idcode is not None else 1,
        margin=jtag.margin,
        exhaustive_opcodes=jtag.exhaustive_opcodes,
        ijtag_access_opcode=opcode,
        boundary=plan,
        reset_pins=reset_pins,
    )


def _pin_map(
    module: Mapping[str, Any],
    program: TckProgram,
    access: AutombistTestAccess | None,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]], list[tuple[str, str]]]:
    """The program's pins as netlist port bits: (drive, observe, inouts), each (pin
    name, port bit). A pin names a bit by its HDL number; the ranges the manifest
    records (or the netlist's own offset and upto) give its position."""
    ranges: dict[str, tuple[int, int, bool]] = {}
    if access is not None and access.boundary is not None:
        ranges = {p.name: (p.width, p.offset, p.upto) for p in access.boundary.ports}
    drive: list[tuple[str, str]] = []
    observe: list[tuple[str, str]] = []
    inouts: list[tuple[str, str]] = []
    ports = module.get("ports", {})
    for pin in program.pins:
        port = ports.get(pin.port)
        if port is None or port.get("direction") != pin.direction:
            raise JtagError(
                f"the TCK program's pin {pin.name} is no {pin.direction} of the chip"
            )
        width = len(port.get("bits", []))
        known = ranges.get(pin.port)
        offset = int(port.get("offset", 0)) if known is None else known[1]
        upto = bool(port.get("upto", 0)) if known is None else known[2]
        if pin.bit is None:
            position = 0 if width == 1 else -1
        else:
            position = pin.bit - offset
            if upto:
                position = width - 1 - position
        if not 0 <= position < width:
            raise JtagError(f"the chip's {pin.port} has no bit for pin {pin.name}")
        bit = pin.port if width == 1 else f"{pin.port}[{position}]"
        group = {"input": drive, "output": observe}.get(pin.direction, inouts)
        group.append((pin.name, bit))
    return drive, observe, inouts


def _build_setup(
    core: Any,
    cfg: FaultflowConfig,
    netlist: Path,
    access: AutombistTestAccess | None,
    program: TckProgram,
    soc_tap: _SocTap | None = None,
) -> JtagSetup:
    """The X-isolation proof of ``netlist`` for ``program``: its holds, the chip reset
    it pulses (the manifest's, or the SoC's TAP's), and for a version 2 program its
    pins."""
    from faultflow.scan.cell_map import resolve_scan_cell_map

    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    top = str(manifest["top"])
    drive: list[tuple[str, str]] = []
    observe: list[tuple[str, str]] = []
    inouts: list[tuple[str, str]] = []
    if program.pins:
        data = json.loads(netlist.read_text(encoding="utf-8"))
        drive, observe, inouts = _pin_map(data["modules"][top], program, access)
    jcfg = cfg.jtag
    return analyze(
        core,
        netlist,
        resolve_scan_cell_map(cfg),
        top,
        ports=JtagPorts(
            tck=jcfg.tck, tms=jcfg.tms, tdi=jcfg.tdi, trst_n=jcfg.trst_n, tdo=jcfg.tdo
        ),
        holds=dict(jcfg.hold),
        unsupported=cfg.simulation.unsupported_cells,
        blackbox_instances=list(cfg.blackbox_instances),
        chip_reset=chip_reset_of(access) if soc_tap is None else soc_tap.reset,
        drive=drive,
        observe=observe,
        clocks=_clock_pins(access, drive),
        allow_unknown=cfg.simulation.engine == "x" or _wsp_tap(soc_tap),
        inouts=inouts,
        unforced_tap=_wsp_tap(soc_tap),
    )


def _wsp_tap(soc_tap: _SocTap | None) -> bool:
    """Whether the SoC's TAP reaches its blocks' WSPs: their boundary cells, on TCK,
    are unknown until loaded, and the grade allows unknowns (it credits nothing
    where the fault-free machine is unknown)."""
    return soc_tap is not None and soc_tap.wsp


def _in_graph(
    core: Any,
    netlist: Path,
    cell_map: Path,
    policy: str,
    blackbox: list[str],
    faults: list[FaultRow],
) -> list[FaultRow]:
    """``faults`` with the compiled indices of the graph ``policy`` builds, found by
    site key: the campaign's indices are its own graph's (another with tester
    drivers on inout pads, or another engine's)."""
    index = {
        str(row["site_key"]): int(row["compiled_net_index"])
        for row in core.list_site_keys(str(netlist), str(cell_map), policy, blackbox)
    }
    missing = [f.site_key for f in faults if f.site_key not in index]
    if missing:
        raise JtagError(
            f"the graph ff.py jtag grades ({policy}) has no fault site {missing[0]}: "
            "the scan campaign and this config disagree (rerun 'ff.py sim --scan' "
            "with it)"
        )
    return [f._replace(compiled_net_index=index[f.site_key]) for f in faults]


def _clock_pins(
    access: AutombistTestAccess | None, drive: list[tuple[str, str]]
) -> list[str]:
    """The port bits of the clock pins the program drives (those with a boundary
    register's clock cell)."""
    if access is None or access.boundary is None:
        return []
    bits = dict(drive)
    names = [
        c.port if c.bit is None else f"{c.port}[{c.bit}]"
        for c in access.boundary.cells
        if c.function == "clock"
    ]
    return [bits[name] for name in names if name in bits]


def _instruction(opcode: int | None, ir_width: int) -> str:
    return "EXTEST" if opcode is None else f"IJTAG_ACCESS ({opcode:0{ir_width}b})"


def _program(
    cfg: FaultflowConfig,
    program_path: Path | None,
    access: AutombistTestAccess | None,
    soc_tap: _SocTap | None = None,
) -> TckProgram:
    path = program_path or cfg.jtag.program
    if path is None and soc_tap is not None:
        path = soc_tap.program
    if path is not None:
        program = load_program(path)
        expected = None if access is None else network_access_opcode(access)
        if access is not None and program.tap.ijtag_access_opcode != expected:
            width = program.tap.ir_width
            raise JtagError(
                f"the TCK program {path} reaches the network with "
                f"{_instruction(program.tap.ijtag_access_opcode, width)}, the "
                f"manifest's TAP with {_instruction(expected, width)}"
            )
        if access is not None and program.tap.has_boundary != (
            access.boundary is not None
        ):
            raise JtagError(
                f"the TCK program {path} and the manifest's TAP disagree on whether "
                "it has a boundary-scan register"
            )
        return program
    if cfg.autombist_manifest is None:
        raise JtagError(
            "no TCK program: pass --program, set [jtag] program, or build the design "
            "from an autoMBIST manifest with test_access ([autombist] manifest)"
        )
    if access is None:
        raise JtagError(
            f"{cfg.autombist_manifest} records no TAP (no test_access block, or a "
            "spec build synthesized without add_jtag): the design has no TAP to "
            "build a TCK program for"
        )
    return manifest_program(access, cfg.jtag)


def _mbist_program(
    cfg: FaultflowConfig, access: AutombistTestAccess | None, unknowns: bool
) -> tuple[TckProgram | None, bool]:
    """The BIST run to grade with the integrity program, and whether there is one
    the two-valued engine leaves out."""
    path = cfg.jtag.mbist_program
    if path is not None and not unknowns:
        raise JtagError(
            "[jtag] mbist_program is graded on the X engine only ([simulation] "
            "engine = x): the memories' outputs are unknown"
        )
    if path is None and access is not None:
        path = access.bist_program
    if path is None or not unknowns:
        return None, path is not None
    try:
        return load_program(path), False
    except JtagProgramError as exc:
        raise JtagError(str(exc)) from exc


def _unverified(program: TckProgram, golden: list[int | None]) -> int:
    """The care bits the fault-free simulation has no value for (a memory's)."""
    return sum(
        program.care[period] == "1" and value is None
        for period, value in zip(program.shift_periods(), golden)
    )


def _file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_jtag(
    cfg: FaultflowConfig,
    *,
    program_path: Path | None = None,
    force: bool = False,
    sim_threads: int | None = None,
    export: Path | None = None,
    verify: bool = False,
    reference: bool = False,
) -> JtagOutcome:
    """Grade, record and report; see the module docstring."""
    from faultflow.config import resolve_sim_threads
    from faultflow.db import campaign_type_of, connect
    from faultflow.reporter.coverage import write_reports
    from faultflow.runner.runner import _load_core
    from faultflow.scan.cell_map import resolve_scan_cell_map

    if verify:
        for tool in ("iverilog", "vvp"):
            need_tool(tool, "--verify")
    if cfg.fault_model.model != "stuck_at":
        raise JtagError(
            "ff.py jtag grades stuck-at faults only; fault_model is "
            f"{cfg.fault_model.model}"
        )
    taps = {cfg.jtag.tck, cfg.jtag.tms, cfg.jtag.tdi, cfg.jtag.trst_n, cfg.jtag.tdo}
    for section, settings in (
        ("compression", cfg.compression),
        ("compaction", cfg.compaction),
    ):
        if settings.enabled and settings.channel_port in taps:
            raise JtagError(
                f"[{section}] channel_port is {settings.channel_port}, a TAP port's "
                f"name: name the {section} channels something else"
            )
    core = _load_core()
    if core is None:
        raise JtagError("C++ extension _faultflow_core is required")
    if not cfg.scan_manifest_path.exists():
        raise JtagError(
            "no scan manifest: run 'ff.py scan' and 'ff.py sim --scan' first"
        )
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    netlist = Path(str(manifest["generic_json"]))
    cell_map = resolve_scan_cell_map(cfg)
    soc_tap = _soc_tap(manifest)
    access = None if soc_tap is not None else _test_access(cfg)
    try:
        program = _program(cfg, program_path, access, soc_tap)
    except JtagProgramError as exc:
        raise JtagError(str(exc)) from exc
    if export is not None:
        export.write_text(
            json.dumps(program.to_json(), indent=1) + "\n", encoding="utf-8"
        )
    with connect(cfg.db_path) as conn:
        campaign_id = _require_scan_campaign(
            conn, campaign_type_of(True, str(cfg.test_mode), cfg.scan_bypass)
        )
        cfg = _on_campaign_engine(conn, campaign_id, cfg)
    # The scan campaign's graph policy ("+x" on the X engine, whose x/z bits are
    # unknown).
    unsupported = cfg.simulation.graph_policy
    blackbox = list(cfg.blackbox_instances)

    start = time.perf_counter()
    # The X engine grades a chip with unknown values; the two-valued one doesn't
    # (the setup proof refuses it).
    unknowns = cfg.simulation.engine == "x" or _wsp_tap(soc_tap)
    unknown_nets = _unknown_nets(cfg, netlist, str(manifest["top"]))
    mbist, mbist_left_out = _mbist_program(cfg, access, unknowns)
    if mbist is not None and mbist.digest() == program.digest():
        mbist = None  # asked for as the program itself
    runs: list[_Run] = []
    for played in (program, mbist):
        if played is None:
            continue
        setup = _build_setup(core, cfg, netlist, access, played, soc_tap)
        # The tester drives each inout pad through a driver of its own, in a graph
        # that has it ("+io"): the same sites as the campaign's, other indices.
        policy = (
            f"{cfg.simulation.unsupported_cells}+io+x" if setup.inouts else unsupported
        )
        golden = golden_gate(
            core,
            netlist,
            cell_map,
            played,
            setup,
            unsupported=policy,
            blackbox=blackbox,
            unknowns=unknowns,
            unknown_nets=unknown_nets,
        )
        if verify:
            from faultflow.jtag.verify import verify_on_gate_level

            verify_on_gate_level(cfg, manifest, played, setup, golden)
        runs.append(_Run(played, setup, policy, golden))
    verified = verify
    setup = runs[0].setup
    beside = (mbist, runs[1].setup) if mbist is not None else None
    unverified = None if mbist is None else _unverified(mbist, runs[1].golden)

    key = run_key(
        program, _file_digest(netlist), setup, blackbox, unknowns, mbist=beside
    )
    periods = sum(len(run.program) for run in runs)
    credit = cfg.fault_model.possible_credit
    with connect(cfg.db_path) as conn:
        previous = latest_run(conn, campaign_id)
        if previous is not None and previous["run_key"] == key and not force:
            return JtagOutcome(
                graded=int(previous["graded"]),
                detected=int(
                    conn.execute(
                        "SELECT COUNT(*) FROM jtag_detections WHERE run_id = ?",
                        (int(previous["id"]),),
                    ).fetchone()[0]
                ),
                reset_path=int(previous["reset_path"]),
                periods=periods,
                seconds=time.perf_counter() - start,
                up_to_date=True,
                verified=verified,
                combined_coverage=_combined_coverage(conn, campaign_id, credit),
                possible=_possible_count(conn, int(previous["id"])),
                mbist_unverified=unverified,
                mbist_left_out=mbist_left_out,
            )
        faults = [
            FaultRow(
                id=int(row["id"]),
                site_key=str(row["fault_site_key"]),
                fault_type=str(row["fault_type"]).lower(),
                compiled_net_index=int(row["compiled_net_index"]),
            )
            for row in conn.execute(
                """
                SELECT id, fault_site_key, fault_type, compiled_net_index
                FROM faults
                WHERE campaign_id = ? AND exclusion IN ('none', 'jtag')
                  AND collapsed_into IS NULL
                ORDER BY id
                """,
                (campaign_id,),
            )
        ]
    threads = resolve_sim_threads(
        sim_threads if sim_threads is not None else cfg.simulation.sim_threads
    )
    grade: JtagGrade | None = None
    for run in runs:
        # The BIST run grades what the integrity program didn't detect.
        left = faults
        if grade is not None:
            left = [f for f in faults if f.id not in grade.detected]
        left = _in_graph(core, netlist, cell_map, run.policy, blackbox, left)
        part = grade_faults(
            core,
            netlist,
            cell_map,
            run.program,
            run.setup,
            left,
            unsupported=run.policy,
            blackbox=blackbox,
            sim_threads=threads,
            reference=reference,
            unknowns=unknowns,
            unknown_nets=unknown_nets,
        )
        grade = part if grade is None else merge_grades(grade, part, len(faults))
    assert grade is not None  # there is always the integrity program
    with connect(cfg.db_path) as conn:
        graded_beside = None if beside is None else (beside[0], unverified or 0)
        record_run(conn, campaign_id, key, program, setup, grade, mbist=graded_beside)
        write_reports(
            conn,
            cfg,
            scan_context={
                "pseudo_port_map": {},
                "manifest_hash": str(manifest.get("generic_json_hash", "")),
            },
            campaign_id=campaign_id,
        )
        combined = _combined_coverage(conn, campaign_id, credit)
    return JtagOutcome(
        graded=grade.graded,
        detected=len(grade.detected),
        reset_path=len(grade.reset_path),
        periods=periods,
        seconds=time.perf_counter() - start,
        up_to_date=False,
        verified=verified,
        combined_coverage=combined,
        possible=len(grade.possible),
        mbist_unverified=unverified,
        mbist_left_out=mbist_left_out,
    )
