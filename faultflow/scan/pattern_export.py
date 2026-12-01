"""JSON-safe serialization for scan patterns.

A :class:`~faultflow.scan.protocol.ScanPattern` keys its per-chain sequences by
integer chain id, but JSON object keys are always strings. These helpers convert
between the in-memory pattern and a plain JSON-serializable dict, stringifying
chain ids on the way out and restoring them on the way in. They are the bridge
between block-level ATPG (which produces ``ScanPattern`` objects) and the
SoC-level retarget step (which reads them back from disk).
"""

from __future__ import annotations

from typing import Any

from faultflow.scan.protocol import ScanPattern
from faultflow.scan.setup import setup_from_list, setup_to_list


def scan_pattern_to_dict(pattern: ScanPattern) -> dict[str, Any]:
    """Convert a ScanPattern to a JSON-serializable dict (int keys -> str)."""
    return {
        "load_seqs": {
            str(chain): [bool(b) for b in seq]
            for chain, seq in pattern.load_seqs.items()
        },
        "capture_pi_values": {
            str(port): bool(value) for port, value in pattern.capture_pi_values.items()
        },
        "expected_unload": {
            str(chain): [bool(b) for b in seq]
            for chain, seq in pattern.expected_unload.items()
        },
        "load_care": (
            [[int(chain), int(cycle)] for chain, cycle in pattern.load_care]
            if pattern.load_care is not None
            else None
        ),
        "unload_mask": (
            {
                str(chain): [bool(b) for b in seq]
                for chain, seq in pattern.unload_mask.items()
            }
            if pattern.unload_mask is not None
            else None
        ),
        **(
            {"preamble_cycles": pattern.preamble_cycles}
            if pattern.preamble_cycles
            else {}
        ),
        **(
            {
                "shift_pi_values": {
                    str(port): bool(value)
                    for port, value in pattern.shift_pi_values.items()
                }
            }
            if pattern.shift_pi_values
            else {}
        ),
        **({"launch": pattern.launch} if pattern.launch else {}),
        **(
            {
                "launch_scan_in": {
                    str(chain): bool(bit)
                    for chain, bit in pattern.launch_scan_in.items()
                }
            }
            if pattern.launch_scan_in
            else {}
        ),
        **(
            {
                "channel_seqs": {
                    str(channel): [bool(b) for b in seq]
                    for channel, seq in pattern.channel_seqs.items()
                }
            }
            if pattern.channel_seqs is not None
            else {}
        ),
        **(
            {"shift_length": pattern.shift_length}
            if pattern.shift_length is not None
            else {}
        ),
        **({"setup": setup_to_list(pattern.setup)} if pattern.setup else {}),
        **({"access": pattern.access} if pattern.access else {}),
        **(
            {"capture_clocks": list(pattern.capture_clocks)}
            if pattern.capture_clocks is not None
            else {}
        ),
    }


def scan_pattern_from_dict(data: dict[str, Any]) -> ScanPattern:
    """Restore a ScanPattern from :func:`scan_pattern_to_dict` output (str -> int)."""

    def _int_keyed(raw: dict[str, Any]) -> dict[int, list[bool]]:
        return {int(chain): [bool(b) for b in seq] for chain, seq in raw.items()}

    load_care = data.get("load_care")
    unload_mask = data.get("unload_mask")
    return ScanPattern(
        load_seqs=_int_keyed(data["load_seqs"]),
        capture_pi_values={
            str(port): bool(value) for port, value in data["capture_pi_values"].items()
        },
        expected_unload=_int_keyed(data["expected_unload"]),
        load_care=(
            tuple((int(chain), int(cycle)) for chain, cycle in load_care)
            if load_care is not None
            else None
        ),
        unload_mask=_int_keyed(unload_mask) if unload_mask is not None else None,
        preamble_cycles=int(data.get("preamble_cycles", 0)),
        shift_pi_values={
            str(port): bool(value)
            for port, value in data.get("shift_pi_values", {}).items()
        },
        launch=str(data.get("launch", "")),
        launch_scan_in={
            int(chain): bool(bit)
            for chain, bit in data.get("launch_scan_in", {}).items()
        },
        channel_seqs=(
            _int_keyed(data["channel_seqs"])
            if data.get("channel_seqs") is not None
            else None
        ),
        shift_length=(
            int(data["shift_length"]) if data.get("shift_length") is not None else None
        ),
        setup=setup_from_list(data.get("setup", []), "pattern setup"),
        access=str(data.get("access", "")),
        capture_clocks=(
            tuple(str(clock) for clock in data["capture_clocks"])
            if data.get("capture_clocks") is not None
            else None
        ),
    )
