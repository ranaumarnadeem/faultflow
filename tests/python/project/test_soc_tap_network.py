"""A SoC whose blocks share generated channel pins (``soc.dft``) beside a TAP
(``soc.test_access``).

``dft_sel``, which names the block the compacted channels show, may be one of the
TAP's controls, though no glue input: a TDR as wide as the bus, which the generated
network reads inside the chip, so the chip has no select pins. Every mode's program
leaves it at 0 and each block has an INTEST program of its own, the mode's with its
number: its retargeted patterns start with it. Three blocks: a two-bit select.

- A block's patterns replay on the chip after their program, and every credit of its
  INTEST holds there; after another block's program they don't replay.
- EXTEST grades as with everything on pins, and its patterns are the wrapped chip's.
- Left out of the controls, ``dft_sel`` stays pins beside the TAP."""

from __future__ import annotations

import dataclasses
import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from faultflow.config import load_config
from faultflow.project.manifest import ProjectError, load_soc_project
from faultflow.project.soc_flow import (
    SocScopes,
    block_sites,
    build_soc,
    project_output,
    run_soc_project,
)
from scan_credit import soc_compressed_credit_not_reproduced
from scan_replay import replay_on_cells
from soc_v2_fixtures import write_soc_v2
from warptap_helpers import skip_unless_warptap
from wrap_flow import manifest_validator

SELECT = "dft_sel"
MODE_PINS = ("t_intest", "t_extest")
BLOCKS = {"u_a": "blkA", "u_b": "blkB", "u_c": "blkC"}

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("yosys") is None, reason="needs Yosys on PATH"),
]


def _access(*controls: str) -> dict[str, Any]:
    return {
        "controls": list(controls),
        "reset": {"port": "rst_a", "active": "high"},
        "jtag": {"tck_max_mhz": 10},
    }


def _tools() -> None:
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")
    skip_unless_warptap("warptap.tap_integrity")


def _project(root: Path, **soc: Any) -> Path:
    """write_soc_v2()'s SoC of compressed, compacted blocks with a third one: the
    first block again, its wrapper chain the last of the SoC's one chain."""
    path = write_soc_v2(root, compressed=True, compact=True, **soc)
    glue = root / "soc_glue.v"
    text = glue.read_text(encoding="utf-8")
    for old, new in (
        ("output chip_out);", "output chip_out, output [3:0] acc_c, output carry_c);"),
        ("wire w_mid;", "wire w_mid; wire w_c;"),
        (".wbr_so_ext(wso)", ".wbr_so_ext(w_c)"),
        (
            "  assign chip_out",
            "  alu_acc u_c(.clk(clk), .rst(rst_b), .add_sub(add_sub), .b(count_o),\n"
            "              .acc(acc_c), .carry(carry_c), .scan_en(scan_en),\n"
            "              .wbr_si_ext(w_c), .wbr_so_ext(wso),\n"
            "              .wbr_intest(t_intest), .wbr_extest(t_extest));\n"
            "  assign chip_out",
        ),
    ):
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    glue.write_text(text, encoding="utf-8")
    data = json.loads(path.read_text(encoding="utf-8"))
    first = data["blocks"][0]
    data["blocks"].append({**first, "name": "blkC", "soc_instance": "u_c"})
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


class Soc:
    """The project run under `root`, its EXTEST patterns, and each block's INTEST
    patterns retargeted onto the SoC."""

    def __init__(self, root: Path, **soc: Any) -> None:
        from faultflow.cli import main
        from faultflow.service.flow import FlowService

        self.root = root
        self.extest = root / "extest.json"
        self.intest = {name: root / f"{name}.json" for name in BLOCKS}
        with pytest.MonkeyPatch.context() as patch:
            patch.chdir(root)
            path = _project(root, **soc)
            project = load_soc_project(path)
            service = FlowService()
            self.scopes: SocScopes = run_soc_project(
                project,
                load_config(project.base_config, project.soc.top),
                run_atpg=service.run_atpg,
                check_scan=service.check_scan,
                out=project_output(project),
                soc_patterns=self.extest,
            )
            for instance, name in BLOCKS.items():
                command = ["project", "retarget", "-p", str(path), "--block", name]
                out = ["--out", str(self.intest[instance])]
                assert main([*command, *out]) == 0, name
        self.cfg = self.scopes.soc
        self.manifest: dict[str, Any] = json.loads(
            self.cfg.scan_manifest_path.read_text("utf-8")
        )
        self.records = {r["instance"]: r for r in self.manifest["compressed_blocks"]}

    def chip(self) -> dict[str, Any]:
        dft = self.manifest["dft"]
        data = json.loads(Path(str(dft["json"])).read_text("utf-8"))
        return dict(data["modules"][str(dft["top"])])

    def core(self) -> dict[str, Any]:
        path = Path(str(self.manifest["generic_json"]))
        return dict(json.loads(path.read_text("utf-8"))["modules"][self.cfg.top])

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

    def verdicts(self) -> dict[tuple[str, str], tuple[str, str]]:
        """(site key, type) -> (status, exclusion) in the EXTEST campaign."""
        with sqlite3.connect(self.cfg.db_path) as conn:
            rows = conn.execute(
                "SELECT fault_site_key, lower(fault_type), CASE WHEN collapsed_into "
                "IS NULL THEN status ELSE 'collapsed' END, exclusion FROM faults "
                "WHERE campaign_id = (SELECT MAX(id) FROM campaigns WHERE "
                "campaign_type = 'scan_extest')"
            ).fetchall()
        assert rows
        return {(str(r[0]), str(r[1])): (str(r[2]), str(r[3])) for r in rows}


