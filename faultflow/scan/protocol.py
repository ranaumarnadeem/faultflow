from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from faultflow.scan.atpg_view import PPI_PREFIX, PPO_PREFIX
from faultflow.scan.capture_sets import CAPTURE_SELECT_PREFIX, selected_set
from faultflow.scan.protocol_constants import load_sequence, unload_sequence
from faultflow.scan.setup import SetupCycle


def _with_clock(values: dict[str, bool], clock: str, level: bool) -> dict[str, bool]:
    out = dict(values)
    out[clock] = level
    return out


def clock_pulse_cycles(
    values: dict[str, bool],
    clock: str = "CLK",
    sample_after_edge: bool = False,
) -> list[dict[str, bool]]:
    del sample_after_edge
    return [_with_clock(values, clock, False), _with_clock(values, clock, True)]


def scan_shift_cycles(
    bits: list[bool],
    primary_inputs: dict[str, bool],
    clock: str = "CLK",
    scan_in: str = "scan_in",
    scan_enable: str = "scan_en",
) -> list[dict[str, bool]]:
    cycles: list[dict[str, bool]] = []
    for bit in bits:
        values = dict(primary_inputs)
        values[scan_in] = bit
        values[scan_enable] = True
        cycles.extend(clock_pulse_cycles(values, clock))
    return cycles


def scan_capture_cycles(
    primary_inputs: dict[str, bool],
    clock: str = "CLK",
    scan_enable: str = "scan_en",
) -> list[dict[str, bool]]:
    values = dict(primary_inputs)
    values[scan_enable] = False
    return clock_pulse_cycles(values, clock)


def scan_shift_capture_shiftout_cycles(
    shift_in_bits: list[bool],
    capture_inputs: dict[str, bool],
    shift_out_length: int,
    clock: str = "CLK",
    scan_in: str = "scan_in",
    scan_enable: str = "scan_en",
) -> list[dict[str, bool]]:
    cycles = scan_shift_cycles(
        shift_in_bits,
        capture_inputs,
        clock=clock,
        scan_in=scan_in,
        scan_enable=scan_enable,
    )
    cycles.extend(
        scan_capture_cycles(
            capture_inputs,
            clock=clock,
            scan_enable=scan_enable,
        )
    )
    cycles.extend(
        scan_shift_cycles(
            [False] * shift_out_length,
            capture_inputs,
            clock=clock,
            scan_in=scan_in,
            scan_enable=scan_enable,
        )
    )
    return cycles


def _multi_scan_inputs(
    scan_inputs: Sequence[str], values: Sequence[bool], default: bool = False
) -> dict[str, bool]:
    return {
        name: values[index] if index < len(values) else default
        for index, name in enumerate(scan_inputs)
    }


def multi_chain_scan_shift_cycles(
    chains: Sequence[Sequence[bool]],
    primary_inputs: dict[str, bool],
    clock: str = "CLK",
    scan_inputs: Sequence[str] = ("scan_in",),
    scan_enable: str = "scan_en",
) -> list[dict[str, bool]]:
    cycles: list[dict[str, bool]] = []
    depth = max((len(bits) for bits in chains), default=0)
    for offset in range(depth):
        values = dict(primary_inputs)
        values[scan_enable] = True
        values.update(
            _multi_scan_inputs(
                scan_inputs,
                [bits[offset] if offset < len(bits) else False for bits in chains],
            )
        )
        cycles.extend(clock_pulse_cycles(values, clock))
    return cycles


