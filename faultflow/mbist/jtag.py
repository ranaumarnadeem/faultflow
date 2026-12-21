"""The JTAG side of mbist-insert: a TAP and an IJTAG network, inserted by
warptap, in place of the test ports threaded to the top -- and, with
`boundary_scan`, an IEEE 1149.1 boundary-scan register on the same TAP.

Every control port becomes a WRITE TDR that also clears on the chip reset
(warptap's chip_reset: test_mode can't come up 1 without TRST), every status
port a READ TDR that captures through two TCK flops (capture_sync: the status
comes from the memory's clock domain), and a dedicated IJTAG_ACCESS instruction
selects the network (ijtag_access_opcode), so a board-level EXTEST can't start a
BIST. The threaded ports are then removed: the chip gains only the TAP's five
pins.

The boundary register is warptap's two-state one (no tri-state buffer, which the
two-valued engine can't hold): one cell per pin bit, each output's mode mux a cell
of its own. TDO is driven low outside the shift states for the same reason
(tdo_drive="low").
"""

from __future__ import annotations

import importlib
import inspect
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from faultflow.mbist.netlist import InsertError
from faultflow.mbist.spec import BoundarySpec, JtagSpec, ResetSpec

TAP_PORTS = ("tck", "tms", "tdi", "tdo", "trst_n")
# The modules warptap adds for this network, and for a boundary register.
WARPTAP_MODULES = (
    "tap_core",
    "sib_cell",
    "bc1_shift_only",
    "bc1_shift_only_sync",
    "instrument_write",
    "instrument_write_clr",
    "tck_reset_sync",
    "tap_core_access",
    "bc2_output2",
    "bsr_mode_mux",
    "bsr_decode",
)
# warptap names every cell and wire it adds to the top with this prefix.
WARPTAP_PREFIX = "warptap_"
# The instance warptap gives the control TDRs' clear synchronizer.
CHIP_RESET_SYNC = "warptap_chip_reset_sync"


@dataclass(frozen=True)
class TestPort:
    """A test port threaded to the top, put behind the network: a control port
    becomes a WRITE TDR, a status port a READ TDR (an autombist_jtag
    PortInstrument)."""

    name: str
    role: str  # "control" | "status"
    width: int
    capture_sync: bool = False


@dataclass(frozen=True)
class JtagInsertion:
    ports: tuple[TestPort, ...]  # in network order, TDI side first
    graph: Any  # warptap PhysicalGraph
    root: Any  # warptap ModuleInstance
    opcode: int  # IJTAG_ACCESS's
    idcode: int
    # Every cell warptap added to the top -> its type.
    cells: dict[str, str]
    # The boundary register on the same TAP (warptap's two-state BsrPlan), or None.
    # Without ports there is no network: `graph` is empty and `opcode` unused.
    boundary: Any = None

    @property
    def has_network(self) -> bool:
        return bool(self.ports) or bool(getattr(self.graph, "chain", ()))

    def instances(self) -> dict[str, str]:
        """The cells that instantiate warptap's modules -> the module: the TAP,
        the SIBs, the TDR bits and the TDRs' clear synchronizer. (The others
        are the top's own logic: the network's select decode, an inverter.)"""
        return {c: t for c, t in self.cells.items() if not t.startswith("$")}


def check_names(
    modules: dict[str, dict[str, Any]], top: str, taken: Iterable[str]
) -> None:
    """Refuse a design the TAP can't be added to: one with a TAP pin already
    (a chip with its own TAP isn't supported), a module or liberty cell named
    like one warptap adds, or a top-level cell or wire with warptap's prefix."""
    top_module = modules[top]
    pins = [p for p in TAP_PORTS if p in top_module.get("ports", {})]
    if pins:
        raise InsertError(
            f"the top already has port(s) {pins}: mbist-insert adds a JTAG TAP with "
            f"ports {', '.join(TAP_PORTS)}, and a chip with a TAP of its own isn't "
            "supported"
        )
    taken_names = set(taken)
    clash = sorted(m for m in WARPTAP_MODULES if m in modules or m in taken_names)
    if clash:
        raise InsertError(
            f"the design or the liberty already has {clash}, module names the JTAG "
            "TAP and network need"
        )
    named = [*top_module.get("cells", {}), *top_module.get("netnames", {})]
    used = sorted({n for n in named if n.startswith(WARPTAP_PREFIX)})
    if used:
        raise InsertError(
            f"the top already has cells or wires named {used[:5]}: the names "
            f"starting {WARPTAP_PREFIX} are the JTAG network's"
        )


def _require_warptap() -> None:
    from faultflow.integrations.autombist_jtag import warptap_available

    if not warptap_available():
        raise InsertError(
            "jtag needs warptap importable (pip install -e <a warptap clone>)"
        )