def _load(path: Path) -> list[dict[str, Any]]:
    return list(json.loads(path.read_text(encoding="utf-8")))


@pytest.fixture(scope="module")
def pins(tmp_path_factory: pytest.TempPathFactory) -> Soc:
    _tools()
    return Soc(tmp_path_factory.mktemp("pins"), dft=(2, 2), hold={"rst_a": 0})


@pytest.fixture(scope="module")
def tap(tmp_path_factory: pytest.TempPathFactory) -> Soc:
    _tools()
    access = _access(*MODE_PINS, SELECT)
    return Soc(tmp_path_factory.mktemp("tap"), dft=(2, 2), test_access=access)


@pytest.fixture(scope="module")
def mixed(tmp_path_factory: pytest.TempPathFactory) -> Soc:
    """The mode pins behind the TAP, the select still pins."""
    _tools()
    access = _access(*MODE_PINS)
    return Soc(tmp_path_factory.mktemp("mixed"), dft=(2, 2), test_access=access)


def test_the_select_is_a_register_of_the_soc(tap: Soc) -> None:
    manifest = tap.manifest
    manifest_validator().validate(manifest)
    ports = tap.chip()["ports"]
    assert {"dft_ci", "dft_co", "tck", "tms", "tdi", "trst_n", "tdo"} <= set(ports)
    assert not {SELECT, *MODE_PINS} & set(ports)
    select = tap.core()["ports"][SELECT]
    assert select["direction"] == "output" and len(select["bits"]) == 2
    assert manifest["dft"]["select_pins"] == []
    assert manifest["dft"]["select_control"] == SELECT
    access = manifest["wrapper"]["access"]
    assert access["exports"] == [SELECT]
    assert access["controls"][SELECT]["nets"] == select["bits"]
    for value, instance in enumerate(BLOCKS):
        assert tap.records[instance]["select"] == {
            "pins": [],
            "control": SELECT,
            "value": value,
        }


def test_each_block_has_its_own_program(tap: Soc) -> None:
    access = tap.manifest["wrapper"]["access"]
    programs = access["block_setups"]
    assert list(programs) == list(BLOCKS)
    # The first block is the select's 0: the mode's own program.
    assert programs["u_a"] == access["setups"]["intest"]
    assert len({json.dumps(p) for p in programs.values()}) == 3
    for instance in BLOCKS:
        patterns = _load(tap.intest[instance])
        assert patterns and all(p["setup"] == programs[instance] for p in patterns)
        assert all(p["access"] == f"block:{instance}" for p in patterns)
        assert not any(
            SELECT in pin for p in patterns for pin in p["capture_pi_values"]
        )
    assert all(p["setup"] == access["setups"]["extest"] for p in _load(tap.extest))


@pytest.mark.parametrize("instance", list(BLOCKS))
@pytest.mark.parametrize("which", ["tap", "mixed"])
def test_a_blocks_patterns_run_on_the_chip(
    request: pytest.FixtureRequest, tmp_path: Path, which: str, instance: str
) -> None:
    """Every INTEST credit of the block holds on the chip, whatever the rest of the
    SoC's inputs are."""
    from faultflow.project.identity import soc_identities
    from faultflow.runner.runner import _load_core
    from faultflow.scan.cell_map import resolve_scan_cell_map

    soc: Soc = request.getfixturevalue(which)
    path, name = soc.intest[instance], BLOCKS[instance]
    patterns = _load(path)
    if which == "mixed":
        value = list(BLOCKS).index(instance)
        for k in range(2):
            pin = f"{SELECT}[{k}]"
            held = bool((value >> k) & 1)
            assert all(p["capture_pi_values"][pin] == held for p in patterns)
    unset = soc.unset(patterns)
    assert unset
    core = _load_core()
    assert core is not None
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(soc.root)
        replay = tmp_path / "replay"
        assert replay_on_cells(soc.cfg, path, replay, unknown_inputs=unset) == []
        sites = block_sites(soc.scopes)
        rows = core.list_site_keys(
            str(soc.scopes.build.composed),
            str(resolve_scan_cell_map(soc.cfg)),
            "fail",
            [],
        )
        soc_sites: dict[str, set[str]] = {}
        for key, owners in soc_identities(list(rows), sites).items():
            for owner, own in owners:
                if owner == name:
                    soc_sites.setdefault(own, set()).add(key)
        missing = soc_compressed_credit_not_reproduced(
            soc.scopes.blocks[instance], soc.cfg, path, soc_sites, unset
        )
    assert soc_sites and [c for c in missing if c[0] in soc_sites] == []


