from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Iterator,
    Mapping,
    NamedTuple,
    Sequence,
    TypeVar,
)

from faultflow.external_tools import ToolError, find_tool, need_tool, run_tool
from faultflow.atpg import (
    PatternError,
    VectorSet,
    parse_bench_inputs,
    parse_bench_outputs,
    parse_quaigh_test,
)
from faultflow.cell_map import load_cell_map, lookup_cell
from faultflow.control_trace import port_bits
from faultflow.config import (
    DEFAULT_NETLIST,
    BOTH_MODELS,
    FaultflowConfig,
    LEGACY_SCAN_DB_NAME,
    benchmark_synth_bench,
    benchmark_synth_gate_verilog,
    benchmark_synth_json,
    benchmark_synth_test,
    resolve_sim_threads,
)
from faultflow.db import (
    CAMPAIGN_TYPE_SCAN,
    CAMPAIGN_TYPE_SCAN_EXTEST,
    CAMPAIGN_TYPE_SCAN_TRANSITION,
    SchemaError,
    abort_pending_candidates,
    campaign_type_of,
    connect,
    ensure_campaign,
    init_schema,
    latest_campaign_id,
    summary,
)
from faultflow.db.run_vectors import finished_run
from faultflow.netlist.cell_names import CellNames
from faultflow.netlist.design import design_graph, design_names
from faultflow.netlist.graph import NetlistGraph
from faultflow.pdk.synth import LIBERTY_CELL_ATTR, quote_path
from faultflow.reporter import write_reports
from faultflow.scan import (
    ScanError,
    plan_scan_json,
    stitch_scan_json,
    write_scan_techmap,
    run_scan_techmap,
    run_scan_techmap_json,
    verilog_to_json,
)
from faultflow.rule_check.model import RuleCheckReport
from faultflow.scan.checks import (
    Transparent,
    check_scan_structure,
    compressed_block_bridges,
)
from faultflow.scan.atpg_view import build_scan_atpg_view
from faultflow.scan.capture_sets import (
    CaptureSets,
    capture_crossings,
    plan_capture_sets,
)
from faultflow.scan.cell_map import resolve_scan_cell_map
from faultflow.scan.clock_gates import clock_path_problems
from faultflow.scan.clocks import resolve_declared_clocks
from faultflow.scan.compression import (
    ContinuousDecompressor,
    insert_continuous_compression,
)
from faultflow.scan.decompressor_check import check_composed_decompressor
from faultflow.scan.techmap import scan_techmap_config
from faultflow.pdk.synth import SynthLibrary
from faultflow.scan.compaction import insert_compaction
from faultflow.scan.compaction_checks import check_compaction_structure
from faultflow.scan.instrument_guard import (
    check_test_instruments,
    manifest_instrument_globs,
)
from faultflow.scan.manifest import (
    manifest_clock_net_ids,
    manifest_clock_off_states,
    manifest_clock_ports,
)
from faultflow.scan.reports import (
    format_dry_run,
    hash_file,
    load_manifest,
    manifest_from_result,
    utc_timestamp,
    write_scan_artifacts,
)
from faultflow.scan.nonscan import (
    NONSCAN_REASON,
    WSP_REASON,
    NonscanSetup,
    analyze_nonscan,
    nonscan_instances,
    scan_clock_off,
)
from faultflow.scan.bypass import (
    BYPASS,
    bypass_manifest,
    check_select_program,
    core_select,
    select_behind_tap,
)
from faultflow.scan.setup import SetupCycle, check_setup, load_setup, setup_hash
from faultflow.scan.sharing import (
    pin_bit,
    pin_location,
    pin_sharing,
    shared_scan_inputs,
)
from faultflow.scan.chain_test import CHAIN_TEST, NoChainTest
from faultflow.scan.chain_test import chain_test as chain_test_of
from faultflow.scan.appending import (
    Record,
    blocks_of,
    counts_to_append,
    may_write,
)
from faultflow.scan.stil import write_stil
from faultflow.jtag.verify import port_stubs
from faultflow.scan.testbench import (
    Testbench,
    bench_module,
    iverilog_script,
    write_testbench,
)
from faultflow.scan.timing import Timing
from faultflow.scan.tester_program import (
    ONE_CLOCK,
    TWO_CLOCK,
    Chip,
    Cycle,
    check_chip_setup,
    chip_of,
    for_both_models,
    pattern_numbers,
)
from faultflow.scan.shift_controls import (
    shift_control_message,
    shift_control_violations,
)
from faultflow.scan.x_mask import XMask, launch_mode_key, mask_scan_view
from faultflow.scan.yosys import json_to_verilog
from faultflow.verify import IverilogVerifier, VerificationError
from faultflow.wrap.block import WrapOptions, WrapResult, format_decisions, wrap_block
from faultflow.wrap.environment import ENVIRONMENT, intest_harness, with_environment
from faultflow.wrap.graybox import (
    chip_patterns,
    extest_graybox,
    is_soc_wrapper,
    with_core,
)
from faultflow.wrap.sides import EXTEST, FAULT_TYPES, owner, sides_of
from faultflow.wrap.errors import WrapError
from faultflow.wrap.record import (
    inner_outputs,
    mode_holds,
    mode_setup,
    serial_nets,
    wrapper_clock,
    wrapper_record,
)
from faultflow.wrap.serial import (
    PLAIN,
    for_patterns,
    is_serial,
    plain_extest_ports,
    serial_extest,
    serial_manifest,
)
from faultflow.yosys import run_yosys

if TYPE_CHECKING:
    from faultflow.scan.combined import Half
    from faultflow.scan.detection_pipeline import ScanPipelineContext
    from faultflow.scan.protocol import ScanPattern

log = logging.getLogger(__name__)


class RunnerError(RuntimeError):
    pass


class FingerprintMismatchError(RunnerError):
    pass


class ScanRun(NamedTuple):
    """A finished scan campaign run, for what goes on from it."""

    message: str
    ctx: "ScanPipelineContext"
    view: Path  # the ATPG view
    input_order: list[str]
    campaign_id: int
    run_id: int  # whose vectors the campaign keeps
    scan_context: dict[str, Any]  # write_reports' argument


# Internal pipeline-generation marker (distinct from the faultflow package
# version) -- part of the Policy 2 resume fingerprint. Bump this whenever a
# change alters the meaning of persisted per-fault artifacts (blocked_patterns/
# pattern_key layout, redundancy semantics, etc.), even when nothing in the DB
# schema itself changes: bumped for the multi-bit-PI witness-truncation fix,
# since ordered_pis()'s PI-naming/cardinality change makes any blocked_patterns
# row persisted by pre-fix code the wrong length for a post-fix re-solve.
FAULTFLOW_PIPELINE_VERSION = "pipeline-v3"


TRANSIENT_NAMES = {
    "__pycache__",
    ".pytest_cache",
    "parser.out",
    "parsetab.py",
}


# Every library's Liberty is read as cell modules first, so a design may instantiate
# library cells (any of its libraries', [design] extra_libraries) and gate-level
# Verilog synthesizes as it is; the cell modules are deleted before the netlists are
# written, which are then as without them. Flops and logic map onto `liberty` alone.
YOSYS_TEMPLATE = """{read_libraries}read_verilog -sv {verilog}
hierarchy -check -top {top}
proc
{x_tribuf}flatten
opt_expr
opt_clean
synth -top {top}
dfflibmap -liberty {liberty}{dont_use}
{x_map}abc -liberty {liberty}{dont_use}
delete t:$scopeinfo
delete =A:faultflow_liberty_cell
clean
write_json {json}
write_verilog {gate_verilog}
"""


def full_scan_blockers(manifest: dict[str, Any]) -> list[str]:
    """The flops (instance names, sorted) that keep a scan manifest from full scan.

    Flops left out by [scan] nonscan_cells, and an IEEE 1500 WSP's, aren't: the
    view ties them (scan.nonscan refuses one it can't). Genuinely unscannable
    ones (unsupported_ff_shape, unknown_cell_type, existing_scan_cell, ...) are.
    scan-check and sim --scan both refuse them, so the two can't disagree."""
    ineligible = manifest.get("ineligible_ffs", [])
    if not isinstance(ineligible, list):
        return []
    return sorted(
        str(item.get("instance", "?"))
        for item in ineligible
        if isinstance(item, dict)
        and item.get("reason") not in (NONSCAN_REASON, WSP_REASON)
    )


def _hash_file(path: Path) -> str:
    if not path.exists():
        return ""
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _is_json(path: Path) -> bool:
    return path.suffix.lower() == ".json"


