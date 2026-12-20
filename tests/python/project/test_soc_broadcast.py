"""soc.dft.broadcast: copies of one compressed block tested at once.

The SoC holds ``alu_acc`` twice (blkA ``u_a``, blkC ``u_c``) beside ``ctr_fsm`` (blkB),
on two channel pins in and four out. With broadcast the two copies share a select
value, 3, after the three blocks' own: the same channel words reach both and each
copy's compacted channels come out on two pins of their own. Their INTEST runs once,
on blkA, and stands for blkC too -- because its patterns, retargeted onto both copies
at once, replay on the SoC chip and on its sky130 cells, and every credit is
reproduced there on each copy's own pins.

The same SoC without broadcast tests the copies one at a time: its numbers are the
same, fault for fault, and its tester program twice as long for the copies."""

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
    soc_chip_coverage,
)
from scan_credit import soc_compressed_credit_not_reproduced
from scan_replay import replay_on_cells
from soc_v2_fixtures import add_alu_copy, write_soc_v2
from warptap_helpers import skip_unless_warptap

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("yosys") is None, reason="needs Yosys on PATH"),
]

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
    """The three-block SoC run under `root`, with or without broadcast."""

    def __init__(self, root: Path, broadcast: bool, **soc: Any) -> None:
        from faultflow.service.flow import FlowService

        self.root = root
        with pytest.MonkeyPatch.context() as patch:
            patch.chdir(root)
            path = add_alu_copy(
                root, write_soc_v2(root, compressed=True, compact=True, **soc)
            )
            data = json.loads(path.read_text(encoding="utf-8"))
            data["soc"]["dft"]["broadcast"] = broadcast
            path.write_text(json.dumps(data), encoding="utf-8")
            self.path = path
            self.project = load_soc_project(path)
            service = FlowService()
            self.scopes: SocScopes = run_soc_project(
                self.project,
                load_config(self.project.base_config, self.project.soc.top),
                run_atpg=service.run_atpg,
                check_scan=service.check_scan,
                out=project_output(self.project),
            )
            self.chip = soc_chip_coverage(self.project, self.scopes)
        self.cfg = self.scopes.soc
        self.manifest: dict[str, Any] = json.loads(
            self.cfg.scan_manifest_path.read_text("utf-8")
        )

    def group(self) -> dict[str, Any]:
        (group,) = self.manifest["broadcast_groups"]
        return dict(group)

    def patterns_path(self) -> Path:
        return broadcast_patterns_path(self.scopes.blocks["u_a"], "bcast0")

    def unset(self, patterns: list[dict[str, Any]]) -> list[str]:
        """The chip's inputs `patterns` leave to the environment."""
        from faultflow.scan.cell_map import resolve_scan_cell_map
        from faultflow.scan.tester_program import chip_of
        from faultflow.wrap.serial import for_patterns

        cells = json.loads(resolve_scan_cell_map(self.cfg).read_text("utf-8"))
        view = chip_of(for_patterns(self.manifest, patterns, cells))
        driven = {view.scan_enable, *view.clocks, *view.channel_ins, *view.scan_ins}
        driven |= {"tck", "tms", "tdi", "trst_n"}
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


def _detected(db: Path) -> set[tuple[str, str]]:
    with sqlite3.connect(db) as conn:
        rows = conn.execute(
            "SELECT fault_site_key, fault_type FROM faults WHERE campaign_id = "
            "(SELECT MAX(id) FROM campaigns WHERE campaign_type = 'scan') "
            "AND status = 'detected'"
        ).fetchall()
    return {(str(k), str(t)) for k, t in rows}


@pytest.fixture(scope="module")
def together(tmp_path_factory: pytest.TempPathFactory) -> Soc:
    _tools()
    return Soc(tmp_path_factory.mktemp("together"), True, dft=(2, 4))


@pytest.fixture(scope="module")
def apart(tmp_path_factory: pytest.TempPathFactory) -> Soc:
    _tools()
    return Soc(tmp_path_factory.mktemp("apart"), False, dft=(2, 4))


