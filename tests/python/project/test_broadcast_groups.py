"""soc.dft.broadcast: which blocks are copies of one block, and how they group under
the pin budget (faultflow.project.broadcast)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from faultflow.project.broadcast import block_identity, plan_groups
from faultflow.project.manifest import BlockSpec, ProjectError, load_soc_project


def _block(
    root: Path, instance: str, top: str = "alu", netlist: str = "n1"
) -> BlockSpec:
    folder = root / instance
    folder.mkdir(parents=True)
    generic = folder / f"{top}_scan.json"
    generic.write_text(netlist, encoding="utf-8")
    manifest = folder / "scan_manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    return BlockSpec(instance, top, generic, manifest, instance)


def _manifest(
    root: Path, instance: str, *, outs: int = 2, composed: str = "c1"
) -> dict[str, Any]:
    """A compressed, compacted block's scan manifest, naming its composed chip by an
    absolute path of its own directory."""
    chip = root / instance / "composed.json"
    chip.write_text(composed, encoding="utf-8")
    return {
        "top": "alu",
        "generic_json": str(root / instance / "alu_scan.json"),
        "compression": {"enabled": True, "num_channels": 2, "composed": str(chip)},
        "compaction": {"enabled": outs > 0, "num_outputs": outs},
        "latest_check": {"status": "PASS", "at": instance},
    }


def test_copies_written_to_other_directories_are_one_group(tmp_path: Path) -> None:
    blocks = [_block(tmp_path, i) for i in ("u_a", "u_b")]
    manifests = {b.soc_instance: _manifest(tmp_path, b.soc_instance) for b in blocks}
    plan = plan_groups(blocks, manifests, channels_out=4)
    assert [g.members for g in plan.groups] == [("u_a", "u_b")]
    assert plan.groups[0].leader == "u_a"
    assert plan.groups[0].access == "group:bcast0"
    assert plan.groups[0].co_width == 2
    assert plan.alone == ()


def test_a_group_holds_as_many_copies_as_the_output_pins_hold(tmp_path: Path) -> None:
    blocks = [_block(tmp_path, f"u_{k}") for k in range(5)]
    manifests = {b.soc_instance: _manifest(tmp_path, b.soc_instance) for b in blocks}
    plan = plan_groups(blocks, manifests, channels_out=4)
    assert [g.members for g in plan.groups] == [("u_0", "u_1"), ("u_2", "u_3")]
    assert [g.name for g in plan.groups] == ["bcast0", "bcast1"]
    assert plan.alone == (("u_4", "left over: the other groups are full"),)
    wide = plan_groups(blocks, manifests, channels_out=10)
    assert [g.members for g in wide.groups] == [tuple(f"u_{k}" for k in range(5))]


def test_one_copy_wide_budget_groups_nothing(tmp_path: Path) -> None:
    blocks = [_block(tmp_path, i) for i in ("u_a", "u_b")]
    manifests = {b.soc_instance: _manifest(tmp_path, b.soc_instance) for b in blocks}
    plan = plan_groups(blocks, manifests, channels_out=3)
    assert plan.groups == ()
    assert [i for i, _ in plan.alone] == ["u_a", "u_b"]
    assert "holds one copy's 2" in plan.alone[0][1]


@pytest.mark.parametrize("what", ["netlist", "composed chip", "manifest field"])
def test_blocks_that_differ_are_no_copies(tmp_path: Path, what: str) -> None:
    a = _block(tmp_path, "u_a")
    b = _block(tmp_path, "u_b", netlist="n2" if what == "netlist" else "n1")
    manifests = {
        "u_a": _manifest(tmp_path, "u_a"),
        "u_b": _manifest(
            tmp_path, "u_b", composed="c2" if what == "composed chip" else "c1"
        ),
    }
    if what == "manifest field":
        manifests["u_b"]["compression"]["num_channels"] = 3
    plan = plan_groups([a, b], manifests, channels_out=4)
    assert plan.groups == ()
    assert plan.alone == (
        ("u_a", "not the same block as the other alu copies"),
        ("u_b", "not the same block as the other alu copies"),
    )
    assert block_identity(a, manifests["u_a"]) != block_identity(b, manifests["u_b"])


def test_a_copy_without_a_compactor_is_tested_alone(tmp_path: Path) -> None:
    blocks = [_block(tmp_path, i) for i in ("u_a", "u_b", "u_c")]
    manifests = {
        "u_a": _manifest(tmp_path, "u_a"),
        "u_b": _manifest(tmp_path, "u_b"),
        "u_c": _manifest(tmp_path, "u_c", outs=0),
    }
    plan = plan_groups(blocks, manifests, channels_out=4)
    assert [g.members for g in plan.groups] == [("u_a", "u_b")]
    assert plan.alone == (("u_c", "no scan compression with a compactor"),)


def test_different_blocks_are_never_grouped(tmp_path: Path) -> None:
    blocks = [_block(tmp_path, "u_a"), _block(tmp_path, "u_b", top="ctr")]
    manifests = {b.soc_instance: _manifest(tmp_path, b.soc_instance) for b in blocks}
    manifests["u_b"]["top"] = "ctr"
    plan = plan_groups(blocks, manifests, channels_out=8)
    assert plan.groups == () and plan.alone == ()


def _project(tmp_path: Path, dft: dict[str, Any]) -> Path:
    path = tmp_path / "project.json"
    path.write_text(
        json.dumps(
            {
                "schema": "faultflow_project_v2",
                "blocks": [
                    {
                        "name": "blkA",
                        "top": "alu",
                        "soc_instance": "u_a",
                        "generic_json": "a.json",
                        "scan_manifest": "a_manifest.json",
                    }
                ],
                "soc": {"top": "soc_top", "rtl": "glue.v", "dft": dft},
            }
        ),
        encoding="utf-8",
    )
    return path


def test_broadcast_is_off_unless_the_manifest_asks(tmp_path: Path) -> None:
    off = load_soc_project(_project(tmp_path, {"channels_in": 2, "channels_out": 4}))
    assert off.soc.dft is not None and off.soc.dft.broadcast is False
    on = load_soc_project(
        _project(tmp_path, {"channels_in": 2, "channels_out": 4, "broadcast": True})
    )
    assert on.soc.dft is not None and on.soc.dft.broadcast is True
    with pytest.raises(ProjectError, match="broadcast must be true or false"):
        load_soc_project(
            _project(tmp_path, {"channels_in": 2, "channels_out": 4, "broadcast": 1})
        )
