"""A project with ``soc.dft``: the SoC's pins for its compressed blocks are the
generated network's -- ``dft_ci`` to every block's channels, ``dft_co`` from the block
``dft_sel`` names -- and the chip a tester connects to is the SoC wrapped in it.

A block's INTEST patterns retarget onto those pins: the block's words on ``dft_ci``, its
compacted unload compared on ``dft_co``, ``dft_sel`` holding its number the whole
pattern. They replay on the chip itself (the gate), on its sky130 cells, and every
credit of the block's INTEST is reproduced by the tester program they make there."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from faultflow.config import load_config
from faultflow.project.manifest import load_soc_project
from soc_v2_fixtures import write_soc_v2


@pytest.fixture
def flow_tools() -> None:
    from faultflow.runner.runner import _load_core

    if shutil.which("yosys") is None or _load_core() is None:
        pytest.skip("needs Yosys on PATH and the C++ core")
    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")


@pytest.mark.integration
def test_a_blocks_intest_patterns_run_through_the_generated_network(
    tmp_path: Path, flow_tools: None
) -> None:
    from faultflow.cli import main
    from faultflow.project.identity import soc_identities
    from faultflow.project.soc_flow import (
        block_sites,
        project_output,
        run_soc_project,
    )
    from faultflow.runner.runner import _load_core
    from faultflow.scan.cell_map import resolve_scan_cell_map
    from faultflow.scan.tester_program import chip_of
    from faultflow.service.flow import FlowService
    from faultflow.wrap.serial import for_patterns
    from scan_credit import soc_compressed_credit_not_reproduced
    from scan_replay import replay_on_cells

    core = _load_core()
    assert core is not None
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        path = write_soc_v2(tmp_path, compressed=True, compact=True, dft=(2, 2))
        project = load_soc_project(path)
        service = FlowService()
        scopes = run_soc_project(
            project,
            load_config(project.base_config, project.soc.top),
            run_atpg=service.run_atpg,
            check_scan=service.check_scan,
            out=project_output(project),
        )
        soc = scopes.build.cfg
        manifest = json.loads(soc.scan_manifest_path.read_text("utf-8"))
        records = {r["instance"]: r for r in manifest["compressed_blocks"]}
        sites = block_sites(scopes)
        rows = list(
            core.list_site_keys(
                str(scopes.build.composed), str(resolve_scan_cell_map(soc)), "fail", []
            )
        )
        identities = soc_identities(rows, sites)
        cell_map = json.loads(resolve_scan_cell_map(soc).read_text("utf-8"))
        # The chip the tester connects to has the network's pins, not the glue's.
        dft_ports = json.loads(Path(manifest["dft"]["json"]).read_text("utf-8"))[
            "modules"
        ]["soc_top_dft"]["ports"]
        assert {"dft_ci", "dft_co", "dft_sel"} <= set(dft_ports)
        assert not [p for p in dft_ports if "tdi" in p or "tdo" in p]
        for instance, cfg in scopes.blocks.items():
            name = sites[instance].name
            dest = tmp_path / f"{name}_on_soc.json"
            command = ["project", "retarget", "-p", str(path), "--block", name]
            assert main([*command, "--out", str(dest)]) == 0
            patterns = json.loads(dest.read_text("utf-8"))
            assert patterns
            value = records[instance]["select"]["value"]
            for pattern in patterns:
                # The block's number is held through the pattern, on dft_sel.
                assert pattern["capture_pi_values"]["dft_sel"] == bool(value)
                assert pattern["access"] == f"block:{instance}"
            view = chip_of(for_patterns(manifest, patterns, cell_map))
            assert view.top == "soc_top_dft"
            assert view.channel_ins == ("dft_ci[0]", "dft_ci[1]")
            assert view.channel_bits == ("dft_co[0]", "dft_co[1]")
            fixed = {view.scan_enable, *view.clocks, "dft_ci[0]", "dft_ci[1]"}
            unset = [
                bit
                for bit in view.inputs
                if bit not in fixed
                and not any(bit in p["capture_pi_values"] for p in patterns)
            ]
            assert unset
            replayed = replay_on_cells(
                soc, dest, tmp_path / f"replay_{name}", unknown_inputs=unset
            )
            assert replayed == [], name
            soc_sites: dict[str, set[str]] = {}
            for soc_key, owners in identities.items():
                for owner, key in owners:
                    if owner == name:
                        soc_sites.setdefault(key, set()).add(soc_key)
            conn = sqlite3.connect(cfg.db_path)
            credited = {
                str(key)
                for (key,) in conn.execute(
                    "SELECT fault_site_key FROM faults WHERE campaign_id = "
                    "(SELECT MAX(id) FROM campaigns WHERE campaign_type = 'scan') "
                    "AND status = 'detected'"
                )
            }
            conn.close()
            assert len(credited & set(soc_sites)) * 2 > len(credited), name
            missing = soc_compressed_credit_not_reproduced(
                cfg, soc, dest, soc_sites, unset
            )
            assert [c for c in missing if c[0] in soc_sites] == [], name
