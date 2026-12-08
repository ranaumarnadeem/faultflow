from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Collection, Mapping, Sequence

from faultflow.coverage.site_key import SiteProvenance, canonical_site_key
from faultflow.scan.sharing import pin_bit


def build_site_key_index(
    core: Any,
    json_path: str | Path,
    cell_map_path: str | Path,
    unsupported: str,
    blackbox_instances: Sequence[str] = (),
) -> dict[str, int]:
    rows = core.list_site_keys(
        str(json_path), str(cell_map_path), unsupported, list(blackbox_instances)
    )
    return {str(row["site_key"]): int(row["compiled_net_index"]) for row in rows}


def fault_type_to_sa_code(fault_type: str) -> int:
    if fault_type == "sa0":
        return 0
    if fault_type == "sa1":
        return 1
    raise ValueError(f"unexpected fault_type {fault_type!r}; expected 'sa0' or 'sa1'")


def _rows_by_key(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(row["site_key"]): dict(row) for row in rows}


def _compiled_by_stem_yid(rows: list[dict[str, Any]]) -> dict[int, int]:
    return {
        int(row["yosys_net_id"]): int(row["compiled_net_index"])
        for row in rows
        if str(row["kind"]) == "stem"
    }


@dataclass(frozen=True)
class _SharedPath:
    """The scan path's sites on functional pins (faultflow.scan.sharing)."""

    inputs: frozenset[str] = frozenset()  # shared scan-in pins
    enable_net: int | None = None  # the core's scan enable, a shared one's gate
    stems: Mapping[int, str] = field(default_factory=dict)  # net -> exclusion
    # (consumer, pin) -> exclusion
    branches: Mapping[tuple[str, str], str] = field(default_factory=dict)


def _readers(module: Mapping[str, Any], net: int) -> int:
    """The places `net` is read: cell input pins and output port bits."""
    count = 0
    for cell in module.get("cells", {}).values():
        directions = cell.get("port_directions", {})
        for pin, bits in cell.get("connections", {}).items():
            if directions.get(pin) != "output":
                count += sum(1 for bit in bits if bit == net)
    for port in module.get("ports", {}).values():
        if port.get("direction") == "output":
            count += sum(1 for bit in port.get("bits", []) if bit == net)
    return count


def _shared_path(module: Mapping[str, Any], manifest: Mapping[str, Any]) -> _SharedPath:
    shared = manifest.get("shared")
    if not isinstance(shared, dict):
        return _SharedPath()
    cells = module.get("cells", {})
    stems: dict[int, str] = {}
    branches: dict[tuple[str, str], str] = {}
    inputs = frozenset(str(p) for p in shared.get("scan_inputs", []))
    for chain in manifest.get("chains", []):
        if str(chain.get("scan_in")) in inputs:
            stems[pin_bit(module, str(chain["scan_in"]), "input")] = "scan_chain"
            branches[(str(chain["cells"][0]), "SDI")] = "scan_chain"
        mux = shared.get("scan_outputs", {}).get(str(chain.get("scan_out")))
        for pin, bits in cells.get(mux, {}).get("connections", {}).items():
            if bits == [chain.get("scan_out_net")]:
                branches[(str(mux), pin)] = "scan_chain"
    # A decompressor's channel pins: where the chip's logic reads one in more than
    # one place, the pin's own net is the chain test's too -- a fault on it spoils
    # the load, which the grade of the core takes as it should be.
    for pin in shared.get("channel_inputs", []):
        net = pin_bit(module, str(pin), "input")
        if _readers(module, net) > 1:
            stems[net] = "scan_chain"
    # What a compactor drives the muxes of shared outputs through.
    for output in shared.get("channel_outputs", []):
        driven = pin_bit(module, str(output["input"]), "input")
        stems[driven] = "scan_chain"
        for pin, bits in cells.get(output["mux"], {}).get("connections", {}).items():
            if bits == [driven]:
                branches[(str(output["mux"]), pin)] = "scan_chain"
    enable_net = None
    record = shared.get("scan_enable")
    if record:
        stems[pin_bit(module, str(record["pin"]), "input")] = "scan_internal"
        gate = cells[record["gate"]]
        directions = gate.get("port_directions", {})
        for pin, bits in gate.get("connections", {}).items():
            if directions.get(pin) == "output":
                enable_net = int(bits[0])
            else:
                branches[(str(record["gate"]), pin)] = "scan_internal"
    return _SharedPath(inputs, enable_net, stems, branches)