@pytest.fixture(scope="module")
def tap(tmp_path_factory: pytest.TempPathFactory) -> Soc:
    _tools(tap=True)
    access = {
        "controls": [*MODE_PINS, SELECT],
        "reset": {"port": "rst_a", "active": "high"},
        "jtag": {"tck_max_mhz": 10},
    }
    return Soc(tmp_path_factory.mktemp("tap"), True, dft=(2, 4), test_access=access)


def test_the_copies_are_one_group_after_the_blocks(together: Soc) -> None:
    group = together.group()
    assert group["name"] == "bcast0" and group["members"] == ["u_a", "u_c"]
    assert group["instance"] == "group:bcast0"
    # Three blocks and the group: dft_sel 0..3, the group 3.
    assert group["select"] == {"pins": ["dft_sel[0]", "dft_sel[1]"], "value": 3}
    assert group["channel_ins"] == ["dft_ci[0]", "dft_ci[1]"]
    assert group["member_outs"] == {
        "u_a": ["dft_co[0]", "dft_co[1]"],
        "u_c": ["dft_co[2]", "dft_co[3]"],
    }
    assert len(group["fanout"]) == 4 and group["fanout"][:2] == group["fanout"][2:]
    # Each copy keeps its own value.
    by = {r["instance"]: r for r in together.manifest["compressed_blocks"]}
    assert [by[i]["select"]["value"] for i in ("u_a", "u_b", "u_c")] == [0, 1, 2]
    assert together.manifest["dft"]["broadcast"] == {"groups": ["bcast0"], "alone": {}}
    # blkC runs no INTEST: blkA's campaign stands for it.
    assert together.scopes.credited_by == {"u_c": "u_a"}
    assert together.scopes.campaign_of("u_c") is together.scopes.blocks["u_a"]
    assert not together.scopes.blocks["u_c"].db_path.exists()


def test_without_broadcast_the_soc_is_as_before(apart: Soc) -> None:
    assert "broadcast_groups" not in apart.manifest
    assert "broadcast" not in apart.manifest["dft"]
    assert apart.scopes.credited_by == {} and apart.scopes.broadcast == []
    assert apart.chip.broadcast == []
    assert apart.manifest["dft"]["select_pins"] == ["dft_sel[0]", "dft_sel[1]"]


def test_one_load_tests_both_copies_on_their_own_pins(together: Soc) -> None:
    from faultflow.scan.cell_map import resolve_scan_cell_map
    from faultflow.scan.tester_program import chip_of
    from faultflow.wrap.serial import for_patterns

    dest = together.patterns_path()
    patterns = json.loads(dest.read_text("utf-8"))
    assert patterns
    for pattern in patterns:
        assert pattern["access"] == "group:bcast0"
        assert pattern["capture_pi_values"]["dft_sel[0]"] is True
        assert pattern["capture_pi_values"]["dft_sel[1]"] is True
    cells = json.loads(resolve_scan_cell_map(together.cfg).read_text("utf-8"))
    view = chip_of(for_patterns(together.manifest, patterns, cells))
    assert view.channel_ins == ("dft_ci[0]", "dft_ci[1]")
    assert view.channel_bits == tuple(f"dft_co[{k}]" for k in range(4))
    unset = together.unset(patterns)
    replayed = replay_on_cells(
        together.cfg, dest, together.root / "replay", unknown_inputs=unset
    )
    assert replayed == []
    sites = together.soc_sites()
    leader = together.scopes.blocks["u_a"]
    credited = _detected(leader.db_path)
    group = together.group()
    for instance, name in (("u_a", "blkA"), ("u_c", "blkC")):
        mine = group["member_outs"][instance]
        other = group["member_outs"]["u_c" if instance == "u_a" else "u_a"]
        # Every credit of the campaign holds on each copy, on its own pins.
        missing = soc_compressed_credit_not_reproduced(
            leader, together.cfg, dest, sites[name], unset, observe=mine
        )
        assert [c for c in missing if c[0] in sites[name]] == [], name
        # A fault of one copy shows on its pins, not the other's: only the few
        # sites the copies share (the scan enable's stem) reach both.
        crossing = soc_compressed_credit_not_reproduced(
            leader, together.cfg, dest, sites[name], unset, observe=other
        )
        shown = len(credited) - len(crossing)
        assert shown * 20 < len(credited), (name, shown, len(credited))


