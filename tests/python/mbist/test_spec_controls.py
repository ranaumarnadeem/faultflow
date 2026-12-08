"""The insertion file's controls: a chip's static test inputs (test mode, compression
bypass...) put behind the TAP, each a WRITE TDR the test setup program loads."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from faultflow.mbist.spec import ControlSpec, MbistSpecError, load_mbist_spec

pytestmark = pytest.mark.unit


def _write(tmp_path: Path, **extra: Any) -> Path:
    rtl = tmp_path / "chip.v"
    rtl.write_text("module chip(input a, output y); assign y = a; endmodule\n")
    data: dict[str, Any] = {
        "design": {"sources": ["chip.v"]},
        "reset": {"port": "rst_n", "active": "low"},
        "jtag": {"tck_max_mhz": 10},
        "controls": [{"port": "test_mode", "value": 1}, {"port": "sel", "value": 2}],
    }
    data.update(extra)
    data = {k: v for k, v in data.items() if v is not None}
    path = tmp_path / "access.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_controls_load_without_a_memory(tmp_path: Path) -> None:
    spec = load_mbist_spec(_write(tmp_path))
    assert spec.memories == () and spec.schedule == ()
    assert spec.controls == (ControlSpec("test_mode", 1), ControlSpec("sel", 2))


def test_a_value_may_be_written_in_any_base(tmp_path: Path) -> None:
    spec = load_mbist_spec(
        _write(tmp_path, controls=[{"port": "sel", "value": "0b10"}])
    )
    assert spec.controls == (ControlSpec("sel", 2),)


@pytest.mark.parametrize(
    "extra, message",
    [
        ({"jtag": None}, "controls need jtag"),
        ({"controls": [{"port": "a", "value": 0}] * 2}, "listed twice"),
        ({"controls": [{"port": "a"}]}, "value"),
        ({"controls": [{"port": "a", "value": -1}]}, "negative"),
        ({"controls": [{"port": "a", "value": True}]}, "integer"),
        ({"controls": [{"port": "a b", "value": 0}]}, "identifier"),
        ({"controls": [{"port": "a", "value": 0, "x": 1}]}, "unknown key"),
        ({"controls": "test_mode"}, "controls must be a list"),
        ({"controls": []}, "at least one"),
    ],
)
def test_a_bad_controls_entry_is_refused(
    tmp_path: Path, extra: dict[str, Any], message: str
) -> None:
    with pytest.raises(MbistSpecError, match=message):
        load_mbist_spec(_write(tmp_path, **extra))


def test_controls_and_memories_share_the_tap(tmp_path: Path) -> None:
    sram = tmp_path / "sram.yml"
    sram.write_text("{}\n")
    memory = {"name": "m", "instance": "u", "autombist_config": "sram.yml"}
    spec = load_mbist_spec(_write(tmp_path, memories=[memory]))
    assert [m.name for m in spec.memories] == ["m"]
    assert [c.port for c in spec.controls] == ["test_mode", "sel"]


def test_a_file_without_controls_has_none(tmp_path: Path) -> None:
    spec = load_mbist_spec(_write(tmp_path, controls=None, jtag=None))
    assert spec.controls == ()
