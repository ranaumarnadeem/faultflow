"""Test access without a memory: the chip's static test inputs (``controls`` in the
insertion file) put behind a JTAG TAP, and/or an IEEE 1149.1 boundary-scan register
on its pins (``boundary_scan``), on that TAP.

Each control port becomes a WRITE TDR of the IJTAG network warptap inserts, the port
leaves the chip and its net keeps the port's name -- driven by the TDR. The TDR
clears on TRST and on the chip reset, so the control is 0 until written. The test
setup program (``<top>_access_setup.json``, :mod:`faultflow.scan.access_setup`) is the
IJTAG write of every control's value, retargeted to TCK periods by warptap and
played through the TAP's pins; ``[scan] test_setup`` names it, scan holds TRST
inactive and TCK at 0 after it, and the TDRs are *programmed* non-scan flops
(:mod:`faultflow.scan.nonscan`): the program leaves them at their values, from any
power-up state, and they hold. ``<top>_access.pdl`` is the same write as IEEE 1687
PDL, beside the ICL and BSDL.

A control marked ``export`` is a bit the design doesn't have: its TDR drives an output
port of the inserted chip instead, which a wrapper FaultFlow generates around it reads
(``[compression] bypass_port``), and ``<top>_access_setup_<port>.json`` is the program
of the mode it is for, the same but for that bit.

The boundary register's cells and the TAP are test instruments (``ff.py jtag`` tests
them); its mode muxes on the output path stay scan's. Without controls there is no
network, no setup program, and scan holds TRST active.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from faultflow.integrations.autombist import _quote, _run_yosys
from faultflow.mbist.insert import (
    InsertResult,
    Modules,
    _read_back,
    _recheck,
    _refuse_unsupported,
    has_tristate_driver,
)
from faultflow.mbist.jtag import (
    WARPTAP_MODULES,
    JtagInsertion,
    TestPort,
    boundary_summary,
    check_names,
    insert_boundary,
    insert_network,
    write_descriptions,
)
from faultflow.mbist.manifest import chip_manifest
from faultflow.mbist.netlist import InsertError
from faultflow.mbist.program import Step, Vector, retarget
from faultflow.mbist.sdc import crossings, rtl_sdc
from faultflow.mbist.spec import ControlSpec, MbistSpec
from faultflow.mbist.yosys import elaborate
from faultflow.scan.access_setup import tap_setup
from faultflow.scan.setup import SETUP_FORMAT, setup_to_list

SETUP_FILE = "{top}_access_setup.json"
# The program of the mode an exported control is for: that control at its other value.
MODE_SETUP_FILE = "{top}_access_setup_{port}.json"
PDL_FILE = "{top}_access.pdl"


def control_ports(
    top_module: dict[str, Any],
    controls: Sequence[ControlSpec],
    reset_port: str,
) -> list[TestPort]:
    """The WRITE TDR of each control: its port must be an input of the top, wide
    enough for its value, and not the chip reset. An exported control's is no port of
    the design: it is added here, an input that drives nothing, which warptap gives
    its TDR like the others' (export_ports then shows the TDR as an output)."""
    ports = top_module.get("ports", {})
    found = []
    for control in controls:
        if control.export:
            _add_input(top_module, control.port)
        port = ports.get(control.port)
        if port is None:
            raise InsertError(
                f"controls: the top has no port {control.port!r} "
                f"(ports: {', '.join(sorted(ports))})"
            )
        if port.get("direction") != "input":
            raise InsertError(
                f"controls: {control.port!r} is an {port.get('direction')}, not an "
                "input of the chip"
            )
        if control.port == reset_port:
            raise InsertError(
                f"controls: {control.port!r} is the chip reset, which the TDRs "
                "already clear on"
            )
        width = len(port.get("bits", []))
        if control.value >> width:
            raise InsertError(
                f"controls: {control.port!r} is {width} bit(s) wide; its value "
                f"{control.value:#x} doesn't fit"
            )
        found.append(TestPort(control.port, "control", width))
    return found