def insert_network(
    netlist: dict[str, Any],
    top: str,
    ports: Sequence[TestPort],
    *,
    reset: ResetSpec,
    jtag: JtagSpec,
    segments: Sequence[tuple[Any, Sequence[Any]]] = (),
    removed: Sequence[str] = (),
) -> JtagInsertion:
    """Put a TAP and an IJTAG network into `top` (Yosys JSON, edited in place)
    for `ports`, then remove those ports from the top. `segments`: more of the
    network after the ports' SIBs, each a warptap slot and the instance tree under
    it (an IEEE 1500 wrapper chain, warptap.wsp_tap); `removed`: the top's ports
    they drive, removed too."""
    _require_warptap()
    # warptap is optional: without it, mypy finds no module to check against.
    from warptap.netlist import Netlist  # type: ignore[import-not-found]
    from warptap.sib_insert import (  # type: ignore[import-not-found]
        SibInsertError,
        insert_sib_network,
    )
    from warptap.sib_plan import build_sib_plan  # type: ignore[import-not-found]
    from warptap.tap_model import (  # type: ignore[import-not-found]
        IDCODE_VALUE,
        OPCODE_IJTAG_ACCESS,
    )

    from faultflow.integrations.autombist_jtag import instrument_specs

    graph, root = build_sib_plan(instrument_specs(ports), top_name=top)
    if segments:
        graph = graph._replace(chain=(*graph.chain, *(s for s, _ in segments)))
        root = root._replace(
            children=(*root.children, *(n for _, tree in segments for n in tree))
        )
    idcode = jtag.idcode if jtag.idcode is not None else IDCODE_VALUE
    top_module = netlist["modules"][top]
    before = set(top_module.get("cells", {}))
    try:
        insert_sib_network(
            Netlist.from_json(netlist),
            top,
            graph,
            idcode_value=idcode,
            chip_reset=reset.port,
            chip_reset_active_low=reset.active_low,
            ijtag_access_opcode=OPCODE_IJTAG_ACCESS,
            **tdo_low(insert_sib_network),
        )
    except SibInsertError as exc:
        raise InsertError(f"warptap could not insert the JTAG network: {exc}") from exc
    cells = {
        name: str(cell["type"])
        for name, cell in top_module["cells"].items()
        if name not in before
    }
    _remove_ports(top_module, ports)
    _remove_ports(top_module, [TestPort(name, "control", 1) for name in removed])
    return JtagInsertion(
        ports=tuple(ports),
        graph=graph,
        root=root,
        opcode=OPCODE_IJTAG_ACCESS,
        idcode=idcode,
        cells=cells,
    )


def tdo_low(function: Callable[..., Any]) -> dict[str, Any]:
    """``{"tdo_drive": "low"}`` for a warptap function that takes it (0.0.7 on):
    its default there tri-states TDO, which the two-valued engine can't hold."""
    if "tdo_drive" in inspect.signature(function).parameters:
        return {"tdo_drive": "low"}
    return {}


def _boundary_warptap() -> tuple[Any, Any]:
    """warptap's bsr_plan and bsr_insert modules, if they build two-state registers.
    Loaded by name: their signatures differ between warptap versions."""
    _require_warptap()
    plan = importlib.import_module("warptap.bsr_plan")
    insert = importlib.import_module("warptap.bsr_insert")
    if "observe_clocks" not in inspect.signature(plan.build_bsr_plan).parameters:
        raise InsertError(
            "boundary_scan needs warptap with two-state boundary registers and cells "
            "on clock pins (build_bsr_plan(observe_clocks=...)); the installed one "
            "predates them"
        )
    return plan, insert


