"""Which faults an exported scan pattern detects, by the full scan protocol on the
scanned netlist: what a campaign's credits must stand up to (CLAUDE.md #24)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from faultflow.config import resolve_sim_threads
from faultflow.scan.pattern_export import scan_pattern_from_dict
from faultflow.scan.setup import setup_request
from faultflow.scan.sharing import shared_scan_inputs
from faultflow.wave.command import ScanBench
from faultflow.wave.trace import TRANSITION, Fault

PART = 63 * 8  # faults whose failing bits are asked for at once


class ProtocolGrader:
    def __init__(self, bench: ScanBench, manifest: Mapping[str, Any]) -> None:
        self._bench = bench
        chip = bench.chip
        self._scan_outs = set(chip.scan_outs)
        self._threads = resolve_sim_threads(bench.cfg.simulation.sim_threads)
        self._fixed: dict[str, Any] = {
            "clock_ports": list(chip.clocks),
            "clock_off_states": [bool(chip.clock_off.get(c, 0)) for c in chip.clocks],
            "scan_enable_port": chip.scan_enable,
            "scan_input_ports": list(chip.scan_ins),
            "scan_output_ports": list(chip.scan_outs),
            "functional_scan_inputs": shared_scan_inputs(manifest),
        }

    @staticmethod
    def _groups(
        raw: Mapping[str, Any], faults: Sequence[Fault], strict: bool
    ) -> dict[tuple[bool, bool], list[int]]:
        """The faults to simulate together, by index: whether they are transition
        faults, and whether the unload runs without them."""
        launched = raw.get("launch") == "loc"
        groups: dict[tuple[bool, bool], list[int]] = {}
        for index, fault in enumerate(faults):
            transition = fault.kind in TRANSITION
            if transition and not launched:
                continue
            own_pin = fault.at_flop_data and not transition and (launched or strict)
            groups.setdefault((transition, own_pin), []).append(index)
        return groups

    def detects(
        self, raw: Mapping[str, Any], faults: Sequence[Fault], *, strict: bool = False
    ) -> set[int]:
        """The indices of the faults the pattern detects. A transition fault needs a
        launch. ``strict``: a fault on a scan flop's data, clear or preset pin leaves
        the unload alone, as a launch-on-capture pattern always has it: where such a
        pin's net is the scan path's too, the shift would show it for the wrong
        reason."""
        return {
            index
            for (transition, own_pin), members in self._groups(
                raw, faults, strict
            ).items()
            for index, _ in self._passing(raw, faults, members, transition, own_pin)
        }

    def shows(
        self, raw: Mapping[str, Any], faults: Sequence[Fault]
    ) -> dict[int, tuple[list[str], list[tuple[str, int]]]]:
        """What each fault the pattern detects fails, by the fault's index: outputs at
        the capture, and scan outputs with the shift of the unload."""
        found = {}
        # Every bit of every fault is a lot of memory: only of the detected, in parts.
        shown = sorted(self.detects(raw, faults))
        for at in range(0, len(shown), PART):
            part = shown[at : at + PART]
            some = [faults[i] for i in part]
            for (transition, own_pin), members in self._groups(
                raw, some, False
            ).items():
                for index, lane in self._passing(
                    raw, some, members, transition, own_pin, bits=True
                ):
                    found[part[index]] = (
                        list(lane["diff_outputs"]),
                        [
                            (self._bench.chip.scan_outs[chain], shift)
                            for chain, wrong in lane["diff_unload_seqs"].items()
                            for shift, bit in enumerate(wrong)
                            if bit
                        ],
                    )
        return found

    def _passing(
        self,
        raw: Mapping[str, Any],
        faults: Sequence[Fault],
        members: list[int],
        transition: bool,
        own_pin: bool,
        bits: bool = False,
    ) -> list[tuple[int, dict[str, Any]]]:
        """The members the pattern detects and the simulator's record of each, with the
        bits that differ if asked for."""
        launched = raw.get("launch") == "loc"
        bench = self._bench
        pattern = scan_pattern_from_dict(dict(raw))
        given = pattern.capture_pi_values
        result = bench.core.simulate_scan_protocol_faults(
            str(bench.chip.json_path),
            str(bench.cell_map),
            faults=[(faults[i].net, faults[i].stuck) for i in members],
            functional_output_ports=[
                port
                for port in bench.chip.outputs
                if port in given and port not in self._scan_outs
            ],
            max_chain_length=pattern.shift_length or bench.chip.max_chain_length,
            load_seqs=pattern.load_seqs,
            capture_pi_values=given,
            shift_pi_values=dict(pattern.shift_pi_values),
            preamble_cycles=pattern.preamble_cycles,
            setup_cycles=setup_request(pattern.setup),
            active_clock_ports=list(pattern.capture_clocks or []),
            unload_mask=pattern.unload_mask or {},
            unsupported_policy=bench.policy,
            loc_two_capture=launched,
            stuck_at=launched and not transition,
            fault_free_unload=own_pin,
            sim_threads=self._threads,
            capture_diffs=bits,
            **self._fixed,
        )
        return [
            (members[int(lane["fault_index"])], lane)
            for batch in result["batches"]
            for lane in batch["lanes"]
            if lane["outcome"] == "pass"
        ]
