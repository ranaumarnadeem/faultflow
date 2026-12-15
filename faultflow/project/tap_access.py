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

Two controls need not be inputs of the SoC (its ``exports``), a wrapper FaultFlow
generates reading them instead: the bypass of the SoC's own scan compression
(``[compression] bypass_port``), and the select of its channel network (``soc.dft``:
``dft_sel``, as wide as the blocks need). Their TDRs drive output ports of the SoC, 0 in
every mode's program. A second program per mode opens the bypass (``bypass_setups``),
and an INTEST program per block selects it (``block_setups``).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from faultflow.config import CompressionConfig, JtagConfig
from faultflow.control_trace import port_bits
from faultflow.integrations.autombist import _quote, _run_yosys
from faultflow.jtag.program import JtagProgramError, program_from_warptap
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
from faultflow.project.channel_network import SEL_PORT
from faultflow.project.manifest import AccessSpec, ProjectError
from faultflow.scan.access_setup import tap_setup
from faultflow.scan.setup import setup_to_list
from faultflow.wrap.record import MODES

# The TAP's cells in the composed SoC, and the [scan] nonscan_cells glob that
# selects them: test instruments, tested by their own program, never by scan.
PREFIX = "faultflow_access"
NONSCAN_GLOB = f"{PREFIX}__*"
# warptap's TAP has a 4-bit instruction register.
IR_WIDTH = 4
# A control's output of the host module.
_OUT = "__faultflow_tdr"
# What a control needs that is no SoC input, but could be a generated wrapper's.
_NEEDS = {
    CompressionConfig().bypass_port: "the bypass of the SoC's own scan compression "
    "needs [compression] enabled and bypass = true",
    SEL_PORT: "the channel network's select needs soc.dft",
}


def scan_holds(spec: AccessSpec) -> tuple[tuple[str, int], ...]:
    """The inputs every scan test of the SoC holds for the TAP: the chip reset
    inactive, TRST inactive and TCK at 0, so the TDRs keep what the setup program
    wrote."""
    return ((spec.reset.port, int(spec.reset.active_low)), ("trst_n", 1), ("tck", 0))


def check_soc(
    spec: AccessSpec, module: Mapping[str, Any], exports: Mapping[str, int]
) -> None:
    """Refuse a SoC (`module`, composed) the TAP can't go into. `exports`: the
    controls a generated wrapper reads, and their bits."""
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
        if control in exports:
            if port is not None:
                raise ProjectError(
                    f"soc.test_access: {control} is a control of the wrapper "
                    "FaultFlow generates around the SoC and a port of the SoC too"
                )
            continue
        if port is None or port.get("direction") != "input":
            raise ProjectError(
                f"soc.test_access: {control} isn't an input of the SoC"
                + (f"; {_NEEDS[control]}" if control in _NEEDS else "")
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
    exports: Mapping[str, int],
) -> dict[str, dict[str, int]]:
    """Each control's value in each test mode: the mode's, for a wrapper's mode pin
    (`mode_holds`: mode -> input -> value), 0 for one a generated wrapper reads
    (`exports`), else the one `holds` (soc.hold and [scan] hold) gives it in every test.
    """
    values: dict[str, dict[str, int]] = {}
    for control in spec.controls:
        per_mode: dict[str, int] = {}
        for mode in MODES:
            wanted = 0 if control in exports else mode_holds.get(mode, {}).get(control)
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


def _host_verilog(name: str, spec: AccessSpec, exports: Mapping[str, int]) -> str:
    def wire(port: str, control: str = "") -> str:
        width = exports.get(control, 1)
        bus = f"[{width - 1}:0] " if width > 1 else ""
        return f"wire {bus}{_escaped(port)}"

    ports = [f"input {wire(spec.reset.port)}"]
    ports += [f"input {wire(c, c)}" for c in spec.controls]
    ports += [f"output {wire(c + _OUT, c)}" for c in spec.controls]
    body = [f"  assign {_escaped(c + _OUT)} = {_escaped(c)};" for c in spec.controls]
    return "\n".join(
        [f"module {name} (", "  " + ",\n  ".join(ports), ");", *body, "endmodule", ""]
    )


