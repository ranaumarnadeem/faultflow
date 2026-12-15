"""FaultFlow synthesis generation from autoMBIST instance manifests.

autoMBIST (a separate tool, package ``autombist``) generates MBIST wrapper RTL
for SRAM macros and, with ``--emit-manifest``, an ``autombist_instance_manifest``
JSON describing which RTL instances are memory (always blackboxed, never
synthesized) versus test-instrument logic (``hierarchy_hint == "separate"``:
synthesizable standalone, needs ATPG grading). FaultFlow talks to autoMBIST only
as a subprocess (``invoke_autombist_generate``) and by reading the files it
writes -- never imports or modifies it.

The pipeline mirrors ``faultflow.project.assemble``'s own two-phase design
(freeze each block standalone, then splice into a glue netlist) but is NOT
``assemble_soc`` reused as-is: that function reads the glue without ``-sv``
(autoMBIST's wrapper is SystemVerilog), writes one stub per *instance* rather
than per distinct module (`assemble_soc`'s own callers never share a module
across instances, so this never mattered before), and ``block_stub_verilog``
emits no parameters (autoMBIST's "separate" instruments are frequently
parameterized, e.g. ``ADDR_WIDTH``/``DATA_WIDTH`` on a march algorithm). This
module writes its own parallel orchestration but reuses ``compose_soc`` (the
actual splicer) and ``block_stub_verilog`` (extended with an optional
``parameters`` argument) directly.

Every instance is keyed by its ``hierarchical_path`` (the name it will carry as
a flat cell after ``flatten``), never ``instance_name`` -- the two happen to be
textually identical for a flat (non-nested) design but are documented as
distinct fields, and only ``hierarchical_path`` survives synthesis as the real
netlist cell name.

A design wrapped for JTAG access (``autombist wrap-test-access``, recorded in
the manifest's ``test_access`` block) is built from that block alone: its
``output_verilog`` defines every module the wrapped netlist uses, already
parameter-specialized (``$paramod$<hash>\\march_c_top``), plus warptap's TAP,
SIB and TDR cells. Each distinct "separate" module is synthesized once from
that file, the glue is the same file with those modules blackboxed, and the
memory stays the base manifest's blackbox stub. The TAP and its IJTAG network
are test instruments, tested through TCK by ff.py jtag, not by scan ATPG: the .ofs
keeps them out of scan ([scan] nonscan_cells) and holds them in reset ([scan]
hold), one clock domain (clk/rst_n) left for the MBIST logic. With ``scan_tap`` they
are scan flops on tck/trst_n instead -- a two-clock-domain design -- and the .ofs
says so ([scan] scan_test_access).

autoMBIST's spec flow (``autombist generate mbist.yml``, ``autombist add_jtag
jtag.yml``), which ``ff.py autombist-generate --config`` runs, writes no
``test_access`` block: ``faultflow.integrations.autombist_chip`` reads the chip
add_jtag records (chip.json), or FaultFlow's own elaboration of an MBIST top
without a TAP, into the same plan.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from faultflow.config import ConfigError, JtagConfig
from faultflow.pdk.synth import DELETE_LIBERTY_CELLS, LibraryArg, SynthLibrary
from faultflow.project.assemble import AssembleError, block_stub_verilog, compose_soc
from faultflow.scan.stitch import scan_clock_domains, scan_domain_count

MANIFEST_FORMAT = "autombist_instance_manifest"


class AutombistManifestError(ConfigError):
    """A malformed or inconsistent autoMBIST instance manifest, or a
    plan_blocks grouping conflict (data-shape problems, not subprocess or
    synthesis failures)."""


class AutombistRunError(RuntimeError):
    """An autoMBIST subprocess failed, or didn't write what it documents
    (build.json, jtag/chip.json, or mbist-insert's <out>/<stem>/manifest.json)."""


@dataclass(frozen=True)
class AutombistInstance:
    category: str
    hierarchical_path: str
    hierarchy_hint: str  # "blackbox" | "separate"
    instance_name: str
    module_type: str
    sources: tuple[Path, ...]
    parameters: dict[str, Any] = field(default_factory=dict)
    present_because: str = "always"
    geometry: dict[str, Any] | None = None


@dataclass(frozen=True)
class AutombistTestAccessInstance:
    """One instance of the JTAG-wrapped netlist (a `test_access.instances`
    entry). `module_type` is spelled as the wrapped netlist spells it, e.g.
    `\\$paramod$<hash>\\march_c_top`: used verbatim, never re-parameterized.
    `sources` is set for a blackbox (the memory) only: its stub. SIB and TDR
    instances name their SIB (`sib_name`), and a TDR bit its `instrument` and
    `bit`; in a plain-JTAG chip a TDR bit names its data `register` instead of
    a SIB."""

    category: str
    hierarchical_path: str
    hierarchy_hint: str  # "blackbox" | "separate"
    instance_name: str
    module_type: str
    sources: tuple[Path, ...] = ()
    sib_name: str | None = None
    instrument: str | None = None
    bit: int | None = None
    register: str | None = None


@dataclass(frozen=True)
class AutombistTestAccessInstrument:
    """One wrapped port: a control port becomes JTAG-only, a status port stays
    readable at its pin and is only tapped. A `test_access` block lists them in
    scan-chain order, TDI side first; a chip (autombist_chip) in build.json's pin
    order. `sib` and `tdr_bits` are instance paths; `sib` is None in a plain-JTAG
    chip, whose port sits in the data `register` it names. A status port with
    `capture_sync` is captured through two TCK flops."""

    name: str
    role: str  # "control" | "status"
    width: int
    sib: str | None
    tdr_bits: tuple[str, ...]
    capture_sync: bool = False
    register: str | None = None


@dataclass(frozen=True)
class AutombistTdrRegister:
    """A plain-JTAG chip's data register: one network branch, selected by an
    instruction of its own."""

    name: str
    instruction: str
    opcode: int


@dataclass(frozen=True)
class AutombistBoundaryCell:
    """One cell of a boundary-scan register, in chain order (cell 0 nearest TDI).
    `bit` is the HDL bit number of a vector port, None for a 1-bit port."""

    cell_number: int
    cell_type: str
    port: str
    bit: int | None
    function: str  # "input" | "clock" | "output2" | "control" | "bidir"
    instance: str


@dataclass(frozen=True)
class AutombistBoundaryPort:
    """A top-level port as it was when the register was planned."""

    name: str
    direction: str
    width: int
    offset: int = 0
    upto: bool = False


@dataclass(frozen=True)
class AutombistBoundary:
    """The manifest's `test_access.boundary_register`: a two-state boundary-scan
    register on the same TAP (mbist-insert's `boundary_scan`). `skipped_ports` have
    no cell."""

    cells: tuple[AutombistBoundaryCell, ...]
    ports: tuple[AutombistBoundaryPort, ...]
    skipped_ports: tuple[str, ...]


@dataclass(frozen=True)
class AutombistTestAccess:
    """The manifest's `test_access` block for a design wrapped with a JTAG TAP
    and an IJTAG network (`autombist wrap-test-access`, or mbist-insert).

    `network_instruction`/`network_opcode` are the instruction that selects the
    network: EXTEST (0) unless the block says otherwise, as every block written
    before the field existed means; "none" for a TAP with a boundary register and
    no network. `chip_reset` names the chip reset the control TDRs also clear on
    (None: they clear on TRST only). `boundary` is the boundary-scan register on
    the TAP, if any.

    A chip autoMBIST's `add_jtag` built (autombist_chip) has the same plan, read
    from chip.json and the netlist, plus its `access`: "ijtag", an IJTAG network
    whose `branch_sibs` (instance paths) each hold one branch's ports, or "jtag",
    plain JTAG, a data register per branch (`registers`) behind an instruction of
    its own and no network instruction ("none"). `instruction_length` is the
    TAP's IR width when the record gives it. The MBIST top of an autoMBIST spec
    build that has no TAP (FaultFlow's elaboration of it, autombist_chip) has the
    plan with access "none": its controllers and memories, and no TAP
    (`has_tap`)."""

    top_module: str
    output_verilog: Path
    boundary_ports: tuple[str, ...]
    instances: tuple[AutombistTestAccessInstance, ...]
    instruments: tuple[AutombistTestAccessInstrument, ...]
    icl_path: Path | None = None
    bsdl_path: Path | None = None
    network_instruction: str = "EXTEST"
    network_opcode: int = 0
    chip_reset: str | None = None
    chip_reset_active_low: bool = True
    idcode_value: int | None = None
    boundary: AutombistBoundary | None = None
    # The BIST run as a program ff.py jtag grades (mbist-insert writes it).
    bist_program: Path | None = None
    access: str = "ijtag"  # "ijtag" | "jtag" | "none"
    instruction_length: int | None = None
    branch_sibs: tuple[str, ...] = ()
    registers: tuple[AutombistTdrRegister, ...] = ()

    @property
    def has_tap(self) -> bool:
        """False for an autoMBIST spec build synthesized without add_jtag (access
        "none"): the same plan of the MBIST top, with no TAP and no network."""
        return self.access != "none"


@dataclass(frozen=True)
class AutombistManifest:
    """An autoMBIST instance manifest, or a chip (chip.json, autombist_chip) or a
    spec build FaultFlow elaborated (its build record, autombist_chip): then
    `wrapper` is the netlist, `instances` is empty and `test_access` is the plan
    read from it."""

    top_module: str
    wrapper: Path
    instances: tuple[AutombistInstance, ...]
    # Set when `autombist wrap-test-access` wrapped the design for JTAG
    # access, or for a chip: synthesis then builds from this block instead of
    # `instances`.
    test_access: AutombistTestAccess | None = None
    root: Path = field(default=Path("."))
    # The manifest file this was loaded from.
    path: Path | None = None


def _req(obj: dict[str, Any], key: str, where: str) -> Any:
    if key not in obj:
        raise AutombistManifestError(f"{where}: missing required field {key!r}")
    return obj[key]


def _resolve(root: Path, value: Any, where: str) -> Path:
    if not isinstance(value, str) or not value:
        raise AutombistManifestError(f"{where}: expected a non-empty path string")
    p = Path(value)
    return p if p.is_absolute() else (root / p)


def _optional_str(raw: dict[str, Any], key: str) -> str | None:
    value = raw.get(key)
    return None if value is None else str(value)


def _load_test_access(
    raw: Any, root: Path, base: tuple[AutombistInstance, ...]
) -> AutombistTestAccess | None:
    """Parse the `test_access` block, or None for a design not wrapped for
    JTAG access. Paths resolve like `sources`: absolute as written (autoMBIST
    writes them so), relative against the manifest's own directory. A memory
    entry without its own `sources` takes the base instance's stub."""
    if raw is None:
        return None
    where = "manifest.test_access"
    if not isinstance(raw, dict):
        raise AutombistManifestError(f"{where} must be an object or null")
    if raw.get("wrapped") is not True:
        return None
    if raw.get("memory_blackboxed") is not True:
        raise AutombistManifestError(
            f"{where}.memory_blackboxed is not true: the wrapped netlist builds the "
            "memory from its model, but FaultFlow tests the memory as a blackbox. "
            "Rerun `autombist wrap-test-access --manifest DIR`, which wraps the "
            "memory's blackbox stub"
        )
    top_module = str(_req(raw, "top_module", where))
    output_verilog = _resolve(
        root, _req(raw, "output_verilog", where), f"{where}.output_verilog"
    )
    icl_raw = raw.get("icl_path")
    icl_path = None if icl_raw is None else _resolve(root, icl_raw, f"{where}.icl")
    ports = _req(raw, "boundary_ports", where)
    if not isinstance(ports, list) or not all(isinstance(p, str) for p in ports):
        raise AutombistManifestError(f"{where}.boundary_ports must list port names")

    base_sources = {inst.hierarchical_path: inst.sources for inst in base}
    raw_instances = _req(raw, "instances", where)
    if not isinstance(raw_instances, list) or not raw_instances:
        raise AutombistManifestError(f"{where}.instances must be a non-empty list")
    instances: list[AutombistTestAccessInstance] = []
    seen: set[str] = set()
    for i, entry in enumerate(raw_instances):
        at = f"{where}.instances[{i}]"
        if not isinstance(entry, dict):
            raise AutombistManifestError(f"{at}: must be an object")
        path = str(_req(entry, "hierarchical_path", at))
        if path in seen:
            raise AutombistManifestError(f"{at}: duplicate hierarchical_path {path!r}")
        seen.add(path)
        hint = str(_req(entry, "hierarchy_hint", at))
        if hint not in ("blackbox", "separate"):
            raise AutombistManifestError(
                f"{at}: hierarchy_hint must be 'blackbox' or 'separate', got {hint!r}"
            )
        sources: tuple[Path, ...] = ()
        if hint == "blackbox":
            raw_sources = entry.get("sources")
            if raw_sources is None:
                sources = base_sources.get(path, ())
            elif isinstance(raw_sources, list):
                sources = tuple(_resolve(root, s, at) for s in raw_sources)
            if not sources:
                raise AutombistManifestError(
                    f"{at}: blackbox {path!r} has no stub: neither its own sources "
                    "nor a base instance of that path"
                )
        bit = entry.get("bit")
        if bit is not None and not isinstance(bit, int):
            raise AutombistManifestError(f"{at}: bit must be an integer")
        instances.append(
            AutombistTestAccessInstance(
                category=str(_req(entry, "category", at)),
                hierarchical_path=path,
                hierarchy_hint=hint,
                instance_name=str(entry.get("instance_name", path)),
                module_type=str(_req(entry, "module_type", at)),
                sources=sources,
                sib_name=_optional_str(entry, "sib_name"),
                instrument=_optional_str(entry, "instrument"),
                bit=bit,
            )
        )

    raw_instruments = _req(raw, "instruments", where)
    if not isinstance(raw_instruments, list):
        raise AutombistManifestError(f"{where}.instruments must be a list")
    instruments: list[AutombistTestAccessInstrument] = []
    for i, entry in enumerate(raw_instruments):
        at = f"{where}.instruments[{i}]"
        if not isinstance(entry, dict):
            raise AutombistManifestError(f"{at}: must be an object")
        role = str(_req(entry, "role", at))
        if role not in ("control", "status"):
            raise AutombistManifestError(
                f"{at}: role must be 'control' or 'status', got {role!r}"
            )
        width = _req(entry, "width", at)
        if not isinstance(width, int) or width < 1:
            raise AutombistManifestError(f"{at}: width must be a positive integer")
        sib = str(_req(entry, "sib", at))
        tdr_bits = _req(entry, "tdr_bits", at)
        if not isinstance(tdr_bits, list) or len(tdr_bits) != width:
            raise AutombistManifestError(
                f"{at}: tdr_bits must list one TDR cell per bit ({width})"
            )
        unknown = [p for p in (sib, *map(str, tdr_bits)) if p not in seen]
        if unknown:
            raise AutombistManifestError(
                f"{at}: names instances not in {where}.instances: {unknown}"
            )
        capture_sync = entry.get("capture_sync", False)
        if not isinstance(capture_sync, bool):
            raise AutombistManifestError(f"{at}: capture_sync must be true or false")
        instruments.append(
            AutombistTestAccessInstrument(
                name=str(_req(entry, "name", at)),
                role=role,
                width=width,
                sib=sib,
                tdr_bits=tuple(str(b) for b in tdr_bits),
                capture_sync=capture_sync,
            )
        )

    bsdl_raw = raw.get("bsdl_path")
    instruction = raw.get("network_instruction", "EXTEST")
    opcode = raw.get("network_opcode", 0 if instruction == "EXTEST" else None)
    if not isinstance(instruction, str) or not instruction:
        raise AutombistManifestError(f"{where}.network_instruction must be a name")
    if isinstance(opcode, bool) or not isinstance(opcode, int) or opcode < 0:
        raise AutombistManifestError(
            f"{where}.network_opcode must be the opcode of {instruction} (an integer)"
        )
    idcode = raw.get("idcode_value")
    if idcode is not None and (isinstance(idcode, bool) or not isinstance(idcode, int)):
        raise AutombistManifestError(f"{where}.idcode_value must be an integer")
    reset_port, reset_active_low = _chip_reset(raw.get("chip_reset"), where)
    boundary = _boundary(raw.get("boundary_register"), seen, where)
    return AutombistTestAccess(
        top_module=top_module,
        output_verilog=output_verilog,
        boundary_ports=tuple(ports),
        instances=tuple(instances),
        instruments=tuple(instruments),
        icl_path=icl_path,
        bsdl_path=(
            None if bsdl_raw is None else _resolve(root, bsdl_raw, f"{where}.bsdl")
        ),
        network_instruction=instruction,
        network_opcode=opcode,
        chip_reset=reset_port,
        chip_reset_active_low=reset_active_low,
        idcode_value=idcode,
        boundary=boundary,
        bist_program=(
            None
            if raw.get("bist_program") is None
            else _resolve(root, raw["bist_program"], f"{where}.bist_program")
        ),
    )


def _boundary(raw: Any, instances: set[str], where: str) -> AutombistBoundary | None:
    """`test_access.boundary_register`, or None without one."""
    if raw is None:
        return None
    at = f"{where}.boundary_register"
    if not isinstance(raw, dict) or raw.get("output_style") != "two_state":
        raise AutombistManifestError(f"{at} must be a two_state register's object")
    try:
        cells = tuple(
            AutombistBoundaryCell(
                cell_number=int(c["cell_number"]),
                cell_type=str(c["cell_type"]),
                port=str(c["port"]),
                bit=None if c["bit"] is None else int(c["bit"]),
                function=str(c["function"]),
                instance=str(c["instance"]),
            )
            for c in raw["cells"]
        )
        ports = tuple(
            AutombistBoundaryPort(
                name=str(p["name"]),
                direction=str(p["direction"]),
                width=int(p["width"]),
                offset=int(p["offset"]),
                upto=bool(p["upto"]),
            )
            for p in raw["ports"]
        )
        skipped = tuple(str(p) for p in raw["skipped_ports"])
    except (KeyError, TypeError, ValueError) as exc:
        raise AutombistManifestError(f"{at} is malformed: {exc!r}") from exc
    names = {p.name for p in ports}
    for number, cell in enumerate(cells):
        if cell.cell_number != number:
            raise AutombistManifestError(f"{at}.cells must be numbered in chain order")
        # An inout's control cell is named for its pad's enable, "<port>_oe".
        served = (
            cell.port.removesuffix("_oe") if cell.function == "control" else cell.port
        )
        if (
            cell.function not in ("input", "clock", "output2", "control", "bidir")
            or served not in names
        ):
            raise AutombistManifestError(f"{at}.cells[{number}] names no port or role")
        if cell.instance not in instances:
            raise AutombistManifestError(
                f"{at}.cells[{number}] names an instance not in {where}.instances: "
                f"{cell.instance}"
            )
    if not cells:
        raise AutombistManifestError(f"{at}.cells is empty")
    return AutombistBoundary(cells=cells, ports=ports, skipped_ports=skipped)


def observed_clock_reset_pins(
    access: AutombistTestAccess | None,
) -> list[tuple[str, str]]:
    """(input port bit, boundary cell instance) of each clock cell and of the chip
    reset's cell in the manifest's boundary register."""
    if access is None or access.boundary is None:
        return []
    ports = {p.name: p for p in access.boundary.ports}
    found = []
    for cell in access.boundary.cells:
        if cell.function != "clock" and cell.port != access.chip_reset:
            continue
        port = ports[cell.port]
        position = 0
        if cell.bit is not None:
            position = cell.bit - port.offset
            if port.upto:
                position = port.width - 1 - position
        name = cell.port if port.width == 1 else f"{cell.port}[{position}]"
        found.append((name, cell.instance))
    return found


def _chip_reset(raw: Any, where: str) -> tuple[str | None, bool]:
    """`test_access.chip_reset`, {port, active: low|high}: (port, active low),
    or (None, True) without one."""
    if raw is None:
        return None, True
    if not isinstance(raw, dict) or not isinstance(raw.get("port"), str):
        raise AutombistManifestError(
            f"{where}.chip_reset must be {{port: <input>, active: low|high}}"
        )
    active = raw.get("active", "low")
    if active not in ("low", "high"):
        raise AutombistManifestError(
            f"{where}.chip_reset.active must be 'low' or 'high', got {active!r}"
        )
    return str(raw["port"]), active == "low"


def read_json_object(path: Path, what: str) -> dict[str, Any]:
    """The JSON object in `path`, or AutombistManifestError naming `what`."""
    if not path.exists():
        raise AutombistManifestError(f"{what} not found: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise AutombistManifestError(f"{what} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise AutombistManifestError(f"{what} root must be a JSON object")
    return data


def load_autombist_manifest(path: str | Path) -> AutombistManifest:
    """Parse + validate an autoMBIST instance manifest, or read a chip that
    autoMBIST's `add_jtag` recorded (chip.json, format "autombist-chip"): see
    `faultflow.integrations.autombist_chip`.

    Every `sources` path resolves against the manifest FILE's own directory
    (`manifest_path.resolve().parent`), mirroring
    `faultflow.project.manifest.load_soc_project`'s exact convention --
    deliberately never against the JSON's own `module_outdir` string, which is
    single-machine debris (an absolute path baked in wherever autoMBIST was
    originally run) and would make a manifest non-portable if trusted.
    """
    manifest_path = Path(path)
    data = read_json_object(manifest_path, "autoMBIST manifest")
    from faultflow.integrations.autombist_chip import (
        BUILD_RECORD_FORMAT,
        CHIP_FORMAT,
        load_autombist_build,
        load_autombist_chip,
    )

    if data.get("format") == CHIP_FORMAT:
        return load_autombist_chip(manifest_path)
    if data.get("format") == BUILD_RECORD_FORMAT:
        return load_autombist_build(manifest_path)
    return _instance_manifest(manifest_path, data)


def load_instance_manifest(path: str | Path) -> AutombistManifest:
    """An autoMBIST instance manifest only: a chip record is refused."""
    manifest_path = Path(path)
    return _instance_manifest(
        manifest_path, read_json_object(manifest_path, "autoMBIST manifest")
    )


def _instance_manifest(manifest_path: Path, data: dict[str, Any]) -> AutombistManifest:
    fmt = data.get("format")
    if fmt != MANIFEST_FORMAT:
        raise AutombistManifestError(
            f"unsupported manifest format {fmt!r}; expected {MANIFEST_FORMAT!r}"
        )

    schema_version = str(_req(data, "schema_version", "manifest"))
    major = schema_version.split(".", 1)[0]
    if major != "1":
        raise AutombistManifestError(
            f"unsupported manifest schema_version {schema_version!r}; "
            "expected major version 1"
        )

    root = manifest_path.resolve().parent

    top_module = str(_req(data, "top_module", "manifest"))
    raw_sources = _req(data, "sources", "manifest")
    if not isinstance(raw_sources, dict):
        raise AutombistManifestError("manifest.sources must be an object")
    wrapper = _resolve(
        root, _req(raw_sources, "wrapper", "manifest.sources"), "manifest.sources"
    )

    raw_instances = _req(data, "instances", "manifest")
    # A chip with test access and no memory (mbist-insert controls) lists only the
    # network's instances, under test_access.
    access = data.get("test_access")
    network_only = isinstance(access, dict) and access.get("wrapped") is True
    if not isinstance(raw_instances, list) or not (raw_instances or network_only):
        raise AutombistManifestError("manifest.instances must be a non-empty list")

    instances: list[AutombistInstance] = []
    seen_paths: set[str] = set()
    for i, raw in enumerate(raw_instances):
        where = f"manifest.instances[{i}]"
        if not isinstance(raw, dict):
            raise AutombistManifestError(f"{where}: must be an object")
        hierarchical_path = str(_req(raw, "hierarchical_path", where))
        if hierarchical_path in seen_paths:
            raise AutombistManifestError(
                f"{where}: duplicate hierarchical_path {hierarchical_path!r}"
            )
        seen_paths.add(hierarchical_path)

        hierarchy_hint = str(_req(raw, "hierarchy_hint", where))
        if hierarchy_hint not in ("blackbox", "separate"):
            raise AutombistManifestError(
                f"{where}: hierarchy_hint must be 'blackbox' or 'separate', "
                f"got {hierarchy_hint!r}"
            )

        raw_src_list = _req(raw, "sources", where)
        if not isinstance(raw_src_list, list) or not raw_src_list:
            raise AutombistManifestError(f"{where}: sources must be a non-empty list")
        sources = tuple(_resolve(root, s, where) for s in raw_src_list)

        parameters = raw.get("parameters", {})
        if not isinstance(parameters, dict):
            raise AutombistManifestError(f"{where}: parameters must be an object")

        geometry = raw.get("geometry")
        if geometry is not None and not isinstance(geometry, dict):
            raise AutombistManifestError(f"{where}: geometry must be an object")

        instances.append(
            AutombistInstance(
                category=str(_req(raw, "category", where)),
                hierarchical_path=hierarchical_path,
                hierarchy_hint=hierarchy_hint,
                instance_name=str(_req(raw, "instance_name", where)),
                module_type=str(_req(raw, "module_type", where)),
                sources=sources,
                parameters=dict(parameters),
                present_because=str(raw.get("present_because", "always")),
                geometry=dict(geometry) if geometry is not None else None,
            )
        )

    return AutombistManifest(
        top_module=top_module,
        wrapper=wrapper,
        instances=tuple(instances),
        test_access=_load_test_access(data.get("test_access"), root, tuple(instances)),
        root=root,
        path=manifest_path.resolve(),
    )


@dataclass(frozen=True)
class Block:
    """A distinct synthesizable unit: one or more "separate" instances that
    share the same (module_type, parameters) and therefore compile to the
    same gate-level netlist -- synthesized ONCE, spliced into every one of
    `instance_paths`' glue instance sites."""

    module: str
    parameters: dict[str, Any]
    sources: tuple[Path, ...]
    instance_paths: tuple[str, ...]


def plan_blocks(manifest: AutombistManifest) -> tuple[Block, ...]:
    """Group "separate" instances into Blocks by (module_type, parameters).

    "blackbox" instances (memories) never appear here -- they're never
    synthesized; their own already-blackbox-tagged source is reused directly
    during glue synthesis. Raises AutombistManifestError if one module_type
    appears with two different parameter sets (in the composed glue both
    would be the same cell type, so there'd be no way to tell them apart) or
    with different sources (a real manifest inconsistency, not something to
    silently resolve by picking one)."""
    by_module: dict[str, Block] = {}
    order: list[str] = []
    for inst in manifest.instances:
        if inst.hierarchy_hint != "separate":
            continue
        existing = by_module.get(inst.module_type)
        if existing is None:
            by_module[inst.module_type] = Block(
                module=inst.module_type,
                parameters=dict(inst.parameters),
                sources=inst.sources,
                instance_paths=(inst.hierarchical_path,),
            )
            order.append(inst.module_type)
            continue
        if existing.parameters != inst.parameters:
            raise AutombistManifestError(
                f"module_type {inst.module_type!r} appears with two different "
                f"parameter sets: {existing.parameters!r} vs {inst.parameters!r} "
                f"(instance {inst.hierarchical_path!r})"
            )
        if existing.sources != inst.sources:
            raise AutombistManifestError(
                f"module_type {inst.module_type!r} appears with two different "
                f"source lists: {existing.sources!r} vs {inst.sources!r} "
                f"(instance {inst.hierarchical_path!r})"
            )
        by_module[inst.module_type] = Block(
            module=existing.module,
            parameters=existing.parameters,
            sources=existing.sources,
            instance_paths=existing.instance_paths + (inst.hierarchical_path,),
        )
    return tuple(by_module[m] for m in order)


def invoke_autombist_generate(
    config: Path,
    out: Path,
    cmd: Sequence[str] = ("autombist",),
    *,
    algo: str | None = None,
) -> Path:
    """Run `<cmd> generate --config <config> --out <out> --emit-manifest` and
    return the path to the single manifest.json it writes. `algo` adds
    `--algo <algo>` (march-c, march-raw, ...); without it autoMBIST uses its
    default. This is the per-memory command mbist-insert runs; autoMBIST's spec
    flow, which ff.py autombist-generate runs, is invoke_autombist_spec_generate.

    `cmd` is a command PREFIX (e.g. `("autombist",)` or `("python3", "-m",
    "autombist.cli")`), not a single binary-name string -- the two forms are
    not interchangeable in every environment (the `autombist` console-script
    can be on PATH in an environment where `python -m autombist.cli` fails
    because the module isn't importable under whatever interpreter is
    running, or vice versa).
    """
    proc = subprocess.run(
        [
            *cmd,
            "generate",
            "--config",
            str(config),
            "--out",
            str(out),
            "--emit-manifest",
            *(["--algo", algo] if algo is not None else []),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AutombistRunError(
            f"autombist generate failed (exit {proc.returncode}): {proc.stderr}"
        )
    matches = sorted(out.glob("*/manifest.json"))
    if not matches:
        raise AutombistRunError(
            f"autombist generate produced no */manifest.json under {out}"
        )
    if len(matches) > 1:
        raise AutombistRunError(
            f"autombist generate produced multiple manifest.json files under "
            f"{out}: {matches}"
        )
    return matches[0]


def _run_autombist(argv: list[str], what: str) -> None:
    proc = subprocess.run(argv, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise AutombistRunError(
            f"autombist {what} failed (exit {proc.returncode}): "
            f"{proc.stderr or proc.stdout}"
        )


def invoke_autombist_spec_generate(
    spec: Path, out: Path, cmd: Sequence[str] = ("autombist",)
) -> Path:
    """Run `<cmd> generate <spec> --out <out>`, autoMBIST's spec flow: every
    controller the spec (mbist.yml) names, the MBIST top, jtag.yml and build.json
    under `out`. Returns `out`/build.json."""
    _run_autombist([*cmd, "generate", str(spec), "--out", str(out)], "generate")
    build = out / "build.json"
    if not build.is_file():
        raise AutombistRunError(f"autombist generate wrote no build.json in {out}")
    return build


def invoke_autombist_add_jtag(
    jtag_yml: Path, cmd: Sequence[str] = ("autombist",)
) -> Path:
    """Run `<cmd> add_jtag <jtag_yml>`: the JTAG TAP (and IJTAG network) inserted
    into the MBIST top as jtag.yml asks, the chip recorded in jtag/chip.json beside
    it, which is returned. autoMBIST needs warptap importable and Yosys on PATH."""
    _run_autombist([*cmd, "add_jtag", str(jtag_yml)], "add_jtag")
    chip = jtag_yml.parent / "jtag" / "chip.json"
    if not chip.is_file():
        raise AutombistRunError(f"autombist add_jtag recorded no chip: no {chip}")
    return chip


def _quote(path: Path) -> str:
    text = str(path)
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _synth_lines(top: str, liberty: LibraryArg, output_json: Path) -> list[str]:
    """The locked synthesis sequence, from reading the library's cells to
    `write_json`, that every block and glue run shares once its sources are read
    (faultflow.pdk.synth: `liberty` a SynthLibrary, or a Liberty path)."""
    library = SynthLibrary.of(liberty)
    return [
        *library.read_lines(),
        f"hierarchy -check -top {top}",
        "proc",
        *library.tribuf_lines(),
        "flatten",
        f"synth -top {top}",
        *library.map_lines(),
        "delete t:$scopeinfo",
        DELETE_LIBERTY_CELLS,
        "clean",
        f"write_json {_quote(output_json)}",
    ]


def _run_yosys(
    script_lines: list[str],
    *,
    log_path: Path,
    script_path: Path,
    error_message: str = "autoMBIST synthesis failed",
) -> None:
    yosys = shutil.which("yosys")
    if yosys is None:
        raise AssembleError("autoMBIST synthesis requires yosys on PATH")
    script_path.parent.mkdir(parents=True, exist_ok=True)
    script_path.write_text("\n".join(script_lines) + "\n", encoding="utf-8")
    proc = subprocess.run(
        [yosys, "-Q", "-s", str(script_path)],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    log_path.write_text(proc.stdout, encoding="utf-8")
    if proc.returncode != 0:
        raise AssembleError(f"{error_message}; see {log_path}")


@dataclass(frozen=True)
class CheckProblem:
    """One problem Yosys's `check` pass reported: its warning line, without
    "Warning: ", and the indented lines under it (a net's drivers, a loop's
    cells). The message names the net by module and wire, so it is the same
    from one synthesis run to the next; the details name cells, which aren't."""

    message: str
    details: tuple[str, ...] = ()


_CHECK_PASS = re.compile(r"^\d+(?:\.\d+)*\. Executing CHECK pass\b")
_CHECK_DONE = re.compile(r"^Found and reported (\d+) problems?\.")


def parse_check_problems(log: str) -> tuple[CheckProblem, ...]:
    """The problems the CHECK pass in a Yosys log reported, in order. Raises
    AssembleError if the log has no finished CHECK pass, or if the count Yosys
    printed isn't the number of warnings parsed -- a format this parser doesn't
    know, which must not pass as fewer problems."""
    lines = log.splitlines()
    start = next((i for i, line in enumerate(lines) if _CHECK_PASS.match(line)), None)
    if start is None:
        raise AssembleError("the Yosys log has no CHECK pass")
    problems: list[CheckProblem] = []
    message: str | None = None
    details: list[str] = []
    for line in lines[start + 1 :]:
        if message is not None and line.startswith((" ", "\t")):
            details.append(line.strip())
            continue
        if message is not None:
            problems.append(CheckProblem(message, tuple(details)))
            message, details = None, []
        done = _CHECK_DONE.match(line)
        if done:
            if int(done.group(1)) != len(problems):
                raise AssembleError(
                    f"Yosys reported {done.group(1)} check problems, but "
                    f"{len(problems)} were parsed from its log"
                )
            return tuple(problems)
        if line.startswith("Warning: "):
            message = line[len("Warning: ") :].strip()
    raise AssembleError("the Yosys CHECK pass in the log did not finish")


def _check_composed_netlist_drivers(
    manifest: AutombistManifest,
    composed_json_path: Path,
    *,
    liberty: LibraryArg,
    workdir: Path,
    baseline: frozenset[str] = frozenset(),
) -> None:
    """Guard against a repeat of compose_soc's silent-connection-loss class of
    bug: run Yosys `check` on the FINAL composed netlist and raise if it
    reports ANY problem -- a "used but has no driver" or multiple-driver net,
    say -- other than those in `baseline`: the CheckProblem messages of
    problems the design already had before composition, which composition
    isn't to blame for.

    Each blackbox (memory) instance's own real source is loaded via
    `read_verilog -lib` so `check` knows its port directions -- "separate"
    blocks need no such stub here, since by this point they're already real,
    fully-visible sky130 gates spliced into the composed JSON, not blackbox
    instance cells. autoMBIST's real glue netlists check clean (0 problems,
    measured -- autoMBIST ties unused block inputs to constants explicitly),
    so zero is the bar for the composed netlist too. A failure means either
    compose_soc dropped a connection, or the wrapper genuinely leaves a block
    input unconnected: compose_soc lets that input float (valid Verilog), and
    the spliced cells reading it then have no driver.
    """
    access = manifest.test_access
    if access is not None:
        top = access.top_module
        memory_sources = _memory_stubs(access)
    else:
        top = manifest.top_module
        memory_sources = [
            inst.sources[0]
            for inst in manifest.instances
            if inst.hierarchy_hint == "blackbox"
        ]
    script_lines = SynthLibrary.of(liberty).read_lines()
    if memory_sources:
        script_lines.append(
            "read_verilog -lib " + " ".join(_quote(p) for p in memory_sources)
        )
    script_lines.extend(
        [
            f"read_json {_quote(composed_json_path)}",
            f"hierarchy -top {top}",
            "check",
        ]
    )
    log_path = workdir / "composed_check.log"
    _run_yosys(
        script_lines,
        log_path=log_path,
        script_path=workdir / "composed_check.tcl",
        error_message="the driver check of the composed netlist failed to run",
    )
    problems = parse_check_problems(log_path.read_text(encoding="utf-8"))
    new = [p for p in problems if p.message not in baseline]
    if new:
        shown = "; ".join(p.message for p in new[:10])
        more = f" (and {len(new) - 10} more)" if len(new) > 10 else ""
        raise AssembleError(
            f"composed netlist fails Yosys check ({len(new)} new problems): "
            "either the wrapper leaves a block input unconnected (it floats), or "
            f"compose_soc dropped a connection: {shown}{more}; see {log_path}"
        )


def synthesize_block(block: Block, *, liberty: LibraryArg, workdir: Path) -> Path:
    """Synthesize one Block standalone, producing <workdir>/blocks/<module>.json.

    One Yosys run per Block (not per instance) -- `block.instance_paths` may
    have more than one entry, all sharing this single synthesis.
    """
    blocks_dir = workdir / "blocks"
    output_json = blocks_dir / f"{block.module}.json"
    log_path = blocks_dir / f"{block.module}_synth.log"
    script_path = blocks_dir / f"{block.module}_synth.tcl"

    reads = " ".join(_quote(p) for p in block.sources)
    script_lines = [f"read_verilog -sv {reads}"]
    if block.parameters:
        sets = " ".join(
            f"-set {k} {v!r}" if isinstance(v, str) else f"-set {k} {v}"
            for k, v in block.parameters.items()
        )
        script_lines.append(f"chparam {sets} {block.module}")
    script_lines.extend(_synth_lines(block.module, liberty, output_json))
    _run_yosys(script_lines, log_path=log_path, script_path=script_path)
    return output_json


def synthesize_glue(
    manifest: AutombistManifest,
    blocks: tuple[Block, ...],
    block_json_paths: dict[str, Path],
    *,
    liberty: LibraryArg,
    workdir: Path,
) -> Path:
    """Synthesize the wrapper glue (each block + each memory as a blackbox),
    producing <workdir>/glue.json. Verifies the glue top's non-library cell
    names equal the manifest's full hierarchical_path set -- a hard failure
    (AssembleError), not a warning, since a mismatch here means splicing would
    silently miss or misname an instance downstream.
    """
    stubs_dir = workdir / "stubs"
    stubs_dir.mkdir(parents=True, exist_ok=True)
    lib_sources: list[Path] = []
    for block in blocks:
        block_json = json.loads(
            block_json_paths[block.module].read_text(encoding="utf-8")
        )
        stub = block_stub_verilog(block_json, block.module, parameters=block.parameters)
        stub_path = stubs_dir / f"{block.module}_stub.v"
        stub_path.write_text(stub, encoding="utf-8")
        lib_sources.append(stub_path)
    memory_paths = {
        inst.hierarchical_path: inst.sources[0]
        for inst in manifest.instances
        if inst.hierarchy_hint == "blackbox"
    }
    lib_sources.extend(memory_paths.values())

    output_json = workdir / "glue.json"
    log_path = workdir / "glue_synth.log"
    script_path = workdir / "glue_synth.tcl"

    script_lines = [f"read_verilog -sv {_quote(manifest.wrapper)}"]
    if lib_sources:
        script_lines.append(
            "read_verilog -lib " + " ".join(_quote(p) for p in lib_sources)
        )
    script_lines.extend(_synth_lines(manifest.top_module, liberty, output_json))
    _run_yosys(script_lines, log_path=log_path, script_path=script_path)

    glue_json = json.loads(output_json.read_text(encoding="utf-8"))
    modules = glue_json.get("modules", {})
    top = modules.get(manifest.top_module)
    if not isinstance(top, dict):
        raise AssembleError(
            f"glue synthesis did not produce top module {manifest.top_module!r}"
        )
    # Verify every manifest instance survived synthesis as its own untouched
    # instance cell, named exactly its hierarchical_path and typed exactly its
    # module_type -- NOT that these are the ONLY cells (the wrapper may have
    # real interconnect logic of its own, e.g. test-mode muxing, which
    # legitimately synthesizes into real library gates alongside the
    # blackbox instances).
    cells = top.get("cells", {})
    missing: list[str] = []
    wrong_type: list[str] = []
    for inst in manifest.instances:
        cell = cells.get(inst.hierarchical_path)
        if not isinstance(cell, dict):
            missing.append(inst.hierarchical_path)
            continue
        if str(cell.get("type", "")) != inst.module_type:
            wrong_type.append(inst.hierarchical_path)
    if missing or wrong_type:
        raise AssembleError(
            "glue synthesis lost or renamed manifest instances: "
            f"missing={missing}, wrong_type={wrong_type}"
        )
    return output_json


def wrapped_block_modules(access: AutombistTestAccess) -> tuple[str, ...]:
    """The distinct module types of a wrapped design's "separate" instances, in
    manifest order: each is synthesized once and spliced into every instance
    of it (one SIB module serves every SIB)."""
    modules: list[str] = []
    for inst in access.instances:
        if inst.hierarchy_hint == "separate" and inst.module_type not in modules:
            modules.append(inst.module_type)
    return tuple(modules)


def _memory_stubs(access: AutombistTestAccess) -> list[Path]:
    stubs: list[Path] = []
    for inst in access.instances:
        if inst.hierarchy_hint != "blackbox":
            continue
        for source in inst.sources:
            if source not in stubs:
                stubs.append(source)
    return stubs


def _file_stems(modules: Sequence[str]) -> dict[str, str]:
    """A distinct file name stem per module. A wrapped design's module names
    carry Yosys's parameter mangling (`\\$paramod$<hash>\\march_c_top`)."""
    stems: dict[str, str] = {}
    for module in modules:
        base = re.sub(r"[^A-Za-z0-9_.-]+", "_", module).strip("_") or "module"
        stem, n = base, 1
        while stem in stems.values():
            n += 1
            stem = f"{base}_{n}"
        stems[module] = stem
    return stems


def _wrapped_reads(access: AutombistTestAccess) -> list[str]:
    lines = [f"read_verilog -sv {_quote(access.output_verilog)}"]
    stubs = _memory_stubs(access)
    if stubs:
        lines.append("read_verilog -lib " + " ".join(_quote(p) for p in stubs))
    return lines


def synthesize_wrapped_block(
    access: AutombistTestAccess,
    module: str,
    *,
    liberty: LibraryArg,
    workdir: Path,
    stem: str,
) -> Path:
    """Synthesize one module of the wrapped netlist standalone, from
    `output_verilog` as it stands, producing <workdir>/blocks/<stem>.json."""
    blocks_dir = workdir / "blocks"
    output_json = blocks_dir / f"{stem}.json"
    script_lines = _wrapped_reads(access) + _synth_lines(module, liberty, output_json)
    _run_yosys(
        script_lines,
        log_path=blocks_dir / f"{stem}_synth.log",
        script_path=blocks_dir / f"{stem}_synth.tcl",
    )
    return output_json


def synthesize_wrapped_glue(
    access: AutombistTestAccess,
    modules: Sequence[str],
    *,
    liberty: LibraryArg,
    workdir: Path,
) -> Path:
    """Synthesize the wrapped top with every module in `modules` blackboxed,
    producing <workdir>/glue.json, and check that its non-library cells are
    exactly the `test_access.instances`: a cell anywhere else would be logic
    no instance's category accounts for."""
    output_json = workdir / "glue.json"
    script_lines = [
        *_wrapped_reads(access),
        *(f"blackbox {module}" for module in modules),
        *_synth_lines(access.top_module, liberty, output_json),
    ]
    _run_yosys(
        script_lines,
        log_path=workdir / "glue_synth.log",
        script_path=workdir / "glue_synth.tcl",
    )
    glue_json = json.loads(output_json.read_text(encoding="utf-8"))
    modules_json = glue_json.get("modules", {})
    top = modules_json.get(access.top_module)
    if not isinstance(top, dict):
        raise AssembleError(
            f"glue synthesis did not produce top module {access.top_module!r}"
        )
    # A library cell's type is no module of the netlist; a blackbox's is, and
    # an unmapped Yosys cell's starts with "$".
    designs = set(modules_json) - {access.top_module}
    found: dict[str, str] = {}
    for name, cell in top.get("cells", {}).items():
        cell_type = str(cell.get("type", "")) if isinstance(cell, dict) else ""
        if cell_type in designs or cell_type.startswith("$"):
            found[name] = cell_type
    expected = {inst.hierarchical_path: inst.module_type for inst in access.instances}
    if found != expected:
        wrong = sorted(p for p in set(found) & set(expected) if found[p] != expected[p])
        raise AssembleError(
            "wrapped glue's non-library cells differ from test_access.instances: "
            f"missing={sorted(set(expected) - set(found))}, "
            f"unlisted={sorted(set(found) - set(expected))}, wrong_type={wrong}"
        )
    return output_json


@dataclass(frozen=True)
class GenerateLibraries:
    """The libraries autombist-generate synthesizes on, the cell map of them,
    and the [design] keys naming them in the .ofs it writes."""

    synth: SynthLibrary
    cell_lib: Path
    design: tuple[tuple[str, str], ...]


def generate_libraries(
    *,
    liberty: Path | None = None,
    cell_lib: Path | None = None,
    pdk: str = "",
    std_cell_library: str = "",
    extra_libraries: Sequence[str] = (),
    pdk_root: Path | None = None,
) -> GenerateLibraries:
    """autombist-generate's libraries, as an .ofs's [design] names them: a
    Liberty and a cell map, or a PDK's standard-cell library (and extra
    libraries) resolved as load_config does (config.design_libraries)."""
    import configparser

    from faultflow.config import design_libraries

    if not std_cell_library and (liberty is None or cell_lib is None):
        raise ConfigError(
            "autombist-generate needs a Liberty and a cell map (--liberty, "
            "--cell-lib), or a PDK's library (--pdk, --std-cell-library)"
        )
    keys = [
        ("pdk", pdk),
        ("std_cell_library", std_cell_library),
        ("extra_libraries", ", ".join(extra_libraries)),
        ("pdk_root", str(Path(pdk_root).resolve()) if pdk_root else ""),
        ("liberty", str(Path(liberty).resolve()) if liberty else ""),
        ("cell_lib", str(Path(cell_lib).resolve()) if cell_lib else ""),
    ]
    design = tuple((key, value) for key, value in keys if value)
    parser = configparser.ConfigParser()
    parser.read_dict({"design": dict(design)})
    libraries = design_libraries(parser)
    return GenerateLibraries(
        SynthLibrary(libraries.liberty, libraries.liberty_files, libraries.dont_use),
        libraries.cell_lib,
        design,
    )


def write_ofs(
    path: Path,
    *,
    netlist: Path,
    top: str,
    cell_lib: Path,
    liberty: Path,
    blackbox_instances: tuple[str, ...],
    clock_ports: tuple[str, ...] = (),
    scan_chains: int | None = None,
    manifest: Path | None = None,
    nonscan_cells: tuple[str, ...] = (),
    scan_holds: tuple[tuple[str, int], ...] = (),
    scan_test_access: bool = False,
    design: Sequence[tuple[str, str]] = (),
) -> Path:
    """Write a fresh `.ofs` for the composed netlist. Its libraries are
    `design`'s [design] keys (GenerateLibraries.design), else `cell_lib` and
    `liberty`. `.ofs` paths resolve
    against the CWD, not the .ofs file's own directory (`config.py::_path`) --
    every path here is written absolute (`.resolve()`d) to be safe regardless
    of the caller's cwd. Deliberately no `top =` line: no `.ofs` in this
    codebase carries one, `top` is always a separate CLI/API argument.

    `clock_ports` are declared in `[clocks]`, and `scan_chains`,
    `nonscan_cells`, `scan_holds` and `scan_test_access` (the TAP's flops are scan
    flops on purpose) in `[scan]`. `manifest`, the autoMBIST
    manifest the netlist was built from, goes in `[autombist]`: the coverage
    report breaks coverage down by its instance categories.
    """
    lines = [
        "[design]",
        f"netlist = {netlist.resolve()}",
        *(
            [f"{key} = {value}" for key, value in design]
            if design
            else [
                f"cell_lib = {cell_lib.resolve()}",
                f"liberty = {liberty.resolve()}",
            ]
        ),
        "",
        "[blackbox]",
        f"instances = {', '.join(blackbox_instances)}",
        "",
    ]
    if clock_ports:
        lines.extend(["[clocks]", f"ports = {', '.join(clock_ports)}", ""])
    scan = [f"chains = {scan_chains}"] if scan_chains is not None else []
    if nonscan_cells:
        scan.append(f"nonscan_cells = {', '.join(nonscan_cells)}")
    if scan_holds:
        scan.append("hold = " + ", ".join(f"{port}:{v}" for port, v in scan_holds))
    if scan_test_access:
        scan.append("scan_test_access = true")
    if scan:
        lines.extend(["[scan]", *scan, ""])
    if manifest is not None:
        lines.extend(["[autombist]", f"manifest = {manifest.resolve()}", ""])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _clock_domains(
    netlist: Path, top: str, cell_lib: Path, nonscan_cells: Sequence[str] = ()
) -> tuple[tuple[str, ...], int]:
    """The input ports clocking the netlist's scan flops -- all but those
    `nonscan_cells` names -- in clock-net order, and how many scan domains those
    flops form (clock domains, each split by cell library): the fewest chains. A
    domain clocked from inside the design has no port to name; scan insertion
    reports it."""
    domains = scan_clock_domains(netlist, cell_lib, top, nonscan_cells)
    ports = json.loads(netlist.read_text(encoding="utf-8"))["modules"][top]["ports"]
    by_net = {
        port["bits"][0]: name
        for name, port in ports.items()
        if port.get("direction") == "input" and len(port.get("bits", [])) == 1
    }
    names = tuple(by_net[net] for net in sorted(domains) if net in by_net)
    return names, max(1, scan_domain_count(netlist, cell_lib, top, nonscan_cells))


def literal_glob(text: str) -> str:
    """`text` as an fnmatch pattern that matches only itself. An instance path
    from a generate block, `u_core.g[0].u_mem`, would otherwise read `[0]` as a
    character set: it would match `u_core.g0.u_mem` and miss itself."""
    return re.sub(r"([*?\[])", r"[\1]", text)


def access_nonscan_settings(
    manifest: AutombistManifest,
) -> tuple[tuple[str, ...], tuple[tuple[str, int], ...]]:
    """[scan] nonscan_cells and [scan] hold that run a JTAG-wrapped design's TAP
    and IJTAG network -- its test instruments -- non-scan: a glob per
    JTAG-category instance, whose cells the
    composed netlist names `<instance path>__<cell>` (the path matched
    literally), and the TAP held in reset with its clock off -- trst_n clears
    every one of their flops."""
    from faultflow.integrations.autombist_coverage import (
        JTAG_CATEGORIES,
        instance_categories,
    )

    if manifest.test_access is None or not manifest.test_access.has_tap:
        raise AutombistManifestError(
            "a TAP runs non-scan only in a design wrapped for JTAG access "
            "(test_access, or a chip add_jtag built); this one has no TAP"
        )
    globs = tuple(
        sorted(
            f"{literal_glob(path)}__*"
            for path, category in instance_categories(manifest).items()
            if category in JTAG_CATEGORIES
        )
    )
    tap = JtagConfig()
    return globs, ((tap.trst_n, 0), (tap.tck, 0))


@dataclass(frozen=True)
class AutombistSynthesisResult:
    ofs_path: Path
    composed_json_path: Path
    top_module: str
    blackbox_instances: tuple[str, ...]
    instance_counts: dict[str, int]
    block_count: int
    # A design wrapped for JTAG access: the clock port of each clock domain,
    # and the scan chain count the .ofs asks for (one per domain).
    clock_ports: tuple[str, ...] = ()
    scan_chains: int | None = None
    # The manifest the design was built from, named in the .ofs [autombist].
    manifest_path: Path | None = None
    # With the TAP non-scan: the .ofs [scan] nonscan_cells and hold.
    nonscan_cells: tuple[str, ...] = ()
    scan_holds: tuple[tuple[str, int], ...] = ()
    # The TAP and the network are scan flops (scan_tap): [scan] scan_test_access.
    scan_test_access: bool = False


@dataclass(frozen=True)
class _Composition:
    top: str
    netlist: dict[str, Any]
    blackbox_instances: tuple[str, ...]
    categories: tuple[str, ...]  # one per instance
    block_count: int


def _compose_base(
    manifest: AutombistManifest, *, liberty: LibraryArg, workdir: Path
) -> _Composition:
    """The design as `autombist generate` wrote it: blocks from `instances`."""
    blocks = plan_blocks(manifest)

    block_json_paths = {
        block.module: synthesize_block(block, liberty=liberty, workdir=workdir)
        for block in blocks
    }
    glue_json_path = synthesize_glue(
        manifest, blocks, block_json_paths, liberty=liberty, workdir=workdir
    )
    glue_json = json.loads(glue_json_path.read_text(encoding="utf-8"))

    blocks_by_instance: dict[str, dict[str, Any]] = {}
    module_by_instance: dict[str, str] = {}
    for block in blocks:
        block_json = json.loads(
            block_json_paths[block.module].read_text(encoding="utf-8")
        )
        for hp in block.instance_paths:
            blocks_by_instance[hp] = block_json
            module_by_instance[hp] = block.module

    composed = compose_soc(
        glue_json=glue_json,
        soc_top=manifest.top_module,
        blocks=blocks_by_instance,
        block_module=module_by_instance,
    )
    return _Composition(
        top=manifest.top_module,
        netlist=composed,
        blackbox_instances=tuple(
            inst.hierarchical_path
            for inst in manifest.instances
            if inst.hierarchy_hint == "blackbox"
        ),
        categories=tuple(inst.category for inst in manifest.instances),
        block_count=len(blocks),
    )


def _compose_wrapped(
    access: AutombistTestAccess, *, liberty: LibraryArg, workdir: Path
) -> _Composition:
    """The JTAG-wrapped design, built from its `test_access` block alone."""
    if not access.output_verilog.is_file():
        raise AutombistManifestError(
            f"test_access.output_verilog not found: {access.output_verilog}"
        )
    modules = wrapped_block_modules(access)
    stems = _file_stems(modules)
    block_json = {
        module: json.loads(
            synthesize_wrapped_block(
                access, module, liberty=liberty, workdir=workdir, stem=stems[module]
            ).read_text(encoding="utf-8")
        )
        for module in modules
    }
    glue_json_path = synthesize_wrapped_glue(
        access, modules, liberty=liberty, workdir=workdir
    )
    separate = [i for i in access.instances if i.hierarchy_hint == "separate"]
    composed = compose_soc(
        glue_json=json.loads(glue_json_path.read_text(encoding="utf-8")),
        soc_top=access.top_module,
        blocks={i.hierarchical_path: block_json[i.module_type] for i in separate},
        block_module={i.hierarchical_path: i.module_type for i in separate},
    )
    return _Composition(
        top=access.top_module,
        netlist=composed,
        blackbox_instances=tuple(
            i.hierarchical_path
            for i in access.instances
            if i.hierarchy_hint == "blackbox"
        ),
        categories=tuple(i.category for i in access.instances),
        block_count=len(modules),
    )


def synthesize_from_manifest(
    manifest: AutombistManifest,
    *,
    out: Path,
    liberty: LibraryArg,
    cell_lib: Path,
    scan_tap: bool = False,
    design: Sequence[tuple[str, str]] = (),
) -> AutombistSynthesisResult:
    """Steps 2-6: plan_blocks -> synthesize each block -> synthesize glue ->
    compose_soc -> write .ofs. No autoMBIST subprocess invocation -- this is
    the entry point for callers that already have a manifest (e.g. the
    fixture-based integration test). A design wrapped for JTAG access is built
    from its `test_access` block instead of `instances`; its .ofs runs the TAP
    and the IJTAG network, which ff.py jtag tests, non-scan
    (access_nonscan_settings), unless `scan_tap` makes them scan flops. A spec
    build without a TAP is built from its plan too, all of it scan."""
    access = manifest.test_access
    has_tap = access is not None and access.has_tap
    if scan_tap and not has_tap:
        raise ConfigError("scan_tap needs a design wrapped for JTAG access")
    nonscan_cells: tuple[str, ...] = ()
    scan_holds: tuple[tuple[str, int], ...] = ()
    if has_tap and not scan_tap:
        nonscan_cells, scan_holds = access_nonscan_settings(manifest)
    workdir = out / "autombist_synth"
    if manifest.test_access is not None:
        composition = _compose_wrapped(
            manifest.test_access, liberty=liberty, workdir=workdir
        )
    else:
        composition = _compose_base(manifest, liberty=liberty, workdir=workdir)

    composed_json_path = out / f"{composition.top}_composed.json"
    composed_json_path.parent.mkdir(parents=True, exist_ok=True)
    composed_json_path.write_text(
        json.dumps(composition.netlist, indent=2), encoding="utf-8"
    )

    _check_composed_netlist_drivers(
        manifest, composed_json_path, liberty=liberty, workdir=workdir
    )

    clock_ports: tuple[str, ...] = ()
    scan_chains: int | None = None
    if manifest.test_access is not None:
        # The TAP runs on its own clock, so the design has two clock domains
        # at least, and a scan chain never spans two: one chain per domain.
        # Non-scan, the TAP's clock clocks no scan flop: one domain. A spec
        # build's controllers may run on clocks of their own too.
        clock_ports, scan_chains = _clock_domains(
            composed_json_path, composition.top, cell_lib, nonscan_cells
        )
    ofs_path = out / f"{composition.top}.ofs"
    write_ofs(
        ofs_path,
        netlist=composed_json_path,
        top=composition.top,
        cell_lib=cell_lib,
        liberty=SynthLibrary.of(liberty).liberty,
        blackbox_instances=composition.blackbox_instances,
        clock_ports=clock_ports,
        scan_chains=scan_chains,
        manifest=manifest.path,
        nonscan_cells=nonscan_cells,
        scan_holds=scan_holds,
        scan_test_access=scan_tap,
        design=design,
    )

    instance_counts: dict[str, int] = {}
    for category in composition.categories:
        instance_counts[category] = instance_counts.get(category, 0) + 1

    return AutombistSynthesisResult(
        ofs_path=ofs_path,
        composed_json_path=composed_json_path,
        top_module=composition.top,
        blackbox_instances=composition.blackbox_instances,
        instance_counts=instance_counts,
        block_count=composition.block_count,
        clock_ports=clock_ports,
        scan_chains=scan_chains,
        manifest_path=manifest.path,
        nonscan_cells=nonscan_cells,
        scan_holds=scan_holds,
        scan_test_access=scan_tap,
    )


def run_autombist_generate(
    spec: Path,
    out: Path,
    *,
    autombist_cmd: Sequence[str] = ("autombist",),
    liberty: LibraryArg,
    cell_lib: Path,
    test_access: bool = False,
    scan_tap: bool = False,
    design: Sequence[tuple[str, str]] = (),
) -> AutombistSynthesisResult:
    """autoMBIST's spec flow, then synthesis: `autombist generate <spec> --out
    <out>` writes every controller, the MBIST top and jtag.yml. With
    `test_access`, `autombist add_jtag <out>/jtag.yml` inserts the TAP (and IJTAG
    network) and records the chip, which is synthesized from chip.json, its TAP
    and network non-scan -- test instruments, tested by ff.py jtag -- unless
    `scan_tap`. Without it, FaultFlow elaborates the MBIST top as add_jtag would,
    without a TAP, records that netlist (<out>/autombist_elaborated) and
    synthesizes it. This is what the CLI and Tcl handlers call. The spec picks
    each controller's test: autoMBIST's spec flow has no --algo."""
    from faultflow.integrations.autombist_chip import (
        elaborate_build,
        load_autombist_build,
        load_autombist_chip,
    )

    if scan_tap and not test_access:
        raise ConfigError("scan_tap needs test access")
    build = invoke_autombist_spec_generate(spec, out, cmd=autombist_cmd)
    if test_access:
        chip = invoke_autombist_add_jtag(build.parent / "jtag.yml", cmd=autombist_cmd)
        manifest = load_autombist_chip(chip)
    else:
        record = elaborate_build(build, out / "autombist_elaborated")
        manifest = load_autombist_build(record)
    return synthesize_from_manifest(
        manifest,
        out=out,
        liberty=liberty,
        cell_lib=cell_lib,
        scan_tap=scan_tap,
        design=design,
    )
