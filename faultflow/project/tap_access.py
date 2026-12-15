"""A SoC's static test inputs behind a TAP (``soc.test_access``).

The inputs it names -- wrapper mode pins, or others a test holds -- leave the chip:
each becomes a WRITE TDR of a TAP and an IJTAG network FaultFlow puts into the
composed SoC, driving the net the input drove. The TDRs clear on TRST and on the
chip reset, so every control is 0 until written; per test mode a setup program
(:mod:`faultflow.scan.setup`) loads the mode's values through the TAP, and the
scan test then holds TRST inactive and TCK at 0, the TDRs *programmed* non-scan
flops (:mod:`faultflow.scan.nonscan`).

The TAP is built in a module of its own, a host whose ports are the chip reset and
the controls' nets, with warptap's insertion and the frozen, nested synthesis an
inserted MBIST design gets (:mod:`faultflow.mbist.synth`), and spliced into the
SoC under ``faultflow_access__``: no synthesis pass ever sees the SoC and the TAP
together.

One control need not be an input of the SoC: the bypass of the SoC's own scan
compression (``[compression] bypass_port``), which the decompressor's wrapper reads.
Its TDR drives an output port of the SoC, 0 in every mode's program; a second program
per mode leaves it at 1 (``bypass_setups``).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from faultflow.config import CompressionConfig
from faultflow.control_trace import port_bits
from faultflow.integrations.autombist import _quote, _run_yosys
from faultflow.mbist.access import control_steps
from faultflow.mbist.jtag import (
    TAP_PORTS,
    JtagInsertion,
    TestPort,
    insert_network,
    write_descriptions,
)
from faultflow.mbist.netlist import InsertError
from faultflow.mbist.program import retarget
from faultflow.mbist.spec import ControlSpec, DesignSources
from faultflow.mbist.synth import synthesize_inserted
from faultflow.mbist.yosys import elaborate
from faultflow.pdk.synth import SynthLibrary
from faultflow.project.assemble import _next_net_id
from faultflow.project.manifest import AccessSpec, ProjectError
from faultflow.scan.access_setup import tap_setup
from faultflow.scan.setup import setup_to_list
from faultflow.wrap.record import MODES

# The TAP's cells in the composed SoC, and the [scan] nonscan_cells glob that
# selects them: test instruments, tested by their own program, never by scan.
PREFIX = "faultflow_access"
NONSCAN_GLOB = f"{PREFIX}__*"
# A control's output of the host module.
_OUT = "__faultflow_tdr"


def scan_holds(spec: AccessSpec) -> tuple[tuple[str, int], ...]:
    """The inputs every scan test of the SoC holds for the TAP: the chip reset
    inactive, TRST inactive and TCK at 0, so the TDRs keep what the setup program
    wrote."""
    return ((spec.reset.port, int(spec.reset.active_low)), ("trst_n", 1), ("tck", 0))


def check_soc(
    spec: AccessSpec, module: Mapping[str, Any], bypass: str | None = None
) -> None:
    """Refuse a SoC (`module`, composed) the TAP can't go into. `bypass`: the
    bypass port of the SoC's own scan compression, if it has one."""
    ports = module.get("ports", {})
    taken = [port for port in TAP_PORTS if port in ports]
    if taken:
        raise ProjectError(
            f"soc.test_access adds a TAP with pins {', '.join(TAP_PORTS)}; the SoC "
            f"already has {', '.join(taken)}"
        )
    inputs = {name for name, _ in port_bits(module, "input")}
    for control in spec.controls:
        port = ports.get(control)
        if control == bypass:
            if port is not None:
                raise ProjectError(
                    f"soc.test_access: {control} is the SoC's compression bypass "
                    "([compression] bypass_port) and a port of the SoC too"
                )
            continue
        if port is None or port.get("direction") != "input":
            raise ProjectError(
                f"soc.test_access: {control} isn't an input of the SoC"
                + (
                    "; the bypass of the SoC's own scan compression needs "
                    "[compression] enabled and bypass = true"
                    if control == CompressionConfig().bypass_port
                    else ""
                )
            )
        if len(port.get("bits", [])) != 1 or control not in inputs:
            raise ProjectError(
                f"soc.test_access: {control} is a bus; one-bit controls only"
            )
    if spec.reset.port not in inputs:
        raise ProjectError(
            f"soc.test_access: the reset {spec.reset.port} isn't an input of the SoC"
        )


