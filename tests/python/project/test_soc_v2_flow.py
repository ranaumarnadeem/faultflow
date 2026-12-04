"""The faultflow_project_v2 flow on the SoC soc_v2_fixtures builds: two blocks Yosys
synthesizes (an accumulator and a counter), each wrapped with the IEEE 1500 wrapper
ff.py wrap puts on and scanned on its own; glue that strings their wrapper chains
into one, brings their core chains and mode pins to SoC pins, and routes the
interconnect through inverters (or through bare wires, one reset for both)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from faultflow.config import load_config
from faultflow.project.manifest import load_soc_project
from faultflow.project.soc_flow import build_soc
from soc_v2_fixtures import write_soc_v2
from wrap_flow import manifest_validator


@pytest.fixture
def flow_tools() -> None:
    from faultflow.runner.runner import _load_core

    if shutil.which("yosys") is None or _load_core() is None:
        pytest.skip("needs Yosys on PATH and the C++ core")
    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")


@pytest.mark.unit
def test_a_project_refuses_a_test_setup_program(tmp_path: Path) -> None:
    """[scan] test_setup is one chip's; a project's blocks and SoC would each need
    their own. Refused before anything is built."""
    import dataclasses
    from typing import cast

    from faultflow.config import SKY130_CELL_LIB
    from faultflow.project.manifest import ProjectError
    from faultflow.project.soc_flow import run_soc_project

    ofs = tmp_path / "base.ofs"
    ofs.write_text(f"[design]\ncell_lib = {SKY130_CELL_LIB}\n", encoding="utf-8")
    base = load_config(ofs, "soc")
    base = dataclasses.replace(
        base, scan=dataclasses.replace(base.scan, test_setup=tmp_path / "setup.json")
    )
    with pytest.raises(ProjectError, match="test_setup"):
        run_soc_project(
            cast(Any, None),
            base,
            run_atpg=lambda *a, **k: None,
            check_scan=lambda cfg: None,
            out=tmp_path / "out",
        )


@pytest.mark.integration
def test_the_soc_is_composed_traced_and_recorded(
    tmp_path: Path, flow_tools: None
) -> None:
    """The SoC's chains traced on its cells, one wrapper record over both blocks'
    rings, its sky130 Verilog, and the inputs soc.hold names held in its tests --
    unless the base config holds one of them the other way."""
    import dataclasses

    from faultflow.project.manifest import ProjectError

    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        project = load_soc_project(write_soc_v2(tmp_path, hold={"en": 1}))
        base = load_config(project.base_config, project.soc.top)
        against = dataclasses.replace(
            base, scan=dataclasses.replace(base.scan, hold=(("en", 0),))
        )
        with pytest.raises(ProjectError, match="soc.hold holds en at 1"):
            build_soc(project, against, tmp_path / "out")
        build = build_soc(project, base, tmp_path / "out")
        manifest = json.loads(build.cfg.scan_manifest_path.read_text("utf-8"))
        verilog = Path(manifest["sky130_verilog"]).read_text(encoding="utf-8")
    assert build.cfg.scan.hold == (("en", 1),)
    manifest_validator().validate(manifest)
    chains = [(c["scan_in"], c["scan_out"], c["kind"]) for c in manifest["chains"]]
    assert chains == [
        ("si_a", "so_a", "core"),
        ("si_b", "so_b", "core"),
        ("wsi", "wso", "wrapper"),
    ]
    assert manifest["scan_enable"] == "scan_en"
    wrapper = manifest["wrapper"]
    assert wrapper["holds"]["extest"] == {"t_intest": 0, "t_extest": 1}
    assert wrapper["holds"]["intest"] == {"t_intest": 1, "t_extest": 0}
    labels = [cell["label"] for cell in wrapper["cells"]]
    # A's ring, then B's, along the one wrapper chain.
    assert labels[0].startswith("blkA/") and labels[-1].startswith("blkB/")
    assert [cell["position"] for cell in wrapper["cells"]] == list(range(len(labels)))
    assert "$scanff" not in verilog and "sky130_fd_sc_hd__sdfxtp_1" in verilog


def _negedge_counter(patch: pytest.MonkeyPatch, *, wired: bool) -> None:
    """u_b's flops on clk's falling edge, scanned on test mode
    (stitch._TestModeClocks): its scan_test_mode input driven from SoC input tm when
    `wired`, left open otherwise."""
    import soc_v2_fixtures

    patch.setattr(
        soc_v2_fixtures,
        "CTR_RTL",
        soc_v2_fixtures.CTR_RTL.replace("posedge clk", "negedge clk"),
    )
    if wired:
        glue = soc_v2_fixtures.GLUE_RTL.replace(
            "input wsi,", "input wsi, input tm,"
        ).replace(
            ".scan_en(scan_en), .scan_in(si_b),",
            ".scan_en(scan_en), .scan_test_mode(tm), .scan_in(si_b),",
        )
        assert glue.count("tm") > soc_v2_fixtures.GLUE_RTL.count("tm")
        patch.setattr(soc_v2_fixtures, "GLUE_RTL", glue)


@pytest.mark.integration
def test_a_soc_holds_its_blocks_test_mode_input(
    tmp_path: Path, flow_tools: None
) -> None:
    """A block whose falling-edge flops were scanned on test mode: the SoC drives
    its test-mode input from a SoC input, which its scan test holds at 1 (there
    the flops capture on the rising edge) and its manifest records."""
    from faultflow.service.flow import FlowService

    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        _negedge_counter(patch, wired=True)
        project = load_soc_project(write_soc_v2(tmp_path))
        base = load_config(project.base_config, project.soc.top)
        build = build_soc(project, base, tmp_path / "out")
        FlowService().check_scan(build.cfg)
        manifest = json.loads(build.cfg.scan_manifest_path.read_text("utf-8"))
    assert manifest["test_mode_port"] == "tm"
    assert manifest["clock_ports"] == ["clk"]
    manifest_validator().validate(manifest)


@pytest.mark.integration
def test_a_soc_refuses_a_blocks_test_mode_input_no_soc_input_drives(
    tmp_path: Path, flow_tools: None
) -> None:
    from faultflow.project.manifest import ProjectError

    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        _negedge_counter(patch, wired=False)
        project = load_soc_project(write_soc_v2(tmp_path))
        base = load_config(project.base_config, project.soc.top)
        with pytest.raises(ProjectError, match=r"blkB.*scan_test_mode"):
            build_soc(project, base, tmp_path / "out")


@pytest.mark.integration
def test_a_project_with_a_test_mode_block_runs_and_replays(
    tmp_path: Path, flow_tools: None
) -> None:
    """Each block's INTEST and the SoC's EXTEST with u_b on test mode: the chip
    number adds up, and the SoC's patterns replay on its cells, every credit
    reproduced."""
    from faultflow.project.soc_flow import run_soc_project, soc_chip_coverage
    from faultflow.service.flow import FlowService
    from scan_credit import credit_not_reproduced
    from scan_replay import replay_on_cells

    patterns = tmp_path / "soc_extest.json"
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        _negedge_counter(patch, wired=True)
        project = load_soc_project(write_soc_v2(tmp_path))
        base = load_config(project.base_config, project.soc.top)
        service = FlowService()
        scopes = run_soc_project(
            project,
            base,
            run_atpg=service.run_atpg,
            check_scan=service.check_scan,
            out=tmp_path / "out",
            soc_patterns=patterns,
        )
        chip = soc_chip_coverage(project, scopes)
        replayed = replay_on_cells(scopes.soc, patterns, tmp_path / "replay")
        reproduced = credit_not_reproduced(
            scopes.soc, patterns, campaign_type="scan_extest"
        )
    assert chip.guards["handoffs_owned"]
    assert chip.chip_denominator == sum(s.owned for s in chip.scopes)
    assert replayed == []
    assert reproduced == []
    exported = json.loads(patterns.read_text(encoding="utf-8"))
    assert all(p["capture_pi_values"]["tm"] is True for p in exported)


@pytest.mark.integration
def test_the_soc_records_its_declared_clocks_off_levels(
    tmp_path: Path, flow_tools: None
) -> None:
    """[clocks] checked against the SoC's scan clocks and its off levels recorded
    in the SoC's scan manifest, as ff.py scan records a chip's."""
    import dataclasses

    from faultflow.config import ClockSpec
    from faultflow.project.manifest import ProjectError

    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        project = load_soc_project(write_soc_v2(tmp_path))
        base = load_config(project.base_config, project.soc.top)
        wrong = dataclasses.replace(base, clocks=(ClockSpec("nope"),))
        with pytest.raises(ProjectError, match="nope is not an input"):
            build_soc(project, wrong, tmp_path / "wrong")
        declared = dataclasses.replace(base, clocks=(ClockSpec("clk", 1),))
        build = build_soc(project, declared, tmp_path / "out")
        manifest = json.loads(build.cfg.scan_manifest_path.read_text("utf-8"))
    assert manifest["clock_ports"] == ["clk"]
    assert manifest["clock_off_states"] == [1]
    manifest_validator().validate(manifest)


@pytest.mark.integration
@pytest.mark.parametrize(
    "source,replaced",
    [
        # A clock buffer in a block: scan-check re-traces the flops to the SoC's clk.
        (
            "always @(posedge clk) begin",
            "wire ck; sky130_fd_sc_hd__clkbuf_1 u_ck(.A(clk), .X(ck));\n"
            "  always @(posedge ck) begin",
        ),
        # A clock gate in a block.
        (
            "always @(posedge clk) begin",
            "wire ck;\n"
            "  sky130_fd_sc_hd__dlclkp_1 u_cg(.CLK(clk), .GATE(en), .GCLK(ck));\n"
            "  always @(posedge ck) begin",
        ),
        # A flop whose D differs from its scan in, its output reaching a SoC output:
        # the normal-mode check has no netlist from before scan to compare it with.
        (
            "assign count=cnt_r; assign done=done_r;",
            "reg t; always @(posedge clk) t <= ~t;\n"
            "  assign count=cnt_r; assign done=done_r ^ t;",
        ),
    ],
    ids=["clock_buffer", "clock_gate", "toggling_output"],
)
def test_scan_check_passes_a_soc_whose_blocks_passed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flow_tools: None,
    source: str,
    replaced: str,
) -> None:
    import soc_v2_fixtures

    from faultflow.service.flow import FlowService

    assert source in soc_v2_fixtures.CTR_RTL
    monkeypatch.setattr(
        soc_v2_fixtures, "CTR_RTL", soc_v2_fixtures.CTR_RTL.replace(source, replaced)
    )
    monkeypatch.chdir(tmp_path)
    project = load_soc_project(write_soc_v2(tmp_path))
    base = load_config(project.base_config, project.soc.top)
    build = build_soc(project, base, tmp_path / "out")
    FlowService().check_scan(build.cfg)
    manifest = json.loads(build.cfg.scan_manifest_path.read_text("utf-8"))
    manifest_validator().validate(manifest)
    assert manifest["clock_ports"] == ["clk"]


@pytest.mark.integration
@pytest.mark.parametrize("wires", [False, True], ids=["inverters", "wires"])
def test_the_project_runs_and_counts_every_fault_once(
    tmp_path: Path, flow_tools: None, wires: bool
) -> None:
    """Each block's INTEST and the SoC's EXTEST, then the chip number: every fault
    counted once, each one a scope leaves to another graded there. The SoC's EXTEST
    patterns replay on the composed SoC's cells, and their every credit is
    reproduced there. With bare wires between the blocks (GLUE_WIRE_RTL) a wire is
    one SoC fault site standing for both blocks' port faults, and the shared reset
    one input reaching both."""
    from faultflow.project.soc_flow import run_soc_project, soc_chip_coverage
    from faultflow.service.flow import FlowService
    from scan_credit import credit_not_reproduced
    from scan_replay import replay_on_cells

    patterns = tmp_path / "soc_extest.json"
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        project = load_soc_project(write_soc_v2(tmp_path, wires=wires))
        base = load_config(project.base_config, project.soc.top)
        service = FlowService()
        scopes = run_soc_project(
            project,
            base,
            run_atpg=service.run_atpg,
            check_scan=service.check_scan,
            out=tmp_path / "out",
            soc_patterns=patterns,
        )
        chip = soc_chip_coverage(project, scopes)
        # The SoC's EXTEST patterns on its cells.
        replayed = replay_on_cells(scopes.soc, patterns, tmp_path / "replay")
        reproduced = credit_not_reproduced(
            scopes.soc, patterns, campaign_type="scan_extest"
        )
        report = json.loads(scopes.soc.coverage_json_path.read_text("utf-8"))
    assert chip.guards["handoffs_owned"]
    assert [s.name for s in chip.scopes] == ["blkA", "blkB", "soc"]
    assert all(s.owned > 0 for s in chip.scopes)
    assert chip.chip_denominator == sum(s.owned for s in chip.scopes)
    percent = chip.chip_coverage_percent
    assert percent is not None and percent > 80.0
    assert replayed == []
    assert reproduced == []
    # The SoC's EXTEST grades its glue and the boundary cells; the cores are
    # stubs, whatever of them it reads left to INTEST.
    parts = report["wrapper"]["parts"]
    assert set(parts) == {"core", "boundary", "mode", "glue"}
    assert parts["glue"]["denominator"] > 0 and parts["glue"]["detected"] > 0
    assert parts["boundary"]["denominator"] > 0
    assert parts["core"]["denominator"] == 0


@pytest.mark.integration
def test_a_soc_of_wsp_blocks_shares_one_wsp_and_counts_every_fault_once(
    tmp_path: Path, flow_tools: None
) -> None:
    """Blocks an IEEE 1500 WSP controls (GLUE_WSP_RTL): the SoC's record traces
    the WSP inputs they share to its pins -- WRSTN through an inverter -- and
    their WSI-WSO chain, their WSPs' flops stay out of its chains, and each test
    of it starts by loading the mode's instruction into both WIRs. The chip
    number counts every fault once; the SoC's EXTEST patterns replay on its cells,
    and their every credit is reproduced there."""
    from faultflow.project.soc_flow import run_soc_project, soc_chip_coverage
    from faultflow.scan.setup import setup_to_list
    from faultflow.service.flow import FlowService
    from faultflow.wrap.record import mode_setup
    from scan_credit import credit_not_reproduced
    from scan_replay import replay_on_cells

    patterns = tmp_path / "soc_extest.json"
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        project = load_soc_project(write_soc_v2(tmp_path, wsp=True))
        base = load_config(project.base_config, project.soc.top)
        service = FlowService()
        scopes = run_soc_project(
            project,
            base,
            run_atpg=service.run_atpg,
            check_scan=service.check_scan,
            out=tmp_path / "out",
            soc_patterns=patterns,
        )
        manifest = json.loads(scopes.build.cfg.scan_manifest_path.read_text("utf-8"))
        chip = soc_chip_coverage(project, scopes)
        replayed = replay_on_cells(scopes.soc, patterns, tmp_path / "replay")
        reproduced = credit_not_reproduced(
            scopes.soc, patterns, campaign_type="scan_extest"
        )
        report = json.loads(scopes.soc.coverage_json_path.read_text("utf-8"))
        exported = json.loads(patterns.read_text("utf-8"))
    manifest_validator().validate(manifest)
    wrapper = manifest["wrapper"]
    assert wrapper["control"] == "wsp"
    wsp = wrapper["wsp"]
    assert (wsp["chain"], wsp["wrck"], wsp["wso"]) == (["u_a", "u_b"], "wrck", "wso")
    assert wsp["pins"]["wrstn"] == {"port": "wrst", "inverted": True}
    assert wsp["pins"]["wsi"] == {"port": "wsi", "inverted": False}
    chains = [(c["scan_in"], c["scan_out"], c["kind"]) for c in manifest["chains"]]
    assert ("wbr_si", "wbr_so", "wrapper") in chains
    off_chain = sorted(f["instance"] for f in manifest["ineligible_ffs"])
    assert [f.split("__")[0] for f in off_chain] == ["u_a"] * 7 + ["u_b"] * 7
    extest = setup_to_list(mode_setup(manifest, "extest"))
    assert len(extest) == 1 + 2 * 3 + 1  # WRSTN, both instructions, the update
    assert exported and all(pattern["setup"] == extest for pattern in exported)
    assert chip.guards["handoffs_owned"]
    assert chip.chip_denominator == sum(s.owned for s in chip.scopes)
    percent = chip.chip_coverage_percent
    assert percent is not None and percent > 80.0
    assert replayed == []
    assert reproduced == []
    assert report["summary"]["excluded_wsp"] > 0


@pytest.mark.integration
@pytest.mark.parametrize("wires", [False, True], ids=["inverters", "wires"])
def test_hierarchical_coverage_holds_against_the_flat_soc(
    tmp_path: Path, flow_tools: None, wires: bool
) -> None:
    """The flat comparison: one functional scan test of the whole composed SoC, its
    wrappers in functional mode. Every fault it detects is detected by the
    hierarchical tests under one of its identities, or explained: a wrapper fault
    no mode can test (blackbox or hold unresolved, redundant), one a block's
    boundary or the scan path accounts for. And the chip number is the flat one's,
    within a point."""
    import sqlite3

    from faultflow.project.identity import BlockSites, soc_identities
    from faultflow.project.soc_flow import run_soc_project, soc_chip_coverage
    from faultflow.runner.runner import _load_core
    from faultflow.scan.cell_map import resolve_scan_cell_map
    from faultflow.service.flow import FlowService

    core = _load_core()
    assert core is not None
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        project = load_soc_project(write_soc_v2(tmp_path, wires=wires))
        base = load_config(project.base_config, project.soc.top)
        service = FlowService()
        scopes = run_soc_project(
            project,
            base,
            run_atpg=service.run_atpg,
            check_scan=service.check_scan,
            out=tmp_path / "out",
        )
        chip = soc_chip_coverage(project, scopes)
        flat = scopes.build.cfg
        assert flat.test_mode == "functional"
        service.run_atpg(flat, scan=True)
        cell_map = str(resolve_scan_cell_map(flat))
        composed = flat.scan_json_path
        soc_rows = list(core.list_site_keys(str(composed), cell_map, "fail", []))
        sites = {}
        for instance, cfg in scopes.blocks.items():
            module = json.loads(cfg.scan_json_path.read_text("utf-8"))["modules"][
                cfg.top
            ]
            inputs = frozenset(
                bit
                for port in module["ports"].values()
                if port["direction"] == "input"
                for bit in port["bits"]
                if isinstance(bit, int)
            )
            rows = tuple(
                dict(r)
                for r in core.list_site_keys(
                    str(cfg.scan_json_path), cell_map, "fail", []
                )
            )
            name = scopes.build.blocks[instance][0]
            sites[instance] = BlockSites(
                name, rows, inputs, scopes.build.remaps[instance]
            )
        identities = soc_identities(soc_rows, sites)

        def statuses(path: Path, campaign_type: str) -> dict[tuple[str, str], Any]:
            conn = sqlite3.connect(path)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT fault_site_key AS k, lower(fault_type) AS t, status, "
                "exclusion, blackbox_unresolved AS bb, hold_unresolved AS hold "
                "FROM faults WHERE campaign_id = (SELECT MAX(id) FROM campaigns "
                "WHERE campaign_type = ?)",
                (campaign_type,),
            ).fetchall()
            conn.close()
            return {(row["k"], row["t"]): row for row in rows}

        flat_faults = statuses(flat.db_path, "scan")
        flat_report = json.loads(flat.coverage_json_path.read_text("utf-8"))
        hier: dict[tuple[tuple[str, str], str], Any] = {}
        for instance, cfg in scopes.blocks.items():
            name = scopes.build.blocks[instance][0]
            for (key, fault_type), row in statuses(cfg.db_path, "scan").items():
                hier[((name, key), fault_type)] = row
        soc_ids = soc_identities(
            core.list_site_keys(
                str(scopes.soc.intermediate_dir / "soc_top_extest.json"),
                cell_map,
                "fail",
                ["u_a__core", "u_b__core"],
            ),
            sites,
            stubs=["u_a__core", "u_b__core"],
        )
        extest = statuses(scopes.soc.db_path, "scan_extest")
        for (key, fault_type), row in extest.items():
            for identity in soc_ids.get(key, [("soc", key)]):
                if row["exclusion"] == "none":
                    hier[(identity, fault_type)] = row
                else:
                    hier.setdefault((identity, fault_type), row)
    unexplained = []
    for (key, fault_type), row in flat_faults.items():
        if row["status"] != "detected":
            continue
        found = [
            hier[(identity, fault_type)]
            for identity in identities[key]
            if (identity, fault_type) in hier
        ]
        if any(f["status"] == "detected" for f in found):
            continue
        if any(f["bb"] or f["hold"] or f["exclusion"] != "none" for f in found) or any(
            f["status"] == "redundant" for f in found
        ):
            continue
        unexplained.append((key, fault_type, identities[key]))
    assert unexplained == []
    flat_percent = flat_report["summary"]["test_coverage_percent"]
    assert chip.chip_coverage_percent is not None
    assert chip.chip_coverage_percent >= flat_percent - 1.0
