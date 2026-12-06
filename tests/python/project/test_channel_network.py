"""The channel network of a SoC of compressed blocks, generated from a pin budget
(faultflow.project.channel_network): the budget, the RTL, the punched ports, and the
check of the synthesized cells against it."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from faultflow.config import load_config
from faultflow.project.channel_network import (
    BlockChannels,
    ChannelNetwork,
    bit_names,
    network_wrapper_verilog,
    punch_ports,
)
from faultflow.project.manifest import ProjectError, load_soc_project
from soc_v2_fixtures import write_soc_v2

BLOCKS = (
    BlockChannels("u_a", "u_a__tdi", 2, "u_a__tdo", 2),
    BlockChannels("u_b", "u_b__tdi", 1, None, 0),
    BlockChannels("u_c", "u_c__tdi", 2, "u_c__tdo", 1),
)


def _soc() -> dict[str, Any]:
    """A SoC module with each block's channel bus punched to a port."""
    ports: dict[str, Any] = {
        "clk": {"direction": "input", "bits": [2]},
        "scan_en": {"direction": "input", "bits": [3]},
        "u_a__tdi": {"direction": "input", "bits": [4, 5]},
        "u_a__tdo": {"direction": "output", "bits": [6, 7]},
        "u_b__tdi": {"direction": "input", "bits": [8]},
        "u_c__tdi": {"direction": "input", "bits": [9, 10]},
        "u_c__tdo": {"direction": "output", "bits": [11]},
    }
    return {"modules": {"soc": {"ports": ports, "cells": {}}}}


@pytest.mark.unit
def test_the_select_bus_is_as_wide_as_the_blocks_need() -> None:
    def width(count: int) -> int:
        blocks = tuple(
            BlockChannels(f"u{k}", f"p{k}", 1, None, 0) for k in range(count)
        )
        return ChannelNetwork(2, 2, blocks).select_width

    assert [width(n) for n in (1, 2, 3, 4, 5, 8, 9)] == [1, 1, 2, 2, 3, 3, 4]
    network = ChannelNetwork(2, 2, BLOCKS)
    assert network.select_pins() == ["dft_sel[0]", "dft_sel[1]"]
    assert network.select_value("u_c") == 2
    with pytest.raises(ProjectError, match="no block"):
        network.select_value("u_x")
    assert bit_names("dft_ci", 1) == ["dft_ci"]
    assert bit_names("dft_ci", 3) == ["dft_ci[0]", "dft_ci[1]", "dft_ci[2]"]


@pytest.mark.unit
def test_a_block_wider_than_the_budget_is_refused() -> None:
    with pytest.raises(ProjectError, match="3 input channels"):
        ChannelNetwork(2, 2, (BlockChannels("u_a", "p", 3, None, 0),))
    with pytest.raises(ProjectError, match="3 output channels"):
        ChannelNetwork(2, 2, (BlockChannels("u_a", "p", 1, "q", 3),))


@pytest.mark.unit
def test_the_wrapper_fans_the_inputs_out_and_selects_the_outputs() -> None:
    rtl = network_wrapper_verilog(
        _soc(), "soc", ChannelNetwork(2, 3, BLOCKS), "soc_dft"
    )
    header = rtl.splitlines()[0]
    assert header == "module soc_dft(clk, scan_en, dft_ci, dft_co, dft_sel);"
    assert "input [1:0] dft_ci;" in rtl and "output [2:0] dft_co;" in rtl
    assert "input [1:0] dft_sel;" in rtl
    # A narrower block reads the low bits; a wider output bus pads with zeros.
    assert "assign ci_0 = dft_ci[1:0];" in rtl
    assert "assign ci_1 = dft_ci[0:0];" in rtl
    assert "2'd0: co_r = {{1{1'b0}}, co_0};" in rtl
    assert "2'd2: co_r = {{2{1'b0}}, co_2};" in rtl
    assert "2'd1" not in rtl.split("case")[1].split("endcase")[0].replace("default", "")
    assert ".u_a__tdi(ci_0)" in rtl and ".u_b__tdo" not in rtl
    # The block pins are the wrapper's ports no more.
    assert "u_a__tdi" not in header


