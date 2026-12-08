from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from faultflow.config import FaultflowConfig
from faultflow.scan.cell_map import resolve_scan_cell_map
from faultflow.scan.manifest import manifest_clock_off_states, manifest_clock_ports
from faultflow.scan.protocol import ScanPattern
from faultflow.scan.setup import setup_request
from faultflow.scan.sharing import shared_scan_inputs


def reduced_protocol_matches(
    cfg: FaultflowConfig,
    manifest: dict[str, Any],
    generic_json: Path,
    pattern: ScanPattern,
    *,
    reduced_vector: dict[str, bool],
    functional_output_order: list[str],
    loc_two_capture: bool = False,
    los_two_capture: bool = False,
    los_launch_scan_in: dict[int, bool] | None = None,
    x_unknown_nets: Sequence[int] | None = None,
) -> bool:
    verify_golden_scan_protocol(
        cfg,
        manifest,
        generic_json,
        pattern,
        vector_index=0,
        fault_id=None,
        reduced_vector=reduced_vector,
        functional_output_order=functional_output_order,
        loc_two_capture=loc_two_capture,
        los_two_capture=los_two_capture,
        los_launch_scan_in=los_launch_scan_in,
        x_unknown_nets=x_unknown_nets,
    )
    return True


def verify_golden_scan_protocol(
    cfg: FaultflowConfig,
    manifest: dict[str, Any],
    generic_json: Path,
    pattern: ScanPattern,
    *,
    vector_index: int,
    fault_id: int | None,
    reduced_vector: dict[str, bool],
    functional_output_order: list[str],
    loc_two_capture: bool = False,
    los_two_capture: bool = False,
    los_launch_scan_in: dict[int, bool] | None = None,
    x_unknown_nets: Sequence[int] | None = None,
) -> None:
    """Raise RunnerError unless the scan protocol on the generic netlist gives
    the expected bits the reduced view computed. `x_unknown_nets` not None: on the
    X engine, every flop powered up unknown and those nets (an unknown blackbox's
    outputs) unknown in every cycle; an expected bit -- every one compared, not
    the pattern's don't-cares -- must then be known and equal."""
    from faultflow.runner.runner import RunnerError, _load_core

    core = _load_core()
    if core is None:
        raise RunnerError(
            "C++ extension _faultflow_core is required. "
            "Run: cmake --build build -- -j2"
        )

    clock_ports = manifest_clock_ports(manifest, generic_json, error_cls=RunnerError)
    clock_off_states = [bool(level) for level in manifest_clock_off_states(manifest)]

    scan_inputs = manifest.get("scan_inputs", [])
    scan_outputs = manifest.get("scan_outputs", [])
    if not isinstance(scan_inputs, list) or not isinstance(scan_outputs, list):
        raise RunnerError("manifest scan_inputs/scan_outputs must be lists")
    scan_input_ports = [str(name) for name in scan_inputs]
    scan_output_ports = [str(name) for name in scan_outputs]
    scan_enable = str(manifest["scan_enable"])
    max_chain_length = int(manifest.get("max_chain_length", 0))

    cell_map = resolve_scan_cell_map(cfg)
    # Its capture set's clocks alone pulse at its launch and capture.
    active_clock_ports = list(pattern.capture_clocks or [])
    if x_unknown_nets is not None:
        result = dict(
            core.simulate_scan_pattern_x(
                str(generic_json),
                str(cell_map),
                clock_ports,
                clock_off_states=clock_off_states,
                scan_enable_port=scan_enable,
                scan_input_ports=scan_input_ports,
                scan_output_ports=scan_output_ports,
                functional_output_ports=functional_output_order,
                max_chain_length=max_chain_length,
                load_seqs=pattern.load_seqs,
                capture_pi_values=pattern.capture_pi_values,
                unsupported_policy=cfg.simulation.graph_policy,
                active_clock_ports=active_clock_ports,
                blackbox_instances=list(cfg.blackbox_instances),
                preamble_cycles=pattern.preamble_cycles,
                shift_pi_values=pattern.shift_pi_values,
                setup_cycles=setup_request(pattern.setup),
                unknown_nets=list(x_unknown_nets),
                loc_two_capture=loc_two_capture,
                los_two_capture=los_two_capture,
                los_launch_scan_in=los_launch_scan_in or {},
                functional_scan_inputs=shared_scan_inputs(manifest),
            )
        )
    else:
        # The same fault-free replay on either engine ([scan] golden_engine).
        replay = (
            core.simulate_scan_pattern
            if cfg.scan.golden_engine == "scalar"
            else core.simulate_scan_pattern_bit_parallel
        )
        result = dict(
            replay(
                str(generic_json),
                str(cell_map),
                clock_ports,
                clock_off_states=clock_off_states,
                scan_enable_port=scan_enable,
                scan_input_ports=scan_input_ports,
                scan_output_ports=scan_output_ports,
                functional_output_ports=functional_output_order,
                max_chain_length=max_chain_length,
                load_seqs=pattern.load_seqs,
                capture_pi_values=pattern.capture_pi_values,
                unsupported_policy=cfg.simulation.unsupported_cells,
                blackbox_instances=list(cfg.blackbox_instances),
                loc_two_capture=loc_two_capture,
                los_two_capture=los_two_capture,
                los_launch_scan_in=los_launch_scan_in or {},
                active_clock_ports=active_clock_ports,
                preamble_cycles=pattern.preamble_cycles,
                shift_pi_values=pattern.shift_pi_values,
                setup_cycles=setup_request(pattern.setup),
                functional_scan_inputs=shared_scan_inputs(manifest),
            )
        )
    # The X engine: an unknown bit (None) matches no expected value.
    real_po_values = dict(result.get("real_po_values", {}))
    unload_raw = result.get("unload_seqs", {})
    unload_seqs = {
        int(chain_id): [None if bit is None else bool(bit) for bit in bits]
        for chain_id, bits in dict(unload_raw).items()
    }

    for port in functional_output_order:
        expected = bool(reduced_vector.get(port, False))
        found = real_po_values.get(port, False)
        actual = None if found is None else bool(found)
        if expected != actual:
            raise RunnerError(
                "golden scan protocol mismatch on functional PO "
                f"vector_index={vector_index} fault_id={fault_id} "
                f"port={port} expected={expected} actual={actual}"
            )

    # A masked bit is don't-care: a flop that captured a blackbox output's
    # unknown value (ScanPattern.unload_mask).
    unload_mask = pattern.unload_mask or {}
    for chain_id, expected_bits in pattern.expected_unload.items():
        actual_bits = unload_seqs.get(chain_id, [])
        care = unload_mask.get(chain_id, [])
        if len(actual_bits) != len(expected_bits) or any(
            actual != expected and (k >= len(care) or care[k])
            for k, (actual, expected) in enumerate(zip(actual_bits, expected_bits))
        ):
            raise RunnerError(
                "golden scan protocol mismatch on unload sequence "
                f"vector_index={vector_index} fault_id={fault_id} "
                f"chain_id={chain_id} expected={expected_bits} actual={actual_bits}"
            )