def insert_boundary(
    netlist: dict[str, Any],
    top: str,
    ports: Sequence[TestPort],
    *,
    reset: ResetSpec,
    jtag: JtagSpec,
    boundary: BoundarySpec,
) -> JtagInsertion:
    """Put a TAP with a boundary-scan register into `top` (Yosys JSON, edited in
    place), and for `ports` (control ports) an IJTAG network on the same TAP; then
    remove those ports. Every other input and output bit of the top gets a cell,
    except `boundary`'s excluded ports: its clocks an observe-only BC_4 cell, the
    chip reset an input cell. With the reset excluded the clocks get none: the test
    program moves a clock only while it holds the chip in reset."""
    bsr_plan, bsr_insert = _boundary_warptap()
    from warptap.netlist import Netlist  # type: ignore[import-not-found]
    from warptap.sib_plan import build_sib_plan  # type: ignore[import-not-found]
    from warptap.tap_model import (  # type: ignore[import-not-found]
        IDCODE_VALUE,
        OPCODE_IJTAG_ACCESS,
    )

    from faultflow.integrations.autombist_jtag import instrument_specs

    top_module = netlist["modules"][top]
    controls = {p.name for p in ports}
    listed = [*boundary.clocks, *boundary.exclude]
    unknown = sorted(set(listed) - set(top_module.get("ports", {})))
    if unknown:
        raise InsertError(
            f"boundary_scan names port(s) {unknown} the top {top} doesn't have"
        )
    if reset.port in boundary.clocks:
        raise InsertError(
            f"boundary_scan lists the chip reset {reset.port} as a clock: leave it "
            "out of clocks (it gets an input cell)"
        )
    reset_has_cell = reset.port not in boundary.exclude
    wrapped = Netlist.from_json(netlist)
    try:
        plan = bsr_plan.build_bsr_plan(
            wrapped.module(top),
            clock_ports=frozenset(boundary.clocks),
            excluded_ports=frozenset({*boundary.exclude, *controls}),
            output_style="two_state",
            observe_clocks=reset_has_cell,
        )
    except ValueError as exc:
        raise InsertError(f"cannot plan the boundary register: {exc}") from exc
    if not plan.cells:
        clocks = "" if reset_has_cell else ", or a clock (none: the reset is excluded)"
        raise InsertError(
            "boundary_scan leaves no pin to scan: every port of the top is a control "
            f"or excluded{clocks}"
        )
    graph, root = build_sib_plan(instrument_specs(ports), top_name=top)
    idcode = jtag.idcode if jtag.idcode is not None else IDCODE_VALUE
    network: dict[str, Any] = {}
    if ports:
        network = {
            "graph": graph,
            "ijtag_access_opcode": OPCODE_IJTAG_ACCESS,
            "chip_reset": reset.port,
            "chip_reset_active_low": reset.active_low,
        }
    before = set(top_module.get("cells", {}))
    try:
        bsr_insert.insert_bsr(
            wrapped,
            top,
            plan,
            idcode_value=idcode,
            **network,
            **tdo_low(bsr_insert.insert_bsr),
        )
    except bsr_insert.BsrInsertError as exc:
        raise InsertError(
            f"warptap could not insert the boundary register: {exc}"
        ) from exc
    cells = {
        name: str(cell["type"])
        for name, cell in top_module["cells"].items()
        if name not in before
    }
    _remove_ports(top_module, ports)
    # The control ports are pins no more: the register (its BSDL, its manifest, its
    # program) knows the chip's ports only.
    plan = plan._replace(
        ports=tuple(p for p in plan.ports if p.name not in controls),
        skipped_ports=[p for p in plan.skipped_ports if p not in controls],
    )
    return JtagInsertion(
        ports=tuple(ports),
        graph=graph,
        root=root,
        opcode=OPCODE_IJTAG_ACCESS,
        idcode=idcode,
        cells=cells,
        boundary=plan,
    )


def boundary_summary(plan: Any) -> dict[str, Any]:
    """insertion.json's account of the boundary register."""
    return {"cells": len(plan.cells), "without_cell": list(plan.skipped_ports)}


def _remove_ports(top_module: dict[str, Any], ports: Sequence[TestPort]) -> None:
    """Remove the test ports from the top, keeping their nets under their names.
    warptap detached each control port: its old bits, now driven by the TDR,
    are named `<port>_pre_bsr`, and the port's new bits drive nothing."""
    netnames = top_module.setdefault("netnames", {})
    for port in ports:
        del top_module["ports"][port.name]
        if port.role == "control":
            netnames.pop(port.name, None)
            netnames[port.name] = netnames.pop(f"{port.name}_pre_bsr")


def write_descriptions(
    insertion: JtagInsertion, jtag: JtagSpec, top: str, out: Path
) -> tuple[Path | None, Path]:
    """`<out>/<top>_mbist.icl` and `<top>_mbist.bsd`: the network, its AccessLink
    naming IJTAG_ACCESS, and the BSDL that declares it -- with a boundary register,
    a chip-level one describing it, and no ICL when there is no network."""
    from warptap.bsdl_emit import (  # type: ignore[import-not-found]
        BsdlEmitError,
        to_bsdl,
    )
    from warptap.icl_emit import to_icl  # type: ignore[import-not-found]

    entity = jtag.bsdl_entity or top
    options: dict[str, Any] = dict(tdo_low(to_bsdl))
    if insertion.boundary is None:
        options["ijtag_access_opcode"] = insertion.opcode
    else:
        options["boundary"] = insertion.boundary
        if insertion.has_network:
            options["ijtag_network"] = True
            options["ijtag_access_opcode"] = insertion.opcode
    try:
        bsdl = to_bsdl(
            entity,
            tck_max_freq_hz=jtag.tck_max_mhz * 1e6,
            idcode_value=insertion.idcode,
            **options,
        )
    except BsdlEmitError as exc:
        raise InsertError(f"cannot write the BSDL: {exc} (jtag.bsdl_entity)") from exc
    bsdl_path = out / f"{top}_mbist.bsd"
    bsdl_path.write_text(bsdl, encoding="utf-8")
    if not insertion.has_network:
        return None, bsdl_path
    icl = to_icl(
        insertion.graph,
        insertion.root,
        include_access_link=True,
        bsdl_entity_name=entity,
        ijtag_access=True,
    )
    icl_path = out / f"{top}_mbist.icl"
    icl_path.write_text(icl, encoding="utf-8")
    return icl_path, bsdl_path
