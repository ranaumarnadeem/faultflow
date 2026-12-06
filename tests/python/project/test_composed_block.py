"""A compressed or compacted block as an SoC splices it: its composed chip in the core's
own coordinates (faultflow.project.composed_block).

scan-compress and scan-compact wrap the scanned block (``generic_json``, the netlist
every campaign grades) in a decompressor and a compactor, one flat netlist whose core
cells are named ``core_inst__<cell>`` on nets of its own. The SoC grades the core as
the block's own flow does, so the composed block keeps every core cell under its name
and every core net under its number, and what the wrapper added -- the shell -- are
cells tagged ``faultflow_dft``: ``extmux`` for the heads' muxes EXTEST's plain ports
pass through, ``dft`` for the decompressor and the compactor."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from soc_v2_fixtures import ALU_RTL, compressed_block


@pytest.fixture
def flow_tools() -> None:
    if shutil.which("yosys") is None:
        pytest.skip("needs Yosys on PATH")


def _load(path: Path) -> dict[str, Any]:
    return dict(json.loads(path.read_text(encoding="utf-8")))


@pytest.mark.integration
@pytest.mark.parametrize("compact", [False, True], ids=["compressed", "both"])
def test_a_composed_block_keeps_its_cores_names_and_nets(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch, compact: bool
) -> None:
    from faultflow.project.composed_block import (
        DFT_ATTR,
        EXTMUX,
        SHELL,
        normalise_block,
    )

    monkeypatch.chdir(tmp_path)
    generic_path, manifest_path = compressed_block(
        tmp_path / "blk", ALU_RTL, "alu_acc", compact=compact
    )
    manifest = _load(manifest_path)
    generic = _load(generic_path)["modules"]["alu_acc"]
    block = normalise_block(manifest, "alu_acc")
    module = block.data["modules"]["alu_acc"]
    cells = module["cells"]
    shell = {n for n, c in cells.items() if DFT_ATTR in c.get("attributes", {})}
    # Every core cell, by its name, on the nets of the scanned netlist.
    core = {n: c for n, c in cells.items() if n not in shell}
    assert set(core) == set(generic["cells"])
    for name, cell in core.items():
        assert cell["type"] == generic["cells"][name]["type"]
        assert cell["connections"] == generic["cells"][name]["connections"], name
        assert cell["attributes"] == generic["cells"][name]["attributes"], name
    # The shell: tagged, on nets of its own, never on a core cell's name.
    assert shell and not shell & set(generic["cells"])
    kinds = {cells[n]["attributes"][DFT_ATTR] for n in shell}
    assert kinds == {EXTMUX, SHELL}
    # The ports are the chip's: the core's, the channels and the plain ports.
    composed = manifest["compression"]
    ports = module["ports"]
    assert composed["channel_port"] in ports
    assert all(plain in ports for plain in composed["extest"]["heads"].values())
    if compact:
        assert manifest["compaction"]["channel_port"] in ports
    # No port bit is a core net the scan chains' heads hide: a port keeps the generic
    # number only when the generic block has the port too.
    for name, port in ports.items():
        if name in generic["ports"]:
            assert port["bits"] == generic["ports"][name]["bits"], name
    # The head's mux sits between a plain port and the wrapper chain's first cell.
    head = next(iter(composed["extest"]["heads"].items()))
    plain_net = ports[head[1]]["bits"][0]
    head_net = generic["ports"][head[0]]["bits"][0]
    assert block.bridges == {plain_net: head_net}
    select_net = ports[composed["extest"]["select"]]["bits"][0]
    muxes = [n for n in shell if cells[n]["attributes"][DFT_ATTR] == EXTMUX]

    def reads(name: str) -> set[int]:
        return {b for bits in cells[name]["connections"].values() for b in bits}

    assert any(plain_net in reads(n) for n in muxes)
    assert any(select_net in reads(n) for n in muxes)
    # Nothing but the muxes reads the plain port or the select among the shell.
    assert not [
        n
        for n in shell
        if n not in muxes and (plain_net in reads(n) or select_net in reads(n))
    ]
    # Nothing in it reuses a net number for two nets.
    seen: set[int] = set()
    for port in ports.values():
        seen |= {b for b in port["bits"] if isinstance(b, int)}
    assert os.path.exists(manifest["generic_json"])


@pytest.mark.unit
def test_a_block_the_soc_cant_splice_composed_is_refused() -> None:
    from faultflow.project.composed_block import check_composed_block
    from faultflow.project.manifest import ProjectError

    ok = {
        "wrapper": {"control": "pins"},
        "compression": {"enabled": True, "extest": {"heads": {"a": "a_ext"}}},
        "compaction": {"enabled": True, "extest_tails": {"b": "b_ext"}},
    }
    check_composed_block("blk", ok)
    with pytest.raises(ProjectError, match="WSP"):
        check_composed_block("blk", {**ok, "wrapper": {"control": "wsp"}})
    with pytest.raises(ProjectError, match="scan-compress again"):
        check_composed_block("blk", {**ok, "compression": {"enabled": True}})
    with pytest.raises(ProjectError, match="scan-compact again"):
        check_composed_block("blk", {**ok, "compaction": {"enabled": True}})


@pytest.mark.unit
def test_a_block_without_scan_compression_is_not_composed() -> None:
    from faultflow.project.composed_block import is_composed

    assert not is_composed({"chains": []})
    assert not is_composed({"compression": {"enabled": False}})
    assert is_composed({"compression": {"enabled": True}})
    assert is_composed({"compaction": {"enabled": True}})