def _escaped(name: str) -> str:
    return name if name.replace("_", "a").isalnum() else f"\\{name} "


def build_tap(
    spec: AccessSpec,
    soc_top: str,
    liberty: SynthLibrary,
    workdir: Path,
    exports: Mapping[str, int],
) -> tuple[dict[str, Any], JtagInsertion]:
    """The TAP and its network in a host module, synthesized: the module (Yosys
    JSON) and what warptap inserted. `exports`: the bits of each control a generated
    wrapper reads; any other has one."""
    workdir.mkdir(parents=True, exist_ok=True)
    host = f"{soc_top}_test_access"
    source = workdir / f"{host}.v"
    source.write_text(_host_verilog(host, spec, exports), encoding="utf-8")
    try:
        design = elaborate(DesignSources((source,)), host, workdir=workdir / "design")
        ports = [TestPort(c, "control", exports.get(c, 1)) for c in spec.controls]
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
    exports: Mapping[str, int],
) -> dict[str, list[int]]:
    """Put the host module `tap` into the composed SoC `module`, in place: the
    controls' ports leave it, their nets driven by the TDRs; the TAP's pins join
    it; its reset is the SoC's. A control a generated wrapper reads (`exports`), no
    input of the SoC, joins it as an output its TDR drives. Returns each control's
    nets."""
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
        if control in exports:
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
        if control not in exports:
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
    exports: Mapping[str, int],
    selects: Mapping[str, int],
    grading: JtagConfig,
) -> dict[str, Any]:
    """The SoC wrapper record's ``access``: each control's nets and per-mode values,
    the setup program that loads them in each mode, and the ICL and BSDL. With the
    compression bypass among the `exports`, also the mode's program that opens it;
    with the channel network's select, the INTEST program of each block in `selects`
    (instance -> the select's value).

    Beside them the program that tests the TAP and its network themselves, warptap's for
    the very network inserted (``program``, which ``ff.py project`` grades them with;
    `grading`: its options, [jtag] margin and exhaustive_opcodes)."""

    def program(mode: str, control: str = "", value: int = 0) -> list[dict[str, Any]]:
        steps = control_steps(
            [
                ControlSpec(c, value if c == control else values[c][mode])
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

    record: dict[str, Any] = {"setups": {mode: program(mode) for mode in MODES}}
    if exports:
        record["exports"] = list(exports)
    for control in exports:
        if control == SEL_PORT:
            record["block_setups"] = {
                instance: program("intest", control, value)
                for instance, value in selects.items()
            }
        else:
            record["bypass_setups"] = {
                mode: program(mode, control, 1) for mode in MODES
            }
    out.mkdir(parents=True, exist_ok=True)
    try:
        icl, bsdl = write_descriptions(jtag, spec.jtag, soc_top, out)
    except InsertError as exc:
        raise ProjectError(f"soc.test_access: {exc}") from exc
    try:
        integrity = program_from_warptap(
            jtag.graph,
            jtag.root,
            ir_width=IR_WIDTH,
            has_idcode=True,
            idcode_value=jtag.idcode,
            margin=grading.margin,
            exhaustive_opcodes=grading.exhaustive_opcodes,
            ijtag_access_opcode=jtag.opcode,
        )
    except JtagProgramError as exc:
        raise ProjectError(f"soc.test_access: {exc}") from exc
    tested_with = out / f"{soc_top}_tap_program.json"
    tested_with.write_text(
        json.dumps(integrity.to_json(), indent=1) + "\n", encoding="utf-8"
    )
    return {
        "reset": {"port": spec.reset.port, "active_low": spec.reset.active_low},
        "controls": {
            c: {"nets": control_nets[c], "values": dict(values[c])}
            for c in spec.controls
        },
        **record,
        "program": str(tested_with),
        "icl": str(icl),
        "bsdl": str(bsdl),
    }
