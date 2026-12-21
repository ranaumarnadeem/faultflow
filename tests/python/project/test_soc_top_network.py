"""A SoC with its own scan compression and soc.dft's channel network together.

The SoC's decompressor and compactor (the base config's ``[compression]`` and
``[compaction]``, over its wrapper chains) share the network's pins with the blocks':
its decompressor reads ``dft_ci`` like theirs, and its compactor is the network's first
entry, ``dft_sel`` = 0, which every pin idles at and every TAP mode program leaves, so
EXTEST's patterns set no select. The chip a tester connects to is nested: the network
around the SoC's composed chip around the SoC.

- EXTEST grades as without the network, fault for fault, and its patterns replay on the
  nested chip's cells, every credit reproduced there.
- Each block's INTEST (and a broadcast group's) replays on the same chip and reproduces
  every credit, as with the network alone.
- The shell -- network, decompressor, compactor -- is graded together.
- Behind a TAP, with the bypass of the SoC's compression one of its controls too, the
  same holds."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from faultflow.config import load_config
from faultflow.project.manifest import load_soc_project
from faultflow.project.soc_flow import (
    SocScopes,
    block_sites,
    broadcast_patterns_path,
    project_output,
    run_soc_project,
)
from scan_credit import chip_credit_not_reproduced, soc_compressed_credit_not_reproduced
from scan_replay import replay_on_cells
from soc_v2_fixtures import add_alu_copy, write_soc_v2
from warptap_helpers import skip_unless_warptap

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("yosys") is None, reason="needs Yosys on PATH"),
]

OWN = (
    "[compression]\nenabled = true\nchannels = 2\nclock = clk\n\n"
    "[compaction]\nenabled = true\nchannels = 1\n"  # the SoC has one wrapper chain
)
BYPASS = OWN.replace("clock = clk\n", "clock = clk\nbypass = true\n")
SELECT = "dft_sel"
MODE_PINS = ("t_intest", "t_extest")


def _tools(tap: bool = False) -> None:
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")
    if tap:
        skip_unless_warptap("warptap.tap_integrity")


class Soc:
    """A SoC of compressed, compacted blocks with its own compression, run under
    `root`: `copy` adds a second alu_acc (blkC) and broadcast; `network` False drops
    soc.dft (the glue still leaves the blocks' channels to it)."""

    def __init__(
        self,
        root: Path,
        *,
        base: str = OWN,
        dft: tuple[int, int] = (2, 2),
        copy: bool = False,
        network: bool = True,
        bypass: bool = False,
        **soc: Any,
    ) -> None:
        from faultflow.service.flow import FlowService

        self.root = root
        self.extest = root / "extest.json"
        with pytest.MonkeyPatch.context() as patch:
            patch.chdir(root)
            path = write_soc_v2(
                root, base=base, compressed=True, compact=True, dft=dft, **soc
            )
            if copy:
                add_alu_copy(root, path)
            data = json.loads(path.read_text(encoding="utf-8"))
            if copy:
                data["soc"]["dft"]["broadcast"] = True
            if not network:
                del data["soc"]["dft"]
            path.write_text(json.dumps(data), encoding="utf-8")
            self.path = path
            self.project = load_soc_project(path)
            service = FlowService()
            self.scopes: SocScopes = run_soc_project(
                self.project,
                load_config(self.project.base_config, self.project.soc.top),
                run_atpg=service.run_atpg,
                check_scan=service.check_scan,
                compress=service.scan_compress,
                compact=service.scan_compact,
                out=project_output(self.project),
                soc_patterns=self.extest,
                bypass=bypass,
            )
        self.cfg = self.scopes.soc
        self.manifest: dict[str, Any] = json.loads(
            self.cfg.scan_manifest_path.read_text("utf-8")
        )

    def retarget(self, name: str) -> Path:
        from faultflow.cli import main

        dest = self.root / f"{name}_on_soc.json"
        with pytest.MonkeyPatch.context() as patch:
            patch.chdir(self.root)
            command = ["project", "retarget", "-p", str(self.path), "--block", name]
            assert main([*command, "--out", str(dest)]) == 0, name
        return dest

    def view(self, patterns: list[dict[str, Any]]) -> Any:
        from faultflow.scan.cell_map import resolve_scan_cell_map
        from faultflow.scan.tester_program import chip_of
        from faultflow.wrap.serial import for_patterns

        cells = json.loads(resolve_scan_cell_map(self.cfg).read_text("utf-8"))
        return chip_of(for_patterns(self.manifest, patterns, cells))

    def unset(self, patterns: list[dict[str, Any]]) -> list[str]:
        """The chip's inputs `patterns` leave to the environment."""
        view = self.view(patterns)
        driven = {view.scan_enable, *view.clocks, *view.channel_ins, *view.scan_ins}
        driven |= {"tck", "tms", "tdi", "trst_n", *view.held}
        for pattern in patterns:
            driven |= set(pattern["capture_pi_values"])
        return [bit for bit in view.inputs if bit not in driven]

    def soc_sites(self) -> dict[str, dict[str, set[str]]]:
        """Per block name: block site key -> the SoC site keys standing for it."""
        from faultflow.project.identity import soc_identities
        from faultflow.runner.runner import _load_core
        from faultflow.scan.cell_map import resolve_scan_cell_map

        core = _load_core()
        assert core is not None
        rows = list(
            core.list_site_keys(
                str(self.scopes.build.composed),
                str(resolve_scan_cell_map(self.cfg)),
                "fail",
                [],
            )
        )
        found: dict[str, dict[str, set[str]]] = {}
        for soc_key, owners in soc_identities(rows, block_sites(self.scopes)).items():
            for owner, key in owners:
                found.setdefault(owner, {}).setdefault(key, set()).add(soc_key)
        return found

    def verdicts(self, campaign: str = "scan_extest") -> dict[tuple[str, str], str]:
        with sqlite3.connect(self.cfg.db_path) as conn:
            rows = conn.execute(
                "SELECT fault_site_key, fault_type, CASE WHEN collapsed_into IS NULL "
                "THEN status ELSE 'collapsed' END FROM faults WHERE campaign_id = "
                "(SELECT MAX(id) FROM campaigns WHERE campaign_type = ?)",
                (campaign,),
            ).fetchall()
        assert rows
        return {(str(k), str(t)): str(s) for k, t, s in rows}

    def block_credits_hold(self, name: str, instance: str, dest: Path) -> None:
        patterns = json.loads(dest.read_text("utf-8"))
        assert patterns
        unset = self.unset(patterns)
        replayed = replay_on_cells(
            self.cfg, dest, self.root / f"replay_{name}", unknown_inputs=unset
        )
        assert replayed == [], name
        sites = self.soc_sites()
        leader = self.scopes.campaign_of(instance)
        missing = soc_compressed_credit_not_reproduced(
            leader, self.cfg, dest, sites[name], unset
        )
        assert [c for c in missing if c[0] in sites[name]] == [], name


@pytest.fixture(scope="module")
def shared(tmp_path_factory: pytest.TempPathFactory) -> Soc:
    """Three blocks (two alu_acc copies, broadcast) and the SoC on 2 + 4 pins."""
    _tools()
    return Soc(tmp_path_factory.mktemp("shared"), dft=(2, 4), copy=True)


@pytest.fixture(scope="module")
def apart(tmp_path_factory: pytest.TempPathFactory) -> Soc:
    """The same SoC without soc.dft: its own compression on pins of its own."""
    _tools()
    return Soc(tmp_path_factory.mktemp("apart"), dft=(2, 4), copy=True, network=False)


@pytest.fixture(scope="module")
def bypassed(tmp_path_factory: pytest.TempPathFactory) -> Soc:
    """Two blocks; the SoC's compression with a bypass, EXTEST run through it."""
    _tools()
    return Soc(tmp_path_factory.mktemp("bypassed"), base=BYPASS, bypass=True)


@pytest.fixture(scope="module")
def tap(tmp_path_factory: pytest.TempPathFactory) -> Soc:
    """Two blocks behind a TAP: the mode pins, dft_sel and the bypass its controls."""
    _tools(tap=True)
    access = {
        "controls": [*MODE_PINS, SELECT, "comp_bypass"],
        "reset": {"port": "rst_a", "active": "high"},
        "jtag": {"tck_max_mhz": 10},
    }
    return Soc(tmp_path_factory.mktemp("tap"), base=BYPASS, test_access=access)


def test_the_socs_channels_are_the_networks_first_entry(shared: Soc) -> None:
    dft = shared.manifest["dft"]
    # The SoC, the three blocks, the group: five values, three select bits.
    assert dft["select_pins"] == ["dft_sel[0]", "dft_sel[1]", "dft_sel[2]"]
    assert dft["soc"] == {
        "channel_ins": ["dft_ci[0]", "dft_ci[1]"],
        "channel_outs": ["dft_co[0]"],
        "select": {"pins": dft["select_pins"], "value": 0},
    }
    by = {r["instance"]: r for r in shared.manifest["compressed_blocks"]}
    assert [by[i]["select"]["value"] for i in ("u_a", "u_b", "u_c")] == [1, 2, 3]
    (group,) = shared.manifest["broadcast_groups"]
    assert group["select"]["value"] == 4
    # One chip: the network around the SoC's composed chip around the SoC.
    chip = json.loads(Path(dft["json"]).read_text("utf-8"))["modules"][dft["top"]]
    assert {"dft_ci", "dft_co", "dft_sel"} <= set(chip["ports"])
    assert not {"tdi", "tdo"} & set(chip["ports"])
    assert any(c.startswith("core_inst__core_inst__") for c in chip["cells"])
    view = shared.view(json.loads(shared.extest.read_text("utf-8")))
    assert view.top == "soc_top_dft"
    assert view.instance_prefix == "core_inst__core_inst__"
    assert view.channel_ins == ("dft_ci[0]", "dft_ci[1]")
    assert view.channel_bits == ("dft_co",) or view.channel_bits == ("dft_co[0]",)


def test_extest_grades_as_without_the_network(shared: Soc, apart: Soc) -> None:
    assert shared.verdicts() == apart.verdicts()
    patterns = json.loads(shared.extest.read_text("utf-8"))
    assert patterns and all(p["channel_seqs"] for p in patterns)
    # No select: dft_sel idles at 0, the SoC's value.
    assert not any(SELECT in str(p["capture_pi_values"]) for p in patterns)
    unset = shared.unset(patterns)
    replayed = replay_on_cells(
        shared.cfg, shared.extest, shared.root / "replay_extest", unknown_inputs=unset
    )
    assert replayed == []
    assert (
        chip_credit_not_reproduced(
            shared.cfg, shared.extest, "scan_extest", environment=unset
        )
        == []
    )


def test_every_blocks_intest_holds_on_the_same_chip(shared: Soc) -> None:
    shared.block_credits_hold("blkB", "u_b", shared.retarget("blkB"))
    group = broadcast_patterns_path(shared.scopes.blocks["u_a"], "bcast0")
    for name, instance in (("blkA", "u_a"), ("blkC", "u_c")):
        shared.block_credits_hold(name, instance, group)


def test_the_shell_is_graded_together(shared: Soc) -> None:
    from faultflow.runner.runner import _load_core
    from faultflow.scan.cell_map import resolve_scan_cell_map
    from faultflow.scan.shell_grade import shell_sites

    core = _load_core()
    view = shared.view(json.loads(shared.extest.read_text("utf-8")))
    cell_map = resolve_scan_cell_map(shared.cfg)
    sites = shell_sites(core, view, cell_map)
    module = view.module
    shell = {
        name for name in module["cells"] if not name.startswith(view.instance_prefix)
    }
    # The network's cells and the SoC's decompressor's and compactor's.
    assert any(not n.startswith("core_inst__") for n in shell)
    assert any(n.startswith("core_inst__") for n in shell)
    assert sites


def test_extest_through_the_bypass_on_the_nested_chip(bypassed: Soc) -> None:
    patterns = json.loads(bypassed.extest.read_text("utf-8"))
    assert patterns and {p.get("access") for p in patterns} == {"bypass"}
    view = bypassed.view(patterns)
    assert view.top == "soc_top_dft" and view.scan_ins and not view.channel_ins
    unset = bypassed.unset(patterns)
    replayed = replay_on_cells(
        bypassed.cfg, bypassed.extest, bypassed.root / "replay", unknown_inputs=unset
    )
    assert replayed == []
    bypassed.block_credits_hold("blkA", "u_a", bypassed.retarget("blkA"))


def test_behind_the_tap_the_soc_is_what_every_mode_selects(tap: Soc) -> None:
    access = tap.manifest["wrapper"]["access"]
    assert set(access["block_setups"]) == {"u_a", "u_b"}
    assert {"dft_sel", "comp_bypass"} <= set(access["controls"])
    by = {r["instance"]: r for r in tap.manifest["compressed_blocks"]}
    assert [by[i]["select"]["value"] for i in ("u_a", "u_b")] == [1, 2]
    patterns = json.loads(tap.extest.read_text("utf-8"))
    assert patterns and all(p["setup"] for p in patterns)
    unset = tap.unset(patterns)
    replayed = replay_on_cells(
        tap.cfg, tap.extest, tap.root / "replay_extest", unknown_inputs=unset
    )
    assert replayed == []
    for name, instance in (("blkA", "u_a"), ("blkB", "u_b")):
        tap.block_credits_hold(name, instance, tap.retarget(name))