def _add_input(top_module: dict[str, Any], name: str) -> None:
    ports, netnames = top_module["ports"], top_module.setdefault("netnames", {})
    if name in ports or name in netnames:
        kind = "port" if name in ports else "net"
        raise InsertError(
            f"controls: the top already has a {kind} {name!r}; an exported control is "
            "a new bit (leave out export to put the port behind the TAP)"
        )
    used = [0]
    for entry in (*ports.values(), *netnames.values()):
        used += [bit for bit in entry.get("bits", []) if isinstance(bit, int)]
    for cell in top_module.get("cells", {}).values():
        for bits in cell.get("connections", {}).values():
            used += [bit for bit in bits if isinstance(bit, int)]
    bit = max(used) + 1
    ports[name] = {"direction": "input", "bits": [bit]}
    netnames[name] = {"hide_name": 0, "bits": [bit], "attributes": {}}


def export_ports(top_module: dict[str, Any], controls: Sequence[ControlSpec]) -> None:
    """Show each exported control's TDR as an output port of its name (after the
    insertion, which left its net that name)."""
    for control in controls:
        if control.export:
            top_module["ports"][control.port] = {
                "direction": "output",
                "bits": list(top_module["netnames"][control.port]["bits"]),
            }


def control_steps(controls: Sequence[ControlSpec]) -> list[Step]:
    """The IJTAG program: each control written, each write applied on its own."""
    steps: list[Step] = []
    for control in controls:
        steps.append(Step("write", control.port, control.value))
        steps.append(Step("apply"))
    return steps


def control_summary(control: ControlSpec) -> dict[str, Any]:
    """insertion.json's entry for a control."""
    summary: dict[str, Any] = {"port": control.port, "value": control.value}
    return {**summary, "export": True} if control.export else summary


def mode_setups_summary(modes: Mapping[str, Path]) -> dict[str, Any]:
    """insertion.json's entry for the exported controls' other programs, if any."""
    if not modes:
        return {}
    return {"mode_setups": {port: str(path) for port, path in modes.items()}}


def _periods(vectors: Sequence[Vector]) -> list[tuple[int, int]]:
    runs = [v for v in vectors if v.kind != "tck"]
    if runs:
        raise InsertError("the controls' program unexpectedly runs a clock")
    return [(v.tms, v.tdi) for v in vectors]


def write_access_files(
    jtag: JtagInsertion,
    spec: MbistSpec,
    top: str,
    out: Path,
    *,
    modes: dict[str, Path] | None = None,
) -> tuple[Path, Path]:
    """`<top>_access_setup.json` (the test setup program) and `<top>_access.pdl`. Per
    exported control also the program of its other value, whose path goes into `modes`
    by the control's port."""
    from warptap.icl_emit import (  # type: ignore[import-not-found]
        INSTRUMENT_MODULE_PREFIX,
    )

    reset = spec.reset
    assert reset is not None

    def write_setup(path: Path, controls: Sequence[ControlSpec]) -> Path:
        vectors = retarget(
            jtag.graph, jtag.root, control_steps(controls), opcode=jtag.opcode
        )
        cycles = tap_setup(
            _periods(vectors),
            reset_port=reset.port,
            reset_active_low=reset.active_low,
        )
        program = {"format": SETUP_FORMAT, "cycles": setup_to_list(cycles)}
        path.write_text(json.dumps(program) + "\n", encoding="utf-8")
        return path

    setup = write_setup(out / SETUP_FILE.format(top=top), spec.controls)
    # Each program's controls, by its PDL procedure.
    programs = {"set_controls": spec.controls}
    for exported in (c for c in spec.controls if c.export):
        other = tuple(
            replace(c, value=1 - c.value) if c is exported else c for c in spec.controls
        )
        path = out / MODE_SETUP_FILE.format(top=top, port=exported.port)
        write_setup(path, other)
        programs[f"set_controls_{exported.port}"] = other
        if modes is not None:
            modes[exported.port] = path
    widths = {p.name: p.width for p in jtag.ports}
    lines = [
        f"# IEEE 1687 PDL: load the static controls of {top} through the TAP.",
        "# Generated by FaultFlow mbist-insert (controls). Run after TRST with the",
        "# chip reset released; the network is selected by IJTAG_ACCESS "
        f"(IR {jtag.opcode:04b}).",
        "",
        f"iProcsForModule {top}",
    ]
    for name, controls in programs.items():
        lines += ["", f"iProc {name} {{}} {{"]
        for control in controls:
            register = f"{INSTRUMENT_MODULE_PREFIX}{control.port}.DR"
            value = "0b" + format(control.value, f"0{widths[control.port]}b")
            lines += [f"    iWrite {register} {value}", "    iApply"]
        lines.append("}")
    lines.append("")
    pdl = out / PDL_FILE.format(top=top)
    pdl.write_text("\n".join(lines), encoding="utf-8")
    return setup, pdl