def test_another_blocks_program_shows_another_block(tap: Soc, tmp_path: Path) -> None:
    """(The first and the third block are one design, fed by the same channels: their
    responses are the same.)"""
    programs = tap.manifest["wrapper"]["access"]["block_setups"]
    for own, other in (("u_b", "u_a"), ("u_b", "u_c"), ("u_c", "u_b")):
        patterns = _load(tap.intest[own])
        wrong = tmp_path / f"{own}_{other}.json"
        wrong.write_text(
            json.dumps([{**p, "setup": programs[other]} for p in patterns]),
            encoding="utf-8",
        )
        replay = tmp_path / f"replay_{own}_{other}"
        assert replay_on_cells(tap.cfg, wrong, replay) != [], (own, other)


def test_extest_grades_as_with_everything_on_pins(pins: Soc, tap: Soc) -> None:
    reference, graded = pins.verdicts(), tap.verdicts()
    controls = tap.manifest["wrapper"]["access"]["controls"]
    stems = {f"net:{bit}:stem" for c in controls.values() for bit in c["nets"]}
    assert set(reference) <= set(graded), sorted(set(reference) - set(graded))[:5]
    moved = {key for key in reference if graded[key] != reference[key]}
    assert moved and {site for site, _ in moved} <= stems, sorted(moved)[:5]
    assert all(graded[key][1] == "jtag" for key in moved), sorted(moved)[:5]
    select = {f"net:{bit}:stem" for bit in controls[SELECT]["nets"]}
    assert {graded[key][1] for key in graded if key[0] in select} == {"jtag"}
    left = {
        key: verdict
        for key, verdict in graded.items()
        if key not in reference
        and verdict[1] not in ("jtag", "clock", "reset")
        and verdict[0] not in ("redundant", "collapsed")
    }
    assert not left, sorted(left.items())[:5]


@pytest.mark.parametrize("which", ["pins", "tap"])
def test_extest_is_the_wrapped_chips(
    request: pytest.FixtureRequest, tmp_path: Path, which: str
) -> None:
    """What a tester connects to is the SoC in its network: EXTEST's patterns, and
    their STIL, are that chip's."""
    from faultflow.cli import main

    soc: Soc = request.getfixturevalue(which)
    unset = soc.unset(_load(soc.extest))
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(soc.root)
        replay = tmp_path / "replay"
        assert replay_on_cells(soc.cfg, soc.extest, replay, unknown_inputs=unset) == []
        assert (
            soc_compressed_credit_not_reproduced(
                soc.cfg, soc.cfg, soc.extest, None, unset, "scan_extest"
            )
            == []
        )
        stil = tmp_path / "extest.stil"
        command = ["project", "write-patterns", "-p", str(soc.root / "project.json")]
        files = ["--patterns", str(soc.extest), "--out", str(stil)]
        assert main([*command, *files]) == 0
    text = stil.read_text(encoding="utf-8")
    assert '"dft_ci[0]"' in text
    assert (f'"{SELECT}' in text) == (which == "pins")


@pytest.mark.parametrize(
    ("dft", "rtl", "said"),
    [
        (None, "", "dft_sel isn't an input of the SoC; the channel network's"),
        ((2, 2), "input dft_sel, ", "a port of the SoC too"),
    ],
    ids=["no-network", "glue-port"],
)
def test_a_select_there_is_none_of_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dft: tuple[int, int] | None,
    rtl: str,
    said: str,
) -> None:
    _tools()
    monkeypatch.chdir(tmp_path)
    access = _access(*MODE_PINS, SELECT)
    path = _project(tmp_path, dft=dft, test_access=access)
    glue = tmp_path / "soc_glue.v"
    text = glue.read_text(encoding="utf-8")
    glue.write_text(text.replace("input scan_en, ", f"input scan_en, {rtl}"), "utf-8")
    project = load_soc_project(path)
    config = load_config(project.base_config, project.soc.top)
    with pytest.raises(ProjectError, match=said):
        build_soc(project, config, tmp_path / "out")


def test_a_network_that_reads_the_register_wrong_is_caught(
    tap: Soc, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import faultflow.project.channel_network as network_module

    original = network_module.network_wrapper_verilog

    def inverted(*args: Any, **kwargs: Any) -> str:
        rtl: str = original(*args, **kwargs)
        assert rtl.count(f"case ({SELECT})") == 1
        return rtl.replace(f"case ({SELECT})", f"case (~{SELECT})")

    monkeypatch.setattr(network_module, "network_wrapper_verilog", inverted)
    monkeypatch.chdir(tap.root)
    project = load_soc_project(tap.root / "project.json")
    config = load_config(project.base_config, project.soc.top)
    with pytest.raises(ProjectError, match="channel network is wrong"):
        build_soc(project, dataclasses.replace(config), tmp_path / "wrong")