def build_scan_execution_map(
    core: Any,
    generic_json_path: str | Path,
    reduced_json_path: str | Path,
    generic_cell_map: str | Path,
    reduced_cell_map: str | Path,
    unsupported: str,
    pseudo_port_map: dict[str, dict[str, Any]],
    manifest: Mapping[str, Any],
    blackbox_instances: Sequence[str] = (),
    clock_nets: Collection[int] = (),
) -> tuple[dict[str, int], dict[str, str]]:
    # `blackbox_instances` are the GENERIC netlist's: the reduced view models
    # them opaque (atpg_view._model_blackboxes_opaque) and contains none.
    # `clock_nets`: nets on the scan flops' clock paths (the manifest's
    # clock_paths), clock nets whatever the core tagged (Policy 3).
    generic_rows: list[dict[str, Any]] = list(
        core.list_site_keys(
            str(generic_json_path),
            str(generic_cell_map),
            unsupported,
            list(blackbox_instances),
        )
    )
    reduced_rows: list[dict[str, Any]] = list(
        core.list_site_keys(str(reduced_json_path), str(reduced_cell_map), unsupported)
    )
    reduced_by_key = _rows_by_key(reduced_rows)
    reduced_stems = _compiled_by_stem_yid(reduced_rows)
    # View nets that fan out (their readers get branch sites), and view nets an
    # output port observes: a stem stands for one reader's branch only when
    # its net is neither.
    reduced_fanout_yids = {
        int(row["yosys_net_id"]) for row in reduced_rows if str(row["kind"]) == "branch"
    }
    reduced_data: dict[str, Any] = json.loads(
        Path(reduced_json_path).read_text(encoding="utf-8")
    )
    reduced_output_yids = {
        bit
        for port in reduced_data["modules"][str(manifest["top"])]
        .get("ports", {})
        .values()
        if isinstance(port, dict) and port.get("direction") == "output"
        for bit in port.get("bits", [])
        if isinstance(bit, int)
    }
    execution: dict[str, int] = {}
    exclusions: dict[str, str] = {}
    clock_yids = set(clock_nets)

    q_boundaries: dict[int, dict[str, Any]] = {}
    d_boundaries: dict[str, int] = {}
    # Async control (RESET_B/SET_B) branch site -> reduced-view observe net.
    # The scan FF cell is removed from the reduced view (replaced by the capture
    # mux), so its control-pin branch fault has no direct reduced consumer; it is
    # graded at the dedicated control branch-buffer net the mux reads.
    control_boundaries: dict[str, int] = {}
    scan_instances: set[str] = set()
    for instance, entry in pseudo_port_map.items():
        scan_instances.add(instance)
        boundary = dict(entry["boundary"])
        q_yid = int(str(boundary["q_stem_site_key"]).split(":")[1])
        q_boundaries[q_yid] = entry
        d_boundaries[str(boundary["d_boundary_site_key"])] = int(
            boundary["d_observe_net_id"]
        )
        if boundary.get("control_boundary_site_key") is not None:
            control_boundaries[str(boundary["control_boundary_site_key"])] = int(
                boundary["control_observe_net_id"]
            )

    generic_data: dict[str, Any] = json.loads(
        Path(generic_json_path).read_text(encoding="utf-8")
    )
    module = generic_data["modules"][str(manifest["top"])]
    # A WS_EXTEST manifest (faultflow.wrap.serial) shifts through WSI and ShiftWR;
    # the chip's parallel scan inputs and scan enable, which it holds, are its scan
    # path still.
    raw_serial = manifest.get("serial")
    serial: dict[str, Any] = raw_serial if isinstance(raw_serial, dict) else {}
    # Scan on functional pins (faultflow.scan.sharing): a shared pin's own net is
    # the chain test's, as a scan port's is, but the wires from it into the logic
    # are graded; only those into the scan path are excluded with it.
    path = _shared_path(module, manifest)
    scan_chain_yids: set[int] = set()
    for name in [
        str(value)
        for value in [
            *manifest.get("scan_inputs", []),
            *serial.get("parallel_scan_inputs", []),
        ]
        if str(value) not in path.inputs
    ]:
        port = module.get("ports", {}).get(name, {})
        scan_chain_yids.update(
            bit for bit in port.get("bits", []) if isinstance(bit, int)
        )
    scan_internal_yids: set[int] = set()
    enables = [str(manifest["scan_enable"])]
    if serial.get("parallel_scan_enable"):
        enables.append(str(serial["parallel_scan_enable"]))
    if path.enable_net is not None:
        enables = enables[1:]
        scan_internal_yids.add(path.enable_net)
    for name in enables:
        port = module.get("ports", {}).get(name, {})
        scan_internal_yids.update(
            bit for bit in port.get("bits", []) if isinstance(bit, int)
        )

    for raw_row in generic_rows:
        row = dict(raw_row)
        key = str(row["site_key"])
        yid = int(row["yosys_net_id"])
        kind = str(row["kind"])
        if yid in clock_yids:
            exclusions[key] = "clock"
            continue
        if kind == "stem" and yid in path.stems:
            exclusions[key] = path.stems[yid]
            continue
        consumer = (str(row.get("consumer_instance", "")), str(row.get("input_pin")))
        if kind == "branch" and consumer in path.branches:
            exclusions[key] = path.branches[consumer]
            continue
        if yid in scan_chain_yids:
            exclusions[key] = "scan_chain"
            continue
        if yid in scan_internal_yids:
            exclusions[key] = "scan_internal"
            continue
        if (
            kind == "branch"
            and str(row.get("consumer_instance", "")) in scan_instances
            and str(row.get("input_pin", "")) in ("SDI", "SE")
        ):
            # A scan flop's own scan pins, whatever drives them -- the scan
            # enable port, or an IEEE 1500 WSP's gate beside it (wrap.wsp).
            exclusions[key] = "scan_internal"
            continue
        direct = reduced_by_key.get(key)
        if direct is not None:
            execution[key] = int(direct["compiled_net_index"])
            continue
        # A branch into a removed scan flop's D or async control: graded where
        # that flop's capture reads it. Before the Q block: the branch's net may
        # be another scan flop's Q.
        if kind == "branch":
            observe_yid = d_boundaries.get(key, control_boundaries.get(key))
            if observe_yid is not None:
                if observe_yid in reduced_stems:
                    execution[key] = reduced_stems[observe_yid]
                continue
        q_entry = q_boundaries.get(yid)
        if q_entry is not None:
            if kind == "stem":
                ppi_yid = int(q_entry["ppi_net_id"])
                if ppi_yid in reduced_stems:
                    execution[key] = reduced_stems[ppi_yid]
                continue
            # The flop's readers read its PPI, or an async flop's control mux.
            q_drive_yid = int(q_entry["q_drive_net_id"])
            translated = canonical_site_key(
                SiteProvenance(
                    yosys_net_id=q_drive_yid,
                    kind="branch",
                    consumer_instance=str(row["consumer_instance"]),
                    input_pin=str(row["input_pin"]),
                )
            )
            translated_row = reduced_by_key.get(translated)
            if translated_row is not None:
                execution[key] = int(translated_row["compiled_net_index"])
            elif (
                q_drive_yid in reduced_stems
                and q_drive_yid not in reduced_fanout_yids
                and q_drive_yid not in reduced_output_yids
            ):
                # Without the scan-in the view dropped, this reader is the
                # net's only observer: its stem is the branch. Otherwise the
                # site stays unmapped, and apply_scan_execution_map says so.
                execution[key] = reduced_stems[q_drive_yid]
            continue

    return execution, exclusions