def multi_chain_scan_shift_capture_shiftout_cycles(
    shift_in_bits_by_chain: Sequence[Sequence[bool]],
    capture_inputs: dict[str, bool],
    shift_out_lengths: Sequence[int],
    clock: str = "CLK",
    scan_inputs: Sequence[str] = ("scan_in",),
    scan_enable: str = "scan_en",
) -> list[dict[str, bool]]:
    cycles = multi_chain_scan_shift_cycles(
        shift_in_bits_by_chain,
        capture_inputs,
        clock=clock,
        scan_inputs=scan_inputs,
        scan_enable=scan_enable,
    )
    cycles.extend(
        scan_capture_cycles(capture_inputs, clock=clock, scan_enable=scan_enable)
    )
    cycles.extend(
        multi_chain_scan_shift_cycles(
            [[False] * length for length in shift_out_lengths],
            capture_inputs,
            clock=clock,
            scan_inputs=scan_inputs,
            scan_enable=scan_enable,
        )
    )
    return cycles


@dataclass(frozen=True)
class ScanPattern:
    load_seqs: dict[int, list[bool]]
    capture_pi_values: dict[str, bool]
    expected_unload: dict[int, list[bool]]
    # (chain_id, cycle) positions of load_seqs a tester must reproduce. With
    # scan compression every position: the pattern is what the channel words
    # (channel_seqs) make the decompressor shift in (detection_pipeline.
    # _decompressed), so any words making them all are that load. None without
    # compression.
    load_care: tuple[tuple[int, int], ...] | None = None
    # Per chain, parallel to expected_unload: False where the expected bit is
    # don't-care -- a flop that captured a blackbox output's unknown value
    # (faultflow.scan.x_mask), or a SoC position no block pattern retargeted
    # there sets (faultflow.retarget) -- True where it is compared. None compares
    # every bit.
    unload_mask: dict[int, list[bool]] | None = None
    # Scan-clock pulses before the load, scan enable off and the holds applied,
    # given before every pattern's load: they settle the non-scan flops the scan
    # clock keeps clocking (a reset synchronizer: faultflow.scan.nonscan), and with
    # scan compression they arm the decompressor's reseed (at least one).
    preamble_cycles: int = 0
    # Inputs held at these values, not capture_pi_values', while the chains shift
    # (the preamble, load and unload): testing the reset, a capture may set a
    # reset input active, and it stays inactive while a real scan flop's reset
    # would wipe the load (faultflow.scan.shift_controls). Empty: none.
    shift_pi_values: dict[str, bool] = field(default_factory=dict)
    # A transition pattern's launch, between the load and the capture: "loc", a
    # functional pulse (launch on capture); "los", one more shift with scan enable
    # on and launch_scan_in's bit at each chain's scan-in (launch on shift). ""
    # for a stuck-at pattern, which captures right after the load.
    launch: str = ""
    launch_scan_in: dict[int, bool] = field(default_factory=dict)
    # With scan compression, what a tester drives on the decompressor's channels
    # while the chains load: per channel (the k-th bit of the channel port), one
    # bit per shift of the load (detection_pipeline._decompressed). A one-shot
    # decompressor takes its seed at the first shift, so its channel holds one
    # value all the load. None without compression.
    channel_seqs: dict[int, list[bool]] | None = None
    # How many shifts its load and its unload take, when it loads only some chains
    # (an IEEE 1500 wrapper's EXTEST: its wrapper chains): their longest. The
    # other chains shift as many bits, and nothing of theirs is compared. None:
    # the chip's longest chain.
    shift_length: int | None = None
    # The test setup program ([scan] test_setup, faultflow.scan.setup), applied
    # before everything else: what puts the chip in its test mode. Empty: none.
    setup: tuple[SetupCycle, ...] = ()
    # How a tester reaches the chains: "" the scan manifest's chains;
    # "WS_EXTEST" an IEEE 1500 wrapper's boundary register from WSI to WSO, the
    # chip's serial chain (faultflow.wrap.serial.serial_manifest).
    access: str = ""
    # The scan clocks its launch and capture pulse -- one capture set
    # (faultflow.scan.capture_sets); the others' flops hold their load. None:
    # every scan clock (a design with one capture set). The load and unload
    # shift every chain whatever it is.
    capture_clocks: tuple[str, ...] | None = None