def test_the_numbers_are_those_of_one_copy_at_a_time(together: Soc, apart: Soc) -> None:
    # The copies' campaigns one at a time credit what blkA's credits, fault for fault.
    assert _detected(apart.scopes.blocks["u_c"].db_path) == _detected(
        together.scopes.blocks["u_a"].db_path
    )
    assert _detected(apart.scopes.blocks["u_a"].db_path) == _detected(
        together.scopes.blocks["u_a"].db_path
    )

    def scopes(soc: Soc) -> dict[str, tuple[int, int, int, int]]:
        return {
            s.name: (s.owned, s.owned_detected, s.excluded, s.total)
            for s in soc.chip.scopes
        }

    assert scopes(together) == scopes(apart)
    assert (together.chip.chip_denominator, together.chip.chip_detected) == (
        apart.chip.chip_denominator,
        apart.chip.chip_detected,
    )


def test_the_report_counts_the_tester_cycles(together: Soc) -> None:
    from faultflow.reporter.soc import write_soc_report

    (run,) = together.chip.broadcast
    assert run["name"] == "bcast0" and run["names"] == ["blkA", "blkC"]
    assert run["members"] == ["u_a", "u_c"] and run["replayed"] is True
    assert run["patterns"] == len(json.loads(together.patterns_path().read_text()))
    assert 0 < run["tester_cycles"] < run["tester_cycles_one_at_a_time"]
    assert run["tester_cycles_one_at_a_time"] == 2 * run["tester_cycles"]
    json_path, txt_path = write_soc_report(together.chip, together.root / "report")
    assert json.loads(json_path.read_text("utf-8"))["broadcast"] == [run]
    assert "bcast0: blkA, blkC:" in txt_path.read_text("utf-8")


def test_a_group_and_a_copy_retarget_from_the_command_line(together: Soc) -> None:
    from faultflow.cli import main

    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(together.root)
        for name in ("bcast0", "blkC"):
            dest = together.root / f"{name}_on_soc.json"
            command = ["project", "retarget", "-p", str(together.path)]
            assert main([*command, "--block", name, "--out", str(dest)]) == 0, name
            patterns = json.loads(dest.read_text("utf-8"))
            access = "group:bcast0" if name == "bcast0" else "block:u_c"
            assert {p["access"] for p in patterns} == {access}
    # blkC alone: blkA's patterns on blkC's own select value.
    alone = json.loads((together.root / "blkC_on_soc.json").read_text("utf-8"))
    assert alone[0]["capture_pi_values"]["dft_sel[1]"] is True
    assert alone[0]["capture_pi_values"]["dft_sel[0]"] is False


def test_behind_the_tap_the_group_has_a_program_of_its_own(tap: Soc) -> None:
    access = tap.manifest["wrapper"]["access"]
    assert set(access["block_setups"]) == {"u_a", "u_b", "u_c", "group:bcast0"}
    group = tap.group()
    assert group["select"] == {"pins": [], "control": SELECT, "value": 3}
    dest = tap.patterns_path()
    patterns = json.loads(dest.read_text("utf-8"))
    assert patterns and all(p["setup"] for p in patterns)
    assert not any(SELECT in str(p["capture_pi_values"]) for p in patterns)
    unset = tap.unset(patterns)
    assert (
        replay_on_cells(tap.cfg, dest, tap.root / "replay", unknown_inputs=unset) == []
    )
    sites = tap.soc_sites()
    leader = tap.scopes.blocks["u_a"]
    for instance, name in (("u_a", "blkA"), ("u_c", "blkC")):
        missing = soc_compressed_credit_not_reproduced(
            leader,
            tap.cfg,
            dest,
            sites[name],
            unset,
            observe=group["member_outs"][instance],
        )
        assert [c for c in missing if c[0] in sites[name]] == [], name
