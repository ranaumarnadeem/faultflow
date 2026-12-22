"""Staging a block for a project: its scan-check must have passed on the very netlist
staged, not on an earlier version of it."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from faultflow.project.manifest import ProjectError
from faultflow.project.soc_flow import _stage_block
from faultflow.scan.reports import hash_file


def _block(tmp_path: Path, checked: bytes, staged: bytes) -> tuple[Path, Path, Any]:
    """A manifest whose scan-check passed on `checked`, the netlist file holding
    `staged`, and a scope config writing under `tmp_path`."""
    checked_file = tmp_path / "checked.json"
    checked_file.write_bytes(checked)
    digest = hash_file(checked_file)
    netlist = tmp_path / "block.json"
    netlist.write_bytes(staged)
    manifest = tmp_path / "scan_manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "generic_json": str(netlist),
                "generic_json_hash": digest,
                "latest_check": {"status": "PASS", "generic_json_hash": digest},
            }
        ),
        encoding="utf-8",
    )
    cfg = SimpleNamespace(
        ensure_workspace=lambda: None,
        top="block",
        scan_json_path=tmp_path / "out" / "block_scan.json",
        scan_manifest_path=tmp_path / "out" / "scan_manifest.json",
    )
    cfg.scan_json_path.parent.mkdir(parents=True, exist_ok=True)
    return netlist, manifest, cfg


@pytest.mark.unit
def test_a_block_changed_since_its_scan_check_is_refused(tmp_path: Path) -> None:
    netlist, manifest, cfg = _block(tmp_path, b'{"v": 1}', b'{"v": 2}')
    with pytest.raises(ProjectError, match="isn't the netlist scan-check passed"):
        _stage_block(cfg, netlist, manifest)
    assert not cfg.scan_json_path.exists()


@pytest.mark.unit
def test_the_checked_netlist_is_staged(tmp_path: Path) -> None:
    netlist, manifest, cfg = _block(tmp_path, b'{"v": 1}', b'{"v": 1}')
    _stage_block(cfg, netlist, manifest)
    assert cfg.scan_json_path.read_bytes() == b'{"v": 1}'
    staged = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    assert staged["latest_check"]["status"] == "PASS"
    assert staged["generic_json_hash"] == hash_file(cfg.scan_json_path)
