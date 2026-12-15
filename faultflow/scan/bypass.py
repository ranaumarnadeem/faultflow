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

from typing import Any, Mapping

from faultflow.scan.errors import ScanError
from faultflow.scan.sharing import shared_scan_inputs

# A bypass pattern's ``access``.
BYPASS = "bypass"


def _entry(manifest: Mapping[str, Any], key: str) -> dict[str, Any]:
    entry = manifest.get(key)
    return entry if isinstance(entry, dict) and entry.get("enabled") else {}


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