def _truthy_attr(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    text = str(value).strip().lower()
    if text in {"1", "true"}:
        return True
    if set(text) <= {"0", "1"}:
        return "1" in text
    return False


def _unknown_cells(
    cfg: FaultflowConfig, json_path: Path | str, cell_map: Path | str
) -> tuple[str, ...]:
    """The cells of ``json_path`` that unsupported_cells = blackbox leaves out
    of the model (missing from ``cell_map``, or mapped "unsupported")."""
    if cfg.simulation.unsupported_cells != "blackbox":
        return ()
    core = _load_core()
    if core is None:
        raise RunnerError("C++ extension _faultflow_core is required")
    found = core.unknown_cell_instances(
        str(json_path), str(cell_map), "blackbox", list(cfg.blackbox_instances)
    )
    return tuple(str(i) for i in found)


def _with_unknown_cells(cfg: FaultflowConfig, generic_json: Path) -> FaultflowConfig:
    """``cfg`` with ``unknown_cells``, those of the scanned ``generic_json``."""
    return dataclasses.replace(
        cfg,
        unknown_cells=_unknown_cells(cfg, generic_json, resolve_scan_cell_map(cfg)),
    )


def _is_composed(manifest: Mapping[str, Any]) -> bool:
    """Whether scan compression or compaction composed the chip a tester connects
    to (the manifest has an enabled entry) *around a block*: a SoC's own decompressor
    and compactor load its wrapper chains in EXTEST as they are (:func:`_soc_composed`),
    where a block's are bypassed through plain ports."""
    return not is_soc_wrapper(manifest.get("wrapper")) and any(
        isinstance(manifest.get(key), dict) and manifest[key].get("enabled")
        for key in ("compression", "compaction")
    )


def _soc_composed(manifest: Mapping[str, Any]) -> bool:
    """Whether the manifest is a SoC's with its own scan compression or compaction."""
    return is_soc_wrapper(manifest.get("wrapper")) and any(
        isinstance(manifest.get(key), dict) and manifest[key].get("enabled")
        for key in ("compression", "compaction")
    )


def _without_composed_chip(cfg: FaultflowConfig) -> FaultflowConfig:
    """``cfg`` for the EXTEST of a compressed or compacted block, whose wrapper chains
    are loaded and read one by one through plain ports (faultflow.wrap.serial), or
    for a scan test through the compression bypass, whose every chain is
    (faultflow.scan.bypass): the run grades them without the decompressor and the
    compactor."""
    return dataclasses.replace(
        cfg,
        compression=dataclasses.replace(cfg.compression, enabled=False),
        compaction=dataclasses.replace(cfg.compaction, enabled=False),
    )


def _bypass_patterns(patterns: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """A bypass run's patterns, marked as going through the compression bypass
    (faultflow.scan.bypass): the chip takes them by its plain ports, the bypass
    pin at 1."""
    return [{**pattern, "access": BYPASS} for pattern in patterns]


def _keep_exported_patterns(
    path: Path,
    kept: Sequence[int],
    raw_count: int,
    merged: Sequence[dict[str, Any]] = (),
) -> None:
    """Cut a scan run's exported patterns at ``path`` (one per vector of the run,
    in its order) to the ones pattern compaction kept, ``kept`` their indices,
    then the ``merged`` ones it made, whose indices are past the run's. An
    export with another number of patterns can't be matched: refused, unchanged."""
    patterns = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(patterns, list) or len(patterns) != raw_count:
        count = len(patterns) if isinstance(patterns, list) else "no list of"
        raise RunnerError(
            f"{path} holds {count} scan patterns for {raw_count} vectors: can't tell "
            "which ones compaction kept"
        )
    # Compact: indented, a pattern's bits took a line each, about 12 bytes a bit.
    _replace_json(path, [*(patterns[i] for i in kept if i < raw_count), *merged])


def _replace_json(path: Path, data: Any) -> None:
    """Rewrite ``path`` as compact JSON through a temporary file, so a kill midway
    leaves the old file, never a cut one a resume would read."""
    temporary = path.with_name(path.name + ".tmp")
    try:
        temporary.write_text(
            json.dumps(data, separators=(",", ":")) + "\n", encoding="utf-8"
        )
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _run_vector_set(
    conn: sqlite3.Connection, run: sqlite3.Row, input_order: list[str]
) -> VectorSet:
    """The vectors stored for ``run``, as the ATPG that wrote them returned them."""
    rows = conn.execute(
        "SELECT pattern FROM vectors WHERE run_id = ? ORDER BY vector_index",
        (run["id"],),
    ).fetchall()
    return VectorSet(
        str(run["vector_source"]),
        input_order,
        [
            {name: str(row[0])[i] == "1" for i, name in enumerate(input_order)}
            for row in rows
        ],
    )


def _pattern_runs(conn: sqlite3.Connection, campaign_id: int) -> set[int]:
    """The campaign's ATPG runs that accepted patterns (a compaction's run, which
    keeps some of another run's, is not one)."""
    rows = conn.execute(
        "SELECT DISTINCT v.run_id FROM vectors v JOIN runs r ON r.id = v.run_id "
        "WHERE v.campaign_id = ? "
        "AND COALESCE(r.vector_source, '') NOT LIKE 'compacted%'",
        (campaign_id,),
    ).fetchall()
    return {int(row[0]) for row in rows}


def _earlier_export(
    conn: sqlite3.Connection, campaign_id: int, path: Path
) -> tuple[list[Any], set[int]]:
    """The patterns the campaign's earlier runs exported to ``path``, and those runs.

    A resumed campaign's coverage counts every run's detections, so its export must
    hold every run's patterns. They are carried over from an export of the
    campaign's that holds them all and is unchanged since it was written: ``path``
    itself first, else another file an earlier run exported to. With none, the run
    is refused rather than export patterns that don't reproduce the coverage (or
    leave a stale file)."""
    earlier = _pattern_runs(conn, campaign_id)
    if not earlier:
        return [], set()
    target = str(path.resolve())
    rows = conn.execute(
        "SELECT path, digest, runs FROM scan_exports WHERE campaign_id = ?",
        (campaign_id,),
    ).fetchall()
    for row in sorted(rows, key=lambda r: str(r[0]) != target):
        source = Path(str(row[0]))
        held = {int(run) for run in json.loads(str(row[2]))}
        if earlier <= held and source.exists() and _hash_file(source) == str(row[1]):
            patterns = json.loads(source.read_text(encoding="utf-8"))
            if isinstance(patterns, list):
                return patterns, held
    raise RunnerError(
        f"{path}: this scan campaign has patterns from earlier runs that no export "
        "of it holds (never exported, or the file changed since), so this run's "
        "export wouldn't reproduce the campaign's coverage; re-run with --clean"
    )


def _finish_export(
    conn: sqlite3.Connection,
    campaign_id: int,
    path: Path,
    earlier: list[Any],
    held: set[int],
    run_id: int,
) -> None:
    """Write ``path`` as the earlier runs' patterns then this run's (what this run
    exported there, already cut to what compaction kept), and record what it holds."""
    new = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    path.parent.mkdir(parents=True, exist_ok=True)
    _replace_json(path, [*earlier, *new])
    conn.execute(
        "INSERT INTO scan_exports (campaign_id, path, digest, runs) "
        "VALUES (?, ?, ?, ?) ON CONFLICT(campaign_id, path) DO UPDATE SET "
        "digest = excluded.digest, runs = excluded.runs",
        (
            campaign_id,
            str(path.resolve()),
            _hash_file(path),
            json.dumps(sorted(held | {run_id})),
        ),
    )
    conn.commit()


def _load_json_object(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise RunnerError(f"JSON root must be an object: {path}")
    return data


def _json_top_module(path: Path, top: str) -> tuple[str, dict[str, Any]]:
    data = _load_json_object(path)
    modules = data.get("modules")
    if not isinstance(modules, dict):
        raise RunnerError(f"Yosys JSON missing modules: {path}")
    if top in modules and isinstance(modules[top], dict):
        return top, modules[top]
    for name, module in modules.items():
        if not isinstance(module, dict):
            continue
        attrs = module.get("attributes", {})
        if isinstance(attrs, dict) and _truthy_attr(attrs.get("top", False)):
            return str(name), module
    raise RunnerError(f"Cannot find top module {top} in {path}")


def _expand_bus_bits(
    port_name: str, bits: list[Any], netnames: dict[str, Any]
) -> list[str]:
    """Expand a multi-bit port to individual bit-indexed names via netnames.

    Tries portname[N] entries in netnames, matching each bit by net ID. If any
    bit can't be resolved -- Yosys writes no per-bit netnames for a plain bus
    port -- every bit is named by position, "<port>[<i>]" for bits[i]
    (_positional_bus_bits), which the C++ core resolves the same way. (It used to
    fall back to the bare port name, which resolves to bit 0: the scan flow's
    golden gate, protocol sims and exported patterns saw bit 0 of such a bus
    only.)

    ``bits``: all of the port's, constants ("0", "1", "x", "z") included. Those get
    no name but keep their position: without them every later bit would be named
    too low, and the last ones not at all.
    """
    prefix = port_name + "["
    bit_id_to_indexed: dict[int, str] = {}
    for nn_name, nn_val in netnames.items():
        if not nn_name.startswith(prefix) or not nn_name.endswith("]"):
            continue
        if not isinstance(nn_val, dict):
            continue
        nn_bits = nn_val.get("bits", [])
        if (
            isinstance(nn_bits, list)
            and len(nn_bits) == 1
            and isinstance(nn_bits[0], int)
        ):
            bit_id_to_indexed[nn_bits[0]] = nn_name
    nets = [(i, bit) for i, bit in enumerate(bits) if isinstance(bit, int)]
    if any(bit not in bit_id_to_indexed for _, bit in nets):
        by_position = _positional_bus_bits(port_name, len(bits))
        return [by_position[i] for i, _ in nets]
    return [bit_id_to_indexed[bit] for _, bit in nets] or [port_name]


def _port_names(
    path: Path, top: str, direction: str, expand_buses: bool = False
) -> list[str]:
    _, module = _json_top_module(path, top)
    ports = module.get("ports")
    if not isinstance(ports, dict):
        raise RunnerError(f"module {top} ports must be an object")
    raw_netnames = module.get("netnames", {}) if expand_buses else {}
    netnames: dict[str, Any] = raw_netnames if isinstance(raw_netnames, dict) else {}
    out: list[str] = []
    for name, port in ports.items():
        if isinstance(port, dict) and port.get("direction") == direction:
            bits = port.get("bits")
            if not isinstance(bits, list) or not any(isinstance(b, int) for b in bits):
                continue
            if expand_buses and len(bits) > 1:
                out.extend(_expand_bus_bits(str(name), bits, netnames))
            else:
                out.append(str(name))
    return sorted(out)


def _constant_output_bits(path: Path, top: str, constants: str = "01") -> list[str]:
    """The top module's output bits tied to one of `constants` ("x", "z": nothing
    drives it), which _port_names leaves out, each by position
    (_positional_bus_bits)."""
    _, module = _json_top_module(path, top)
    return sorted(
        bit_name
        for name, port in module.get("ports", {}).items()
        if isinstance(port, dict) and port.get("direction") == "output"
        for bits in (port.get("bits", []),)
        for bit_name, bit in zip(_positional_bus_bits(str(name), len(bits)), bits)
        if isinstance(bit, str) and bit in constants
    )


def _flip_flop_instances(path: Path, top: str, cell_map: Path) -> list[str]:
    """The top module's instances whose cell the cell map makes a flip-flop
    (node_type FF), matched as the core matches them: the cells it compiles
    into its flop nodes."""
    _, module = _json_top_module(path, top)
    cells = module.get("cells", {})
    if not isinstance(cells, dict):
        return []
    entries = load_cell_map(cell_map)
    flops: list[str] = []
    for name, cell in cells.items():
        if not isinstance(cell, dict):
            continue
        entry = lookup_cell(str(cell.get("type", "")), entries)
        if isinstance(entry, dict) and entry.get("node_type") == "FF":
            flops.append(str(name))
    return sorted(flops)


def _positional_bus_bits(port_name: str, bit_count: int) -> list[str]:
    """Positionally expand a multi-bit port: f"{port_name}[{i}]" per bit
    index, independent of Yosys's `netnames` table.

    Unlike `_expand_bus_bits` (which takes the netname of each bit where all of
    them have one, and leaves constant bits out), this names every bit:
    `bits[i]` is always the i-th entry of a port's stable, ordered Yosys net-id
    list. Must match `ordered_pis()`'s per-bit naming in
    src/core/atpg/fault_solver.cpp byte-for-byte -- both sides use
    this exact "<port>[<i>]" convention and a single flat sort, so a
    multi-bit PI's bits line up between the two independently-built lists
    with no special-casing needed on either side.
    """
    if bit_count <= 1:
        return [port_name]
    return [f"{port_name}[{i}]" for i in range(bit_count)]


def _atpg_pi_names(path: Path, top: str) -> list[str]:
    """Native SAT-ATPG PI name list: one entry per PI bit, positionally
    expanded for multi-bit ports.

    Distinct from `_port_names(..., "input", expand_buses=True)` (which
    nothing calls for this purpose): ATPG `input_order` construction must use
    this, not `_port_names`, so pattern_key()/blocked_patterns stay in sync
    with the C++ side's `ordered_pis()`.
    """
    _, module = _json_top_module(path, top)
    ports = module.get("ports")
    if not isinstance(ports, dict):
        raise RunnerError(f"module {top} ports must be an object")
    out: list[str] = []
    for name, port in ports.items():
        if not isinstance(port, dict) or port.get("direction") != "input":
            continue
        bits = port.get("bits")
        if not isinstance(bits, list) or not any(isinstance(b, int) for b in bits):
            continue
        out.extend(_positional_bus_bits(str(name), len(bits)))
    return sorted(out)


_unloadable_core_reported = False


def _report_unloadable_core(folders: list[Path], error: ImportError) -> None:
    """Say, once, why a core that was built doesn't load (another Python's, a missing
    library): "build it" alone, which the callers say, would send the user in circles.
    """
    global _unloadable_core_reported
    built = [so for folder in folders for so in folder.glob("_faultflow_core*.so")]
    if built and not _unloadable_core_reported:
        _unloadable_core_reported = True
        log.warning(
            "the C++ core %s doesn't load in Python %d.%d: %s",
            built[0],
            *sys.version_info[:2],
            error,
        )


def _load_core() -> Any | None:
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        repo_root / "build/src/core",
        repo_root / "build",
        repo_root,
        Path("build/src/core"),
        Path("build"),
        Path("."),
    ]
    old_path = list(sys.path)
    try:
        for candidate in candidates:
            if candidate.exists():
                sys.path.insert(0, str(candidate.resolve()))
        try:
            import _faultflow_core  # type: ignore[import-not-found]

            return _faultflow_core
        except ImportError as exc:
            _report_unloadable_core(candidates, exc)
            return None
    finally:
        sys.path[:] = old_path


_Named = TypeVar("_Named", CellNames, NetlistGraph)


class Runner:
    def __init__(self, cfg: FaultflowConfig):
        self.cfg = cfg

    def _conn(self, scan: bool = False) -> sqlite3.Connection:
        del scan  # unified DB; campaign_type selects scope
        conn = connect(self.cfg.db_path)
        init_schema(conn)
        return conn

    @contextmanager
    def _db(self, scan: bool = False) -> Iterator[sqlite3.Connection]:
        conn = self._conn(scan=scan)
        try:
            yield conn
        finally:
            conn.close()

    def _campaign_type(self, scan: bool = False) -> str:
        return campaign_type_of(
            scan, str(self.cfg.test_mode), bool(self.cfg.scan_bypass)
        )

    def _ensure_campaign(
        self,
        conn: sqlite3.Connection,
        fp: dict[str, object],
        *,
        scan: bool = False,
        campaign_type: str | None = None,
    ) -> int:
        payload = dict(fp)
        if scan:
            payload.setdefault("manifest_hash", "")
            payload.setdefault("atpg_view_schema_ver", "")
        return ensure_campaign(
            conn, campaign_type or self._campaign_type(scan), payload
        )

    def _declared_clock_off_states(
        self,
        scan_clock_ports: list[str],
        module: dict[str, Any],
        wrapper_clock_port: str | None = None,
    ) -> tuple[int, ...]:
        """[clocks] checked against the scan clocks (faultflow.scan.clocks): each
        scan clock's off level, or RunnerError. `wrapper_clock_port`: the IEEE
        1500 wrapper's clock, FaultFlow's own (declared already)."""
        inputs = [name for name, _ in port_bits(module, "input")]
        try:
            return resolve_declared_clocks(
                scan_clock_ports,
                inputs,
                self.cfg.clocks,
                self.cfg.clock_groups,
                implicit=[wrapper_clock_port] if wrapper_clock_port else (),
            )
        except ScanError as exc:
            raise RunnerError(str(exc)) from exc

    def _capture_sets(
        self,
        cfg: FaultflowConfig,
        manifest: dict[str, Any],
        generic_json: Path,
        view: dict[str, Any],
        pseudo_port_map: dict[str, dict[str, Any]],
    ) -> CaptureSets:
        """The campaign's capture sets (faultflow.scan.capture_sets), planned from
        the data paths `view` (built without them) has between the domains."""
        ports = manifest_clock_ports(manifest, generic_json, error_cls=RunnerError)
        if len(ports) < 2:
            return (tuple(ports),)
        core = _load_core()
        if core is None:
            raise RunnerError(
                "C++ extension _faultflow_core is required. "
                "Run: cmake --build build -- -j2"
            )
        # A file of its own: the core's graph cache keys a path by its size and
        # time, and the view is written again at its own path.
        path = self.cfg.intermediate_dir / "scan_atpg_view.domains.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(view), encoding="utf-8")
        try:
            crossings = capture_crossings(
                core,
                path,
                resolve_scan_cell_map(cfg),
                cfg.simulation.unsupported_cells,
                pseudo_port_map,
                dict(zip(manifest_clock_net_ids(manifest), ports)),
            )
        finally:
            path.unlink(missing_ok=True)
        try:
            return plan_capture_sets(
                ports, manifest_clock_off_states(manifest), cfg.clock_groups, crossings
            )
        except ScanError as exc:
            raise RunnerError(str(exc)) from exc

    def _check_manifest_clocks(
        self, manifest: dict[str, Any], module: dict[str, Any]
    ) -> None:
        """The scan manifest's clocks are the config's: a [clocks] edited after
        `ff.py scan` (an off level, a clock declared or dropped) would grade with
        levels the scanned netlist's manifest doesn't record."""
        ports = manifest_clock_ports(manifest, module=module, error_cls=RunnerError)
        wanted = list(
            self._declared_clock_off_states(ports, module, wrapper_clock(manifest))
        )
        # A manifest that records none reads every clock at 0.
        if manifest_clock_off_states(manifest) != wanted:
            raise RunnerError(
                "[clocks] differs from what ff.py scan recorded in the scan manifest "
                "(the clocks' off levels): re-run ff.py scan"
            )

    def _config_fingerprint_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "top": self.cfg.top,
            "cell_lib": str(self.cfg.cell_lib),
            "fault_model": self.cfg.fault_model.model,
            "launch": self.cfg.fault_model.launch,
            "collapsing": self.cfg.fault_model.collapsing,
            "unsupported_cells": self.cfg.simulation.unsupported_cells,
            "include_clock_faults": self.cfg.fault_model.include_clock_faults,
            "include_reset_faults": self.cfg.fault_model.include_reset_faults,
            "atpg_tool": self.cfg.atpg.tool,
            "atpg_mode": self.cfg.atpg.mode,
            # Blackboxing changes normalization (boundary nets) and therefore the
            # fault set, so a change must invalidate resume via config_hash.
            "blackbox_instances": list(self.cfg.blackbox_instances),
            # IEEE 1500 test mode reconfigures the observable/control point sets,
            # so INTEST and EXTEST are distinct runs from FUNCTIONAL.
            "test_mode": self.cfg.test_mode,
            # Enabling/disabling compression, or resizing its channel count,
            # changes the synthesized netlist (new ring-generator/phase-shifter
            # gates = new fault sites), so it's part of the fingerprint too.
            "compression_enabled": self.cfg.compression.enabled,
            "compression_channels": self.cfg.compression.channels,
            # Enabling/disabling compaction, or resizing its channel count,
            # changes fault classification outcomes -- a fault can flip
            # between compaction_unresolved and detected purely as a function
            # of channel count -- so it's part of the fingerprint too.
            "compaction_enabled": self.cfg.compaction.enabled,
            "compaction_channels": self.cfg.compaction.channels,
        }
        if self.cfg.blackbox_output_values:
            # What each blackbox outputs in a scan test (x or 0) decides what
            # the test may observe (scan.x_mask). Keyed only with blackboxes, so
            # a design without any keeps its config_hash.
            payload["blackbox_output_values"] = [
                list(pair) for pair in self.cfg.blackbox_output_values
            ]
        if self.cfg.scan.nonscan_cells or self.cfg.scan.hold:
            # Which flops stay out of scan and which inputs are held decide the
            # scan view and which faults scan leaves to JTAG. Keyed only when
            # set, so a design without them keeps its config_hash.
            payload["scan_nonscan_cells"] = list(self.cfg.scan.nonscan_cells)
            payload["scan_hold"] = [list(pair) for pair in self.cfg.scan.hold]
        if self.cfg.test_mode == "extest" and serial_extest(self.cfg):
            # EXTEST through the WSP (WS_EXTEST) shifts the boundary register from
            # WSI to WSO: another scan access than the wrapper chains' own ports,
            # so it can't resume a parallel one. Keyed only for it.
            payload["wrap_extest_instruction"] = self.cfg.wrap.extest_instruction
        if self.cfg.scan_bypass:
            # Through the compression bypass no load is the decompressor's and no
            # unload the compactor's. Keyed only for such a run.
            payload["scan_access"] = BYPASS
        if self.cfg.scan.test_setup is not None:
            # What the test setup program loads decides the programmed non-scan
            # flops' values and the faults left to JTAG. Keyed only when set,
            # so a design without one keeps its config_hash.
            payload["scan_test_setup"] = setup_hash(self._user_test_setup())
        if self.cfg.compression.enabled:
            # Compressed, every pattern is the load of a set of channel words
            # (scan.detection_pipeline._decompressed) through the continuous
            # decompressor; a campaign graded before -- a one-shot seed's loads,
            # random loads, care bits checked after the fact -- credits tests the
            # chip can't apply, so it must not resume into this one, nor one with
            # another ring or warm-up (the loads those make are not these).
            payload["compression_atpg"] = "continuous"
            payload["compression_ring_width"] = (
                self.cfg.compression.effective_ring_width
            )
            payload["compression_warmup"] = self.cfg.compression.effective_warmup
        if self.cfg.clocks:
            # The declared clocks' off levels are the levels every scan test holds
            # them at between pulses. Keyed only when declared, so a design
            # without [clocks] keeps its config_hash.
            payload["clocks"] = [
                [clock.port, clock.off_state] for clock in self.cfg.clocks
            ]
        if self.cfg.clock_groups:
            # Clocks pulsed together decide which faults are cross-domain.
            payload["clock_groups"] = [list(group) for group in self.cfg.clock_groups]
        if self.cfg.simulation.unsupported_cells == "blackbox":
            # The cells this leaves out have unknown outputs: nothing they reach
            # is credited, and what only they block is blackbox_unresolved. A
            # campaign graded before read them as 0 (and SAT as free), crediting
            # through them and calling what they block redundant, so it must
            # not resume into this one; a design under "fail" keeps its
            # config_hash.
            payload["unknown_cells"] = "x"
        if self.cfg.simulation.engine != "two_valued":
            # The X engine grades other faults detected (and some only
            # possibly), reads x/z bits as unknown and builds another graph, so
            # a two-valued campaign must not resume into an X one or back.
            # Keyed only off the default, so a two-valued design keeps its
            # config_hash. The possible credit is not keyed: it changes no
            # fault's status, only how a report counts it.
            payload["engine"] = self.cfg.simulation.engine
        return payload

    def _rendered_yosys_script(self, source: Path | None = None) -> str:
        src = source or self._existing_verilog_source()
        return YOSYS_TEMPLATE.format(
            read_libraries="".join(
                f"read_liberty -lib -setattr {LIBERTY_CELL_ATTR} {quote_path(path)}\n"
                for path in self.cfg.synthesis_libraries
            ),
            verilog=quote_path(src if src is not None else self.cfg.netlist),
            top=self.cfg.top,
            liberty=quote_path(self.cfg.liberty) if self.cfg.liberty else "",
            # Cells the library's map doesn't model (faultflow.pdk.resolve).
            dont_use="".join(f" -dont_use {cell}" for cell in self.cfg.dont_use),
            # The X engine's tristates and latches as library cells (both empty
            # two-valued: the script is the one it always was).
            x_tribuf="tribuf\n" if self.cfg.simulation.engine == "x" else "",
            x_map=self._x_map_lines(),
            json=quote_path(self.cfg.intermediate_dir / f"{self.cfg.top}.json"),
            gate_verilog=quote_path(
                self.cfg.intermediate_dir / f"{self.cfg.top}_gate.v"
            ),
        )

    def _x_map_path(self) -> Path:
        return self.cfg.generated_scripts_dir / "x_latch_map.v"

    def _x_latch_cells(self) -> dict[str, Any]:
        if self.cfg.simulation.engine != "x" or not self.cfg.cell_lib.exists():
            return {}
        from faultflow.pdk.x_synth import latch_cells

        return latch_cells(_load_json_object(self.cfg.cell_lib))

    def _x_tristate_cell(self) -> Any:
        if self.cfg.simulation.engine != "x" or not self.cfg.cell_lib.exists():
            return None
        from faultflow.pdk.x_synth import tristate_cell

        return tristate_cell(_load_json_object(self.cfg.cell_lib))

    def _x_map_lines(self) -> str:
        from faultflow.pdk.x_synth import x_map_lines

        return x_map_lines(
            self._x_latch_cells(), self._x_map_path(), self._x_tristate_cell()
        )

    def _existing_verilog_source(self) -> Path | None:
        if self.cfg.netlist != DEFAULT_NETLIST:
            # The config names its netlist: no other file stands in for it.
            candidates = (
                [self.cfg.netlist] if self.cfg.netlist.suffix in {".v", ".sv"} else []
            )
        else:
            candidates = [
                Path("tests/benchmarks/iscas85") / f"{self.cfg.top}.v",
                Path("tests/benchmarks/iscas89") / f"{self.cfg.top}.v",
            ]
        for path in candidates:
            if path.exists():
                return path
        return None

    def _extract_yosys_version(self) -> str:
        log = self.cfg.logs_dir / "yosys.log"
        if log.exists():
            for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
                match = re.match(r"^Yosys\s+(.+)$", line.strip())
                if match:
                    return match.group(1).strip()
        return self.cfg.yosys_ver

    def config_hash(self) -> str:
        """The config's part of a campaign's fingerprint (campaigns.config_hash)."""
        return _hash_text(
            json.dumps(self._config_fingerprint_payload(), sort_keys=True)
        )

    def _fingerprint(self, netlist: Path | None = None) -> dict[str, object]:
        netlist_path = netlist if netlist is not None else self.cfg.netlist
        config_hash = self.config_hash()
        return {
            "top": self.cfg.top,
            "netlist_hash": _hash_file(netlist_path),
            "cell_lib_hash": _hash_file(self.cfg.cell_lib),
            "config_hash": config_hash,
            "template_hash": _hash_text(self._rendered_yosys_script()),
            "yosys_version": self._extract_yosys_version(),
            "faultflow_version": FAULTFLOW_PIPELINE_VERSION,
            "collapsing": int(self.cfg.fault_model.collapsing),
            "unsupported_cells": self.cfg.simulation.unsupported_cells,
            "include_clock_faults": int(self.cfg.fault_model.include_clock_faults),
            "include_reset_faults": int(self.cfg.fault_model.include_reset_faults),
            "fault_model": self.cfg.fault_model.model,
            # Only a transition campaign's redundancy depends on it
            # (progressive_atpg.redundancy_model_id); "loc" keeps every other id.
            "launch": (
                self.cfg.fault_model.launch
                if self.cfg.fault_model.model == "transition"
                else "loc"
            ),
            "blackbox_instances": list(self.cfg.blackbox_instances),
            "test_mode": self.cfg.test_mode,
            "engine": self.cfg.simulation.engine,
        }

    def _stored_fingerprint(
        self, conn: sqlite3.Connection, *, scan: bool = False
    ) -> dict[str, object] | None:
        campaign_id = latest_campaign_id(conn, self._campaign_type(scan))
        if campaign_id is None:
            return None
        row = conn.execute(
            "SELECT * FROM campaigns WHERE id = ?",
            (campaign_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def _check_fingerprint(
        self,
        conn: sqlite3.Connection,
        current: dict[str, object],
        *,
        scan: bool = False,
        campaign_type: str | None = None,
    ) -> int:
        try:
            return self._ensure_campaign(
                conn, current, scan=scan, campaign_type=campaign_type
            )
        except SchemaError as exc:
            raise FingerprintMismatchError(str(exc)) from exc

    def init(self) -> str:
        self._require_netlist()
        self.cfg.ensure_workspace()
        with self._db() as conn:
            existing_netlist = self._existing_json_netlist()
            if existing_netlist is not None:
                fp = self._fingerprint(existing_netlist)
                self._check_fingerprint(conn, fp)
        return f"initialized {self.cfg.output_dir}"

    def _json_netlist_candidates(self) -> list[Path]:
        candidates: list[Path] = []
        if _is_json(self.cfg.netlist):
            candidates.append(self.cfg.netlist)
        if self.cfg.netlist == DEFAULT_NETLIST:
            candidates.extend(benchmark_synth_json(self.cfg.top))
        candidates.append(self.cfg.intermediate_dir / f"{self.cfg.top}.json")
        return candidates

    def _existing_json_netlist(self) -> Path | None:
        for path in self._json_netlist_candidates():
            if path.exists():
                return path
        return None

    def cell_names(self, *, chip: bool = False) -> CellNames:
        """The short names (faultflow.netlist.cell_names) of the design's cells: the
        scanned netlist's once there is one, else the synthesized one's. ``chip``: of
        the netlist a tester connects to, the decompressor and compactor included."""
        return self._named(design_names, chip)

    def netlist_graph(self, *, chip: bool = False) -> NetlistGraph:
        """The netlist :meth:`cell_names` names, to trace signals in."""
        return self._named(design_graph, chip)

    def _named(self, make: Callable[..., _Named], chip: bool) -> _Named:
        synthesized = self._existing_json_netlist()
        path = self._scan_manifest_path()
        with self._db() as conn:
            if not path.exists():
                if synthesized is None:
                    raise RunnerError("no netlist yet: run `synth` first")
                return make(conn, self.cfg, synthesized, synthesized=synthesized)
            manifest = load_manifest(path)
            whole = chip_of(manifest) if chip else None
            if whole is None or not whole.instance_prefix or whole.json_path is None:
                generic = Path(str(manifest["generic_json"]))
                return make(
                    conn,
                    self.cfg,
                    generic,
                    synthesized=synthesized,
                    manifest=manifest,
                )
            return make(
                conn,
                self.cfg,
                whole.json_path,
                synthesized=synthesized,
                chip=whole,
                manifest=manifest,
            )

    def _require_netlist(self) -> None:
        """Refuse a [design] netlist that isn't there, rather than read another file."""
        if self.cfg.netlist != DEFAULT_NETLIST and not self.cfg.netlist.exists():
            raise RunnerError(
                f"[design] netlist not found: {self.cfg.netlist} "
                f"(from {Path.cwd()}; set in {self.cfg.path})"
            )

    def _find_netlist(self) -> Path:
        self._require_netlist()
        if self.cfg.netlist.suffix in {".v", ".sv"}:
            return self._run_yosys()
        if (
            not self.cfg.netlist.exists()
            and self._existing_verilog_source() is not None
        ):
            return self._run_yosys()
        candidates = self._json_netlist_candidates()
        for path in candidates:
            if path.exists():
                return path
        return self._run_yosys()

    def find_netlist(self) -> Path:
        return self._find_netlist()

    def synth(self) -> Path:
        t0 = time.perf_counter()
        log.info("synth  running Yosys (top=%s) ...", self.cfg.top)
        result = self._run_yosys()
        stat = self._yosys_stat(result)
        log.info("synth  complete  %s  %.1fs", stat, time.perf_counter() - t0)
        return result

    def _find_verilog_source(self) -> Path:
        existing = self._existing_verilog_source()
        if existing is not None:
            return existing
        raise RunnerError(
            f"Cannot find JSON netlist or Verilog source for top {self.cfg.top}"
        )

    def _run_yosys(self) -> Path:
        if self.cfg.liberty is None or not self.cfg.liberty.exists():
            raise RunnerError("Yosys generation requires an existing liberty file")
        self.cfg.ensure_workspace()
        source = self._find_verilog_source()
        json_path = self.cfg.intermediate_dir / f"{self.cfg.top}.json"
        script = self.cfg.generated_scripts_dir / "yosys_synth.tcl"
        latch_cells = self._x_latch_cells()
        tristate = self._x_tristate_cell()
        if latch_cells or tristate is not None:
            from faultflow.pdk.x_synth import latch_techmap

            self._x_map_path().write_text(
                latch_techmap(latch_cells, tristate), encoding="utf-8"
            )
        script.write_text(self._rendered_yosys_script(source), encoding="utf-8")
        proc = run_yosys(["yosys", "-s", str(script)])
        (self.cfg.logs_dir / "yosys.log").write_text(proc.stdout, encoding="utf-8")
        if proc.returncode != 0:
            raise RunnerError(f"Yosys failed; see {self.cfg.logs_dir / 'yosys.log'}")
        return json_path

    def _yosys_stat(self, path: Path, *, from_verilog: bool = False) -> str:
        """Run yosys stat and return a one-line summary, e.g. '47 cells  285.6 µm²'."""
        read_cmd = f"read_{'verilog' if from_verilog else 'json'} {quote_path(path)}"
        stat_cmd = (
            f"stat -liberty {quote_path(self.cfg.liberty)}"
            if not from_verilog
            and self.cfg.liberty is not None
            and self.cfg.liberty.exists()
            else "stat"
        )
        proc = run_yosys(["yosys", "-Q", "-p", f"{read_cmd}; {stat_cmd}"])
        cells = area = None
        for line in proc.stdout.splitlines():
            # Plain stat (no liberty): "   Number of cells:             47"
            if "Number of cells:" in line:
                cells = line.split()[-1]
            # Liberty stat table row ending with " cells":
            # "       12  110.106 cells"
            elif line.strip().endswith(" cells"):
                parts_l = line.split()
                if len(parts_l) >= 2 and parts_l[0].isdigit():
                    cells = parts_l[0]
                    if len(parts_l) >= 3:
                        area = parts_l[1]
            if "Chip area for module" in line:
                area = line.split()[-1]
        parts = [f"{cells} cells"] if cells else []
        if area:
            parts.append(f"{area} µm²")
        return "  ".join(parts) if parts else "(stat unavailable)"

    def _scan_manifest_path(self) -> Path:
        return self.cfg.scan_manifest_path

    def scan(
        self,
        run_techmap: bool | None = None,
        scan_chains: int | None = None,
        max_chain_length: int | None = None,
        scan_in: str | None = None,
        scan_out: str | None = None,
        scan_enable: str | None = None,
        dry_run: bool = False,
        generic_json_path: Path | None = None,
        scan_report_path: Path | None = None,
    ) -> str:
        self.cfg.ensure_workspace()
        netlist = self._find_netlist()
        wrapped = self._wrap_netlist(netlist) if self.cfg.wrap.enabled else None
        chains = self.cfg.scan.chains if scan_chains is None else scan_chains
        max_len = (
            self.cfg.scan.max_chain_length
            if max_chain_length is None
            else max_chain_length
        )
        si_base = self.cfg.scan.scan_in if scan_in is None else scan_in
        so_base = self.cfg.scan.scan_out if scan_out is None else scan_out
        se_name = self.cfg.scan.scan_enable if scan_enable is None else scan_enable
        do_techmap = self.cfg.scan.run_techmap if run_techmap is None else run_techmap
        try:
            sharing = pin_sharing(self.cfg)
        except ScanError as exc:
            raise RunnerError(str(exc)) from exc

        if dry_run:
            # The wrapped netlist only in a scratch file: a dry run writes nothing.
            with tempfile.TemporaryDirectory() as scratch:
                if wrapped is not None:
                    netlist = Path(scratch) / f"{self.cfg.top}_wrapped.json"
                    netlist.write_text(json.dumps(wrapped.netlist), encoding="utf-8")
                try:
                    plan = plan_scan_json(
                        netlist_json=netlist,
                        cell_map_json=self.cfg.cell_lib,
                        top=self.cfg.top,
                        scan_chains=chains,
                        max_chain_length=max_len,
                        scan_in_base=si_base,
                        scan_out_base=so_base,
                        scan_enable=se_name,
                        nonscan_cells=self.cfg.scan.nonscan_cells,
                        wrapper_chains=self.cfg.scan.wrapper_chains,
                        holds=dict(self.cfg.scan.hold),
                        sharing=sharing,
                    )
                except ScanError as exc:
                    raise RunnerError(str(exc)) from exc
            return format_dry_run(plan)
        if wrapped is not None:
            netlist = self._write_wrapped(wrapped)[0]

        generic_json = generic_json_path or self.cfg.scan_json_path
        techmap_v = self.cfg.generated_scripts_dir / "faultflow_scanff_map.v"
        sky130_v = self.cfg.scan_verilog_path
        try:
            t_stitch = time.perf_counter()
            log.info("scan   stitching %d chains (top=%s) ...", chains, self.cfg.top)
            result = stitch_scan_json(
                netlist_json=netlist,
                cell_map_json=self.cfg.cell_lib,
                top=self.cfg.top,
                output_json=generic_json,
                scan_chains=chains,
                max_chain_length=max_len,
                scan_in_base=si_base,
                scan_out_base=so_base,
                scan_enable=se_name,
                nonscan_cells=self.cfg.scan.nonscan_cells,
                wrapper_chains=self.cfg.scan.wrapper_chains,
                holds=dict(self.cfg.scan.hold),
                test_mode_port=self.cfg.scan.test_mode_port,
                sharing=sharing,
            )
            log.info(
                "scan   inserted  %d chains  %d scan cells  %.1fs",
                result.chain_count,
                result.cell_count,
                time.perf_counter() - t_stitch,
            )
            _, stitched = _json_top_module(generic_json, result.top)
            test_access_scanned = check_test_instruments(
                [(cell.instance, cell.clock_net) for cell in result.cells],
                stitched,
                tck=self.cfg.jtag.tck,
                globs=manifest_instrument_globs(self.cfg.autombist_manifest),
                allow=self.cfg.scan.scan_test_access,
            )
            write_scan_techmap(
                techmap_v, scan_techmap_config(resolve_scan_cell_map(self.cfg))
            )
            techmapped: Path | None = None
            if do_techmap:
                t_tech = time.perf_counter()
                log.info("scan   techmapping to Sky130 ...")
                techmapped = run_scan_techmap(
                    generic_json=generic_json,
                    techmap_verilog=techmap_v,
                    output_verilog=sky130_v,
                    top=result.top,
                    log_path=self.cfg.logs_dir / "yosys_scan.log",
                    script_path=self.cfg.generated_scripts_dir / "yosys_scan.ys",
                )
                stat = self._yosys_stat(techmapped, from_verilog=True)
                log.info(
                    "scan   techmap complete  %s  %.1fs",
                    stat,
                    time.perf_counter() - t_tech,
                )
        except ScanError as exc:
            raise RunnerError(str(exc)) from exc

        manifest = manifest_from_result(result, netlist, techmap_v, techmapped)
        if test_access_scanned:
            # The TAP and the IJTAG network are scan flops on purpose
            # ([scan] scan_test_access); say so.
            manifest["test_access_scanned"] = test_access_scanned
        chains_found = manifest.get("chains")
        chain_rows = (
            [c for c in chains_found if isinstance(c, dict)]
            if isinstance(chains_found, list)
            else []
        )
        try:
            wrapper = wrapper_record(stitched, chain_rows)
        except WrapError as exc:
            raise RunnerError(str(exc)) from exc
        if wrapper is not None:
            manifest["wrapper"] = wrapper
        off_states = self._declared_clock_off_states(
            list(result.clock_ports), stitched, wrapper_clock(manifest)
        )
        if self.cfg.clocks:
            # The level each scan clock idles at in every scan test (an
            # undeclared single-clock design's manifest stays as it was: 0).
            manifest["clock_off_states"] = list(off_states)
        write_scan_artifacts(
            self.cfg.manifests_dir,
            scan_report_path or self.cfg.scan_report_path,
            manifest,
        )
        manifest_path = self._scan_manifest_path()
        tech_note = f" sky130={sky130_v}" if do_techmap else " sky130=skipped"
        sdc = self._write_inserted_sdc(
            generic_json,
            result.top,
            self.cfg.output_dir / f"{result.top}_scan.sdc",
            self.cfg.scan_verilog_path.name,
        )
        sdc_note = f" sdc={sdc}" if sdc is not None else ""
        return (
            f"scan complete top={result.top} chains={result.chain_count} "
            f"cells={result.cell_count} generic={generic_json} "
            f"techmap={techmap_v}{tech_note} manifest={manifest_path}{sdc_note}"
        )

    def _write_inserted_sdc(
        self,
        netlist_json: Path,
        top: str,
        sdc: Path,
        netlist_name: str,
        *,
        prefix: str = "",
    ) -> Path | None:
        """For a chip mbist-insert built ([autombist] manifest): the SDC of the
        crossings it inserted, by pin of a netlist it became -- the scanned one
        (<top>_scan.sdc beside <top>_scan.v), or a compressed or compacted one,
        the chip under `prefix` -- None when the manifest names no
        synchronizer."""
        if self.cfg.autombist_manifest is None:
            return None
        from faultflow.integrations.autombist import load_autombist_manifest
        from faultflow.mbist.netlist_sdc import (
            NetlistSdcError,
            netlist_crossings,
            netlist_sdc,
        )

        data = json.loads(netlist_json.read_text(encoding="utf-8"))
        try:
            found = netlist_crossings(
                data["modules"][top],
                _load_json_object(resolve_scan_cell_map(self.cfg)),
                load_autombist_manifest(self.cfg.autombist_manifest),
                prefix=prefix,
            )
        except NetlistSdcError as exc:
            raise RunnerError(str(exc)) from exc
        if not found:
            return None
        sdc.write_text(netlist_sdc(netlist_name, found), encoding="utf-8")
        return sdc

    def scan_status(self) -> str:
        manifest_path = self._scan_manifest_path()
        if not manifest_path.exists():
            raise RunnerError(f"scan manifest not found: {manifest_path}")
        manifest = load_manifest(manifest_path)
        latest = manifest.get("latest_check")
        check_status = latest.get("status") if isinstance(latest, dict) else "not-run"
        ineligible = manifest.get("ineligible_ffs", [])
        ineligible_count = len(ineligible) if isinstance(ineligible, list) else 0
        return (
            f"top={manifest.get('top')} chains={manifest.get('chain_count')} "
            f"scan_cells={manifest.get('cell_count')} "
            f"ineligible={ineligible_count} "
            f"check={check_status} manifest={manifest_path}"
        )

    def scan_techmap(self) -> str:
        manifest_path = self._scan_manifest_path()
        if not manifest_path.exists():
            raise RunnerError(f"scan manifest not found: {manifest_path}")
        manifest = load_manifest(manifest_path)
        generic_json = Path(str(manifest["generic_json"]))
        if _hash_file(generic_json) != str(manifest.get("generic_json_hash", "")):
            raise RunnerError("generic scan JSON hash does not match manifest")
        techmap_v = Path(str(manifest["techmap_verilog"]))
        sky130_v = self.cfg.scan_verilog_path
        write_scan_techmap(
            techmap_v, scan_techmap_config(resolve_scan_cell_map(self.cfg))
        )
        try:
            t0 = time.perf_counter()
            log.info("techmap  running (top=%s) ...", str(manifest["top"]))
            techmapped = run_scan_techmap(
                generic_json=generic_json,
                techmap_verilog=techmap_v,
                output_verilog=sky130_v,
                top=str(manifest["top"]),
                log_path=self.cfg.logs_dir / "yosys_scan.log",
                script_path=self.cfg.generated_scripts_dir / "yosys_scan.ys",
            )
            stat = self._yosys_stat(techmapped, from_verilog=True)
            log.info("techmap  complete  %s  %.1fs", stat, time.perf_counter() - t0)
        except ScanError as exc:
            raise RunnerError(str(exc)) from exc
        manifest["sky130_verilog"] = str(techmapped)
        write_scan_artifacts(
            self.cfg.manifests_dir,
            self.cfg.scan_report_path,
            manifest,
        )
        return f"scan techmap complete top={manifest['top']} sky130={techmapped}"

    def _default_clock_port(
        self, manifest: dict[str, object], generic_json: Path
    ) -> str:
        """Resolve the design's declared scan clock to a port name, for
        ``[compression] clock``'s documented "empty = reuse the design's
        existing clock" fallback. Raises if the manifest declares zero or
        more than one clock net -- ambiguous, must be configured explicitly
        via ``[compression] clock`` in that case."""
        clock_nets = manifest_clock_net_ids(manifest, error_cls=RunnerError)
        if len(clock_nets) != 1:
            raise RunnerError(
                "[compression] clock must be set explicitly: the scan manifest "
                f"declares {len(clock_nets)} clock net(s), not exactly one"
            )
        return manifest_clock_ports(manifest, generic_json, error_cls=RunnerError)[0]

    def scan_compress(self) -> str:
        """Insert the continuous-flow scan compression decompressor (a ring
        generator that takes the channel bits on every shift, and a phase
        shifter; ``faultflow.scan.compression.insert_continuous_compression``)
        around the already scan-stitched, scan-check-PASSed netlist, producing a
        new composed netlist artifact and recording it in a
        ``manifest["compression"]`` section.

        ``manifest["generic_json"]`` is left UNCHANGED -- it must keep
        pointing at the plain, pre-compression scan-stitched netlist,
        permanently, since ATPG's scan protocol needs independently
        addressable ``scan_in_N`` ports that only exist there (the composed
        netlist's scan inputs become internal wires driven by the phase
        shifter). See the compression CLI-wiring plan for the full rationale.

        After scan-compact, the compacted chip is composed again, around this
        decompressor too (``_compose_compaction``).
        """
        manifest_path = self._scan_manifest_path()
        if not manifest_path.exists():
            raise RunnerError(f"scan manifest not found: {manifest_path}")
        manifest = load_manifest(manifest_path)
        if not self.cfg.compression.enabled:
            raise RunnerError(
                "[compression] enabled = true is required for scan-compress"
            )
        generic_json = Path(str(manifest["generic_json"]))
        if _hash_file(generic_json) != str(manifest.get("generic_json_hash", "")):
            raise RunnerError("generic scan JSON hash does not match manifest")
        latest = manifest.get("latest_check")
        if not isinstance(latest, dict) or latest.get("status") != "PASS":
            raise RunnerError("run scan-check successfully before scan-compress")
        raw_shared = manifest.get("shared")
        shared: dict[str, Any] = raw_shared if isinstance(raw_shared, dict) else {}
        if shared.get("scan_inputs"):
            raise RunnerError(
                "ff.py scan loaded the chains through the shared pins themselves "
                "([scan] share_scan_in, with no [compression] then): run ff.py scan "
                "again"
            )

        raw_scan_in_ports = manifest.get("scan_inputs", [])
        scan_in_ports = (
            [str(p) for p in raw_scan_in_ports]
            if isinstance(raw_scan_in_ports, list)
            else []
        )
        channel_pins = [str(pin) for pin in shared.get("channel_inputs", [])]
        clock_port = self.cfg.compression.clock or self._default_clock_port(
            manifest, generic_json
        )
        scan_enable_port = self.cfg.compression.scan_enable or str(
            manifest["scan_enable"]
        )
        if self.cfg.liberty is None or not self.cfg.liberty.exists():
            raise RunnerError(f"liberty file not found: {self.cfg.liberty}")

        core_top = str(manifest["top"])
        output_json = self.cfg.output_dir / f"{self.cfg.top}_compressed.json"
        workdir = self.cfg.intermediate_dir / "compression"
        t0 = time.perf_counter()
        log.info(
            "compress running (top=%s, channels=%d) ...",
            core_top,
            self.cfg.compression.channels,
        )
        # A pin-wrapped block's wrapper chains also load from plain ports, while
        # the wrapper's EXTEST pin is 1 (EXTEST can't use the decompressor).
        extest_select, extest_heads, _ = plain_extest_ports(manifest)
        # With [compression] bypass, every chain loads from a plain port while the
        # bypass pin is 1: the wrapper chains' (already EXTEST's), or its own.
        bypass_select = (
            self.cfg.compression.bypass_port if (self.cfg.compression.bypass) else ""
        )
        bypass_heads = (
            {name: extest_heads.get(name, f"{name}_byp") for name in scan_in_ports}
            if bypass_select
            else {}
        )
        shared_select = False
        _, core_module = _json_top_module(generic_json, core_top)
        try:
            # A control behind the TAP, an output of the core, can be the bypass.
            behind_tap = (
                core_select(
                    core_module,
                    _load_json_object(resolve_scan_cell_map(self.cfg)),
                    bypass_select,
                    set(nonscan_instances(manifest)),
                )
                if bypass_select
                else None
            )
        except ScanError as exc:
            raise RunnerError(str(exc)) from exc
        if channel_pins:
            wanted = self.cfg.compression.channels
            if bypass_select:
                wanted = max(wanted, len(scan_in_ports))
            if len(channel_pins) < wanted:
                raise RunnerError(
                    f"ff.py scan shared {len(channel_pins)} input pin(s), the "
                    f"compression needs {wanted}: run ff.py scan again"
                )
            if bypass_select:
                # Chain i's plain head is pin i, and the bypass pin may be a pin too.
                bypass_heads = dict(zip(scan_in_ports, channel_pins))
                shared_select = behind_tap is None and self._shared_bypass_pin(
                    manifest, generic_json, bypass_select, channel_pins
                )
        if "[" in bypass_select and not shared_select:
            raise RunnerError(
                f"[compression] bypass_port: {bypass_select} names a bit of a bus, "
                "which only a pin of the chip can be, with [scan] share_scan_in"
            )
        try:
            _, decompressor = insert_continuous_compression(
                self._compose_source(manifest),
                core_top,
                scan_in_ports,
                self.cfg.compression.channels,
                SynthLibrary.from_config(self.cfg),
                output_json,
                workdir=workdir,
                ring_width=self.cfg.compression.ring_width,
                warmup=self.cfg.compression.warmup,
                clock_port=clock_port,
                scan_enable_port=scan_enable_port,
                channel_port=self.cfg.compression.channel_port,
                extest_select=extest_select,
                extest_heads=extest_heads,
                bypass_select=bypass_select,
                bypass_heads=bypass_heads,
                channel_pins=channel_pins,
                shared_select=shared_select,
                core_select=behind_tap,
            )
        except (ScanError, ValueError) as exc:
            raise RunnerError(str(exc)) from exc
        log.info(
            "compress complete  channels=%d ring=%d warmup=%d composed=%s  %.1fs",
            decompressor.num_channels,
            decompressor.polynomial.width,
            decompressor.warmup,
            output_json,
            time.perf_counter() - t0,
        )

        compression_entry: dict[str, object] = {
            "enabled": True,
            **decompressor.manifest_entry(),
            "composed_json": str(output_json),
            "composed_top": f"{core_top}_compressed",
            "composed_json_hash": _hash_file(output_json),
        }
        manifest["compression"] = compression_entry
        structural = check_composed_decompressor(
            manifest, resolve_scan_cell_map(self.cfg)
        )
        compression_entry["structural_check"] = {
            "status": "PASS" if structural.passed else "FAIL",
            "errors": structural.errors,
        }
        verilog = None
        if structural.passed:
            verilog = self._composed_verilog(
                manifest, output_json, f"{core_top}_compressed", "compressed"
            )
            compression_entry["sky130_verilog"] = (
                str(verilog) if verilog is not None else None
            )
        write_scan_artifacts(
            self.cfg.manifests_dir,
            self.cfg.scan_report_path,
            manifest,
        )
        if not structural.passed:
            raise RunnerError(
                "compression structural check failed: " + "; ".join(structural.errors)
            )
        sdc = self._write_inserted_sdc(
            output_json,
            f"{core_top}_compressed",
            self.cfg.output_dir / f"{self.cfg.top}_compressed.sdc",
            (verilog or output_json).name,
            prefix="core_inst__",
        )
        compacted = ""
        compaction = manifest.get("compaction")
        if isinstance(compaction, dict) and compaction.get("enabled"):
            # scan-compact composed the chip without this decompressor: compose it
            # again around it, so <top>_compacted.json stays the whole chip.
            composed, _ = self._compose_compaction(
                manifest,
                int(compaction["num_outputs"]),
                str(compaction.get("channel_port", "tdo")),
            )
            compacted = f" compacted={composed}"
        return (
            f"scan compress complete top={core_top} "
            f"channels={decompressor.num_channels} composed={output_json}"
            + (f" sdc={sdc}" if sdc is not None else "")
            + compacted
        )

    def _compose_source(self, manifest: Mapping[str, Any]) -> Path:
        """The netlist scan-compress and scan-compact compose their chip around:
        ``generic_json``, or ``compose_json`` when the manifest names one -- a SoC's
        own netlist with its blocks' channel ports punched to ports, for the channel
        network that wraps the composed chip (faultflow.project.soc_flow). Its cells
        and ``generic_json``'s ports must be ``generic_json``'s; ATPG keeps grading
        ``generic_json``."""
        generic = Path(str(manifest["generic_json"]))
        raw = manifest.get("compose_json")
        if not raw:
            return generic
        path = Path(str(raw))
        if _hash_file(path) != str(manifest.get("compose_json_hash", "")):
            raise RunnerError("compose JSON hash does not match manifest")
        top = str(manifest["top"])
        _, graded = _json_top_module(generic, top)
        _, wide = _json_top_module(path, top)
        ports = wide.get("ports", {})
        if graded.get("cells") != wide.get("cells") or any(
            ports.get(name) != port for name, port in graded.get("ports", {}).items()
        ):
            raise RunnerError(
                f"{path} isn't {generic} with ports added: its cells or ports differ"
            )
        return path

    def _shared_bypass_pin(
        self,
        manifest: dict[str, Any],
        generic_json: Path,
        bypass_port: str,
        channel_pins: list[str],
    ) -> bool:
        """Whether [compression] bypass_port names an input pin of the chip, which
        then chooses the bypass; False for a pin of its own."""
        data = json.loads(generic_json.read_text(encoding="utf-8"))
        module = data["modules"][str(manifest["top"])]
        if pin_location(module, bypass_port) is None:
            return False
        try:
            net = pin_bit(module, bypass_port, "input")
        except ScanError as exc:
            raise RunnerError(f"[compression] bypass_port: {exc}") from exc
        taken = [*channel_pins, str(manifest["scan_enable"])]
        if manifest.get("test_mode_port"):
            taken.append(str(manifest["test_mode_port"]))
        clocks = set(manifest_clock_net_ids(manifest))
        if bypass_port in taken or net in clocks:
            raise RunnerError(
                f"[compression] bypass_port: {bypass_port} is a clock or already "
                "carries the scan path"
            )
        return True

    def scan_compact(self) -> str:
        """Insert the static XOR-tree space compactor
        (``faultflow.scan.compaction.insert_compaction``) around the already
        scan-stitched, scan-check-PASSed netlist, producing a new composed
        netlist artifact and recording it in a ``manifest["compaction"]``
        section.

        ``manifest["generic_json"]`` is left UNCHANGED -- exactly the same
        rule as ``scan_compress``: ATPG's fault grading stays pinned to the
        raw, uncompacted scan-out ports; the composed netlist here is only a
        manufacturing artifact plus a structural self-check
        (``check_compaction_structure``), never simulated for per-fault
        pass/fail. See the compactor plan for the full rationale.

        After scan-compress, the compactor's wrapper holds the decompressor too,
        so the composed netlist is the whole chip (``_compose_compaction``).
        """
        manifest_path = self._scan_manifest_path()
        if not manifest_path.exists():
            raise RunnerError(f"scan manifest not found: {manifest_path}")
        manifest = load_manifest(manifest_path)
        if not self.cfg.compaction.enabled:
            raise RunnerError(
                "[compaction] enabled = true is required for scan-compact"
            )
        generic_json = Path(str(manifest["generic_json"]))
        if _hash_file(generic_json) != str(manifest.get("generic_json_hash", "")):
            raise RunnerError("generic scan JSON hash does not match manifest")
        latest = manifest.get("latest_check")
        if not isinstance(latest, dict) or latest.get("status") != "PASS":
            raise RunnerError("run scan-check successfully before scan-compact")
        output_json, sdc = self._compose_compaction(
            manifest, self.cfg.compaction.channels, self.cfg.compaction.channel_port
        )
        return (
            f"scan compact complete top={manifest['top']} "
            f"channels={self.cfg.compaction.channels} composed={output_json}"
            + (f" sdc={sdc}" if sdc is not None else "")
        )

    def _compose_compaction(
        self, manifest: dict[str, Any], channels: int, channel_port: str
    ) -> tuple[Path, Path | None]:
        """Compose the compactor around the scanned core into
        <top>_compacted.json -- and the decompressor too once scan-compress has
        run, so with both it is the whole chip, the core still core_inst -- then
        record it in manifest["compaction"], check it and write the manifest.
        The composed netlist and its SDC (None without one)."""
        liberty = self.cfg.liberty
        if liberty is None or not liberty.exists():
            raise RunnerError(f"liberty file not found: {liberty}")
        raw_shared = manifest.get("shared")
        shared: dict[str, Any] = raw_shared if isinstance(raw_shared, dict) else {}
        if shared.get("scan_outputs"):
            raise RunnerError(
                "ff.py scan unloaded the chains through the shared pins themselves "
                "([scan] share_scan_out, with no [compaction] then): run ff.py scan "
                "again"
            )
        muxed = list(shared.get("channel_outputs", []))
        raw_scan_out_ports = manifest.get("scan_outputs", [])
        scan_out_ports = (
            [str(p) for p in raw_scan_out_ports]
            if isinstance(raw_scan_out_ports, list)
            else []
        )
        core_top = str(manifest["top"])
        compression = manifest.get("compression")
        decompressor = (
            ContinuousDecompressor.from_manifest(compression)
            if isinstance(compression, dict) and compression.get("enabled")
            else None
        )
        output_json = self.cfg.output_dir / f"{self.cfg.top}_compacted.json"
        workdir = self.cfg.intermediate_dir / "compaction"
        t0 = time.perf_counter()
        log.info(
            "compact  running (top=%s, channels=%d%s) ...",
            core_top,
            channels,
            ", with the decompressor" if decompressor is not None else "",
        )
        # A pin-wrapped block's wrapper chains' ends are also plain output ports
        # (EXTEST reads them one by one, not XORed with the core's chains).
        _, _, extest_tails = plain_extest_ports(manifest)
        # With the bypass (the decompressor's pin, or [compaction] bypass alone),
        # every chain's end is a plain output too.
        bypassed = decompressor is not None and bool(decompressor.bypass_heads)
        bypass_tails = (
            {name: extest_tails.get(name, f"{name}_byp") for name in scan_out_ports}
            if self.cfg.compaction.bypass or bypassed
            else {}
        )
        mux_inputs = [str(record["input"]) for record in muxed]
        if muxed:
            # The shared pins show the compactor's channels, and with the
            # decompressor's bypass chain i's end on pin i, by its pin.
            wanted = max(channels, len(scan_out_ports)) if bypassed else channels
            if len(muxed) < wanted:
                raise RunnerError(
                    f"ff.py scan shared {len(muxed)} output pin(s), the compaction "
                    f"needs {wanted}: run ff.py scan again"
                )
            bypass_tails = {}
        try:
            _, compaction_map = insert_compaction(
                self._compose_source(manifest),
                core_top,
                scan_out_ports,
                channels,
                SynthLibrary.from_config(self.cfg),
                output_json,
                workdir=workdir,
                channel_port=channel_port,
                decompressor=decompressor,
                extest_tails=extest_tails,
                bypass_tails=bypass_tails,
                mux_inputs=mux_inputs,
            )
        except (ScanError, ValueError) as exc:
            raise RunnerError(str(exc)) from exc
        log.info(
            "compact  complete  channels=%d composed=%s  %.1fs",
            compaction_map.num_outputs,
            output_json,
            time.perf_counter() - t0,
        )

        composed_top = f"{core_top}_compacted"
        compaction_entry: dict[str, object] = {
            "enabled": True,
            "num_outputs": compaction_map.num_outputs,
            "scan_out_ports": scan_out_ports,
            "channel_port": channel_port,
            "fanout": compaction_map.fanout,
            "composed_json": str(output_json),
            "composed_top": composed_top,
            "composed_json_hash": _hash_file(output_json),
            "with_decompressor": decompressor is not None,
        }
        if compaction_map.extest_tails:
            compaction_entry["extest_tails"] = dict(compaction_map.extest_tails)
        if compaction_map.bypass_tails:
            compaction_entry["bypass_tails"] = dict(compaction_map.bypass_tails)
        if muxed:
            compaction_entry["pins"] = [str(record["pin"]) for record in muxed]
            compaction_entry["mux_inputs"] = mux_inputs
        manifest["compaction"] = compaction_entry
        structural = check_compaction_structure(manifest, Path(self.cfg.cell_lib))
        errors = list(structural.errors)
        if isinstance(compression, dict) and decompressor is not None:
            # The decompressor in the whole chip, checked as scan-compress checks
            # its own netlist's.
            within = check_composed_decompressor(
                {
                    **manifest,
                    "compression": {
                        **compression,
                        "composed_json": str(output_json),
                        "composed_top": composed_top,
                    },
                },
                resolve_scan_cell_map(self.cfg),
            )
            errors += [f"decompressor: {error}" for error in within.errors]
        compaction_entry["structural_check"] = {
            "status": "FAIL" if errors else "PASS",
            "errors": errors,
        }
        verilog = None
        if not errors:
            verilog = self._composed_verilog(
                manifest, output_json, composed_top, "compacted"
            )
            compaction_entry["sky130_verilog"] = (
                str(verilog) if verilog is not None else None
            )
        write_scan_artifacts(
            self.cfg.manifests_dir,
            self.cfg.scan_report_path,
            manifest,
        )
        if errors:
            raise RunnerError(
                "compaction structural check failed: " + "; ".join(errors)
            )
        sdc = self._write_inserted_sdc(
            output_json,
            composed_top,
            self.cfg.output_dir / f"{self.cfg.top}_compacted.sdc",
            (verilog or output_json).name,
            prefix="core_inst__",
        )
        return output_json, sdc

    def shell_coverage(self, patterns: Path, output: Path | None = None) -> str:
        """The stuck-at coverage of the composed chip's shell -- the decompressor and
        compactor scan-compress and scan-compact added -- by the exported `patterns`
        (faultflow.scan.shell_grade), written as JSON to `output` (default
        ``shell_coverage.json`` in the output directory). Beside the campaigns: it
        adds nothing to their denominators."""
        from faultflow.scan.shell_grade import grade_shell

        manifest_path = self._scan_manifest_path()
        if not manifest_path.exists():
            raise RunnerError(f"scan manifest not found: {manifest_path}")
        if not patterns.exists():
            raise RunnerError(f"exported patterns not found: {patterns}")
        manifest = load_manifest(manifest_path)
        exported = json.loads(patterns.read_text(encoding="utf-8"))
        core = _load_core()
        if core is None:
            raise RunnerError("C++ extension _faultflow_core is required")
        cell_map = resolve_scan_cell_map(self.cfg)
        try:
            manifest = for_patterns(manifest, exported, _load_json_object(cell_map))
            chip = chip_of(manifest)
            result = grade_shell(
                core,
                chip,
                exported,
                cell_map,
                unsupported=self.cfg.simulation.unsupported_cells,
            )
        except (ScanError, WrapError) as exc:
            raise RunnerError(str(exc)) from exc
        target = output or self.cfg.output_dir / "shell_coverage.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(result.to_json(), indent=2) + "\n", "utf-8")
        percent = result.percent
        return (
            f"shell coverage {result.detected}/{result.faults} stuck-at faults "
            f"({'n/a' if percent is None else f'{percent:.2f}%'}) on {result.sites} "
            f"sites, by {len(exported)} pattern(s); report {target}"
        )

    def write_patterns(
        self,
        patterns: Path,
        output: Path,
        *,
        overlap: bool = True,
        split: bool = False,
        chain_test: bool = True,
        overwrite: bool = False,
        append: bool = False,
    ) -> str:
        """Scan patterns `sim --scan --export-patterns` exported, as STIL: the
        cycles a tester applies to the chip (faultflow.scan.tester_program), the
        scanned netlist or the one compression or compaction composed -- each
        load overlapping the unload before, or each pattern alone. A run for both
        fault models has a pattern block per kind of pattern, in one file, or with
        ``split`` a file each, beside ``output`` and named after it and the kind. A
        block of its own, first in each file, tests the scan chains
        (faultflow.scan.chain_test), unless ``chain_test`` is off or the chip is taken
        through a decompressor or compactor. A file that is there stops it, unless
        ``overwrite`` or ``append`` is given (faultflow.scan.appending)."""
        self._names_a_file(output)
        split_files = [
            output.with_name(f"{output.stem}_{name}{output.suffix}")
            for name in (TWO_CLOCK, ONE_CLOCK)
        ]
        self._may_write(split_files if split else [output], patterns, overwrite, append)
        if split and append:
            raise RunnerError("-append doesn't take -split")
        exported = self._exported(patterns)
        if split and not for_both_models(exported):
            raise RunnerError(
                "--split writes a file per kind of pattern, which only a run for both "
                f"fault models ([fault_model] model = {BOTH_MODELS}) has: {patterns} "
                "holds one model's"
            )
        try:
            manifest = self._pattern_manifest(exported)
            chains = manifest.get("chains", [])
            if not isinstance(chains, list):
                chains = []
            chip = chip_of(manifest)
            tested, why = (
                self._chain_test(chip, exported) if chain_test else ({}, "off")
            )
            timing = Timing(self.cfg.clock_speeds, chip.clocks, self.cfg.clock_groups)

            def written(
                held: Sequence[Mapping[str, Any]], record: Record
            ) -> dict[Path, str]:
                blocks = blocks_of(chip, held, record.counts, overlap=overlap)
                files = {output: {**tested, **blocks}}
                if split:
                    files = {
                        path: {**tested, name: blocks[name]}
                        for path, name in zip(split_files, (TWO_CLOCK, ONE_CLOCK))
                        if name in blocks
                    }
                return {
                    path: write_stil(
                        chip, own, chains=chains, timing=timing, note=str(record)
                    )
                    for path, own in files.items()
                }

            counts: tuple[int, ...] = (len(exported),)
            if append and output.exists():
                counts = counts_to_append(output, exported, written)
            texts = written(exported, Record.of(exported, counts))
            cycles = blocks_of(chip, exported, counts, overlap=overlap)
        except (ScanError, WrapError) as exc:
            raise RunnerError(str(exc)) from exc
        output.parent.mkdir(parents=True, exist_ok=True)
        if split:
            for stale in split_files:
                # An earlier split's, when these patterns have none of the kind.
                if stale not in texts:
                    stale.unlink(missing_ok=True)
        for path, text in texts.items():
            path.write_text(text, encoding="utf-8")
        return (
            f"patterns written top={self.cfg.top} chip={chip.top} "
            f"patterns={len(exported)} cycles={sum(map(len, cycles.values()))} "
            f"overlapped={'yes' if overlap else 'no'} "
            f"chain_test={'yes' if tested else f'no ({why})'} "
            + (f"appended={counts[-1]} " if len(counts) > 1 else "")
            + " ".join(f"stil={path}" for path in texts)
        )

    def _names_a_file(self, output: Path) -> None:
        if not output.name or output.is_dir():
            raise RunnerError(f"{output} is a folder: name a file")

    def _may_write(
        self, paths: Sequence[Path], source: Path, overwrite: bool, append: bool
    ) -> None:
        try:
            may_write(paths, source, overwrite=overwrite, append=append)
        except ScanError as exc:
            raise RunnerError(str(exc)) from exc

    def _exported(self, patterns: Path) -> list[dict[str, Any]]:
        """The patterns of an exported file, for the scanned design there is."""
        manifest_path = self._scan_manifest_path()
        if not manifest_path.exists():
            raise RunnerError(f"scan manifest not found: {manifest_path}")
        if not patterns.exists():
            raise RunnerError(f"exported patterns not found: {patterns}")
        return list(json.loads(patterns.read_text(encoding="utf-8")))

    def _pattern_manifest(
        self, exported: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        """The scan manifest those patterns are applied with: WS_EXTEST's shift the
        chip's serial chain."""
        return for_patterns(
            load_manifest(self._scan_manifest_path()),
            exported,
            _load_json_object(resolve_scan_cell_map(self.cfg)),
        )

    def write_testbench(
        self,
        patterns: Path,
        output: Path,
        *,
        numbers: str | None = None,
        overlap: bool = True,
        chain_test: bool = True,
        overwrite: bool = False,
        append: bool = False,
    ) -> str:
        """The patterns `write_patterns` writes as STIL, as a Verilog testbench
        (faultflow.scan.testbench): ``output``, its cycles beside it (``.dat``) and a
        script that runs it in Icarus Verilog (``.sh``). ``numbers``: only these, by
        their place in the file. ``overwrite``, ``append``: as `write_patterns`."""
        self._names_a_file(output)
        if output.suffix in (".dat", ".sh", ".vcd"):
            raise RunnerError(f"{output}: name the Verilog file, such as tb.v")
        data, script = output.with_suffix(".dat"), output.with_suffix(".sh")
        self._may_write([output, data, script], patterns, overwrite, append)
        exported = self._exported(patterns)
        if numbers is not None and append:
            raise RunnerError("-append takes every pattern: leave out -pattern")
        try:
            chosen = list(range(len(exported)))
            if numbers is not None:
                chosen = pattern_numbers(numbers, len(exported))
            picked = [exported[number] for number in chosen]
            chip = chip_of(self._pattern_manifest(picked))
            tested, why = self._chain_test(chip, picked) if chain_test else ({}, "off")
            if chip.netlist is None or not chip.netlist.exists():
                raise ScanError(
                    "the chip's Verilog netlist wasn't written ([scan] run_techmap)"
                )
            boxes = {f"{chip.instance_prefix}{b}" for b in self.cfg.blackbox_instances}

            def bench_of(
                held: Sequence[Mapping[str, Any]], record: Record
            ) -> Testbench:
                blocks = {
                    name: [
                        dataclasses.replace(
                            cycle,
                            pattern=chosen[cycle.pattern],
                            unloading=(
                                None
                                if cycle.unloading is None
                                else chosen[cycle.unloading]
                            ),
                        )
                        for cycle in block
                    ]
                    for name, block in blocks_of(
                        chip, held, record.counts, overlap=overlap
                    ).items()
                }
                return write_testbench(
                    chip,
                    {**tested, **blocks},
                    Timing(self.cfg.clock_speeds, chip.clocks, self.cfg.clock_groups),
                    data_name=data.name,
                    dump_name=f"{output.stem}.vcd",
                    stubs=port_stubs(chip.module, boxes) if boxes else "",
                    note=str(record),
                )

            def written(
                held: Sequence[Mapping[str, Any]], record: Record
            ) -> dict[Path, str]:
                bench = bench_of(held, record)
                return {output: bench.verilog, data: bench.data}

            counts: tuple[int, ...] = (len(picked),)
            if append and output.exists():
                counts = counts_to_append(output, picked, written)
            bench = bench_of(picked, Record.of(picked, counts))
        except (ScanError, WrapError) as exc:
            raise RunnerError(str(exc)) from exc
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(bench.verilog, encoding="utf-8")
        data.write_text(bench.data, encoding="utf-8")
        script.write_text(
            iverilog_script(
                output,
                chip.netlist,
                self.cfg.verilog_models,
                top=bench_module(chip),
            ),
            encoding="utf-8",
            newline="\n",
        )
        script.chmod(0o755)
        return (
            f"testbench written top={self.cfg.top} chip={chip.top} "
            f"patterns={len(picked)} cycles={bench.cycles} compares={bench.compares} "
            f"chain_test={'yes' if tested else f'no ({why})'} "
            + (f"appended={counts[-1]} " if len(counts) > 1 else "")
            + f"testbench={output}\n"
            f"  run it in Icarus Verilog: sh {script} (+dump writes a waveform)"
        )

    def _chain_test(
        self, chip: Chip, patterns: Sequence[Mapping[str, Any]]
    ) -> tuple[dict[str, list[Cycle]], str]:
        """The chain test as a pattern block, or none and why."""
        core = _load_core()
        if core is None:
            raise RunnerError("C++ extension _faultflow_core is required")
        if not patterns:
            return {}, "no patterns"
        if self.cfg.simulation.engine == "x":
            return {}, "the X engine"
        try:
            program = chain_test_of(
                core,
                chip,
                patterns[0],
                resolve_scan_cell_map(self.cfg),
                unsupported=self.cfg.simulation.unsupported_cells,
                blackbox_instances=self.cfg.blackbox_instances,
            )
        except NoChainTest as exc:
            return {}, str(exc)
        return {CHAIN_TEST: program}, ""

    def write_cnf(self, site: str, fault_type: str, output: Path) -> str:
        """The per-fault CNF native ATPG solves for one fault of the
        combinational campaign (stuck-at, or broadside transition under
        [fault_model] model = transition), as DIMACS at ``output``, and beside
        it ``<output>.json``: the variables of the inputs (and of the launch
        frame's), of the fault net's faulty copy and of the observable
        differences, and the verdict on the file. ``site`` is the fault's site
        key or, when only one site has it, its net name."""
        if self.cfg.fault_model.model == BOTH_MODELS:
            raise RunnerError(
                "write-cnf writes one fault model's CNF: set [fault_model] model to "
                "stuck_at or transition"
            )
        netlist = self._existing_json_netlist()
        if netlist is None:
            raise RunnerError(
                "write-cnf needs the synthesized JSON netlist; run `sim` first"
            )
        core = _load_core()
        if core is None:
            raise RunnerError("C++ extension _faultflow_core is required")
        with self._db() as conn:
            campaign_id = self._check_fingerprint(conn, self._fingerprint(netlist))
            rows = conn.execute(
                "SELECT id, fault_site_key, net_name FROM faults "
                "WHERE campaign_id = ? AND fault_type = ? "
                "AND (fault_site_key = ? OR net_name = ?) ORDER BY id",
                (campaign_id, fault_type, site, site),
            ).fetchall()
        exact = [row for row in rows if row["fault_site_key"] == site]
        rows = exact or rows
        if not rows:
            raise RunnerError(
                f"no {fault_type} fault at {site!r} in the combinational campaign "
                "(run `sim` first; `site` is a fault site key or a net name)"
            )
        if len(rows) > 1:
            keys = ", ".join(str(row["fault_site_key"]) for row in rows)
            raise RunnerError(f"net {site!r} has several fault sites: {keys}")
        row = rows[0]
        transition = self.cfg.fault_model.model == "transition"
        output.parent.mkdir(parents=True, exist_ok=True)
        cnf = core.export_fault_cnf(
            str(netlist),
            str(self.cfg.cell_lib),
            str(self.cfg.db_path),
            int(row["id"]),
            str(output),
            transition=transition,
            sat_timeout_seconds=self.cfg.atpg.sat_timeout_seconds,
            unsupported_policy=self.cfg.simulation.graph_policy,
            blackbox_instances=list(self.cfg.blackbox_instances),
            cone_restrict=self.cfg.atpg.cone_restrict,
        )
        sidecar = output.with_name(output.name + ".json")
        sidecar.write_text(
            json.dumps(
                {
                    "format": "faultflow-fault-cnf",
                    "version": 1,
                    "top": self.cfg.top,
                    "cnf": output.name,
                    "fault": {
                        "id": int(row["id"]),
                        "site_key": str(row["fault_site_key"]),
                        "net_name": str(row["net_name"]),
                        "type": fault_type,
                        "model": "transition" if transition else "stuck_at",
                    },
                    "result": str(cnf["result"]),
                    "structurally_unsat": bool(cnf["structurally_unsat"]),
                    "inputs": dict(cnf["inputs"]),
                    "launch_inputs": dict(cnf["launch_inputs"]),
                    "fault_var": int(cnf["fault_var"]),
                    "diff_vars": [int(d) for d in cnf["diff_vars"]],
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        return (
            f"cnf written top={self.cfg.top} fault={row['fault_site_key']}/"
            f"{fault_type} result={cnf['result']} cnf={output} map={sidecar}"
        )

    def wrap(self, *, dry_run: bool = False) -> str:
        """[wrap] on the design: an IEEE 1500 boundary cell on each port bit it wraps
        (faultflow.wrap.block). ``dry_run``: just the table of port bits; otherwise
        also the wrapped netlist, as JSON and as Verilog, and the table as a
        report."""
        self.cfg.ensure_workspace()
        result = self._wrap_netlist(self._find_netlist())
        if dry_run:
            return format_decisions(result)
        wrapped_json, verilog, report = self._write_wrapped(result)
        inputs = sum(cell.side == "input" for cell in result.cells)
        control = (
            "control=wsp"
            if self.cfg.wrap.control == "wsp"
            else f"intest={self.cfg.wrap.intest_pin} extest={self.cfg.wrap.extest_pin}"
        )
        return (
            f"wrap complete top={self.cfg.top} cells={len(result.cells)} "
            f"inputs={inputs} outputs={len(result.cells) - inputs} "
            f"clock={result.clock} {control} "
            f"json={wrapped_json} verilog={verilog} report={report}"
        )

    def _wrap_netlist(self, netlist: Path) -> WrapResult:
        """``netlist`` with [wrap]'s IEEE 1500 wrapper on its ports."""
        options = WrapOptions(
            clock=self.cfg.wrap.clock,
            intest_pin=self.cfg.wrap.intest_pin,
            extest_pin=self.cfg.wrap.extest_pin,
            exclude=self.cfg.wrap.exclude,
            control=self.cfg.wrap.control,
            wir_reset=self.cfg.wrap.wir_reset,
        )
        try:
            return wrap_block(
                json.loads(netlist.read_text(encoding="utf-8")),
                self.cfg.top,
                _load_json_object(self.cfg.cell_lib),
                options,
            )
        except WrapError as exc:
            raise RunnerError(str(exc)) from exc

    def _write_wrapped(self, result: WrapResult) -> tuple[Path, Path, Path]:
        """The wrapped netlist as <top>_wrapped.json and <top>_wrapped.v, and its
        table of port bits as wrap.rpt."""
        top = self.cfg.top
        wrapped_json = self.cfg.output_dir / f"{top}_wrapped.json"
        wrapped_json.write_text(json.dumps(result.netlist, indent=2), encoding="utf-8")
        try:
            verilog = json_to_verilog(
                wrapped_json,
                self.cfg.output_dir / f"{top}_wrapped.v",
                self.cfg.logs_dir / "yosys_wrap.log",
                self.cfg.generated_scripts_dir / "yosys_wrap.ys",
            )
        except ScanError as exc:
            raise RunnerError(str(exc)) from exc
        report = self.cfg.output_dir / "wrap.rpt"
        report.write_text(format_decisions(result) + "\n", encoding="utf-8")
        return wrapped_json, verilog, report

    def _intest_harness(self, manifest: Mapping[str, Any], generic_json: Path) -> Path:
        """The scanned netlist with its environment around it
        (wrap.environment.intest_harness), as <top>_intest.json in the workspace.
        It must have exactly the scanned netlist's fault sites: every fault is
        graded or excluded, none dropped."""
        top = str(manifest["top"])
        try:
            harness = intest_harness(
                _load_json_object(generic_json), top, manifest["wrapper"]
            )
        except WrapError as exc:
            raise RunnerError(str(exc)) from exc
        path = self.cfg.intermediate_dir / f"{top}_intest.json"
        path.write_text(
            json.dumps(harness, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        core = _load_core()
        if core is None:
            raise RunnerError("C++ extension _faultflow_core is required")
        cell_map = str(resolve_scan_cell_map(self.cfg))
        # The graph the campaign grades (the X engine's: a latch, a tristate bus).
        unsupported = self.cfg.simulation.graph_policy

        def site_keys(netlist: Path, blackboxes: list[str]) -> list[str]:
            rows = core.list_site_keys(str(netlist), cell_map, unsupported, blackboxes)
            return sorted(str(row["site_key"]) for row in rows)

        blackboxes = list(self.cfg.blackbox_instances)
        if site_keys(path, [*blackboxes, ENVIRONMENT]) != site_keys(
            generic_json, blackboxes
        ):
            raise RunnerError(
                f"the INTEST harness {path} doesn't have the scanned netlist's "
                "fault sites"
            )
        return path

    def _extest_graybox(
        self, manifest: Mapping[str, Any], generic_json: Path
    ) -> tuple[Path, dict[str, Any], dict[int, int], tuple[str, ...]]:
        """The block's -- or SoC's -- EXTEST graybox (wrap.graybox) as
        <top>_extest.json in the workspace, its scan manifest (the wrapper chains
        alone), each of its chains' number on the chip, and the blackboxes standing
        for cores. Every fault EXTEST owns must sit on one of the scanned netlist's
        fault sites, as the whole chip grades it."""
        top = str(manifest["top"])
        cell_map_path = resolve_scan_cell_map(self.cfg)
        try:
            box = extest_graybox(
                _load_json_object(generic_json),
                manifest,
                _load_json_object(cell_map_path),
            )
        except WrapError as exc:
            raise RunnerError(str(exc)) from exc
        path = self.cfg.intermediate_dir / f"{top}_extest.json"
        path.write_text(
            json.dumps(box.netlist, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        core = _load_core()
        if core is None:
            raise RunnerError("C++ extension _faultflow_core is required")
        unsupported = self.cfg.simulation.graph_policy
        wrapper = manifest["wrapper"]
        rows = [
            dict(row)
            for row in core.list_site_keys(
                str(path), str(cell_map_path), unsupported, list(box.cores)
            )
        ]
        sides = sides_of(wrapper, rows, box.netlist["modules"][top])
        owned = {
            str(row["site_key"])
            for row in rows
            if any(owner(row, t, wrapper, _sides=sides) == EXTEST for t in FAULT_TYPES)
        }
        scanned = {
            str(row["site_key"])
            for row in core.list_site_keys(
                str(generic_json),
                str(cell_map_path),
                unsupported,
                list(self.cfg.blackbox_instances),
            )
        }
        if owned - scanned:
            raise RunnerError(
                "EXTEST's fault sites in the graybox aren't the block's: "
                f"{sorted(owned - scanned)[:5]}"
            )
        chains = box.chains
        shifted = box.manifest
        if (
            wrapper.get("control") == "wsp"
            and _is_composed(manifest)
            and not serial_extest(self.cfg)
        ):
            raise RunnerError(
                "EXTEST of a compressed or compacted block a WSP controls runs in "
                "WS_EXTEST ([wrap] extest_instruction = WS_EXTEST): the other "
                "instructions load the wrapper chains through their own scan ports, "
                "which the decompressor drives"
            )
        if serial_extest(self.cfg):
            # WS_EXTEST: the boundary register from WSI to WSO, traced on the
            # chip's own cells; the chip takes the patterns as they are.
            try:
                shifted = serial_manifest(
                    manifest,
                    _load_json_object(cell_map_path),
                    _json_top_module(generic_json, top)[1],
                )
            except WrapError as exc:
                raise RunnerError(str(exc)) from exc
            chains = {}
        run_manifest = {
            **shifted,
            "generic_json": str(path),
            "generic_json_hash": hash_file(path),
        }
        return path, run_manifest, chains, box.cores

    def _test_mode_hold(self, manifest: Mapping[str, Any]) -> dict[str, int]:
        """The test-mode input falling-edge flops' clocks are turned by
        (stitch._TestModeClocks) at 1, as every scan test holds it; none without
        one. [scan] hold holding it at 0 is an error."""
        port = manifest.get("test_mode_port")
        if not port:
            return {}
        user = dict(self.cfg.scan.hold)
        if user.get(str(port), 1) != 1:
            raise RunnerError(
                f"[scan] hold {port}:0 contradicts the scan test, which holds the "
                f"test-mode input {port} at 1 (falling-edge flops capture on the "
                "rising edge there)"
            )
        return {str(port): 1}

    def _holds(self, manifest: Mapping[str, Any]) -> tuple[tuple[str, int], ...]:
        """[scan] hold, the test-mode input at 1 (_test_mode_hold), and an IEEE
        1500 wrapper's mode pins at the campaign's test mode
        (faultflow.wrap.record.mode_holds)."""
        try:
            modes = {
                **mode_holds(manifest, str(self.cfg.test_mode)),
                **self._test_mode_hold(manifest),
            }
        except WrapError as exc:
            raise RunnerError(str(exc)) from exc
        user = dict(self.cfg.scan.hold)
        for port, value in modes.items():
            if port in user and user[port] != value:
                raise RunnerError(
                    f"[scan] hold {port}:{user[port]} contradicts the "
                    f"{self.cfg.test_mode} mode, which holds the wrapper's mode pin "
                    f"{port} at {value}"
                )
        extra = tuple((p, v) for p, v in modes.items() if p not in user)
        return tuple(self.cfg.scan.hold) + extra

    def _composed_verilog(
        self, manifest: dict[str, Any], composed_json: Path, top: str, name: str
    ) -> Path | None:
        """A composed chip as sky130 Verilog, <top>_<name>.v beside its JSON: the
        decompressor's and compactor's cells as synthesized, the design's generic
        scan cells mapped by the scan techmap as ``ff.py scan`` maps them. None with
        [scan] run_techmap off."""
        if not self.cfg.scan.run_techmap:
            return None
        techmap_v = Path(str(manifest["techmap_verilog"]))
        write_scan_techmap(
            techmap_v, scan_techmap_config(resolve_scan_cell_map(self.cfg))
        )
        t0 = time.perf_counter()
        try:
            verilog = run_scan_techmap(
                generic_json=composed_json,
                techmap_verilog=techmap_v,
                output_verilog=self.cfg.output_dir / f"{self.cfg.top}_{name}.v",
                top=top,
                log_path=self.cfg.logs_dir / f"yosys_{name}.log",
                script_path=self.cfg.generated_scripts_dir / f"yosys_{name}.ys",
            )
        except ScanError as exc:
            raise RunnerError(str(exc)) from exc
        log.info("%-8s techmapped  %s  %.1fs", name, verilog, time.perf_counter() - t0)
        return verilog

    def _scan_vector_source(
        self,
        source_json: Path,
        vectors_path: Path | None,
    ) -> tuple[VectorSet, str]:
        input_order = _port_names(source_json, self.cfg.top, "input")
        pattern_order = self._scan_pattern_input_order(source_json, input_order)
        if vectors_path is not None:
            vectors = parse_quaigh_test(
                vectors_path, pattern_order, source=str(vectors_path)
            )
            return vectors, str(vectors_path)

        candidates = [
            self.cfg.patterns_path,
            *benchmark_synth_test(self.cfg.top),
        ]
        for path in candidates:
            if path.exists():
                try:
                    vectors = parse_quaigh_test(path, pattern_order, source=str(path))
                except PatternError:
                    continue
                return vectors, str(path)

        try:
            generated = self._find_vectors()
            _, generated_order = self._find_order_sidecar()
            vectors = parse_quaigh_test(
                generated, generated_order, source=str(generated)
            )
            return vectors, str(generated)
        except (PatternError, RunnerError):
            # Need at least max_chain_length + 2 cycles to shift through every
            # cell in the longest chain. Using total cell count was 4-8x too many.
            cycle_count = max(10, self._max_scan_chain_length() + 2)
            smoke_vectors: list[dict[str, bool]] = []
            for cycle_index in range(cycle_count):
                smoke_vectors.append(
                    {
                        name: ((cycle_index + pi_index) % 2) == 1
                        for pi_index, name in enumerate(input_order)
                    }
                )
            return (
                VectorSet("deterministic_scan_smoke", input_order, smoke_vectors),
                "smoke",
            )

    def _scan_pattern_input_order(
        self,
        source_json: Path,
        fallback_order: list[str],
    ) -> list[str]:
        input_names = set(_port_names(source_json, self.cfg.top, "input"))
        candidates = [
            self.cfg.intermediate_dir / f"{self.cfg.top}.bench",
            *benchmark_synth_bench(self.cfg.top),
        ]
        for path in candidates:
            if not path.exists():
                continue
            try:
                order = parse_bench_inputs(path)
            except PatternError:
                continue
            if set(order) <= input_names:
                return order
        return fallback_order

    def _current_scan_cell_count(self) -> int:
        manifest_path = self._scan_manifest_path()
        if not manifest_path.exists():
            return 0
        manifest = load_manifest(manifest_path)
        value = manifest.get("cell_count", 0)
        return int(value) if isinstance(value, int) else 0

    def _max_scan_chain_length(self) -> int:
        """Return the length of the longest scan chain (not the total cell count).
        Used to compute the minimum number of smoke-test cycles needed to shift
        through every cell in the longest chain exactly once."""
        manifest_path = self._scan_manifest_path()
        if not manifest_path.exists():
            return self._current_scan_cell_count()
        manifest = load_manifest(manifest_path)
        chains = manifest.get("chains")
        if not isinstance(chains, list) or not chains:
            return self._current_scan_cell_count()
        return max(
            len(c.get("cell_records", [])) for c in chains if isinstance(c, dict)
        )

    def _sequence_outputs(
        self,
        netlist: Path,
        vectors: VectorSet,
        output_order: list[str],
        clock_names: list[str],
        extra_inputs: dict[str, bool] | None = None,
        cell_map_path: Path | None = None,
        lead_high: bool = False,
    ) -> list[dict[str, bool]]:
        """Each vector as one clock pulse, low then high -- or, `lead_high`, high,
        low, high: a design with flops on the clocks' falling edge, scanned on
        test mode (stitch._TestModeClocks), whose original and scanned netlists
        must see the falling edge in the same cycle (the core's first cycle reads
        every net's previous value as 0)."""
        core = _load_core()
        if core is None:
            raise RunnerError(
                "C++ extension _faultflow_core is required. "
                "Run: cmake --build build -- -j2"
            )
        extra = extra_inputs or {}
        input_order = sorted(set(vectors.input_order) | set(extra) | set(clock_names))
        sequences = []
        for vector in vectors.vectors:
            base = {name: bool(vector.get(name, False)) for name in input_order}
            base.update(extra)
            low = dict(base)
            high = dict(base)
            for clk in clock_names:
                low[clk] = False
                high[clk] = True
            sequences.append([dict(high), low, high] if lead_high else [low, high])
        cell_map = cell_map_path if cell_map_path is not None else self.cfg.cell_lib
        if self.cfg.simulation.engine == "x":
            # The X engine's graph (a latch, a loop, a tristate bus), every flop and
            # latch powered up 0 as the two-valued check does: with no unknown in
            # the netlist the same outputs; an X output compares as X.
            return list(
                core.fault_free_sequence_outputs_x(
                    str(netlist),
                    str(cell_map),
                    sequences,
                    input_order,
                    output_order,
                    self.cfg.simulation.graph_policy,
                    list(self.cfg.blackbox_instances),
                )
            )
        return list(
            core.fault_free_sequence_outputs(
                str(netlist),
                str(cell_map),
                sequences,
                input_order,
                output_order,
                self.cfg.simulation.unsupported_cells,
                list(self.cfg.blackbox_instances),
            )
        )

    def _scan_normal_mode_context(
        self,
        manifest: dict[str, object],
        vectors_path: Path | None,
    ) -> tuple[VectorSet, VectorSet, list[str], list[str], dict[str, bool], str]:
        source_json = Path(str(manifest["source_json"]))
        output_order = _port_names(
            source_json, str(manifest["top"]), "output", expand_buses=True
        )
        if not output_order:
            raise RunnerError("normal-mode scan check requires at least one PO")
        clock_names = manifest_clock_ports(manifest, source_json, error_cls=RunnerError)
        vectors, vector_source = self._scan_vector_source(source_json, vectors_path)
        raw_scan_inputs = manifest.get("scan_inputs", [])
        scan_inputs = (
            [str(name) for name in raw_scan_inputs]
            if isinstance(raw_scan_inputs, list)
            else []
        )
        # A shared pin (faultflow.scan.sharing) keeps its functional values: the
        # test mode off must be enough to keep the chains from shifting. Where the
        # test mode is a net a setup program sets (a TDR), the shared scan enable is
        # held at 0 instead, since the random vectors may toggle the TAP.
        raw_shared = manifest.get("shared")
        shared: dict[str, Any] = raw_shared if isinstance(raw_shared, dict) else {}
        enable = shared.get("scan_enable")
        functional = set(shared_scan_inputs(manifest))
        scan_extra = {name: False for name in scan_inputs if name not in functional}
        # What a compactor drives shared outputs' muxes through: unused in function.
        for record in shared.get("channel_outputs", []):
            scan_extra[str(record["input"])] = False
        if not enable or not enable["test_mode_is_input"]:
            scan_extra[str(manifest["scan_enable"])] = False
        else:
            scan_extra[str(enable["test_mode"])] = False
        # In function the test-mode input is 0 (stitch._TestModeClocks).
        if manifest.get("test_mode_port"):
            scan_extra[str(manifest["test_mode_port"])] = False
        scanned_vectors = VectorSet(
            source=vectors.source,
            input_order=sorted(set(vectors.input_order) | set(scan_extra)),
            vectors=[
                {
                    **{name: vector.get(name, False) for name in vectors.input_order},
                    **scan_extra,
                }
                for vector in vectors.vectors
            ],
        )
        return (
            vectors,
            scanned_vectors,
            output_order,
            clock_names,
            scan_extra,
            vector_source,
        )

    def _run_scan_normal_mode_check(
        self,
        manifest: dict[str, object],
        vectors_path: Path | None,
    ) -> tuple[
        list[str],
        dict[str, object],
        VectorSet,
        list[str],
        list[str],
        dict[str, bool],
        list[dict[str, bool]],
    ]:
        """Returns (warnings, info, scanned_vectors, output_order, clock_names,
        scan_extra, generic_out). The last five are the normal-mode context
        plus generic_json's already-computed sequence outputs, so a caller
        that goes on to run the techmap-equivalence check can reuse them
        instead of recomputing an identical context and rebuilding
        generic_json's compiled graph a second time -- a real cost at design
        scale (profiled: rebuilding the compiled graph for a ~150k-cell
        design dominates scan-check's wall time; this call was previously
        duplicated verbatim by _run_scan_techmap_equivalence_check against
        the exact same deterministic inputs)."""
        source_json = Path(str(manifest["source_json"]))
        generic_json = Path(str(manifest["generic_json"]))
        (
            vectors,
            scanned_vectors,
            output_order,
            clock_names,
            scan_extra,
            vector_source,
        ) = self._scan_normal_mode_context(manifest, vectors_path)

        lead_high = bool(manifest.get("test_mode_port"))
        scanned = self._sequence_outputs(
            generic_json,
            scanned_vectors,
            output_order,
            clock_names,
            extra_inputs=scan_extra,
            cell_map_path=resolve_scan_cell_map(self.cfg),
            lead_high=lead_high,
        )
        # A chip composed of scanned blocks has no netlist from before scan: an SoC's
        # manifest names the scanned one as its source, with nothing to compare.
        if source_json != generic_json:
            original = self._sequence_outputs(
                source_json, vectors, output_order, clock_names, lead_high=lead_high
            )
            if original != scanned:
                raise RunnerError(
                    "normal-mode scanned outputs differ from original outputs"
                )
        return (
            [],
            {
                "vector_source": vector_source,
                "vector_count": vectors.count,
                "output_order": output_order,
            },
            scanned_vectors,
            output_order,
            clock_names,
            scan_extra,
            scanned,
        )

    def _run_scan_techmap_equivalence_check(
        self,
        manifest: dict[str, object],
        scanned_vectors: VectorSet,
        output_order: list[str],
        clock_names: list[str],
        scan_extra: dict[str, bool],
        generic_out: list[dict[str, bool]],
    ) -> dict[str, object]:
        sky = manifest.get("sky130_verilog")
        if not isinstance(sky, str) or not sky:
            raise RunnerError("techmap equivalence check requires sky130_verilog")
        sky130_v = Path(sky)
        if not sky130_v.exists():
            raise RunnerError(f"techmap verilog not found: {sky130_v}")
        generic_json = Path(str(manifest["generic_json"]))
        techmap_v = Path(str(manifest["techmap_verilog"]))
        techmap_json = self.cfg.intermediate_dir / "scan_techmap_check.json"
        try:
            run_scan_techmap_json(
                generic_json,
                techmap_v,
                techmap_json,
                self.cfg.logs_dir / "yosys_scan_check.log",
                self.cfg.generated_scripts_dir / "yosys_scan_check.ys",
            )
        except ScanError as exc:
            raise RunnerError(str(exc)) from exc

        # Re-deriving techmap_json from techmap_verilog (above) only proves the
        # techmap PROCESS is reproducible -- it never reads sky130_v itself, so a
        # sky130_verilog that has drifted from that process (corrupted, hand-edited,
        # written by a stale/different techmap run) would go undetected. Import the
        # actual on-disk artifact and compare its behavior too.
        sky130_json = self.cfg.intermediate_dir / "scan_sky130_check.json"
        try:
            verilog_to_json(
                sky130_v,
                str(manifest["top"]),
                sky130_json,
                self.cfg.logs_dir / "yosys_sky130_check.log",
                self.cfg.generated_scripts_dir / "yosys_sky130_check.ys",
            )
        except ScanError as exc:
            raise RunnerError(str(exc)) from exc

        # generic_out is supplied by the caller: it's the exact same
        # deterministic computation the normal-mode check already performed
        # against this manifest/vectors_path (same generic_json, same
        # scanned_vectors/output_order/clock_names/scan_extra/cell_map) --
        # recomputing it here would rebuild generic_json's compiled graph and
        # rerun the full sequence simulation a second time for an identical
        # result.
        techmap_out = self._sequence_outputs(
            techmap_json,
            scanned_vectors,
            output_order,
            clock_names,
            extra_inputs=scan_extra,
            cell_map_path=self.cfg.cell_lib,
            lead_high=bool(manifest.get("test_mode_port")),
        )
        if generic_out != techmap_out:
            raise RunnerError(
                "normal-mode generic scan outputs differ from techmapped scan outputs"
            )
        sky130_out = self._sequence_outputs(
            sky130_json,
            scanned_vectors,
            output_order,
            clock_names,
            extra_inputs=scan_extra,
            cell_map_path=self.cfg.cell_lib,
            lead_high=bool(manifest.get("test_mode_port")),
        )
        if generic_out != sky130_out:
            raise RunnerError(
                "normal-mode generic scan outputs differ from the on-disk "
                f"sky130_verilog artifact ({sky130_v})"
            )
        return {
            "vector_count": scanned_vectors.count,
            "techmap_json": str(techmap_json),
            "sky130_verilog": str(sky130_v),
            "sky130_json": str(sky130_json),
        }

    def verify_techmapped_netlist(self, destination: Path) -> dict[str, object]:
        """Verify a just-written techmapped scan Verilog netlist is functionally
        equivalent to the generic scan JSON it was mapped from.

        ``write_netlist -scan -techmap`` writes real Sky130 scan cells; ``-verify``
        must prove that mapped netlist behaves identically to the generic
        ``$scanff_faultflow`` design it came from. Import ``destination`` back to
        JSON (``verilog_to_json`` -- referenced cells stay opaque, the C++ core
        resolves their semantics from the cell-map at sim time), then fault-free
        sequence-simulate the generic scan JSON and the imported mapped netlist over
        the same scan-pattern vectors (generic via the generic scan cell map, mapped
        via the Sky130 cell_lib) and require identical outputs. Raises RunnerError on
        any mismatch or missing prerequisite. Mirrors the comparison in
        ``_run_scan_techmap_equivalence_check``, but pinned to the EXACT file
        ``write_netlist`` produced rather than the manifest's ``sky130_verilog``.
        """
        manifest_path = self._scan_manifest_path()
        if not manifest_path.exists():
            raise RunnerError(f"scan manifest not found: {manifest_path}")
        manifest = load_manifest(manifest_path)
        generic_json = Path(str(manifest["generic_json"]))
        if not destination.exists():
            raise RunnerError(f"techmapped netlist not found: {destination}")

        (
            _vectors,
            scanned_vectors,
            output_order,
            clock_names,
            scan_extra,
            _vector_source,
        ) = self._scan_normal_mode_context(manifest, None)

        mapped_json = self.cfg.intermediate_dir / "scan_write_verify.json"
        try:
            verilog_to_json(
                destination,
                str(manifest["top"]),
                mapped_json,
                self.cfg.logs_dir / "yosys_write_verify.log",
                self.cfg.generated_scripts_dir / "yosys_write_verify.ys",
            )
        except ScanError as exc:
            raise RunnerError(str(exc)) from exc

        lead_high = bool(manifest.get("test_mode_port"))
        generic_out = self._sequence_outputs(
            generic_json,
            scanned_vectors,
            output_order,
            clock_names,
            extra_inputs=scan_extra,
            cell_map_path=resolve_scan_cell_map(self.cfg),
            lead_high=lead_high,
        )
        mapped_out = self._sequence_outputs(
            mapped_json,
            scanned_vectors,
            output_order,
            clock_names,
            extra_inputs=scan_extra,
            cell_map_path=self.cfg.cell_lib,
            lead_high=lead_high,
        )
        if generic_out != mapped_out:
            raise RunnerError(
                "techmap verify: written netlist outputs differ from the generic "
                f"scan netlist ({destination})"
            )
        return {
            "verified": True,
            "vector_count": scanned_vectors.count,
            "mapped_json": str(mapped_json),
            "netlist": str(destination),
        }

    def _transparent(self, manifest: dict[str, Any]) -> Transparent:
        """What scan-check follows a scan cell's SDI and SE through: the inputs
        the scan test holds and the non-scan flops it ties. A non-scan setup that
        can't be found ties nothing here; the shift-control check reports why."""
        generic_json = Path(str(manifest["generic_json"]))
        try:
            nonscan = self._nonscan_setup(manifest, generic_json)
        except RunnerError:
            nonscan = None
        known = {
            flop.q: int(flop.value)
            for flop in (nonscan.flops if nonscan is not None else ())
            if flop.value is not None
        }
        wrapper = manifest.get("wrapper")
        if isinstance(wrapper, dict):
            # Every scan test runs with a parallel instruction (or WS_BYPASS) in
            # a WSP's WIR: no serial path through the wrapper chains' heads, no
            # WSP shift beside the scan enable.
            known.update(serial_nets(wrapper))
        return Transparent(
            cell_map=_load_json_object(resolve_scan_cell_map(self.cfg)),
            holds=dict(self._holds(manifest)),
            known=known,
            bridges=compressed_block_bridges(manifest),
        )

    def scan_check(
        self,
        vectors_path: Path | None = None,
        require_techmap: bool = False,
        structural_only: bool = False,
    ) -> str:
        t0 = time.perf_counter()
        log.info("check  validating scan chains (top=%s) ...", self.cfg.top)
        manifest_path = self._scan_manifest_path()
        if not manifest_path.exists():
            raise RunnerError(f"scan manifest not found: {manifest_path}")
        manifest = load_manifest(manifest_path)
        _, scanned = _json_top_module(Path(str(manifest["generic_json"])), self.cfg.top)
        self._check_manifest_clocks(manifest, scanned)
        structural = check_scan_structure(
            manifest,
            require_techmap=require_techmap,
            transparent=self._transparent(manifest),
        )
        errors = list(structural.errors)
        warnings = list(structural.warnings)
        blockers = full_scan_blockers(manifest)
        if blockers:
            # The flops sim --scan would refuse: the check must not pass them.
            errors.append(
                "full scan required; ineligible FFs remain: " + ", ".join(blockers)
            )
        if not errors:
            try:
                self._check_test_instruments(manifest)
            except (ScanError, RunnerError) as exc:
                errors.append(str(exc))
        if not errors:
            generic_json = Path(str(manifest["generic_json"]))
            _, module = _json_top_module(generic_json, self.cfg.top)
            cell_map = _load_json_object(resolve_scan_cell_map(self.cfg))
            # Each scan flop's clock traced again, with [scan] hold as it is now
            # (and the test-mode input at 1: the scan test's falling-edge flops
            # clock on the rising edge).
            errors.extend(
                clock_path_problems(
                    module,
                    manifest,
                    cell_map,
                    {**dict(self.cfg.scan.hold), **self._test_mode_hold(manifest)},
                )
            )
            if not errors:
                try:
                    violations = shift_control_violations(
                        module,
                        manifest,
                        cell_map,
                        holds=dict(self._holds(manifest)),
                        nonscan=self._nonscan_setup(manifest, generic_json),
                    )
                except RunnerError as exc:
                    errors.append(str(exc))
                else:
                    if violations:
                        warn = self.cfg.scan.shift_controls == "warn"
                        (warnings if warn else errors).append(
                            shift_control_message(violations)
                        )
        normal_mode: dict[str, object] | None = None
        techmap_equivalence: dict[str, object] | None = None
        # Populated by the normal-mode check below so the techmap-equivalence
        # check (if it also runs) can reuse them instead of recomputing an
        # identical context and rebuilding generic_json's compiled graph a
        # second time -- see _run_scan_normal_mode_check's docstring.
        normal_mode_reuse: (
            tuple[
                VectorSet, list[str], list[str], dict[str, bool], list[dict[str, bool]]
            ]
            | None
        ) = None
        if not errors and not structural_only:
            try:
                (
                    extra_warnings,
                    normal_mode,
                    scanned_vectors,
                    output_order,
                    clock_names,
                    scan_extra,
                    generic_out,
                ) = self._run_scan_normal_mode_check(manifest, vectors_path)
                warnings.extend(extra_warnings)
                normal_mode_reuse = (
                    scanned_vectors,
                    output_order,
                    clock_names,
                    scan_extra,
                    generic_out,
                )
            except Exception as exc:
                errors.append(str(exc))

        sky = manifest.get("sky130_verilog")
        run_techmap_check = require_techmap or (
            isinstance(sky, str) and bool(sky) and Path(sky).exists()
        )
        if not errors and run_techmap_check:
            try:
                if normal_mode_reuse is not None:
                    (
                        scanned_vectors,
                        output_order,
                        clock_names,
                        scan_extra,
                        generic_out,
                    ) = normal_mode_reuse
                else:
                    # structural_only=True (or the normal-mode check didn't
                    # run for some other reason): nothing to reuse, so build
                    # the context and generic_json's outputs fresh -- matches
                    # this combination's pre-existing behavior exactly.
                    (
                        _vectors,
                        scanned_vectors,
                        output_order,
                        clock_names,
                        scan_extra,
                        _vector_source,
                    ) = self._scan_normal_mode_context(manifest, vectors_path)
                    generic_out = self._sequence_outputs(
                        Path(str(manifest["generic_json"])),
                        scanned_vectors,
                        output_order,
                        clock_names,
                        extra_inputs=scan_extra,
                        cell_map_path=resolve_scan_cell_map(self.cfg),
                        lead_high=bool(manifest.get("test_mode_port")),
                    )
                techmap_equivalence = self._run_scan_techmap_equivalence_check(
                    manifest,
                    scanned_vectors,
                    output_order,
                    clock_names,
                    scan_extra,
                    generic_out,
                )
            except Exception as exc:
                errors.append(str(exc))

        latest_check = {
            "timestamp": utc_timestamp(),
            "status": "PASS" if not errors else "FAIL",
            "warnings": warnings,
            "errors": errors,
            "normal_mode": normal_mode,
            "techmap_equivalence": techmap_equivalence,
            "generic_json_hash": hash_file(Path(str(manifest["generic_json"]))),
        }
        manifest["latest_check"] = latest_check
        write_scan_artifacts(
            self.cfg.manifests_dir,
            self.cfg.scan_report_path,
            manifest,
        )
        if errors:
            log.info(
                "check  FAIL  %d error(s)  %.1fs", len(errors), time.perf_counter() - t0
            )
            raise RunnerError("scan-check failed: " + "; ".join(errors))
        tech_note = " techmap_equiv=PASS" if techmap_equivalence is not None else ""
        log.info("check  PASS%s  %.1fs", tech_note, time.perf_counter() - t0)
        return (
            f"scan-check PASS top={manifest.get('top')} "
            f"vectors={normal_mode.get('vector_count') if normal_mode else 0}"
            f"{tech_note} manifest={manifest_path}"
        )

    def _check_test_instruments(self, manifest: dict[str, Any]) -> None:
        """Refuse a scan chain that holds a JTAG TAP's or the IJTAG network's flop
        unless [scan] scan_test_access says it should (scan.instrument_guard)."""
        _, module = _json_top_module(Path(str(manifest["generic_json"])), self.cfg.top)
        # Blocks' WSPs behind a SoC's TAP: WRCK is TCK, and their boundary cells are
        # the wrapper chains' flops, no instruments.
        wrapper = manifest.get("wrapper")
        boundary: set[str] = set()
        if isinstance(wrapper, dict) and isinstance(
            (wrapper.get("access") or {}).get("wsp"), dict
        ):
            boundary = {str(cell["ff"]) for cell in wrapper.get("cells", [])}
        cells = [
            (str(row["instance"]), int(row["clock_net"]))
            for row in manifest.get("cells", [])
            if isinstance(row, dict) and str(row["instance"]) not in boundary
        ]
        check_test_instruments(
            cells,
            module,
            tck=self.cfg.jtag.tck,
            globs=manifest_instrument_globs(self.cfg.autombist_manifest),
            allow=self.cfg.scan.scan_test_access,
        )

    def rule_check(self, *, strict: bool = False) -> RuleCheckReport:
        """Run the DFT structural rule set on the synthesized netlist (and the
        scan manifest if present). Standalone: never auto-triggers, never runs
        Yosys; the JSON netlist must already exist."""
        from faultflow.rule_check.report import write_reports as write_rule_reports
        from faultflow.rule_check.rules import run_rule_check

        t0 = time.perf_counter()
        log.info("rule_check  running DFT rules (top=%s) ...", self.cfg.top)
        self.cfg.ensure_workspace()
        netlist = self._existing_json_netlist()
        if netlist is None:
            raise RunnerError(
                "rule_check needs a synthesized JSON netlist; run `sim` or "
                "`synth` first"
            )
        manifest = None
        manifest_path = self._scan_manifest_path()
        if manifest_path.exists():
            manifest = load_manifest(manifest_path)
        report = run_rule_check(
            netlist,
            self.cfg.cell_lib,
            self.cfg.top,
            manifest,
            holds=dict(self.cfg.scan.hold),
            groups=self.cfg.clock_groups,
        )
        txt_path = self.cfg.output_dir / "rule_check.rpt"
        json_path = self.cfg.output_dir / "rule_check.json"
        write_rule_reports(report, txt_path, json_path, strict=strict)
        log.info(
            "rule_check  %s  errors=%d warnings=%d  %.1fs",
            "PASS" if report.passed(strict=strict) else "FAIL",
            len(report.errors),
            len(report.warnings),
            time.perf_counter() - t0,
        )
        return report

    def _find_bench_sidecar(self) -> tuple[Path, list[str]]:
        candidates = [
            self.cfg.intermediate_dir / f"{self.cfg.top}.bench",
            *benchmark_synth_bench(self.cfg.top),
        ]
        for path in candidates:
            if path.exists():
                return path, parse_bench_inputs(path)
        return self._run_nl2bench()

    def _run_nl2bench(self) -> tuple[Path, list[str]]:
        gate_v = self.cfg.intermediate_dir / f"{self.cfg.top}_gate.v"
        if not gate_v.exists():
            self._run_yosys()
        if not gate_v.exists():
            raise RunnerError(f"Cannot generate BENCH; missing {gate_v}")
        if self.cfg.liberty is None or not self.cfg.liberty.exists():
            raise RunnerError("BENCH generation requires an existing liberty file")

        bench = self.cfg.intermediate_dir / f"{self.cfg.top}.bench"
        nl2bench = Path("venv/bin/nl2bench")
        tool = find_tool("nl2bench")
        if tool is None and nl2bench.exists():
            tool = str(nl2bench)
        try:
            tool = tool or need_tool("nl2bench", "BENCH generation")
        except ToolError as exc:  # optional, as Quaigh is: see _run_quaigh
            raise RunnerError(str(exc)) from exc
        cmd = [tool]
        cmd.extend(["-o", str(bench), "-l", str(self.cfg.liberty), str(gate_v)])
        proc = run_tool(cmd, merge_stderr=True)
        (self.cfg.logs_dir / "nl2bench.log").write_text(proc.stdout, encoding="utf-8")
        if proc.returncode != 0:
            raise RunnerError(
                f"nl2bench failed; see {self.cfg.logs_dir / 'nl2bench.log'}"
            )
        return bench, parse_bench_inputs(bench)

    def _find_order_sidecar(self) -> tuple[Path, list[str]]:
        return self._find_bench_sidecar()

    def _gate_verilog_candidates(self) -> list[Path]:
        return [
            self.cfg.intermediate_dir / f"{self.cfg.top}_gate.v",
            *benchmark_synth_gate_verilog(self.cfg.top),
        ]

    def _find_gate_verilog(self) -> Path:
        for path in self._gate_verilog_candidates():
            if path.exists():
                return path
        if self._existing_verilog_source() is not None:
            self._run_yosys()
            for path in self._gate_verilog_candidates():
                if path.exists():
                    return path
        raise RunnerError(
            f"verification requires generated gate Verilog for top {self.cfg.top}"
        )

    def _find_vectors(self) -> Path:
        candidates = [
            self.cfg.patterns_path,
            *benchmark_synth_test(self.cfg.top),
        ]
        for path in candidates:
            if path.exists():
                return path
        return self._run_quaigh()

    def _run_quaigh(self) -> Path:
        sidecar, _ = self._find_bench_sidecar()
        if sidecar.suffix != ".bench":
            raise RunnerError("Quaigh ATPG input must be .bench")
        output = self.cfg.patterns_path
        self.cfg.ensure_workspace()
        try:
            proc = run_tool(
                ["quaigh", "atpg", str(sidecar), "-o", str(output)], merge_stderr=True
            )
        except ToolError as exc:
            # Quaigh is an optional external tool (see CLAUDE.md); a missing
            # binary must surface as a RunnerError so callers that catch
            # (PatternError, RunnerError) around a vector-source search --
            # e.g. _scan_vector_source's fall-through to deterministic smoke
            # vectors -- see it and can fall back instead of hard-failing.
            raise RunnerError(f"Quaigh not available: {exc}") from exc
        (self.cfg.logs_dir / "quaigh.log").write_text(proc.stdout, encoding="utf-8")
        if proc.returncode != 0:
            raise RunnerError(f"Quaigh failed; see {self.cfg.logs_dir / 'quaigh.log'}")
        return output

    def _purge_transients(self) -> int:
        removed = 0
        if not self.cfg.workspace_dir.exists():
            return removed
        for path in self.cfg.workspace_dir.rglob("*"):
            if path.name not in TRANSIENT_NAMES and path.suffix not in {".pyc", ".pyo"}:
                continue
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
            removed += 1
        return removed

    def _clean_workspace(self, scan: bool = False) -> int:
        del scan
        removed = 0
        legacy_db_names = ("faultflow.sqlite", LEGACY_SCAN_DB_NAME)
        for name in legacy_db_names:
            base = self.cfg.output_dir / name
            for path in [
                base,
                base.with_name(base.name + "-wal"),
                base.with_name(base.name + "-shm"),
                base.with_name(base.name + "-journal"),
            ]:
                if path.exists():
                    path.unlink()
                    removed += 1
        legacy_scan = self.cfg.output_dir / "scan"
        if legacy_scan.exists():
            shutil.rmtree(legacy_scan, ignore_errors=True)
            removed += 1
        if self.cfg.workspace_dir.exists():
            for child in self.cfg.workspace_dir.iterdir():
                if child.resolve() == self.cfg.manifests_dir.resolve():
                    continue
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
                removed += 1
        self.cfg.ensure_workspace()
        return removed

    def _simulate_with_core(
        self,
        netlist: Path,
        vectors: VectorSet,
        vector_source: str,
        campaign_id: int,
    ) -> dict[str, object]:
        core = _load_core()
        if core is None:
            raise RunnerError(
                "C++ extension _faultflow_core is required. "
                "Run: cmake --build build -- -j2"
            )
        args = (
            str(netlist),
            str(self.cfg.cell_lib),
            str(self.cfg.db_path),
            campaign_id,
            vectors.vectors,
            vectors.input_order,
            vector_source,
            self.cfg.fault_model.include_clock_faults,
            self.cfg.fault_model.include_reset_faults,
            self.cfg.fault_model.collapsing,
            self.cfg.simulation.graph_policy,
            list(self.cfg.blackbox_instances),
        )
        if self.cfg.simulation.engine == "x":
            return dict(
                core.simulate_to_db_x(
                    *args, self.cfg.fault_model.possible_credit / 100.0
                )
            )
        return dict(core.simulate_to_db(*args))

    def _core(self) -> Any:
        core = _load_core()
        if core is None:
            raise RunnerError(
                "C++ extension _faultflow_core is required. "
                "Run: cmake --build build -- -j2"
            )
        return core

    def _external_vectors(self, ext: Path, netlist: Path) -> tuple[VectorSet, Path]:
        if ext.suffix != ".test":
            raise RunnerError("--ext requires a .test file")
        if not ext.exists():
            raise RunnerError(f"external vector file not found: {ext}")
        bench = ext.with_suffix(".bench")
        if not bench.exists():
            raise RunnerError(f"--ext requires BENCH sidecar: {bench}")
        try:
            input_order = parse_bench_inputs(bench)
            netlist_inputs = _port_names(netlist, self.cfg.top, "input")
            if input_order != netlist_inputs:
                raise RunnerError(
                    "external BENCH PI order mismatch: "
                    f"bench={input_order} netlist={netlist_inputs}"
                )
            vectors = parse_quaigh_test(ext, input_order, source=f"external:{ext}")
        except PatternError as exc:
            raise RunnerError(f"invalid external vectors: {exc}") from exc
        return vectors, bench

    def _write_run_timings(
        self,
        run_id: int,
        atpg_seconds: float,
        fault_sim_seconds: float,
        total_seconds: float,
    ) -> None:
        with self._db() as conn:
            with conn:
                conn.execute(
                    """
                    UPDATE runs
                    SET atpg_generation_seconds = ?,
                        fault_simulation_seconds = ?,
                        total_sim_seconds = ?
                    WHERE id = ?
                    """,
                    (atpg_seconds, fault_sim_seconds, total_seconds, run_id),
                )

    def _fault_free_outputs_with_core(
        self,
        netlist: Path,
        vectors: VectorSet,
        output_order: list[str],
    ) -> list[dict[str, bool]]:
        core = _load_core()
        if core is None:
            raise RunnerError(
                "C++ extension _faultflow_core is required. "
                "Run: cmake --build build -- -j2"
            )
        return list(
            core.fault_free_outputs(
                str(netlist),
                str(self.cfg.cell_lib),
                vectors.vectors,
                vectors.input_order,
                output_order,
                self.cfg.simulation.unsupported_cells,
                list(self.cfg.blackbox_instances),
            )
        )

    def _fault_free_sequence_outputs_with_core(
        self,
        netlist: Path,
        pairs: list[tuple[dict[str, bool], dict[str, bool]]],
        input_order: list[str],
        output_order: list[str],
    ) -> list[dict[str, bool]]:
        core = _load_core()
        if core is None:
            raise RunnerError(
                "C++ extension _faultflow_core is required. "
                "Run: cmake --build build -- -j2"
            )
        sequences = [[launch, capture] for launch, capture in pairs]
        return list(
            core.fault_free_sequence_outputs(
                str(netlist),
                str(self.cfg.cell_lib),
                sequences,
                input_order,
                output_order,
                self.cfg.simulation.unsupported_cells,
                list(self.cfg.blackbox_instances),
            )
        )

    def _write_verified_vectors(
        self,
        run_id: int,
        vectors: VectorSet,
        expected_outputs: list[dict[str, bool]],
    ) -> None:
        if len(expected_outputs) != vectors.count:
            raise RunnerError(
                f"verified output count {len(expected_outputs)} does not match "
                f"{vectors.count} vectors"
            )
        with self._db() as conn:
            with conn:
                for index, (inputs, expected) in enumerate(
                    zip(vectors.vectors, expected_outputs), 1
                ):
                    cur = conn.execute(
                        """
                        UPDATE vectors
                        SET inputs = ?, expected = ?, verified = 1
                        WHERE run_id = ? AND vector_index = ?
                        """,
                        (
                            json.dumps(inputs, sort_keys=True),
                            json.dumps(expected, sort_keys=True),
                            run_id,
                            index,
                        ),
                    )
                    if cur.rowcount != 1:
                        raise RunnerError(
                            f"missing DB vector row for run_id={run_id} "
                            f"vector_index={index}"
                        )

    def _write_verified_vectors_json(
        self,
        vectors: VectorSet,
        output_order: list[str],
        expected_outputs: list[dict[str, bool]],
    ) -> Path:
        path = self.cfg.intermediate_dir / "verified_vectors.json"
        rows = []
        for index, (inputs, expected) in enumerate(
            zip(vectors.vectors, expected_outputs), 1
        ):
            rows.append(
                {
                    "index": index,
                    "inputs": inputs,
                    "expected": expected,
                    "verified": True,
                }
            )
        payload = {
            "version": 1,
            "top": self.cfg.top,
            "source": vectors.source,
            "input_order": vectors.input_order,
            "output_order": output_order,
            "vectors": rows,
        }
        path.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        return path

    def _mark_verification_failure(self, error: str) -> None:
        verify_dir = self.cfg.verification_dir
        json_path = verify_dir / "verification_report.json"
        txt_path = verify_dir / "verification_report.txt"
        if json_path.exists():
            payload = json.loads(json_path.read_text(encoding="utf-8"))
        else:
            payload = {
                "version": 1,
                "metadata": {"top": self.cfg.top, "tool": "iverilog"},
                "expected_outputs": [],
                "vector_count": 0,
            }
        payload["passed"] = False
        errors = payload.get("errors", [])
        if not isinstance(errors, list):
            errors = []
        errors.append(error)
        payload["errors"] = errors
        verify_dir.mkdir(parents=True, exist_ok=True)
        json_path.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        with txt_path.open("a", encoding="utf-8") as f:
            f.write(f"error: {error}\n")

    def _run_verification(
        self,
        netlist: Path,
        sidecar: Path,
        vectors: VectorSet,
        input_order: list[str],
        *,
        transition: bool = False,
        launch_vectors: list[dict[str, bool]] | None = None,
    ) -> list[dict[str, bool]]:
        if self.cfg.simulation.verify_tool != "iverilog":
            raise RunnerError("Only verify_tool=iverilog is supported")
        if self.cfg.verilog_models is None:
            raise RunnerError("verification requires verilog_models")
        output_order = parse_bench_outputs(sidecar)
        verifier = IverilogVerifier(
            top=self.cfg.top,
            work_dir=self.cfg.verification_dir,
            gate_verilog=self._find_gate_verilog(),
            verilog_models=[self.cfg.verilog_models],
            use_power_pins=self.cfg.simulation.verify_use_power_pins,
        )

        sequential_steps = None
        pairs: list[tuple[dict[str, bool], dict[str, bool]]] = []
        if transition:
            from faultflow.verify.gate import build_transition_sequential_steps

            launches = launch_vectors or []
            pairs = list(zip(launches, vectors.vectors))
            sequential_steps = build_transition_sequential_steps(pairs, input_order)

        try:
            result = verifier.run(input_order, output_order, vectors, sequential_steps)
        except VerificationError as exc:
            self._mark_verification_failure(str(exc))
            raise RunnerError(f"verification failed: {exc}") from exc

        if transition:
            cpp_outputs = self._fault_free_sequence_outputs_with_core(
                netlist, pairs, input_order, output_order
            )
        else:
            cpp_outputs = self._fault_free_outputs_with_core(
                netlist, vectors, output_order
            )
        if cpp_outputs != result.expected_outputs:
            error = "C++ fault-free outputs did not match Iverilog golden outputs"
            mismatch_path = self.cfg.verification_dir / "cpp_crosscheck.txt"
            mismatch_path.parent.mkdir(parents=True, exist_ok=True)
            mismatch_path.write_text(
                error + "\n",
                encoding="utf-8",
            )
            self._mark_verification_failure(error)
            raise RunnerError(
                f"verification failed: C++ fault-free mismatch; see {mismatch_path}"
            )
        self._write_verified_vectors_json(
            vectors, output_order, result.expected_outputs
        )
        return result.expected_outputs

    def _preflight_sim_scan(self) -> dict[str, object]:
        manifest_path = self._scan_manifest_path()
        if not manifest_path.exists():
            raise RunnerError(
                f"scan manifest not found: {manifest_path}; run scan first"
            )
        manifest = load_manifest(manifest_path)
        generic_json = Path(str(manifest["generic_json"]))
        if not generic_json.exists():
            raise RunnerError(f"generic scanned JSON not found: {generic_json}")
        actual_hash = hash_file(generic_json)
        expected_hash = str(manifest.get("generic_json_hash", ""))
        if actual_hash != expected_hash:
            raise RunnerError(
                "generic scanned JSON hash does not match scan_manifest.json"
            )
        _, scanned = _json_top_module(generic_json, self.cfg.top)
        self._check_manifest_clocks(manifest, scanned)
        latest = manifest.get("latest_check")
        if not isinstance(latest, dict) or latest.get("status") != "PASS":
            raise RunnerError(
                "scan-check has not passed; run scan-check before sim --scan"
            )
        check_hash = latest.get("generic_json_hash")
        if check_hash != actual_hash:
            raise RunnerError(
                "scan-check is stale for the current generic scanned JSON; "
                "re-run scan-check"
            )
        blockers = full_scan_blockers(manifest)
        if blockers:
            raise RunnerError(
                "sim --scan requires full scan; ineligible FFs remain: "
                + ", ".join(blockers)
            )
        return manifest

    def sim(
        self,
        purge: bool = False,
        clean: bool = False,
        verify: bool | None = None,
        ext: Path | None = None,
        max_rounds: int | None = None,
        target_coverage: float | None = None,
        scan: bool = False,
        export_patterns: Path | None = None,
    ) -> str:
        if scan and ext is not None:
            raise RunnerError(
                "External vectors have no scan pseudo-PI semantics; --scan --ext "
                "is not meaningful in this architecture. A scan-aware vector "
                "format would be required."
            )
        both_models = self.cfg.fault_model.model == BOTH_MODELS
        if both_models:
            from faultflow.scan.combined import refuse_run

            refuse_run(self.cfg, scan=scan)
        if ext is not None and self.cfg.fault_model.model == "transition":
            # Each external vector is one combinational vector, not a
            # launch/capture pair: the core grades them for stuck-at faults,
            # which a transition campaign's report would mislabel.
            raise RunnerError(
                "External vectors (--ext) are graded for stuck-at faults only; "
                "each is one combinational vector, not a launch/capture pair. "
                "Use fault_model = stuck_at with --ext, or run transition ATPG "
                "without --ext."
            )
        mode = str(self.cfg.test_mode)
        if mode != "functional" and not scan:
            # INTEST and EXTEST hold the IEEE 1500 wrapper's mode pins in a scan
            # test (_sim_scan); a combinational run has no wrapper mode.
            raise RunnerError(
                f"{mode.upper()} is a scan test of the IEEE 1500 wrapper: run it "
                f"with --scan (ff.py {mode})"
            )
        if self.cfg.scan_bypass and not scan:
            raise RunnerError(
                "the compression bypass is a scan test's: run it with --scan"
            )
        x_engine = self.cfg.simulation.engine == "x"
        # A scan campaign on the X engine (stuck-at or transition) simulates its
        # unknown values in place of the cone masking (scan.x_mask).
        if scan:
            if self.cfg.simulation.verify if verify is None else verify:
                # The scan flow proves every pattern by its own golden gate
                # (faultflow.scan.verify); the iverilog gate is combinational.
                log.warning(
                    "sim    [simulation] verify / -v is the combinational iverilog "
                    "gate and doesn't run with --scan: the scan golden gate checks "
                    "every pattern instead"
                )
            if both_models:
                from faultflow.scan.combined import run_both_models

                return run_both_models(
                    self.cfg,
                    purge=purge,
                    clean=clean,
                    max_rounds=max_rounds,
                    target_coverage=target_coverage,
                    export_patterns=export_patterns,
                )
            return self.sim_scan(
                purge=purge,
                clean=clean,
                max_rounds=max_rounds,
                target_coverage=target_coverage,
                export_patterns=export_patterns,
            ).message

        total_start = time.perf_counter()
        self.cfg.ensure_workspace()
        cleaned = self._clean_workspace() if clean else 0
        removed = self._purge_transients() if purge else 0
        netlist = self._find_netlist()
        if ext is not None:
            # The core simulates each external vector on its own from power-up:
            # every flop starts in the assumed all-zero state and every input,
            # the clock too, starts low, so a vector that raises a clock clocks
            # its flops. A tester applies the vectors one after another, so on
            # the chip a flop holds what the vectors before it left and a clock
            # rises only after a vector that held it low. Credit through either
            # assumption is credit a real chip need not give. Refuse before the
            # iverilog gate or the grade runs, as the ATPG path refuses.
            flops = _flip_flop_instances(netlist, self.cfg.top, self.cfg.cell_lib)
            if flops:
                raise RunnerError(
                    f"design has sequential elements ({len(flops)} flip-flop(s), "
                    f"e.g. {flops[0]}); external vectors (--ext) are graded one "
                    "at a time from power-up, but a tester applies them in "
                    "sequence, so the flops' state and clock edges on the chip "
                    "differ from the grade's. Insert scan (add_scan / ff.py scan) "
                    "and run ATPG with --scan (ff.py sim --scan, or run_atpg -scan "
                    "in the shell)."
                )
        verify_enabled = self.cfg.simulation.verify if verify is None else verify
        if verify_enabled and x_engine:
            # The iverilog gate needs every sampled output known; the X engine's
            # golden outputs may be X.
            raise RunnerError(
                "simulation.verify (the iverilog gate) needs known outputs; it does "
                "not run with simulation.engine = x"
            )
        # iverilog cannot drive/observe blackbox pseudo-ports, and the blackbox
        # instance has no behavioral model to simulate. Skip the gate rather than
        # mis-verify; the internal GoldenRef/bit-parallel oracle remains the
        # source of truth.
        if verify_enabled and self.cfg.blackbox_instances:
            log.warning(
                "verify  skipped: blackbox instances present (%s); pseudo-ports "
                "are not iverilog-observable",
                ", ".join(self.cfg.blackbox_instances),
            )
            verify_enabled = False
        verified_outputs: list[dict[str, bool]] | None = None
        raw_vector_count: int | None = None
        finished: sqlite3.Row | None = None

        with self._db() as conn:
            fp = self._fingerprint(netlist)
            campaign_id = self._check_fingerprint(conn, fp)

        if ext is not None:
            vectors, sidecar = self._external_vectors(ext, netlist)
            vector_source = f"external:{ext}"
            atpg_seconds = 0.0
            if verify_enabled:
                verified_outputs = self._run_verification(
                    netlist, sidecar, vectors, vectors.input_order
                )
            sim_start = time.perf_counter()
            sim_result = self._simulate_with_core(
                netlist, vectors, vector_source, campaign_id
            )
            fault_sim_seconds = time.perf_counter() - sim_start
            if verified_outputs is not None:
                raw_run_id = sim_result["run_id"]
                if not isinstance(raw_run_id, (int, str)):
                    raise RunnerError(
                        "C++ simulation result did not include a valid run_id"
                    )
                self._write_verified_vectors(int(raw_run_id), vectors, verified_outputs)
            raw_run_id = sim_result["run_id"]
            if not isinstance(raw_run_id, (int, str)):
                raise RunnerError(
                    "C++ simulation result did not include a valid run_id"
                )
            run_id = int(raw_run_id)
            atpg_terminal = ""
        else:
            from faultflow.runner.progressive_atpg import (
                redundancy_model_id,
                run_progressive_native_atpg,
                run_progressive_transition_atpg,
            )

            transition = self.cfg.fault_model.model == "transition"
            if transition and self.cfg.fault_model.launch == "los":
                raise RunnerError(
                    "launch=los is scan-only; broadside combinational transition "
                    "ATPG has no scan shift. Use `sim --scan` for LOS."
                )
            with self._db() as conn:
                fp = self._fingerprint(netlist)
                model_id = redundancy_model_id(fp)
                campaign_id = self._check_fingerprint(conn, fp)
            if transition:
                log.info(
                    "sim    running progressive transition ATPG (top=%s) ...",
                    self.cfg.top,
                )
                run_atpg = run_progressive_transition_atpg
                vector_source = "native_transition_atpg"
            else:
                log.info("sim    running progressive ATPG (top=%s) ...", self.cfg.top)
                run_atpg = run_progressive_native_atpg
                vector_source = "native_sat_atpg"
            sidecar = self.cfg.intermediate_dir / vector_source
            with self._db() as conn:
                finished = finished_run(
                    conn, campaign_id, compacted=self.cfg.atpg.compaction != "none"
                )
                if finished is not None:
                    # Nothing left to target: the stored run is the answer.
                    log.info("sim    the campaign is finished; --clean starts over")
                    vectors = _run_vector_set(
                        conn, finished, _atpg_pi_names(netlist, self.cfg.top)
                    )
                    run_id = int(finished["id"])
                    atpg_seconds = float(finished["atpg_generation_seconds"])
                    fault_sim_seconds = float(finished["fault_simulation_seconds"])
                    atpg_terminal = str(finished["atpg_terminal_reason"])
                    vector_source = vectors.source
            if finished is None:
                try:
                    vectors, atpg_stats, run_id, atpg_seconds, fault_sim_seconds = (
                        run_atpg(
                            self.cfg,
                            netlist,
                            model_id,
                            campaign_id=campaign_id,
                            max_rounds=max_rounds,
                            target_coverage=target_coverage,
                        )
                    )
                except RuntimeError as exc:
                    # The C++ engine rejects sequential designs on the plain
                    # combinational path (stuck-at and broadside transition alike).
                    # Turn its bare "combinational-only" runtime error into an
                    # actionable one pointing at --scan, instead of leaking a raw
                    # engine message for a very common mistake.
                    if "combinational-only" in str(exc):
                        raise RunnerError(
                            "design has sequential elements (flip-flops); "
                            "combinational sim/ATPG cannot test it. Insert scan "
                            "(add_scan / ff.py scan) and run with --scan "
                            "(ff.py sim --scan, or run_atpg -scan in the shell)."
                        ) from exc
                    raise
                atpg_terminal = atpg_stats.terminal_reason
            if finished is None and self.cfg.atpg.compaction != "none":
                if transition:
                    # Two-frame reverse-sweep over (launch, capture) pairs.
                    from faultflow.runner.compaction import compact_run_transition

                    vectors, run_id, raw_vector_count = compact_run_transition(
                        json_path=str(netlist),
                        cell_map_path=str(self.cfg.cell_lib),
                        db_path=str(self.cfg.db_path),
                        campaign_id=campaign_id,
                        run_id=run_id,
                        vectors=vectors,
                        unsupported=self.cfg.simulation.graph_policy,
                        possible_credit=self.cfg.fault_model.possible_credit,
                        blackbox_instances=self.cfg.blackbox_instances,
                    )
                else:
                    from faultflow.runner.compaction import (
                        compact_run,
                        compact_run_dynamic,
                    )

                    if self.cfg.atpg.compaction == "dynamic":
                        vectors, run_id, raw_vector_count = compact_run_dynamic(
                            json_path=str(netlist),
                            cell_map_path=str(self.cfg.cell_lib),
                            db_path=str(self.cfg.db_path),
                            campaign_id=campaign_id,
                            run_id=run_id,
                            vectors=vectors,
                            unsupported=self.cfg.simulation.graph_policy,
                            possible_credit=self.cfg.fault_model.possible_credit,
                            pack_orders=self.cfg.atpg.pack_orders,
                            blackbox_instances=self.cfg.blackbox_instances,
                        )
                    else:
                        vectors, run_id, raw_vector_count = compact_run(
                            json_path=str(netlist),
                            cell_map_path=str(self.cfg.cell_lib),
                            db_path=str(self.cfg.db_path),
                            campaign_id=campaign_id,
                            run_id=run_id,
                            vectors=vectors,
                            unsupported=self.cfg.simulation.graph_policy,
                            possible_credit=self.cfg.fault_model.possible_credit,
                            blackbox_instances=self.cfg.blackbox_instances,
                        )
                vector_source = vectors.source
            if verify_enabled:
                if transition:
                    # Two-frame launch/capture iverilog replay. Launch frames for
                    # the (possibly compacted) run come from the DB launch_pattern
                    # column, aligned with the capture vectors by vector_index.
                    from faultflow.runner.compaction import _decode

                    with self._db() as conn:
                        launch_rows = conn.execute(
                            "SELECT launch_pattern FROM vectors "
                            "WHERE run_id = ? ORDER BY vector_index",
                            (run_id,),
                        ).fetchall()
                    launches = [
                        _decode(str(row["launch_pattern"]), vectors.input_order)
                        for row in launch_rows
                    ]
                    sidecar, _ = self._find_order_sidecar()
                    verified_outputs = self._run_verification(
                        netlist,
                        sidecar,
                        vectors,
                        vectors.input_order,
                        transition=True,
                        launch_vectors=launches,
                    )
                    self._write_verified_vectors(run_id, vectors, verified_outputs)
                else:
                    sidecar, _ = self._find_order_sidecar()
                    verified_outputs = self._run_verification(
                        netlist, sidecar, vectors, vectors.input_order
                    )
                    self._write_verified_vectors(run_id, vectors, verified_outputs)

        total_seconds = time.perf_counter() - total_start
        if finished is None:
            self._write_run_timings(
                run_id, atpg_seconds, fault_sim_seconds, total_seconds
            )
        mode = "c++"

        with self._db() as conn:
            json_path, txt_path, report = write_reports(
                conn,
                self.cfg,
                campaign_id=campaign_id,
                unknown_cells=_unknown_cells(self.cfg, netlist, self.cfg.cell_lib),
            )

        purge_note = f" purged_transients={removed}" if purge else ""
        clean_note = f" cleaned_db_files={cleaned}" if clean else ""
        terminal_note = f" atpg_terminal={atpg_terminal}" if ext is None else ""
        compaction_note = (
            f" raw_vectors={raw_vector_count}"
            if raw_vector_count is not None and raw_vector_count != vectors.count
            else ""
        )
        log.info(
            "sim    complete  coverage=%.3f%%  vectors=%d  %.1fs",
            report["summary"]["coverage_percent"],
            vectors.count,
            time.perf_counter() - total_start,
        )
        return (
            f"sim complete top={self.cfg.top} mode={mode} "
            f"vectors={vectors.count}{compaction_note} "
            f"source={vector_source} sidecar={sidecar} "
            f"coverage={report['summary']['coverage_percent']:.3f}% "
            f"atpg_seconds={atpg_seconds:.3f} "
            f"fault_sim_seconds={fault_sim_seconds:.3f}{terminal_note} "
            f"report={txt_path} json={json_path}{purge_note}{clean_note}"
        )

    def _mask_unknown_blackbox_outputs(
        self,
        view: dict[str, Any],
        view_path: Path,
        manifest: dict[str, Any],
        generic_json: Path,
        functional_output_order: list[str],
        nonscan: NonscanSetup | None = None,
        cfg: FaultflowConfig | None = None,
        blocking: tuple[str, ...] = (),
    ) -> XMask:
        """Mask, in the scan ATPG view on disk, every observation point an
        unknown value reaches (scan.x_mask) -- a blackbox output's, or a
        non-scan flop's no held input keeps in reset -- for this campaign's
        launch mode. Refuses a design where such a value reaches the scan path
        itself. ``cfg``: the run's config, a wrapper mode's INTEST environment or
        EXTEST cores among its blackboxes (wrap.environment, wrap.graybox);
        ``blocking``: those, whose outputs the held mode pins keep out are no
        unknowns."""
        cfg = cfg if cfg is not None else self.cfg
        launch_mode = launch_mode_key(
            cfg.fault_model.model == "transition", cfg.fault_model.launch
        )
        x_flops = nonscan.x_sources if nonscan is not None else ()
        if not cfg.blackbox_x_instances and not x_flops:
            return XMask(launch_mode=launch_mode, x_engine=cfg.simulation.engine == "x")
        core = _load_core()
        if core is None:
            raise RunnerError("C++ extension _faultflow_core is required")
        # What holds while the chains shift: WS_EXTEST's CaptureWR is held at 1
        # for the capture alone (faultflow.wrap.serial).
        shift_holds = dict(nonscan.holds) if nonscan is not None else None
        if shift_holds is not None and is_serial(manifest):
            shift_holds.update(
                {str(p): int(v) for p, v in manifest["serial"]["shift_values"].items()}
            )
        return mask_scan_view(
            core,
            cfg,
            view,
            view_path,
            manifest,
            generic_json,
            functional_output_order,
            launch_mode=launch_mode,
            nonscan_x_nets=x_flops,
            nonscan_q_nets=(
                [flop.q for flop in nonscan.flops] if nonscan is not None else ()
            ),
            blocking_instances=blocking,
            holds=shift_holds,
            known=(
                {f.q: f.value for f in nonscan.flops if f.value is not None}
                if nonscan is not None
                else None
            ),
        )

    def _user_test_setup(self) -> tuple[SetupCycle, ...]:
        """The test setup program [scan] test_setup gives, or none -- or, for a run
        through a compression bypass behind the TAP, [compression] bypass_setup's."""
        path = self.cfg.scan.test_setup
        if self.cfg.scan_bypass and self.cfg.compression.bypass_setup is not None:
            path = self.cfg.compression.bypass_setup
        if path is None:
            return ()
        try:
            return load_setup(path)
        except ScanError as exc:
            raise RunnerError(str(exc)) from exc

    def _test_setup(self, manifest: Mapping[str, Any]) -> tuple[SetupCycle, ...]:
        """The scan test's setup program: [scan] test_setup's, or the wrapper's --
        that of a wrapper an IEEE 1500 WSP controls, which loads the test mode's
        instruction, or of a SoC's TAP, which loads the mode's values into its TDRs
        (faultflow.wrap.record.mode_setup) -- not both -- or none."""
        user = self._user_test_setup()
        try:
            own = mode_setup(
                manifest, str(self.cfg.test_mode), bypass=self.cfg.scan_bypass
            )
        except WrapError as exc:
            raise RunnerError(str(exc)) from exc
        if own and user:
            if (manifest.get("wrapper") or {}).get("access"):
                raise RunnerError(
                    "[scan] test_setup with a SoC's TAP (soc.test_access) isn't "
                    "supported: the program that writes its TDRs is the test setup"
                )
            raise RunnerError(
                "[scan] test_setup with a wrapper an IEEE 1500 WSP controls ([wrap] "
                "control = wsp) isn't supported: the program that loads the test "
                "mode's instruction into the WSP is the test setup"
            )
        return own or user

    def _nonscan_setup(
        self,
        manifest: dict[str, Any],
        generic_json: Path,
        extra_holds: Mapping[str, int] | None = None,
    ) -> NonscanSetup | None:
        """[scan] nonscan_cells and [scan] hold, checked against the scanned
        netlist (scan.nonscan), or None without either. `extra_holds`: more inputs
        held, where neither holds them already."""
        holds = self._holds(manifest)
        held = {port for port, _ in holds}
        holds += tuple(
            (port, int(value))
            for port, value in sorted((extra_holds or {}).items())
            if port not in held
        )
        if not self.cfg.scan.nonscan_cells and not holds:
            return None
        from faultflow.scan.detection_pipeline import _scan_reset_pi_holds

        cell_map = _load_json_object(resolve_scan_cell_map(self.cfg))
        _, module = _json_top_module(generic_json, self.cfg.top)
        try:
            return analyze_nonscan(
                module,
                manifest,
                cell_map,
                globs=self.cfg.scan.nonscan_cells,
                holds=holds,
                scan_reset_holds=_scan_reset_pi_holds(
                    generic_json, self.cfg.top, cell_map
                ),
                setup=self._test_setup(manifest),
                blackbox_instances=list(self.cfg.blackbox_instances),
            )
        except ScanError as exc:
            raise RunnerError(str(exc)) from exc

    def _checked_test_setup(
        self, manifest: Mapping[str, Any], generic_json: Path
    ) -> tuple[SetupCycle, ...]:
        """The test setup program, checked against the scanned netlist and, with scan
        compression or compaction, against the composed chip a tester connects to
        (scan.tester_program.check_chip_setup): it names their inputs and pulses
        its scan clocks only."""
        setup = self._test_setup(manifest)
        if not setup:
            return ()
        _, module = _json_top_module(generic_json, self.cfg.top)
        inputs = [name for name, _ in port_bits(module, "input")]
        try:
            check_setup(setup, inputs, list(scan_clock_off(module, manifest)))
            if any(
                isinstance(manifest.get(key), dict) and manifest[key].get("enabled")
                for key in ("compression", "compaction")
            ):
                check_chip_setup(chip_of(manifest), setup, "the test setup program")
        except ScanError as exc:
            raise RunnerError(str(exc)) from exc
        return setup

    def sim_scan(
        self,
        *,
        purge: bool = False,
        clean: bool = False,
        max_rounds: int | None = None,
        target_coverage: float | None = None,
        export_patterns: Path | None = None,
        half: "Half | None" = None,
    ) -> ScanRun:
        """Run the scan campaign of one fault model: a plain run, or a ``half`` of one
        for both (faultflow.scan.combined)."""
        from faultflow.runner.progressive_atpg import (
            redundancy_model_id,
            run_progressive_native_atpg,
        )

        total_start = time.perf_counter()
        self.cfg.ensure_workspace()
        cleaned = self._clean_workspace() if clean else 0
        removed = self._purge_transients() if purge else 0
        from faultflow.scan.detection_pipeline import (
            _scan_reset_pi_holds,
            build_scan_pipeline_context,
        )

        manifest = self._preflight_sim_scan()
        generic_json = Path(str(manifest["generic_json"]))
        # A wrapper test mode of the wrapper ff.py wrap puts on, the mode pins held
        # (_holds). INTEST runs on a harness of the scanned netlist, the block's
        # surroundings one more blackbox whose outputs are unknown
        # (wrap.environment); EXTEST on its graybox, the core that blackbox
        # (wrap.graybox), and the wrapper chains alone (run_manifest). Everything
        # but the report runs with `cfg`, that blackbox among
        # cfg.blackbox_instances.
        cfg = self.cfg
        run_manifest: dict[str, Any] = dict(manifest)
        found = manifest.get("wrapper")
        wrapper: dict[str, Any] | None = found if isinstance(found, dict) else None
        scope: str | None = None
        extra_holds: dict[str, int] = {}
        chip_chains: dict[int, int] = {}
        blocking: tuple[str, ...] = ()
        mode = str(self.cfg.test_mode)
        if mode != "functional" and wrapper is None:
            raise RunnerError(
                f"{mode.upper()} tests the IEEE 1500 wrapper ff.py wrap puts on, and "
                "the scanned design has none: wrap it ([wrap] enabled, then ff.py "
                "scan)"
            )
        if self.cfg.scan_bypass:
            if mode == "extest" and not is_soc_wrapper(wrapper):
                raise RunnerError(
                    "EXTEST loads the wrapper chains through plain ports, or a WSP's "
                    "serial path, already: run it without the compression bypass"
                )
            try:
                bypass_manifest(manifest)
            except ScanError as exc:
                raise RunnerError(str(exc)) from exc
            if (
                select_behind_tap(manifest) is not None
                and self.cfg.compression.bypass_setup is None
                # A SoC's own TAP (soc.test_access) comes with its programs.
                and not (wrapper or {}).get("access")
            ):
                raise RunnerError(
                    "the compression bypass is behind the TAP: name the test setup "
                    "program that opens it, [compression] bypass_setup "
                    "(mbist-insert writes <top>_access_setup_<port>.json)"
                )
            # The chip as if nothing were composed around the core: its chains, its
            # ports and its ATPG are the plain scan test's.
            cfg = _without_composed_chip(cfg)
            for key in ("compression", "compaction"):
                run_manifest.pop(key, None)
        raw_shared = manifest.get("shared")
        shared: dict[str, Any] = raw_shared if isinstance(raw_shared, dict) else {}
        driven = ("scan_inputs", "channel_inputs", "scan_enable")
        if (
            self.cfg.fault_model.model == "transition"
            and self.cfg.fault_model.launch == "los"
            and any(shared.get(key) for key in driven)
        ):
            # The launch shift drives the shared pins with the launch bits and 1,
            # not the values they hold in the capture, which the two-frame view
            # assumes: it would credit launches that never happen.
            raise RunnerError(
                "[fault_model] launch = los doesn't combine with a shared scan input "
                "or scan enable ([scan] share_scan_in, share_scan_enable); use "
                "launch = loc"
            )
        if wrapper is not None and mode == "intest":
            if "blocks" in wrapper:
                raise RunnerError(
                    "a SoC's blocks run INTEST each on its own (ff.py project); "
                    "the SoC runs EXTEST and its functional scan test"
                )
            scope = "intest"
            generic_json = self._intest_harness(manifest, generic_json)
            cfg = with_environment(cfg)
            blocking = (ENVIRONMENT,)
        elif wrapper is not None and mode == "extest":
            if (
                self.cfg.fault_model.model == "transition"
                and self.cfg.fault_model.launch != "los"
            ):
                raise RunnerError(
                    "EXTEST launches on shift ([fault_model] launch = los): on "
                    "capture it launches nothing at the boundary, where the output "
                    "cells hold and the input cells capture the same port values "
                    "twice"
                )
            scope = "extest"
            # Through a SoC's compression bypass, its chains are loaded as if it had
            # no decompressor (run_manifest has none).
            generic_json, run_manifest, chip_chains, blocking = self._extest_graybox(
                run_manifest if self.cfg.scan_bypass else manifest, generic_json
            )
            cfg = with_core(cfg, blocking)
            if _is_composed(manifest):
                cfg = _without_composed_chip(cfg)
            # The core's resets, as the block's own scan test holds them: the
            # core stays quiet, though nothing of it is observed.
            extra_holds = {
                port: int(value)
                for port, value in _scan_reset_pi_holds(
                    Path(str(manifest["generic_json"])),
                    str(manifest["top"]),
                    _load_json_object(resolve_scan_cell_map(self.cfg)),
                ).items()
            }
        # Unknown cells are unknown in the scan test too: modeled with the
        # blackbox instances, their outputs unknown (Config.unknown_cells).
        cfg = _with_unknown_cells(cfg, generic_json)
        # Blackbox instances are modeled opaque in the reduced view (outputs
        # tied to 0, inputs unobserved) so SAT and the reduced simulators see
        # exactly what the scan protocol does, and every observation point an
        # output of unknown value reaches is masked (scan.x_mask). The view
        # then contains none of them, so it loads with no blackbox list. The
        # generic netlist keeps the real instances and still loads with
        # cfg.blackbox_instances. Non-scan flops and held inputs are tied the
        # same way (scan.nonscan).
        nonscan = self._nonscan_setup(run_manifest, generic_json, extra_holds)
        if scope != "extest" or _soc_composed(manifest):
            # A bypass behind the TAP: this run's program must leave it as the run
            # loads the chains. (A block's EXTEST loads them through plain ports
            # either way.)
            try:
                check_select_program(
                    manifest,
                    _json_top_module(generic_json, self.cfg.top)[1],
                    _load_json_object(resolve_scan_cell_map(self.cfg)),
                    {
                        flop.q: flop.value
                        for flop in (nonscan.programmed if nonscan is not None else ())
                        if flop.value is not None
                    },
                    int(self.cfg.scan_bypass),
                )
            except ScanError as exc:
                raise RunnerError(str(exc)) from exc
        # In bypass too the program must fit the composed chip as its channels reach
        # it: a chip's setup is the same for both.
        setup = self._checked_test_setup(
            manifest if self.cfg.scan_bypass else run_manifest, generic_json
        )
        view, pseudo_port_map = build_scan_atpg_view(
            _load_json_object(generic_json),
            run_manifest,
            blackbox_instances=cfg.scan_boundary_instances,
            nonscan=nonscan,
        )
        # One capture domain per pattern (faultflow.scan.capture_sets): planned on
        # this view; with more than one set, the view selects the set.
        capture_sets = self._capture_sets(
            cfg, run_manifest, generic_json, view, pseudo_port_map
        )
        if len(capture_sets) > 1:
            view, pseudo_port_map = build_scan_atpg_view(
                _load_json_object(generic_json),
                run_manifest,
                blackbox_instances=cfg.scan_boundary_instances,
                nonscan=nonscan,
                capture_sets=capture_sets,
            )

        atpg_view_path = self.cfg.intermediate_dir / "scan_atpg_view.json"
        pseudo_map_path = self.cfg.intermediate_dir / "scan_pseudo_port_map.json"
        atpg_view_path.write_text(
            json.dumps(view, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        pseudo_map_path.write_text(
            json.dumps(pseudo_port_map, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        netlist = atpg_view_path
        # The outputs a constant drives too: the view observes them, so it credits
        # the constant's stuck-at there, and the patterns compare them. Not one
        # nothing drives, which the view ties off: it has no value to compare.
        undriven = set(_constant_output_bits(generic_json, self.cfg.top, "xz"))
        functional_output_order = sorted(
            port
            for port in [
                *_port_names(netlist, self.cfg.top, "output", expand_buses=True),
                *_constant_output_bits(netlist, self.cfg.top),
            ]
            if not port.startswith("__ppo_") and port not in undriven
        )
        # What a generated wrapper reads behind the TAP (the compression bypass, the
        # select of a SoC's channel network) is an output of the core, not of the chip.
        inner = {select_behind_tap(manifest), *inner_outputs(manifest)}
        functional_output_order = [
            port for port in functional_output_order if port.split("[")[0] not in inner
        ]
        if is_serial(run_manifest):
            # WS_EXTEST reads the boundary register at WSO, its scan output: not
            # WSO at the capture, nor the wrapper chains' own scan outputs.
            unobserved = {
                *run_manifest["serial"]["unobserved"],
                *run_manifest["scan_outputs"],
            }
            functional_output_order = [
                port for port in functional_output_order if port not in unobserved
            ]
        # Before the fingerprint, which then hashes the masked view.
        x_mask = self._mask_unknown_blackbox_outputs(
            view,
            atpg_view_path,
            run_manifest,
            generic_json,
            functional_output_order,
            nonscan=nonscan,
            cfg=cfg,
            blocking=blocking,
        )
        scan_pipeline_ctx = build_scan_pipeline_context(
            cfg,
            run_manifest,
            generic_json,
            pseudo_port_map,
            functional_output_order,
            x_mask=x_mask,
            nonscan=nonscan,
            wrapper=wrapper if scope is not None else None,
            wrapper_scope=scope,
            setup=setup,
            capture_sets=capture_sets,
        )
        if half is not None:
            from faultflow.scan.combined import refuse_top_up

            refuse_top_up(cfg, scan_pipeline_ctx)

        from faultflow.scan.atpg_view import ATPG_VIEW_SCHEMA_VER

        # An INTEST campaign cannot resume against a FUNCTIONAL one: test_mode is
        # part of config_hash (see _config_fingerprint_payload), and the harness's
        # atpg_view netlist_hash also differs, so the resume guard already holds.
        fp = self._fingerprint(netlist)
        fp["manifest_hash"] = str(manifest.get("generic_json_hash", ""))
        fp["atpg_view_schema_ver"] = ATPG_VIEW_SCHEMA_VER
        # The real wrapper's EXTEST is a campaign of its own, beside INTEST's.
        # (Through a SoC's compression bypass: the bypass's.)
        campaign_type = (
            CAMPAIGN_TYPE_SCAN_EXTEST
            if scope == "extest" and not self.cfg.scan_bypass
            else None
        )
        if half is not None:
            fp["config_hash"] = half.config_hash
            campaign_type = half.campaign_type
        earlier_patterns: list[Any] = []
        earlier_runs: set[int] = set()
        with self._db(scan=True) as conn:
            campaign_id = self._check_fingerprint(
                conn, fp, scan=True, campaign_type=campaign_type
            )
            abort_pending_candidates(conn, campaign_id)
            if export_patterns is not None:
                # A resumed campaign's earlier runs' patterns (refused if the file
                # doesn't hold them all), written back with this run's below.
                earlier_patterns, earlier_runs = _earlier_export(
                    conn, campaign_id, export_patterns
                )

        model_id = redundancy_model_id(fp)
        if export_patterns is not None:
            # Only this run's patterns are written (and rewritten for the chip, and
            # cut by compaction) below: never a file an earlier run left.
            export_patterns.unlink(missing_ok=True)
        vectors, atpg_stats, run_id, atpg_seconds, fault_sim_seconds = (
            run_progressive_native_atpg(
                cfg,
                netlist,
                model_id,
                campaign_id=campaign_id,
                max_rounds=max_rounds,
                target_coverage=target_coverage,
                vector_source="scan_native_sat_atpg",
                campaign_type=CAMPAIGN_TYPE_SCAN,
                scan_ctx=scan_pipeline_ctx,
                scan_pattern_out=export_patterns,
                launches=half.launches if half is not None else None,
            )
        )
        atpg_run_id = run_id  # compaction's run below keeps some of this one's

        from_graybox = (
            scope == "extest"
            and not is_serial(run_manifest)
            # A SoC with its own decompressor loads its chains -- all wrapper chains --
            # by channel words: the patterns are the chip's as they are.
            and not (_soc_composed(manifest) and not self.cfg.scan_bypass)
        )

        def as_chip_takes(patterns: list[dict[str, Any]]) -> list[dict[str, Any]]:
            """This run's patterns as they are exported."""
            if from_graybox:
                # As the whole block takes them: its chains' numbers, and the wrapper
                # chains' length to shift. (WS_EXTEST's patterns shift the chip's own
                # serial chain, faultflow.wrap.serial: the chip takes them as they
                # are.)
                patterns = chip_patterns(
                    patterns,
                    chip_chains,
                    int(run_manifest["max_chain_length"]),
                    PLAIN if _is_composed(manifest) else "",
                )
            return _bypass_patterns(patterns) if self.cfg.scan_bypass else patterns

        if (
            (from_graybox or self.cfg.scan_bypass)
            and export_patterns is not None
            and export_patterns.exists()
        ):
            _replace_json(
                export_patterns,
                as_chip_takes(json.loads(export_patterns.read_text("utf-8"))),
            )
        # Compaction grades a stuck-at vector as a single capture, which a half's
        # launch-on-capture patterns aren't: they are compacted with the other half's
        # (faultflow.scan.joint_compaction).
        compacted = half is None or half.launches is None
        if self.cfg.atpg.compaction != "none" and compacted:
            scan_cell_map = str(resolve_scan_cell_map(self.cfg))
            # The indices of the vectors compaction keeps, to cut the export to.
            kept: list[int] = []
            merge = self.cfg.atpg.compaction == "dynamic"
            transition = self.cfg.fault_model.model == "transition"
            if merge and (
                (transition and self.cfg.fault_model.launch == "los")
                or scan_pipeline_ctx.decompressor is not None
            ):
                # A merged load would have to be one the decompressor can make, and a
                # launch shift's scan-in bits be merged with it: neither is done.
                log.warning(
                    "compact  dynamic compaction merges only stuck-at and "
                    "launch-on-capture patterns loaded without the decompressor: "
                    "this run's are only cut in reverse order"
                )
                merge = False
            # What a kept vector loads: itself, or a transition's launch frame.
            loads: list[dict[str, bool]] = []
            if transition:
                # Two-frame scan transition compaction MUST re-grade via the
                # two-capture protocol sim, not the single-frame engine (which
                # over-counts and would lose transition coverage).
                from faultflow.scan.detection_pipeline import (
                    compact_run_scan_transition,
                )

                core = _load_core()
                if core is None:
                    raise RunnerError("C++ extension _faultflow_core is required")
                vectors, run_id, raw_vectors_f = compact_run_scan_transition(
                    core,
                    scan_ctx=scan_pipeline_ctx,
                    reduced_json_path=str(netlist),
                    reduced_cell_map=scan_cell_map,
                    generic_cell_map=scan_cell_map,
                    db_path=str(self.cfg.db_path),
                    campaign_id=campaign_id,
                    run_id=run_id,
                    vectors=vectors,
                    # The X engine: its X-mode graphs, possible faults kept.
                    unsupported=self.cfg.simulation.graph_policy,
                    launch_mode=self.cfg.fault_model.launch,
                    kept_out=kept,
                    launches_out=loads,
                    merge=merge,
                    pack_orders=self.cfg.atpg.pack_orders,
                )
                raw_vectors_scan = int(raw_vectors_f)
            else:
                from faultflow.runner.compaction import compact_run
                from faultflow.scan.detection_pipeline import (
                    campaign_compactor_visibility,
                    campaign_load_regrade,
                    campaign_q_stem_credit,
                )

                # On the X engine its view's X sources, and its possible faults
                # kept possibly detected; a fault acting in the load (a latch or
                # loop design's) kept as the protocol credited it. With an XOR
                # compactor, a vector keeps only what a tester sees through it,
                # as the campaign credited. A scan flop's Q-stem the view shows
                # under no vector is kept as the unload credited it.
                vectors, run_id, raw_vectors_scan = compact_run(
                    json_path=str(netlist),
                    cell_map_path=scan_cell_map,
                    db_path=str(self.cfg.db_path),
                    campaign_id=campaign_id,
                    run_id=run_id,
                    vectors=vectors,
                    unsupported=self.cfg.simulation.graph_policy,
                    possible_credit=self.cfg.fault_model.possible_credit,
                    visible=campaign_compactor_visibility(
                        _load_core(),
                        scan_ctx=scan_pipeline_ctx,
                        reduced_json_path=str(netlist),
                        reduced_cell_map=scan_cell_map,
                        generic_cell_map=scan_cell_map,
                        unsupported=self.cfg.simulation.graph_policy,
                        input_order=vectors.input_order,
                        db_path=str(self.cfg.db_path),
                        campaign_id=campaign_id,
                    ),
                    protocol=campaign_load_regrade(
                        _load_core(),
                        scan_ctx=scan_pipeline_ctx,
                        reduced_json_path=str(netlist),
                        reduced_cell_map=scan_cell_map,
                        generic_cell_map=scan_cell_map,
                        unsupported=self.cfg.simulation.graph_policy,
                        input_order=vectors.input_order,
                        db_path=str(self.cfg.db_path),
                        campaign_id=campaign_id,
                    ),
                    q_stems=campaign_q_stem_credit(
                        _load_core(),
                        scan_ctx=scan_pipeline_ctx,
                        reduced_json_path=str(netlist),
                        reduced_cell_map=scan_cell_map,
                        generic_cell_map=scan_cell_map,
                        unsupported=self.cfg.simulation.graph_policy,
                        input_order=vectors.input_order,
                        db_path=str(self.cfg.db_path),
                        campaign_id=campaign_id,
                    ),
                    kept_out=kept,
                    merge=merge,
                    pack_orders=self.cfg.atpg.pack_orders,
                    threads=resolve_sim_threads(self.cfg.simulation.sim_threads),
                )
                loads = vectors.vectors
            if export_patterns is not None and raw_vectors_scan > 0:
                # The ATPG exported every pattern it accepted; a tester applies
                # the ones compaction kept, and those it merged.
                merged = [v for i, v in zip(kept, loads) if i >= raw_vectors_scan]
                _keep_exported_patterns(
                    export_patterns,
                    kept,
                    raw_vectors_scan,
                    as_chip_takes(
                        self._scan_patterns(
                            scan_pipeline_ctx,
                            netlist,
                            scan_cell_map,
                            merged,
                            vectors.input_order,
                        )
                    ),
                )
        else:
            raw_vectors_scan = vectors.count
        if export_patterns is not None:
            with self._db(scan=True) as conn:
                _finish_export(
                    conn,
                    campaign_id,
                    export_patterns,
                    earlier_patterns,
                    earlier_runs,
                    atpg_run_id,
                )
        total_seconds = time.perf_counter() - total_start
        self._write_run_timings(run_id, atpg_seconds, fault_sim_seconds, total_seconds)

        scan_context: dict[str, Any] = {
            "pseudo_port_map": pseudo_port_map,
            "manifest_hash": str(manifest.get("generic_json_hash", "")),
        }
        if scope is not None:
            # The report's coverage by part: core, boundary cells, mode pins --
            # of the netlist the run graded, the harness or the graybox.
            scan_context["wrapper"] = {
                "mode": scope,
                "record": wrapper,
                "module": _json_top_module(generic_json, str(manifest["top"]))[1],
                "cell_map": _load_json_object(resolve_scan_cell_map(self.cfg)),
            }
        with self._db(scan=True) as conn:
            json_path, txt_path, report = write_reports(
                conn,
                self.cfg,
                scan_context=scan_context,
                campaign_id=campaign_id,
                unknown_cells=cfg.unknown_cells,
                suffix=half.report_suffix if half is not None else "",
            )

        purge_note = f" purged_transients={removed}" if purge else ""
        clean_note = f" cleaned_db_files={cleaned}" if clean else ""
        scan_compaction_note = (
            f" raw_vectors={raw_vectors_scan}"
            if raw_vectors_scan != vectors.count
            else ""
        )
        message = (
            f"sim complete top={self.cfg.top} mode=scan "
            f"{self._access_note()}"
            f"vectors={vectors.count}{scan_compaction_note} "
            f"source={vectors.source} sidecar={atpg_view_path} "
            f"coverage={report['summary']['coverage_percent']:.3f}% "
            f"atpg_seconds={atpg_seconds:.3f} "
            f"fault_sim_seconds={fault_sim_seconds:.3f} "
            f"atpg_terminal={atpg_stats.terminal_reason} "
            f"report={txt_path} json={json_path}{purge_note}{clean_note}"
        )
        return ScanRun(
            message,
            scan_pipeline_ctx,
            netlist,
            vectors.input_order,
            campaign_id,
            run_id,
            scan_context,
        )

    def _scan_patterns(
        self,
        ctx: "ScanPipelineContext",
        view: Path,
        cell_map: str,
        vectors: Sequence[dict[str, bool]],
        input_order: list[str],
    ) -> list[dict[str, Any]]:
        """The scan patterns that apply these vectors of the reduced view (stuck-at
        ones, or launch-on-capture launch frames), as the forward pass builds and
        exports them."""
        from faultflow.scan.detection_pipeline import (
            _launch_scan_pattern,
            _vector_scan_pattern,
        )
        from faultflow.scan.pattern_export import scan_pattern_to_dict

        def build(vector: dict[str, bool]) -> "ScanPattern":
            args = (_load_core(), ctx, str(view), cell_map, vector, input_order)
            policy = self.cfg.simulation.graph_policy
            if self.cfg.fault_model.model == "transition":
                return _launch_scan_pattern(*args, policy, "loc", {})[0]
            return _vector_scan_pattern(*args, policy)[0]

        return [scan_pattern_to_dict(build(vector)) for vector in vectors]

    def _access_note(self) -> str:
        """What a scan run's summary says of a run through the compression bypass."""
        return f"scan_access={BYPASS} " if self.cfg.scan_bypass else ""

    def status(self, scan: bool = False) -> str:
        if scan and self.cfg.fault_model.model == BOTH_MODELS:
            return "\n".join(
                f"model={model} {self._campaign_status(True, campaign_type)}"
                for model, campaign_type in (
                    ("stuck_at", CAMPAIGN_TYPE_SCAN),
                    ("transition", CAMPAIGN_TYPE_SCAN_TRANSITION),
                )
            )
        return self._campaign_status(scan, self._campaign_type(scan))

    def _campaign_status(self, scan: bool, campaign_type: str) -> str:
        with self._db(scan=scan) as conn:
            campaign_id = latest_campaign_id(conn, campaign_type)
            if campaign_id is None:
                return (
                    f"top={self.cfg.top} scan_mode={str(scan).lower()} "
                    f"{self._access_note()}coverage=n/a"
                )
            data = summary(
                conn,
                campaign_id=campaign_id,
                possible_credit=self.cfg.fault_model.possible_credit,
            )
            cov = data["coverage_percent"]
            cov_text = "n/a" if cov is None else f"{cov:.3f}%"
            run = conn.execute(
                """
                SELECT atpg_terminal_reason, atpg_rounds, atpg_sat, atpg_unsat,
                       atpg_timeout, atpg_unknown, atpg_rejected_candidates,
                       atpg_generated_vectors, atpg_accepted_vectors,
                       atpg_generation_seconds, fault_simulation_seconds,
                       total_sim_seconds
                FROM runs
                WHERE campaign_id = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (campaign_id,),
            ).fetchone()
            atpg_note = ""
            if run is not None:
                atpg_seconds = float(run["atpg_generation_seconds"] or 0.0)
                fault_sim_seconds = float(run["fault_simulation_seconds"] or 0.0)
                total_sim_seconds = float(run["total_sim_seconds"] or 0.0)
                atpg_note = (
                    f" atpg_seconds={atpg_seconds:.3f}"
                    f" fault_sim_seconds={fault_sim_seconds:.3f}"
                    f" total_sim_seconds={total_sim_seconds:.3f}"
                    f" atpg_terminal={run['atpg_terminal_reason'] or 'n/a'}"
                    f" rounds={run['atpg_rounds']}"
                    f" sat={run['atpg_sat']} unsat={run['atpg_unsat']}"
                    f" timeout={run['atpg_timeout']} unknown={run['atpg_unknown']}"
                    f" rejected={run['atpg_rejected_candidates']}"
                    f" generated={run['atpg_generated_vectors']}"
                    f" accepted={run['atpg_accepted_vectors']}"
                )
            from faultflow.jtag.store import report_blocks

            jtag_blocks = report_blocks(conn, campaign_id, data)
            if jtag_blocks is not None:
                jtag, combined = jtag_blocks
                combined_cov = combined["test_coverage_percent"]
                atpg_note += (
                    f" jtag_detected={jtag['detected']}"
                    f" jtag_only={jtag['detected_only_by_jtag']}"
                    " combined_coverage="
                    + ("n/a" if combined_cov is None else f"{combined_cov:.3f}%")
                )
            return (
                f"top={self.cfg.top} scan_mode={str(scan).lower()} "
                f"{self._access_note()}coverage={cov_text} "
                f"detected={data['detected']} denominator={data['denominator']} "
                f"undetected={data['undetected']} redundant={data.get('redundant', 0)} "
                + (
                    # The X engine's possibly detected faults (none two-valued).
                    f"possible={data['possible']} "
                    f"possible_credit={data['possible_credit_percent']:g}% "
                    if data.get("possible")
                    else ""
                )
                + f"protocol_unresolved={data.get('protocol_unresolved', 0)} "
                f"compression_unresolved={data.get('compression_unresolved', 0)} "
                f"blackbox_unresolved={data.get('blackbox_unresolved', 0)} "
                f"collapsed={data['collapsed']} "
                f"excluded_blackbox={data['excluded_blackbox']} "
                f"excluded_clock={data['excluded_clock']} "
                f"excluded_reset={data['excluded_reset']} "
                f"xdomain={data.get('excluded_cross_domain', 0)}"
                + (
                    f" excluded_jtag={data['excluded_jtag']}"
                    f" hold_unresolved={data.get('hold_unresolved', 0)}"
                    if data.get("excluded_jtag") or data.get("hold_unresolved")
                    else ""
                )
                + (
                    f" excluded_wsp={data['excluded_wsp']}"
                    if data.get("excluded_wsp")
                    else ""
                )
                + atpg_note
            )
