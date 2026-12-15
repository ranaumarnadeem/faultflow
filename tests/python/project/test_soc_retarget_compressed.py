"""A compressed and compacted block's INTEST patterns retargeted onto its SoC.

They stay channel data: the words the tester drives on the block's channel bits -- the
SoC pins the glue brought them to -- and the compacted unload it compares on the
block's compactor pins, every other SoC pin idle at 0. ``ff.py project retarget``
replays them on the SoC chip itself, alone and each load unloading the one before (the
gate), before it writes them; here they replay on the SoC's sky130 cells too, every SoC
input they leave unset at X, and every credit of the block's INTEST is reproduced by
the tester program they make on the SoC, those inputs at 0 and at 1."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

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


def _run(
    work: Path, *, compressed: bool = False, compact: bool = False, base: str = ""
) -> tuple[Any, Any, Path]:
    from faultflow.project.soc_flow import project_output, run_soc_project
    from faultflow.service.flow import FlowService

    path = write_soc_v2(work, compressed=compressed, compact=compact, base=base)
    project = load_soc_project(path)
    service = FlowService()
    scopes = run_soc_project(
        project,
        load_config(project.base_config, project.soc.top),
        run_atpg=service.run_atpg,
        check_scan=service.check_scan,
        compress=service.scan_compress,
        compact=service.scan_compact,
        out=project_output(project),
    )
    return project, scopes, path


@pytest.mark.integration
def test_a_compacted_blocks_intest_patterns_run_on_the_soc(
    tmp_path: Path, flow_tools: None
) -> None:
    from faultflow.cli import main
    from faultflow.project.identity import soc_identities
    from faultflow.project.soc_flow import block_sites
    from faultflow.runner.runner import _load_core
    from faultflow.scan.cell_map import resolve_scan_cell_map
    from faultflow.scan.tester_program import chip_of
    from faultflow.wrap.serial import for_patterns
    from scan_credit import soc_compressed_credit_not_reproduced
    from scan_replay import replay_on_cells

    core = _load_core()
    assert core is not None
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        project, scopes, path = _run(tmp_path, compressed=True, compact=True)
        soc = scopes.build.cfg
        manifest = json.loads(soc.scan_manifest_path.read_text("utf-8"))
        records = {r["instance"]: r for r in manifest["compressed_blocks"]}
        # The pins the glue brought each block's channels to.
        assert records["u_a"]["channel_ins"] == ["tdi_a[0]", "tdi_a[1]"]
        assert records["u_a"]["channel_outs"] == ["tdo_a[0]", "tdo_a[1]"]
        assert records["u_b"]["channel_ins"] == ["tdi_b[0]", "tdi_b[1]"]
        # Its wrapper chain's end is the SoC's too (wso): the channel's own pin.
        assert records["u_b"]["channel_outs"] == ["tdo_b[0]", "tdo_b[1]"]
        sites = block_sites(scopes)
        rows = list(
            core.list_site_keys(
                str(scopes.build.composed), str(resolve_scan_cell_map(soc)), "fail", []
            )
        )
        identities = soc_identities(rows, sites)
        cell_map = json.loads(resolve_scan_cell_map(soc).read_text("utf-8"))
        for instance, cfg in scopes.blocks.items():
            name = sites[instance].name
            dest = tmp_path / f"{name}_on_soc.json"
            command = ["project", "retarget", "-p", str(path), "--block", name]
            assert main([*command, "--out", str(dest)]) == 0
            patterns = json.loads(dest.read_text("utf-8"))
            assert patterns
            record = records[instance]
            for pattern in patterns:
                assert pattern["access"] == f"block:{instance}"
                assert pattern["channel_seqs"]
            stil = tmp_path / f"{name}_on_soc.stil"
            command = ["project", "write-patterns", "-p", str(path)]
            assert main([*command, "--patterns", str(dest), "--out", str(stil)]) == 0
            text = stil.read_text("utf-8")
            assert text.startswith("STIL 1.0")
            for pin in record["channel_ins"] + record["channel_outs"]:
                assert f'"{pin}"' in text
            view = chip_of(for_patterns(manifest, patterns, cell_map))
            fixed = {
                view.scan_enable,
                *view.clocks,
                *(p for r in records.values() for p in r["channel_ins"]),
            }
            unset = [
                bit
                for bit in view.inputs
                if bit not in fixed
                and not any(bit in p["capture_pi_values"] for p in patterns)
            ]
            assert unset, "the other block's and the glue's inputs"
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
            # The check isn't vacuous: most credits are of sites the SoC has.
            assert len(credited & set(soc_sites)) * 2 > len(credited), name
            missing = soc_compressed_credit_not_reproduced(
                cfg, soc, dest, soc_sites, unset
            )
            # A credit with no SoC site: a block input stem the SoC splits into
            # branches or its decompressor drives (the shell's), neither a SoC fault.
            lost = [credit for credit in missing if credit[0] in soc_sites]
            assert lost == [], name


@pytest.mark.integration
def test_a_compressed_blocks_wrapper_chain_no_pin_observes_is_refused(
    tmp_path: Path, flow_tools: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """With compression alone, a block's wrapper chain ends at the next block's plain
    head, not at a SoC pin: its INTEST unload can't be compared on the SoC, so the
    patterns aren't retargeted -- compact the block, or bring the chain to a pin."""
    from faultflow.cli import main

    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        _, _, path = _run(tmp_path, compressed=True)
        capsys.readouterr()
        command = ["project", "retarget", "-p", str(path), "--block", "blkA"]
        with pytest.raises(SystemExit):
            main([*command, "--out", str(tmp_path / "a.json")])
    assert "reaches no SoC output" in capsys.readouterr().err


