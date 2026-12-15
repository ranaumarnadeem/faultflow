"""ff.py insert-tap / Tcl insert_tap: mbist-insert for a chip without memories to test,
from flags instead of an insertion file -- a TAP, static controls behind it, a
boundary-scan register."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from faultflow.command_args import pairs, tap_spec
from faultflow.config import ConfigError


def insertion_file(args: argparse.Namespace) -> dict[str, Any]:
    """The insertion file the flags stand for."""
    if not args.source:
        raise ConfigError("insert-tap needs the chip's Verilog (--source)")
    boundary: bool | dict[str, list[str]] = args.boundary_scan
    if args.boundary_clock or args.boundary_exclude:
        boundary = {"clocks": args.boundary_clock, "exclude": args.boundary_exclude}
    try:
        data: dict[str, Any] = {
            "design": {
                "sources": [str(p.resolve()) for p in args.source],
                "libs": [str(p.resolve()) for p in args.lib],
                "include_dirs": [str(p.resolve()) for p in args.include_dir],
                "defines": args.define,
            },
            **tap_spec(args),
        }
        controls = pairs(args.control, "--control")
        exported = pairs(args.export_control, "--export-control")
    except ValueError as exc:
        raise ConfigError(f"insert-tap: {exc}") from None
    if controls or exported:
        data["controls"] = [
            *({"port": p, "value": v} for p, v in controls.items()),
            *({"port": p, "value": v, "export": True} for p, v in exported.items()),
        ]
    if boundary:
        data["boundary_scan"] = boundary
    if not controls and not exported and not boundary:
        raise ConfigError(
            "insert-tap puts something on the TAP: --control, --export-control or "
            "--boundary-scan"
        )
    return data


def insert_tap(args: argparse.Namespace) -> str:
    """Write the insertion file into the output directory and run it."""
    from faultflow.mbist.insert import insert_command

    data = insertion_file(args)
    out = args.out or Path(f"tap_{args.top}")
    out.mkdir(parents=True, exist_ok=True)
    spec = out / f"{args.top}_tap.json"
    spec.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return insert_command(spec, args.top, out, args.config)