def control_values(
    spec: AccessSpec,
    mode_holds: Mapping[str, Mapping[str, int]],
    holds: Mapping[str, int],
    bypass: str | None = None,
) -> dict[str, dict[str, int]]:
    """Each control's value in each test mode: the mode's, for a wrapper's mode pin
    (`mode_holds`: mode -> input -> value), 0 for the compression bypass (`bypass`),
    else the one `holds` (soc.hold and [scan] hold) gives it in every test."""
    values: dict[str, dict[str, int]] = {}
    for control in spec.controls:
        per_mode: dict[str, int] = {}
        for mode in MODES:
            wanted = 0 if control == bypass else mode_holds.get(mode, {}).get(control)
            held = holds.get(control)
            if wanted is not None and held is not None and wanted != held:
                raise ProjectError(
                    f"{control} is held at {held}; the {mode} mode needs it at {wanted}"
                )
            value = wanted if wanted is not None else held
            if value is None:
                raise ProjectError(
                    f"soc.test_access: {control} has no value in the SoC's tests: "
                    "it is no wrapper mode pin, and neither soc.hold nor [scan] hold "
                    "gives it one"
                )
            per_mode[mode] = int(value)
        values[control] = per_mode
    return values


def _host_verilog(name: str, spec: AccessSpec) -> str:
    inputs = [spec.reset.port, *spec.controls]
    ports = [f"input wire {_escaped(port)}" for port in inputs]
    ports += [f"output wire {_escaped(c + _OUT)}" for c in spec.controls]
    body = [f"  assign {_escaped(c + _OUT)} = {_escaped(c)};" for c in spec.controls]
    return "\n".join(
        [f"module {name} (", "  " + ",\n  ".join(ports), ");", *body, "endmodule", ""]
    )


def _escaped(name: str) -> str:
    return name if name.replace("_", "a").isalnum() else f"\\{name} "


def build_tap(
    spec: AccessSpec, soc_top: str, liberty: SynthLibrary, workdir: Path
) -> tuple[dict[str, Any], JtagInsertion]:
    """The TAP and its network in a host module, synthesized: the module (Yosys
    JSON) and what warptap inserted."""
    workdir.mkdir(parents=True, exist_ok=True)
    host = f"{soc_top}_test_access"
    source = workdir / f"{host}.v"
    source.write_text(_host_verilog(host, spec), encoding="utf-8")
    try:
        design = elaborate(DesignSources((source,)), host, workdir=workdir / "design")
        ports = [TestPort(control, "control", 1) for control in spec.controls]
        jtag = insert_network(
            design.netlist, host, ports, reset=spec.reset, jtag=spec.jtag
        )
        merged = workdir / f"{host}.json"
        merged.write_text(json.dumps(design.netlist), encoding="utf-8")
        rtl = workdir / f"{host}_tap.v"
        _run_yosys(
            [f"read_json {_quote(merged)}", f"write_verilog -noattr {_quote(rtl)}"],
            log_path=workdir / "write_verilog.log",
            script_path=workdir / "write_verilog.ys",
            error_message="Yosys could not write the SoC's TAP",
        )
        chip = synthesize_inserted(
            rtl,
            host,
            {},
            libs=[],
            liberty=liberty,
            workdir=workdir / "synth",
            top_leaves=jtag.instances(),
        )
    except InsertError as exc:
        raise ProjectError(f"soc.test_access: {exc}") from exc
    data = json.loads(chip.composed_json.read_text(encoding="utf-8"))
    return data["modules"][host], jtag