def _chain_lengths(manifest: dict[str, Any]) -> dict[int, int]:
    chains = manifest.get("chains", [])
    if not isinstance(chains, list):
        return {}
    lengths: dict[int, int] = {}
    for raw in chains:
        if not isinstance(raw, dict):
            continue
        index = raw.get("index")
        length = raw.get("length")
        if isinstance(index, int) and isinstance(length, int):
            lengths[index] = length
    return lengths


def serialize_vector(
    vector: dict[str, bool],
    pseudo_port_map: dict[str, dict[str, Any]],
    manifest: dict[str, Any],
    *,
    masked_ppo_ports: frozenset[str] = frozenset(),
    masked_outputs: frozenset[str] = frozenset(),
    capture_sets: Sequence[Sequence[str]] = (),
) -> ScanPattern:
    """`masked_ppo_ports` and `masked_outputs` are the observation points a
    blackbox output's unknown value reaches (x_mask.XMask): their expected
    bits are don't-care, marked in unload_mask or left out of the output
    values carried in capture_pi_values. `capture_sets` (the view's, when more
    than one): the vector's select inputs pick the set whose clocks the pattern
    pulses (capture_clocks)."""
    lengths = _chain_lengths(manifest)
    max_chain_length = int(
        manifest.get("max_chain_length", max(lengths.values(), default=0))
    )
    load_by_chain: dict[int, dict[int, bool]] = {}
    unload_by_chain: dict[int, dict[int, bool]] = {}
    care_by_chain: dict[int, dict[int, bool]] = {}
    for entry in pseudo_port_map.values():
        chain_id = int(entry["chain_id"])
        position = int(entry["position_in_chain"])
        load_by_chain.setdefault(chain_id, {})[position] = bool(
            vector.get(str(entry["ppi_port"]), False)
        )
        ppo = entry.get("ppo_port")
        if ppo is not None:
            unload_val = bool(vector.get(str(ppo), False))
        else:
            # Inactive-domain FF: no PPO; it holds its loaded value.
            unload_val = bool(vector.get(str(entry["ppi_port"]), False))
        unload_by_chain.setdefault(chain_id, {})[position] = unload_val
        care_by_chain.setdefault(chain_id, {})[position] = (
            ppo is None or str(ppo) not in masked_ppo_ports
        )
    load_seqs: dict[int, list[bool]] = {}
    expected_unload: dict[int, list[bool]] = {}
    unload_mask: dict[int, list[bool]] = {}
    for chain_id, targets in load_by_chain.items():
        chain_length = lengths.get(chain_id, len(targets))
        padding = max_chain_length - chain_length
        if padding < 0:
            raise ValueError("chain length exceeds manifest max_chain_length")
        load_seqs[chain_id] = [
            *([False] * padding),
            *load_sequence(targets, chain_length),
        ]
    for chain_id, targets in unload_by_chain.items():
        chain_length = lengths.get(chain_id, len(targets))
        padding = max_chain_length - chain_length
        if padding < 0:
            raise ValueError("chain length exceeds manifest max_chain_length")
        expected_unload[chain_id] = [
            *unload_sequence(targets, chain_length),
            *([False] * padding),
        ]
        # Padding bits are the zeros the unload shifts in: always known.
        unload_mask[chain_id] = [
            *unload_sequence(care_by_chain[chain_id], chain_length),
            *([True] * padding),
        ]
    capture_pi_values = {
        name: bool(value)
        for name, value in vector.items()
        if not name.startswith(PPI_PREFIX)
        and not name.startswith(PPO_PREFIX)
        and not name.startswith(CAPTURE_SELECT_PREFIX)
        and name not in masked_outputs
    }
    capture_clocks = (
        tuple(capture_sets[selected_set(vector, len(capture_sets))])
        if len(capture_sets) > 1
        else None
    )
    return ScanPattern(
        load_seqs=load_seqs,
        capture_pi_values=capture_pi_values,
        expected_unload=expected_unload,
        unload_mask=(
            unload_mask
            if any(not care for bits in unload_mask.values() for care in bits)
            else None
        ),
        capture_clocks=capture_clocks,
    )
