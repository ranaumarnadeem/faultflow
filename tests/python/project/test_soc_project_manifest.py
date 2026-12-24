"""The faultflow_project_v2 manifest (faultflow.project.manifest.load_soc_project)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from faultflow.project.manifest import ProjectError, load_soc_project


def _write(tmp_path: Path, data: dict[str, Any]) -> Path:
    path = tmp_path / "project.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _project() -> dict[str, Any]:
    return {
        "schema": "faultflow_project_v2",
        "name": "soc2",
        "blocks": [
            {
                "name": "blkA",
                "top": "alu",
                "soc_instance": "u_a",
                "generic_json": "a/alu_scan.json",
                "scan_manifest": "a/scan_manifest.json",
            }
        ],
        "soc": {"top": "soc_top", "rtl": "glue.v", "hold": {"test_en": 1}},
    }


def test_a_v2_project_names_its_blocks_and_its_soc(tmp_path: Path) -> None:
    project = load_soc_project(_write(tmp_path, _project()))
    (block,) = project.blocks
    assert (block.name, block.top, block.soc_instance) == ("blkA", "alu", "u_a")
    assert block.generic_json == tmp_path.resolve() / "a/alu_scan.json"
    assert (project.soc.top, project.soc.rtl.name) == ("soc_top", "glue.v")
    assert project.soc.hold == (("test_en", 1),)
    assert project.base_config == tmp_path.resolve() / "config.ofs"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"schema": "faultflow_project_v1"}, "abstract"),
        ({"schema": "nope"}, "unsupported project schema"),
        ({"soc": {"top": "alu", "rtl": "glue.v"}}, "is a block's top"),
        ({"soc": {"top": "soc_top", "rtl": "g.v", "hold": {"x": 2}}}, "0 or 1"),
        ({"soc": {"top": "soc_top"}}, "missing required field 'rtl'"),
    ],
)
def test_a_bad_v2_project_is_refused(
    tmp_path: Path, change: dict[str, Any], message: str
) -> None:
    with pytest.raises(ProjectError, match=message):
        load_soc_project(_write(tmp_path, {**_project(), **change}))


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("name", "soc", "can't be named 'soc'"),
        ("soc_instance", "u__a", "has '__'"),
    ],
)
def test_a_block_name_or_instance_the_soc_cant_tell_apart_is_refused(
    tmp_path: Path, field: str, value: str, message: str
) -> None:
    data = _project()
    data["blocks"][0][field] = value
    with pytest.raises(ProjectError, match=message):
        load_soc_project(_write(tmp_path, data))


_ACCESS: dict[str, Any] = {
    "controls": ["t_intest", "t_extest"],
    "reset": {"port": "rst_n", "active": "low"},
    "jtag": {"tck_max_mhz": 10},
}


def _with_access(access: dict[str, Any]) -> dict[str, Any]:
    data = _project()
    data["soc"]["test_access"] = access
    return data


def test_the_soc_may_put_its_static_inputs_behind_a_tap(tmp_path: Path) -> None:
    project = load_soc_project(_write(tmp_path, _with_access(_ACCESS)))
    access = project.soc.test_access
    assert access is not None
    assert access.controls == ("t_intest", "t_extest")
    assert (access.reset.port, access.reset.active_low) == ("rst_n", True)
    assert access.jtag.tck_max_mhz == 10.0
    assert load_soc_project(_write(tmp_path, _project())).soc.test_access is None


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"controls": ["a", "a"]}, "controls"),
        ({"controls": "t_intest"}, "controls"),
        ({"controls": ["rst_n"]}, "reset"),
        ({"reset": None}, "reset"),
        ({"reset": {"port": "rst_n"}}, "reset.active"),
        ({"jtag": None}, "jtag"),
        ({"jtag": {}}, "tck_max_mhz"),
        ({"extra": 1}, "extra"),
    ],
)
def test_a_bad_test_access_is_refused(
    tmp_path: Path, change: dict[str, Any], message: str
) -> None:
    with pytest.raises(ProjectError, match=message):
        load_soc_project(_write(tmp_path, _with_access({**_ACCESS, **change})))


def test_a_block_needs_its_soc_instance_once(tmp_path: Path) -> None:
    data = _project()
    del data["blocks"][0]["soc_instance"]
    with pytest.raises(ProjectError, match="soc_instance"):
        load_soc_project(_write(tmp_path, data))
    data = _project()
    data["blocks"].append({**data["blocks"][0], "name": "blkB"})
    with pytest.raises(ProjectError, match="duplicate soc_instance"):
        load_soc_project(_write(tmp_path, data))
