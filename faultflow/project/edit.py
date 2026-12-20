"""Write a faultflow_project_v2 manifest from commands (ff.py project-create,
project-add-block, project-channels, project-test-access)."""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from faultflow.command_args import pairs, tap_spec
from faultflow.config import ConfigError, load_config
from faultflow.project.manifest import (
    SOC_PROJECT_SCHEMA,
    ProjectError,
    load_soc_project,
)


def _relative(path: Path, root: Path) -> str:
    """`path` as the manifest in `root` names it: relative when it is under `root`."""
    full = path.resolve()
    return str(full.relative_to(root) if full.is_relative_to(root) else full)


def _read(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ProjectError(f"project manifest not found: {path} (ff.py project-create)")
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def _write(path: Path, data: Mapping[str, Any]) -> None:
    """Write the manifest if it loads (one without blocks yet can't)."""
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    try:
        if data["blocks"]:
            load_soc_project(temporary)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def create_project(
    path: Path,
    *,
    top: str,
    rtl: Path,
    config: Path | None = None,
    name: str | None = None,
    hold: Mapping[str, str] | None = None,
) -> str:
    """A new project: the SoC's glue, no block yet."""
    if path.exists():
        raise ProjectError(f"{path} already exists")
    config = config or Path("config.ofs")
    for needed in (rtl, config):
        if not needed.is_file():
            raise ProjectError(f"file not found: {needed}")
    if bad := [v for v in (hold or {}).values() if v not in ("0", "1")]:
        raise ProjectError(f"an SoC input is held at 0 or 1, not '{bad[0]}'")
    root = path.resolve().parent
    root.mkdir(parents=True, exist_ok=True)
    _write(
        path,
        {
            "schema": SOC_PROJECT_SCHEMA,
            "name": name or path.stem,
            "base_config": _relative(config, root),
            "blocks": [],
            "soc": {
                "top": top,
                "rtl": _relative(rtl, root),
                "hold": {port: int(value) for port, value in (hold or {}).items()},
            },
        },
    )
    return f"created {path}: SoC {top}; add its blocks with project-add-block"


def add_block(
    path: Path,
    *,
    block: str,
    instance: str,
    top: str | None = None,
    config: Path | None = None,
) -> str:
    """Add a scanned block (in place of one of the same name): the scan netlist and
    manifest `config` says ff.py scan wrote, compressed or not."""
    data = _read(path)
    root = path.resolve().parent
    top = top or block
    cfg = load_config(config or root / data["base_config"], top)
    files = {
        "generic_json": cfg.scan_json_path,
        "scan_manifest": cfg.scan_manifest_path,
    }
    for file in files.values():
        if not file.is_file():
            raise ProjectError(
                f"{file} not found: scan block {top} first (ff.py scan, scan-check), "
                "or name the .ofs it was scanned with (--config)"
            )
    entry = {
        "name": block,
        "top": top,
        "soc_instance": instance,
        **{key: _relative(file, root) for key, file in files.items()},
    }
    names = [b.get("name", b["top"]) for b in data["blocks"]]
    if block in names:
        data["blocks"][names.index(block)] = entry
    else:
        data["blocks"].append(entry)
    _write(path, data)
    return f"{path}: block {block} ({top}) is {data['soc']['top']}.{instance}"


def _set_soc(path: Path, key: str, value: Any | None) -> None:
    data = _read(path)
    data["soc"].pop(key, None)
    if value is not None:
        data["soc"][key] = value
    _write(path, data)


def set_channels(
    path: Path,
    *,
    channels_in: int | None,
    channels_out: int | None,
    remove: bool,
    broadcast: bool = False,
) -> str:
    """The SoC's pins for its compressed blocks' channels (soc.dft); `broadcast`:
    copies of one block tested at once too (faultflow.project.broadcast)."""
    if remove:
        _set_soc(path, "dft", None)
        return f"{path}: each block's channels on pins of its own"
    if channels_in is None or channels_out is None:
        raise ProjectError("project-channels needs both pin counts, in and out")
    for count in (channels_in, channels_out):
        if count < 1:
            raise ProjectError(f"a pin count is a positive number, not {count}")
    dft: dict[str, Any] = {"channels_in": channels_in, "channels_out": channels_out}
    if broadcast:
        dft["broadcast"] = True
    _set_soc(path, "dft", dft)
    return (
        f"{path}: {channels_in} input and {channels_out} output pins shared by the "
        "blocks' channels" + (", copies of a block tested at once" if broadcast else "")
    )


def set_test_access(path: Path, access: Mapping[str, Any] | None) -> str:
    """The SoC's static test inputs behind a TAP (soc.test_access); None: pins."""
    _set_soc(path, "test_access", access)
    if access is None:
        return f"{path}: no TAP, the test inputs are pins"
    return f"{path}: {', '.join(access['controls'])} behind a TAP"


def edit_project(command: str, args: argparse.Namespace) -> str:
    """ff.py's project-create, project-add-block, project-channels or
    project-test-access, and the Tcl shell's."""
    try:
        if command == "project-create":
            return create_project(
                args.project,
                top=args.top,
                rtl=args.rtl,
                config=args.config,
                name=args.name,
                hold=pairs(args.hold, "--hold"),
            )
        if command == "project-add-block":
            return add_block(
                args.project,
                block=args.block,
                instance=args.instance,
                top=args.top,
                config=args.config,
            )
        if command == "project-channels":
            return set_channels(
                args.project,
                channels_in=getattr(args, "in"),
                channels_out=args.out,
                remove=args.remove,
                broadcast=bool(getattr(args, "broadcast", False)),
            )
        access = None if args.remove else {"controls": args.control, **tap_spec(args)}
        return set_test_access(args.project, access)
    except ValueError as exc:
        raise ConfigError(f"{command}: {exc}") from None
