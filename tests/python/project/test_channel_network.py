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
from faultflow.project.broadcast import BroadcastGroup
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


COPIES = (
    BlockChannels("u_a", "u_a__tdi", 2, "u_a__tdo", 2),
    BlockChannels("u_b", "u_b__tdi", 1, None, 0),
    BlockChannels("u_c", "u_c__tdi", 2, "u_c__tdo", 2),
)


def _copies_soc() -> dict[str, Any]:
    soc = _soc()
    soc["modules"]["soc"]["ports"]["u_c__tdo"]["bits"] = [11, 12]
    return soc


@pytest.mark.unit
def test_a_broadcast_group_takes_the_select_value_after_the_blocks() -> None:
    group = BroadcastGroup("bcast0", ("u_a", "u_c"), 2)
    network = ChannelNetwork(2, 4, COPIES, groups=(group,))
    # Three blocks and a group: four values, two select bits.
    assert network.select_width == 2
    assert network.select_value("u_c") == 2
    assert network.group_value("bcast0") == 3
    with pytest.raises(ProjectError, match="no broadcast group"):
        network.group_value("bcast1")
    assert network.routes(0) == [(0, 0)]
    assert network.routes(1) == []  # u_b has no compactor
    assert network.routes(3) == [(0, 0), (2, 2)]
    # A fourth block would need a third bit with the group.
    more = (*COPIES, BlockChannels("u_d", "u_d__tdi", 1, None, 0))
    assert ChannelNetwork(2, 4, more).select_width == 2
    assert ChannelNetwork(2, 4, more, groups=(group,)).select_width == 3


@pytest.mark.unit
def test_a_group_the_network_cant_show_is_refused() -> None:
    def network(*groups: BroadcastGroup, out: int = 4) -> ChannelNetwork:
        return ChannelNetwork(2, out, COPIES, groups=groups)

    with pytest.raises(ProjectError, match="u_b is no block with a compactor"):
        network(BroadcastGroup("g", ("u_a", "u_b"), 2))
    with pytest.raises(ProjectError, match="u_x is no block"):
        network(BroadcastGroup("g", ("u_a", "u_x"), 2))
    with pytest.raises(ProjectError, match="u_a has 2 output channels, not 1"):
        network(BroadcastGroup("g", ("u_a", "u_c"), 1))
    with pytest.raises(ProjectError, match="2 copies of 2 output channels"):
        network(BroadcastGroup("g", ("u_a", "u_c"), 2), out=3)


@pytest.mark.unit
def test_the_wrapper_puts_a_groups_copies_side_by_side() -> None:
    group = BroadcastGroup("bcast0", ("u_a", "u_c"), 2)
    rtl = network_wrapper_verilog(
        _copies_soc(), "soc", ChannelNetwork(2, 5, COPIES, groups=(group,)), "soc_dft"
    )
    body = rtl.split("case")[1].split("endcase")[0]
    # Each copy alone, as without broadcast...
    assert "2'd0: co_r = {{3{1'b0}}, co_0};" in body
    assert "2'd2: co_r = {{3{1'b0}}, co_2};" in body
    # ...and both at once, the first copy lowest; the bit past them stays 0.
    assert (
        "2'd3: begin\n        co_r[1:0] = co_0;\n        co_r[3:2] = co_2;\n      end"
        in body
    )
    # Every block still reads the same low dft_ci bits.
    assert "assign ci_0 = dft_ci[1:0];" in rtl and "assign ci_2 = dft_ci[1:0];" in rtl


@pytest.mark.unit
def test_without_groups_the_wrapper_is_as_before() -> None:
    """No broadcast, no change: the RTL is the one dev writes."""
    rtl = network_wrapper_verilog(
        _soc(), "soc", ChannelNetwork(2, 3, BLOCKS), "soc_dft"
    )
    body = rtl.split("case")[1].split("endcase")[0]
    assert "begin" not in body
    # The two blocks with a compactor, and the default.
    assert body.count(": co_r = ") == 3 and "default: co_r" in body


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


@pytest.mark.integration
def test_output_pins_no_block_drives_are_checked_as_tied(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A budget wider than every block: the bits past them are 0 for every select, a
    constant in the synthesized chip, which the check reads as one (it once took the
    constant "0" for net 0 and refused the network)."""
    from faultflow.project.soc_flow import build_soc

    monkeypatch.chdir(tmp_path)
    path = write_soc_v2(tmp_path, compressed=True, compact=True, dft=(2, 3))
    project = load_soc_project(path)
    build = build_soc(
        project, load_config(project.base_config, project.soc.top), tmp_path / "out"
    )
    manifest = json.loads(build.cfg.scan_manifest_path.read_text("utf-8"))
    chip = json.loads(Path(manifest["dft"]["json"]).read_text("utf-8"))
    bits = chip["modules"]["soc_top_dft"]["ports"]["dft_co"]["bits"]
    assert len(bits) == 3 and bits[2] == "0"
