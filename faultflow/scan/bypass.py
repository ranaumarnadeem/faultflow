"""The compression bypass as a tester uses it: the composed chip's plain view.

With ``[compression] bypass`` every chain has a plain input at its head, which it loads
from while the bypass pin is 1, and (with a compactor) a plain output at its tail;
``[compaction] bypass`` alone gives the tails, always visible. Through these ports the
chip is the scanned design, so the patterns of an uncompressed scan test apply to it as
they are (``ff.py sim --scan --bypass``). They carry ``access: bypass``, and
:func:`bypass_manifest` is the manifest they are applied with: the chip's, and beside it
each chain's plain pins and what holds the bypass pin
(``faultflow.scan.tester_program.PLAIN_ACCESS``)."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any, Mapping

from faultflow.control_trace import Netlist
from faultflow.scan.errors import ScanError
from faultflow.scan.sharing import shared_scan_inputs

# A bypass pattern's ``access``.
BYPASS = "bypass"


def _entry(manifest: Mapping[str, Any], key: str) -> dict[str, Any]:
    entry = manifest.get(key)
    return entry if isinstance(entry, dict) and entry.get("enabled") else {}


def select_behind_tap(manifest: Mapping[str, Any]) -> str | None:
    """The bypass port when it is a control behind the TAP, an output of the core and
    no pin of the chip; None for a pin, or without a bypass."""
    compression = _entry(manifest, "compression")
    if not compression.get("core_select"):
        return None
    return str(compression["bypass"]["select"])


def core_select(
    module: Mapping[str, Any],
    cell_map: Mapping[str, Any],
    port: str,
    nonscan: Collection[str],
) -> tuple[str, str] | None:
    """The (cell, output pin) of the scanned core that drives its output port `port`,
    when `port` is one -- a control behind the TAP (mbist-insert's ``export``) --
    or None when it is no output of the core. ScanError for any other output, which the
    composed chip would lose: the cell must be one of the `nonscan` flops, as a TDR
    is, and the port one bit."""
    found = module.get("ports", {}).get(port)
    if found is None or found.get("direction") != "output":
        return None
    bits = found.get("bits", [])
    if len(bits) == 1 and isinstance(bits[0], int):
        driver = Netlist(module, cell_map).drivers.get(bits[0])
        if driver is not None and driver[0] in nonscan:
            return str(driver[0]), str(driver[1])
    raise ScanError(
        f"[compression] bypass_port: {port} is an output of the design, but no control "
        "behind its TAP: one bit a TDR drives (mbist-insert's export)"
    )


def check_select_program(
    manifest: Mapping[str, Any],
    module: Mapping[str, Any],
    cell_map: Mapping[str, Any],
    programmed: Mapping[int, int],
    wanted: int,
) -> None:
    """With the bypass behind the TAP: refuse a run whose test setup program doesn't
    leave it at `wanted` (0 through the decompressor, 1 in bypass). `programmed`: each
    net a programmed non-scan flop drives, and its value (scan.nonscan)."""
    port = select_behind_tap(manifest)
    if port is None:
        return
    key = "[compression] bypass_setup" if wanted else "[scan] test_setup"
    bit = module["ports"][port]["bits"][0]
    trace = Netlist(module, cell_map).trace(bit, "", port)
    source = trace.steps[-1][0] if trace.steps else None
    value = programmed.get(source) if source is not None else None
    if value is None:
        raise ScanError(
            f"the test setup program ({key}) doesn't set {port}, the compression "
            "bypass behind the TAP: nothing says whether the chains load through the "
            "decompressor"
        )
    value = trace.value_at_pin(value)
    if value != wanted:
        raise ScanError(
            f"the test setup program ({key}) leaves {port} at {value}; a run "
            + ("through the bypass" if wanted else "through the decompressor")
            + f" needs it at {wanted}"
        )


def bypass_manifest(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """The manifest a tester applies the composed chip's bypass patterns with, or
    ScanError when the chip has no plain port at a chain's head or tail."""
    from faultflow.scan.tester_program import PLAIN_ACCESS

    compression = _entry(manifest, "compression")
    compaction = _entry(manifest, "compaction")
    if not compression and not compaction:
        raise ScanError(
            "the chip has no scan compression or compaction to bypass: its patterns "
            "load the chains through their own pins already (leave out the bypass)"
        )
    scan_inputs = [str(port) for port in manifest["scan_inputs"]]
    scan_outputs = [str(port) for port in manifest["scan_outputs"]]
    # Scan-in pins that are functional inputs too: the capture drives them.
    access: dict[str, Any] = {"functional_inputs": shared_scan_inputs(manifest)}
    if compression:
        bypass = compression.get("bypass")
        if not isinstance(bypass, dict):
            raise ScanError(
                "the chip's decompressor has no bypass: set [compression] bypass = "
                "true and run ff.py scan-compress again (and scan-compact)"
            )
        heads = bypass["heads"]
        scan_inputs = [str(heads[port]) for port in scan_inputs]
        access["functional_inputs"] += [
            str(pin) for pin in compression.get("channel_pins", [])
        ]
        # A pin of its own is 1 all along; a functional one only while the chains
        # shift, the pattern's own value on it in the capture.
        # A control behind the TAP is no pin: the patterns' setup program sets it.
        if not compression.get("core_select"):
            key = "shift_held" if compression.get("shared_select") else "held"
            access[key] = {str(bypass["select"]): 1}
    if compaction:
        shared = [str(pin) for pin in compaction.get("pins", [])]
        tails = compaction.get("bypass_tails") or {}
        if shared and compression and len(shared) >= len(scan_outputs):
            # Scan on functional pins: chain i ends on the i-th shared pin.
            scan_outputs = shared[: len(scan_outputs)]
        elif all(port in tails for port in scan_outputs):
            scan_outputs = [str(tails[port]) for port in scan_outputs]
        else:
            raise ScanError(
                "the chip's compactor has no bypass: set [compaction] bypass = true "
                "and run ff.py scan-compact again"
            )
    access.update(scan_inputs=scan_inputs, scan_outputs=scan_outputs)
    return {**manifest, PLAIN_ACCESS: access}