def splice_tap(
    module: dict[str, Any],
    tap: Mapping[str, Any],
    spec: AccessSpec,
    bypass: str | None = None,
) -> dict[str, list[int]]:
    """Put the host module `tap` into the composed SoC `module`, in place: the
    controls' ports leave it, their nets driven by the TDRs; the TAP's pins join
    it; its reset is the SoC's. The compression bypass (`bypass`), no input of the
    SoC, joins it as an output its TDR drives. Returns each control's nets."""
    ports = module["ports"]
    next_net = _next_net_id(module)
    mapping: dict[int, int] = {}
    control_nets: dict[str, list[int]] = {}

    def fresh(bit: int) -> int:
        nonlocal next_net
        if bit not in mapping:
            mapping[bit] = next_net
            next_net += 1
        return mapping[bit]

    def bind(host_port: str, soc_port: str) -> list[int]:
        host_bits = tap["ports"][host_port]["bits"]
        soc_bits = ports[soc_port]["bits"]
        for host_bit, soc_bit in zip(host_bits, soc_bits, strict=True):
            if not isinstance(host_bit, int) or not isinstance(soc_bit, int):
                raise ProjectError(f"soc.test_access: {soc_port} is tied to a value")
            if mapping.setdefault(host_bit, soc_bit) != soc_bit:
                raise ProjectError(f"soc.test_access: {soc_port} shares a net")
        return [int(b) for b in soc_bits]

    for control in spec.controls:
        if control == bypass:
            bits = [fresh(int(b)) for b in tap["ports"][control + _OUT]["bits"]]
            ports[control] = {"direction": "output", "bits": bits}
            control_nets[control] = bits
        else:
            control_nets[control] = bind(control + _OUT, control)
    bind(spec.reset.port, spec.reset.port)
    added = {
        port: {
            "direction": tap["ports"][port]["direction"],
            "bits": [fresh(int(b)) for b in tap["ports"][port]["bits"]],
        }
        for port in TAP_PORTS
    }
    names = module.setdefault("netnames", {})
    cells = module.setdefault("cells", {})
    for name, cell in tap.get("cells", {}).items():
        copy = json.loads(json.dumps(cell))
        copy["connections"] = {
            pin: [fresh(b) if isinstance(b, int) else b for b in bits]
            for pin, bits in copy.get("connections", {}).items()
        }
        cells[f"{PREFIX}__{name}"] = copy
    for name, net in tap.get("netnames", {}).items():
        # A name holding constants (a function's unused internal wire) names no
        # net; kept, it would add a constant's fault sites to the SoC.
        if not all(isinstance(b, int) for b in net["bits"]):
            continue
        copy = json.loads(json.dumps(net))
        copy["bits"] = [fresh(b) for b in copy["bits"]]
        names[f"{PREFIX}__{name}"] = copy
    for control in spec.controls:
        if control != bypass:
            del ports[control]
        names.setdefault(
            control, {"hide_name": 0, "bits": control_nets[control], "attributes": {}}
        )
    for port, info in added.items():
        ports[port] = info
        names[port] = {"hide_name": 0, "bits": info["bits"], "attributes": {}}
    return control_nets


def access_record(
    spec: AccessSpec,
    jtag: JtagInsertion,
    values: Mapping[str, Mapping[str, int]],
    control_nets: Mapping[str, list[int]],
    soc_top: str,
    out: Path,
    bypass: str | None = None,
) -> dict[str, Any]:
    """The SoC wrapper record's ``access``: each control's nets and per-mode values,
    the setup program that loads them in each mode -- and with the compression bypass
    (`bypass`) among them, the one that also opens it -- and the ICL and BSDL."""

    def program(mode: str, opened: bool) -> list[dict[str, Any]]:
        steps = control_steps(
            [
                ControlSpec(c, 1 if opened and c == bypass else values[c][mode])
                for c in spec.controls
            ]
        )
        vectors = retarget(jtag.graph, jtag.root, steps, opcode=jtag.opcode)
        if any(v.kind != "tck" for v in vectors):
            raise ProjectError("soc.test_access: the program unexpectedly runs a clock")
        return setup_to_list(
            tap_setup(
                [(v.tms, v.tdi) for v in vectors],
                reset_port=spec.reset.port,
                reset_active_low=spec.reset.active_low,
            )
        )

    setups = {mode: program(mode, False) for mode in MODES}
    opens = (
        {"bypass_setups": {mode: program(mode, True) for mode in MODES}}
        if bypass in spec.controls
        else {}
    )
    out.mkdir(parents=True, exist_ok=True)
    try:
        icl, bsdl = write_descriptions(jtag, spec.jtag, soc_top, out)
    except InsertError as exc:
        raise ProjectError(f"soc.test_access: {exc}") from exc
    return {
        "reset": {"port": spec.reset.port, "active_low": spec.reset.active_low},
        "controls": {
            c: {"nets": control_nets[c], "values": dict(values[c])}
            for c in spec.controls
        },
        "setups": setups,
        **opens,
        "icl": str(icl),
        "bsdl": str(bsdl),
    }