def access_insert(
    spec: MbistSpec,
    top: str,
    *,
    out: Path,
    taken: Iterable[str] = (),
    cells: Sequence[Path] = (),
    tristate: bool = False,
) -> InsertResult:
    """Put the controls of `spec` behind a TAP in the design under `top`, and its
    boundary register on its pins, writing `<top>_mbist.v`, its SDC, manifest, BSDL
    and, with controls, ICL, setup program and PDL into `out`. `tristate`: the
    design may drive a pad through a tri-state driver (the X engine's)."""
    if spec.reset is None:
        raise InsertError("mbist-insert needs the chip reset: reset: {port, active}")
    if spec.jtag is None:
        raise InsertError("controls and boundary_scan need jtag")
    out.mkdir(parents=True, exist_ok=True)
    work = out / "work"
    design = elaborate(spec.design, top, workdir=work / "design", cells=cells)
    _refuse_unsupported(design.netlist, tristate=tristate)
    modules: Modules = design.netlist["modules"]
    taken_names = set(taken)
    check_names(modules, top, taken_names)
    taken_names |= set(WARPTAP_MODULES)
    if top not in modules:
        raise InsertError(f"the design has no module {top}")
    ports = control_ports(modules[top], spec.controls, spec.reset.port)
    if spec.boundary_scan is None:
        jtag = insert_network(
            design.netlist, top, ports, reset=spec.reset, jtag=spec.jtag
        )
    else:
        jtag = insert_boundary(
            design.netlist,
            top,
            ports,
            reset=spec.reset,
            jtag=spec.jtag,
            boundary=spec.boundary_scan,
        )
    export_ports(modules[top], spec.controls)

    merged = work / f"{top}_mbist.json"
    merged.write_text(json.dumps(design.netlist), encoding="utf-8")
    rtl = out / f"{top}_mbist.v"
    _run_yosys(
        [f"read_json {_quote(merged)}", f"write_verilog -noattr {_quote(rtl)}"],
        log_path=work / "write_verilog.log",
        script_path=work / "write_verilog.ys",
        error_message="Yosys could not write the inserted design",
    )
    _recheck(spec.design, rtl, top, design.problems, {}, work / "recheck", cells)

    icl, bsdl = write_descriptions(jtag, spec.jtag, top, out)
    setup: Path | None = None
    pdl: Path | None = None
    modes: dict[str, Path] = {}
    if spec.controls:
        setup, pdl = write_access_files(jtag, spec, top, out, modes=modes)
    sdc = out / f"{top}_mbist.sdc"
    sdc.write_text(rtl_sdc(rtl.name, crossings([], jtag)), encoding="utf-8")
    manifest = out / "manifest.json"
    data = chip_manifest(
        top,
        rtl,
        [],
        root=out,
        jtag=jtag,
        top_cells=modules[top].get("cells", {}),
        reset=spec.reset,
        icl=icl,
        bsdl=bsdl,
    )
    manifest.write_text(
        json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    _read_back(manifest, jtag)

    report = out / "insertion.json"
    report.write_text(
        json.dumps(
            {
                "top": top,
                "rtl": str(rtl),
                "sdc": str(sdc),
                "manifest": str(manifest),
                "memories": [],
                "controls": [control_summary(c) for c in spec.controls],
                "module_copies": {},
                "jtag": {
                    "icl": None if icl is None else str(icl),
                    "bsdl": str(bsdl),
                    "access_pdl": None if pdl is None else str(pdl),
                    "setup": None if setup is None else str(setup),
                    **mode_setups_summary(modes),
                    "network_instruction": (
                        "IJTAG_ACCESS" if jtag.has_network else "none"
                    ),
                    "network_opcode": jtag.opcode if jtag.has_network else None,
                    "idcode": jtag.idcode,
                    "instruments": [p.name for p in jtag.ports],
                },
                **(
                    {}
                    if jtag.boundary is None
                    else {"boundary_scan": boundary_summary(jtag.boundary)}
                ),
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return InsertResult(
        rtl=rtl,
        report=report,
        top=top,
        memories=(),
        copies={},
        manifest=manifest,
        sdc=sdc,
        jtag=jtag,
        icl=icl,
        bsdl=bsdl,
        pdl=pdl,
        setup=setup,
        mode_setups=modes,
        controls=spec.controls,
        access_pdl=pdl,
        has_tristate=has_tristate_driver(design.netlist),
    )