def apply_scan_execution_map(
    conn: sqlite3.Connection,
    campaign_id: int,
    execution: dict[str, int],
    exclusions: dict[str, str],
    *,
    jtag_sites: set[str] | frozenset[str] = frozenset(),
    jtag_faults: frozenset[tuple[str, str]] = frozenset(),
    reset_sites: set[str] | frozenset[str] = frozenset(),
    decoupled_faults: frozenset[tuple[str, str]] = frozenset(),
    wsp_sites: set[str] | frozenset[str] = frozenset(),
    observed_pin_sites: set[str] | frozenset[str] = frozenset(),
) -> None:
    """Write the view site of every fault ATPG grades and the exclusion of every
    fault it doesn't. ``reset_sites`` (both faults of each site: a settled non-scan
    flop's, scan/nonscan.py) are reset faults; ``wsp_sites`` (both faults of each
    site: an IEEE 1500 WSP's, wrap.wsp) are left to the WSP's own test, before
    JTAG takes any; ``jtag_sites`` (both faults of each
    site) and ``jtag_faults`` ((site key, "sa0"/"sa1") pairs) are left to JTAG;
    ``decoupled_faults`` (pairs too) to the other IEEE 1500 wrapper test mode
    (faultflow.wrap.sides). Each tags only an uncollapsed fault nothing else
    excludes, so it is counted once -- but ``observed_pin_sites`` (a boundary
    register's observation of a clock or reset pin) go to JTAG from the clock or
    reset category too."""
    conn.execute(
        "UPDATE faults SET atpg_compiled_net_index = NULL WHERE campaign_id = ?",
        (campaign_id,),
    )
    conn.executemany(
        """
        UPDATE faults
        SET atpg_compiled_net_index = ?
        WHERE campaign_id = ? AND fault_site_key = ?
        """,
        [
            (compiled_index, campaign_id, key)
            for key, compiled_index in execution.items()
        ],
    )
    # A collapsed fault is counted as collapsed, and only so: one on the scan
    # enable, say, folded into the gate an IEEE 1500 WSP reads it with.
    conn.executemany(
        """
        UPDATE faults
        SET exclusion = ?, excluded = ?, status = 'excluded',
            atpg_compiled_net_index = NULL
        WHERE campaign_id = ? AND fault_site_key = ? AND collapsed_into IS NULL
        """,
        [
            (exclusion, exclusion, campaign_id, key)
            for key, exclusion in exclusions.items()
        ],
    )
    conn.executemany(
        """
        UPDATE faults
        SET exclusion = 'reset', excluded = 'reset', status = 'excluded',
            atpg_compiled_net_index = NULL
        WHERE campaign_id = ? AND fault_site_key = ?
          AND exclusion = 'none' AND collapsed_into IS NULL
        """,
        [(campaign_id, key) for key in sorted(reset_sites)],
    )
    conn.executemany(
        """
        UPDATE faults
        SET exclusion = 'wsp', excluded = 'wsp', status = 'excluded',
            atpg_compiled_net_index = NULL
        WHERE campaign_id = ? AND fault_site_key = ?
          AND exclusion = 'none' AND collapsed_into IS NULL
        """,
        [(campaign_id, key) for key in sorted(wsp_sites)],
    )
    jtag_update = """
        UPDATE faults
        SET exclusion = 'jtag', excluded = 'jtag', status = 'excluded',
            atpg_compiled_net_index = NULL
        WHERE campaign_id = ? AND fault_site_key = ?
          AND exclusion = 'none' AND collapsed_into IS NULL
        """
    conn.executemany(jtag_update, [(campaign_id, key) for key in sorted(jtag_sites)])
    conn.executemany(
        jtag_update + " AND lower(fault_type) = ?",
        [(campaign_id, key, fault_type) for key, fault_type in sorted(jtag_faults)],
    )
    conn.executemany(
        """
        UPDATE faults
        SET exclusion = 'jtag', excluded = 'jtag', status = 'excluded',
            atpg_compiled_net_index = NULL
        WHERE campaign_id = ? AND fault_site_key = ?
          AND exclusion IN ('none', 'clock', 'reset') AND collapsed_into IS NULL
        """,
        [(campaign_id, key) for key in sorted(observed_pin_sites)],
    )
    conn.executemany(
        """
        UPDATE faults
        SET exclusion = 'wbr_decoupled', excluded = 'wbr_decoupled',
            status = 'excluded', atpg_compiled_net_index = NULL
        WHERE campaign_id = ? AND fault_site_key = ? AND lower(fault_type) = ?
          AND exclusion = 'none' AND collapsed_into IS NULL
        """,
        [(campaign_id, key, ftype) for key, ftype in sorted(decoupled_faults)],
    )
    missing = conn.execute(
        """
        SELECT fault_site_key
        FROM faults
        WHERE campaign_id = ?
          AND exclusion = 'none'
          AND collapsed_into IS NULL
          AND atpg_compiled_net_index IS NULL
        ORDER BY fault_site_key
        LIMIT 1
        """,
        (campaign_id,),
    ).fetchone()
    if missing is not None:
        raise RuntimeError(
            "boundary_map_missing: scan ATPG execution mapping missing for "
            f"canonical site {missing['fault_site_key']}"
        )
    conn.commit()


def mark_blackbox_unresolved(
    conn: sqlite3.Connection, campaign_id: int, faults: frozenset[tuple[str, str]]
) -> int:
    """Mark each (site key, "sa0"/"sa1") of ``faults`` blackbox_unresolved before
    any test is graded: no test may credit it, since its effect lets an unknown
    value in. Only a fault ATPG would grade -- uncollapsed, excluded by nothing,
    not detected. How many it marked."""
    before = conn.total_changes
    conn.executemany(
        """
        UPDATE faults SET blackbox_unresolved = 1
        WHERE campaign_id = ? AND fault_site_key = ? AND lower(fault_type) = ?
          AND exclusion = 'none' AND collapsed_into IS NULL
          AND status != 'detected'
        """,
        [(campaign_id, key, ftype) for key, ftype in sorted(faults)],
    )
    conn.commit()
    return conn.total_changes - before