@pytest.mark.integration
def test_a_socs_own_compression_is_part_of_the_chip(
    tmp_path: Path, flow_tools: None
) -> None:
    """The chip a tester connects to is the SoC in its own decompressor and compactor:
    a block's patterns, and their STIL, name that chip's pins -- its channels, not the
    wrapper chain's own -- and replay on it."""
    from faultflow.cli import main
    from faultflow.project.identity import soc_identities
    from faultflow.project.soc_flow import block_sites
    from faultflow.runner.runner import _load_core
    from faultflow.scan.cell_map import resolve_scan_cell_map
    from faultflow.scan.errors import ScanError
    from faultflow.scan.tester_program import chip_of
    from faultflow.wrap.serial import for_patterns
    from scan_credit import soc_compressed_credit_not_reproduced
    from scan_replay import replay_on_cells

    core = _load_core()
    assert core is not None
    own = (
        "[compression]\nenabled = true\nchannels = 2\nclock = clk\n\n"
        "[compaction]\nenabled = true\nchannels = 1\n"
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        _, scopes, path = _run(tmp_path, compressed=True, compact=True, base=own)
        soc = scopes.build.cfg
        manifest = json.loads(soc.scan_manifest_path.read_text("utf-8"))
        cell_map = json.loads(resolve_scan_cell_map(soc).read_text("utf-8"))
        sites = block_sites(scopes)
        rows = core.list_site_keys(
            str(scopes.build.composed), str(resolve_scan_cell_map(soc)), "fail", []
        )
        identities = soc_identities(list(rows), sites)
        for instance, cfg in scopes.blocks.items():
            name = sites[instance].name
            dest, stil = tmp_path / f"{name}.json", tmp_path / f"{name}.stil"
            command = ["project", "retarget", "-p", str(path), "--block", name]
            assert main([*command, "--out", str(dest)]) == 0
            patterns = json.loads(dest.read_text("utf-8"))
            chip = chip_of(for_patterns(manifest, patterns, cell_map))
            assert chip.top == manifest["compaction"]["composed_top"]
            assert {"tdi[0]", "tdi[1]"} <= set(chip.inputs) and "tdo" in chip.outputs
            assert not {"wsi", "wso"} & {*chip.inputs, *chip.outputs}
            command = ["project", "write-patterns", "-p", str(path)]
            assert main([*command, "--patterns", str(dest), "--out", str(stil)]) == 0
            text = stil.read_text("utf-8")
            assert '"tdi[0]"' in text and '"wsi"' not in text
            driven = {chip.scan_enable, *chip.clocks, *chip.channel_ins}
            driven |= {pin for p in patterns for pin in p["capture_pi_values"]}
            unset = [bit for bit in chip.inputs if bit not in driven]
            assert "tdi[0]" in unset
            replay = tmp_path / f"replay_{name}"
            assert replay_on_cells(soc, dest, replay, unknown_inputs=unset) == []
            soc_sites: dict[str, set[str]] = {}
            for key, owners in identities.items():
                for owner, block_key in owners:
                    if owner == name:
                        soc_sites.setdefault(block_key, set()).add(key)
            missing = soc_compressed_credit_not_reproduced(
                cfg, soc, dest, soc_sites, unset
            )
            assert soc_sites and [c for c in missing if c[0] in soc_sites] == [], name
        # A channel on nothing but the SoC's chain end has no pin of the chip.
        hidden = json.loads(json.dumps(manifest))
        for record in hidden["compressed_blocks"]:
            record["channel_outs"] = ["wso", *record["channel_outs"][1:]]
        with pytest.raises(ScanError, match="wso, no pin of soc_top_compacted"):
            chip_of(for_patterns(hidden, patterns, cell_map))
