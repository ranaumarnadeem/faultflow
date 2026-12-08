"""Scan on functional pins ([scan] share_scan_in, share_scan_out, share_scan_enable).

A chain loads through a functional input pin: its first flop's scan-in reads the pin's
net, beside the logic that reads it. It unloads through a functional output pin: a mux
passes the chain's last Q while the scan enable is on, the logic's value otherwise --
on the core side of the pin's boundary-scan mode mux where there is one, so a board
test still drives the pin. The scan enable is a pin too, gated with the test mode
([scan] test_mode_port: an input the test holds at 1, or a net a test setup program
sets, such as a test-access TDR's), so in function the chains never shift.

With scan compression, the listed inputs are the decompressor's channels (channel k on
pin k), and with compaction the listed outputs show the compactor's: the chains keep
ports of their own, which scan-compress and scan-compact turn into wires. The
compactor drives each output's mux through a one-bit input stitching adds for it. With
the compression bypass the pins are also each chain's plain head and end (chain i on
pin i).

The manifest's ``shared`` block records it. What each side then does with a shared pin:
the ATPG view and a capture treat a shared input as the functional input it is and hold
the shared scan enable at 0; the pin's own net and the wires into the scan path are
the chain test's, the rest of its logic scan ATPG's.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from faultflow.scan.errors import ScanError

# What the two cells stitching adds are tagged with.
SHARED_ATTR = "faultflow_shared_scan"
SE_GATE = "$sharedse_gate"
TAIL_MUX = "$sharedso_mux_{index}"
# The input a compactor's wrapper drives the mux of shared output `index` through.
MUX_INPUT = "scan_shared_so_{index}"

_BIT = re.compile(r"^(?P<name>.+)\[(?P<index>\d+)\]$")


@dataclass(frozen=True)
class PinSharing:
    """The pin bits ("name" or "name[i]") the scan path shares, chain 0 first."""

    scan_inputs: tuple[str, ...] = ()
    scan_outputs: tuple[str, ...] = ()
    scan_enable: str = ""
    # Scan compression's and compaction's channels, 0 without: the listed pins
    # then carry the composed chip's channels, not the chains.
    input_channels: int = 0
    output_channels: int = 0
    # The compression bypass: the pins are each chain's plain head and end too.
    bypass: bool = False

    def __bool__(self) -> bool:
        return bool(self.scan_inputs or self.scan_outputs or self.scan_enable)

    def _wanted(self, channels: int, chains: int) -> int:
        """The pins one side takes: one per chain, or with channels one per channel
        -- and per chain too with the bypass."""
        if not channels:
            return chains
        return max(channels, chains if self.bypass else 0)

    def heads(self, chains: int) -> tuple[str, ...]:
        """The pins the chains load through directly."""
        return () if self.input_channels else self.scan_inputs[:chains]

    def tails(self, chains: int) -> tuple[str, ...]:
        """The pins the chains unload through directly."""
        return () if self.output_channels else self.scan_outputs[:chains]

    def channel_inputs(self, chains: int) -> tuple[str, ...]:
        """The pins a decompressor (and its bypass) reads."""
        if not self.input_channels:
            return ()
        return self.scan_inputs[: self._wanted(self.input_channels, chains)]

    def channel_outputs(self, chains: int) -> tuple[str, ...]:
        """The pins a compactor (and its bypass) drives."""
        if not self.output_channels:
            return ()
        return self.scan_outputs[: self._wanted(self.output_channels, chains)]


def pin_sharing(cfg: Any) -> PinSharing:
    """What the configuration shares: [scan] share_*, and what [compression] and
    [compaction] make the pins carry."""
    scan, compression, compaction = cfg.scan, cfg.compression, cfg.compaction
    bypass = bool(compression.enabled and compression.bypass)
    if scan.share_scan_out and compaction.enabled and compaction.bypass and not bypass:
        raise ScanError(
            "[compaction] bypass alone doesn't combine with [scan] share_scan_out: "
            "a pin can't show the compactor's channel and its chain's end with nothing "
            "to choose; use [compression] bypass, whose pin chooses"
        )
    return PinSharing(
        scan.share_scan_in,
        scan.share_scan_out,
        scan.share_scan_enable,
        input_channels=compression.channels if compression.enabled else 0,
        output_channels=compaction.channels if compaction.enabled else 0,
        bypass=bypass,
    )


def shared_scan_inputs(manifest: Mapping[str, Any]) -> list[str]:
    """The scan inputs that are functional inputs too: the capture drives them."""
    shared = manifest.get("shared")
    if not isinstance(shared, dict):
        return []
    return [str(pin) for pin in shared.get("scan_inputs", [])]


def pin_location(module: Mapping[str, Any], pin: str) -> tuple[str, int] | None:
    """The port and position ``pin`` names, or None. A port named ``pin`` itself
    must be one bit wide."""
    ports = module.get("ports", {})
    whole = ports.get(pin)
    if whole is not None:
        return (pin, 0) if len(whole.get("bits", [])) == 1 else None
    match = _BIT.match(pin)
    if match is None:
        return None
    port = ports.get(match["name"])
    index = int(match["index"])
    if port is None or index >= len(port.get("bits", [])):
        return None
    return match["name"], index


def pin_bit(module: Mapping[str, Any], pin: str, direction: str) -> int:
    """The net of pin bit ``pin``, which must be of ``direction``."""
    found = pin_location(module, pin)
    if found is None:
        raise ScanError(f"{pin} is not a pin bit of the design (name or name[i])")
    name, index = found
    port = module["ports"][name]
    if port.get("direction") != direction:
        raise ScanError(f"{pin} is not an {direction} of the design")
    bit = port["bits"][index]
    if not isinstance(bit, int):
        raise ScanError(f"{pin} is tied to a constant")
    return bit


def check_sharing(
    module: Mapping[str, Any],
    sharing: PinSharing,
    chains: int,
    clock_nets: set[int],
    control_nets: set[int],
) -> None:
    """Refuse pins that can't be shared: not a pin of the right direction, a clock
    or an async control, listed twice, or too few for what they carry."""
    for role, pins, channels in (
        ("share_scan_in", sharing.scan_inputs, sharing.input_channels),
        ("share_scan_out", sharing.scan_outputs, sharing.output_channels),
    ):
        wanted = sharing._wanted(channels, chains)
        if not pins or len(pins) >= wanted:
            continue
        if not channels:
            raise ScanError(
                f"[scan] {role} names {len(pins)} pin(s) for {chains} chains; name "
                "one per chain, or fewer chains"
            )
        each = f", and the bypass's {chains} chains" if sharing.bypass else ""
        raise ScanError(
            f"[scan] {role} names {len(pins)} pin(s) for {channels} channel(s){each}; "
            f"name at least {wanted}"
        )
    used: list[tuple[str, str, str]] = [
        *(("share_scan_in", pin, "input") for pin in sharing.scan_inputs),
        *(("share_scan_out", pin, "output") for pin in sharing.scan_outputs),
    ]
    if sharing.scan_enable:
        used.append(("share_scan_enable", sharing.scan_enable, "input"))
    seen: set[str] = set()
    for role, pin, direction in used:
        if pin in seen:
            raise ScanError(f"[scan] {role}: {pin} is listed twice")
        seen.add(pin)
        net = pin_bit(module, pin, direction)
        if direction == "input" and net in clock_nets:
            raise ScanError(f"[scan] {role}: {pin} is a clock; scan can't share it")
        if direction == "input" and net in control_nets:
            raise ScanError(
                f"[scan] {role}: {pin} is a clear or preset of scan flops; scan "
                "can't share it"
            )


def mode_mux_readers(module: Mapping[str, Any], net: int) -> list[tuple[str, str, int]]:
    """The pins of boundary-scan mode muxes reading ``net``: (cell, pin, position)."""
    found = []
    for name, cell in module.get("cells", {}).items():
        instance = name.split("__", 1)[0]
        if not re.match(r"^warptap_bsr_\d+_mode$", instance):
            continue
        for pin, bits in cell.get("connections", {}).items():
            found += [(name, pin, k) for k, bit in enumerate(bits) if bit == net]
    return found