@pytest.mark.unit
def test_a_channel_pin_the_glue_connected_is_refused() -> None:
    soc = _soc()
    ports = soc["modules"]["soc"]["ports"]
    with pytest.raises(ProjectError, match="leave the block's channel ports"):
        punch_ports(soc, "soc", {"u_d__tdi": ("input", [ports["clk"]["bits"][0]])})
    with pytest.raises(ProjectError, match="already has a port"):
        punch_ports(soc, "soc", {"u_a__tdi": ("input", [20])})
    punch_ports(soc, "soc", {"u_d__tdi": ("input", [21, 22])})
    assert ports["u_d__tdi"] == {"direction": "input", "bits": [21, 22]}


@pytest.mark.unit
def test_the_project_manifest_reads_the_pin_budget(tmp_path: Path) -> None:
    root = tmp_path
    (root / "g.v").write_text("module soc_top(); endmodule\n", encoding="utf-8")

    def project(dft: Any) -> Path:
        soc: dict[str, Any] = {"top": "soc_top", "rtl": "g.v"}
        if dft is not None:
            soc["dft"] = dft
        data = {
            "schema": "faultflow_project_v2",
            "blocks": [
                {
                    "top": "b",
                    "soc_instance": "u",
                    "generic_json": "b.json",
                    "scan_manifest": "m.json",
                }
            ],
            "soc": soc,
        }
        path = root / "p.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    assert load_soc_project(project(None)).soc.dft is None
    spec = load_soc_project(project({"channels_in": 4, "channels_out": 2})).soc.dft
    assert spec is not None and (spec.channels_in, spec.channels_out) == (4, 2)
    for bad in ({"channels_in": 4}, {"channels_in": 0, "channels_out": 2}, 3):
        with pytest.raises(ProjectError):
            load_soc_project(project(bad))


@pytest.fixture
def flow_tools() -> None:
    from faultflow.runner.runner import _load_core

    if shutil.which("yosys") is None or _load_core() is None:
        pytest.skip("needs Yosys on PATH and the C++ core")


@pytest.mark.integration
def test_the_synthesized_network_is_checked_against_its_budget(
    tmp_path: Path,
    flow_tools: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A network the synthesis gets wrong -- here two blocks' outputs swapped -- is
    caught by the check, not left for a pattern to show."""
    import faultflow.project.channel_network as network_module
    from faultflow.project.soc_flow import build_soc

    monkeypatch.chdir(tmp_path)
    path = write_soc_v2(tmp_path, compressed=True, compact=True, dft=(2, 2))
    project = load_soc_project(path)
    base = load_config(project.base_config, project.soc.top)
    build = build_soc(project, base, tmp_path / "ok")
    manifest = json.loads(build.cfg.scan_manifest_path.read_text("utf-8"))
    assert manifest["dft"]["top"] == "soc_top_dft"
    assert manifest["dft"]["blocks"] == ["u_a", "u_b"]
    by = {r["instance"]: r for r in manifest["compressed_blocks"]}
    assert by["u_a"]["channel_ins"] == ["dft_ci[0]", "dft_ci[1]"]
    assert by["u_a"]["channel_outs"] == ["dft_co[0]", "dft_co[1]"]
    assert by["u_a"]["select"] == {"pins": ["dft_sel"], "value": 0}
    assert by["u_b"]["select"] == {"pins": ["dft_sel"], "value": 1}
    original = network_module.network_wrapper_verilog

    def swapped(*args: Any, **kwargs: Any) -> str:
        rtl: str = original(*args, **kwargs)
        return (
            rtl.replace("1'd0: co_r", "1'dX: co_r")
            .replace("1'd1: co_r", "1'd0: co_r")
            .replace("1'dX: co_r", "1'd1: co_r")
        )

    monkeypatch.setattr(network_module, "network_wrapper_verilog", swapped)
    with pytest.raises(ProjectError, match="channel network is wrong"):
        build_soc(project, base, tmp_path / "wrong")
