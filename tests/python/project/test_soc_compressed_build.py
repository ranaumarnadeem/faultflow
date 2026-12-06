"""A SoC of blocks with scan compression (and compaction), each on pins of its own.

The glue instantiates each block as scan-compress and scan-compact left it -- the
channel pins, EXTEST's plain head and tail ports -- and the SoC splices the composed
chip in the core's coordinates (faultflow.project.composed_block), so everything the SoC
knows of a block's core -- fault identities, the wrapper chains, the modes -- is what
it is for the scanned block. Only the wrapper chains are the SoC's chains: the cores'
are behind the decompressors, scan-checked in the blocks' own flows, and EXTEST loads
the wrapper chains through the plain ports, which the SoC's trace and check pass
through while the EXTEST pin opens each head's mux."""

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


def _build(tmp_path: Path, compact: bool) -> tuple[Any, dict[str, Any]]:
    project = load_soc_project(write_soc_v2(tmp_path, compressed=True, compact=compact))
    base = load_config(project.base_config, project.soc.top)
    build = build_soc(project, base, tmp_path / "out")
    manifest = json.loads(build.cfg.scan_manifest_path.read_text("utf-8"))
    return build, manifest


@pytest.mark.integration
@pytest.mark.parametrize("compact", [False, True], ids=["compressed", "both"])
def test_the_soc_traces_its_wrapper_chains_through_the_plain_ports(
    tmp_path: Path, flow_tools: None, compact: bool
) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        build, manifest = _build(tmp_path, compact)
    manifest_validator().validate(manifest)
    # One chain, the wrapper's, WSI to WSO: both blocks' rings in order. The cores'
    # chains are behind the decompressors, not the SoC's.
    assert [(c["scan_in"], c["scan_out"], c["kind"]) for c in manifest["chains"]] == [
        ("wsi", "wso", "wrapper")
    ]
    records = manifest["compressed_blocks"]
    assert [r["name"] for r in records] == ["blkA", "blkB"]
    for record in records:
        assert record["core_cells"] and not set(record["core_cells"]) & {
            cell for chain in manifest["chains"] for cell in chain["cells"]
        }
        assert record["bridges"]
    labels = [cell["label"] for cell in manifest["wrapper"]["cells"]]
    assert labels[0].startswith("blkA/") and labels[-1].startswith("blkB/")
    # The cells of the shell are tagged, the cores' as ever.
    composed = json.loads(build.composed.read_text("utf-8"))
    cells = composed["modules"]["soc_top"]["cells"]
    tags = {c.get("attributes", {}).get("faultflow_dft") for c in cells.values()}
    assert tags == {None, "extmux", "dft"}
    assert all(
        c["attributes"]["faultflow_block"] in {"blkA", "blkB"}
        for c in cells.values()
        if "faultflow_dft" in c.get("attributes", {})
    )


def _run_project(
    work: Path, *, compressed: bool = False, compact: bool = False
) -> tuple[Any, Any, Path]:
    """The project written under `work`, run: each block's INTEST, the SoC's EXTEST
    with exported patterns. Returns the project's scopes, its chip coverage and the
    patterns' path. Runs in `work` (the working directory)."""
    from faultflow.project.soc_flow import run_soc_project, soc_chip_coverage
    from faultflow.service.flow import FlowService

    work.mkdir(exist_ok=True)
    patterns = work / "soc_extest.json"
    project = load_soc_project(
        write_soc_v2(work, compressed=compressed, compact=compact)
    )
    base = load_config(project.base_config, project.soc.top)
    service = FlowService()
    scopes = run_soc_project(
        project,
        base,
        run_atpg=service.run_atpg,
        check_scan=service.check_scan,
        out=work / "out",
        soc_patterns=patterns,
    )
    return scopes, soc_chip_coverage(project, scopes), patterns


@pytest.mark.integration
@pytest.mark.parametrize("compact", [False, True], ids=["compressed", "both"])
def test_the_socs_extest_grades_what_it_does_without_compression(
    tmp_path: Path, flow_tools: None, compact: bool
) -> None:
    """The SoC's EXTEST of compressed blocks is the plain SoC's: its glue, the boundary
    cells and the modes get the same verdicts -- the heads' muxes are the only faults
    more -- and its patterns, which load the wrapper chains through the plain ports,
    replay on the composed SoC's cells and are reproduced in the full protocol. Each
    block's INTEST runs compressed, as its own flow does."""
    from scan_credit import credit_not_reproduced
    from scan_replay import replay_on_cells

    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        (tmp_path / "plain").mkdir()
        patch.chdir(tmp_path / "plain")
        plain, _, _ = _run_project(tmp_path / "plain")
        plain_report = json.loads(plain.soc.coverage_json_path.read_text("utf-8"))
        (tmp_path / "comp").mkdir()
        patch.chdir(tmp_path / "comp")
        scopes, chip, patterns = _run_project(
            tmp_path / "comp", compressed=True, compact=compact
        )
        report = json.loads(scopes.soc.coverage_json_path.read_text("utf-8"))
        replayed = replay_on_cells(scopes.soc, patterns, tmp_path / "comp" / "replay")
        reproduced = credit_not_reproduced(
            scopes.soc, patterns, campaign_type="scan_extest"
        )
        blocks = {
            name: json.loads(cfg.coverage_json_path.read_text("utf-8"))
            for name, cfg in scopes.blocks.items()
        }
    assert replayed == [] and reproduced == []
    assert chip.guards["handoffs_owned"]
    parts, plain_parts = report["wrapper"]["parts"], plain_report["wrapper"]["parts"]
    for part in ("boundary", "mode"):
        assert parts[part] == plain_parts[part], part
    # The cores stay stubs: no verdict of theirs, though the shell's cells -- in the
    # cores, but for the muxes -- put more nets on their boundary, decoupled.
    assert parts["core"]["denominator"] == plain_parts["core"]["denominator"] == 0
    assert parts["core"]["decoupled"] >= plain_parts["core"]["decoupled"]

    # The glue's verdicts are the plain glue's: the heads' muxes are the shell's,
    # accounted for as such (decoupled; the shell's own count is stage S's).
    def verdicts(part: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in part.items() if k != "decoupled"}

    assert verdicts(parts["glue"]) == verdicts(plain_parts["glue"])
    assert parts["glue"]["decoupled"] >= plain_parts["glue"]["decoupled"]
    # The blocks ran their INTEST through their decompressors.
    assert all(
        data["summary"].get("compression_unresolved") is not None
        for data in blocks.values()
    )


@pytest.mark.integration
def test_scan_check_passes_a_soc_of_compressed_blocks(
    tmp_path: Path, flow_tools: None
) -> None:
    from faultflow.service.flow import FlowService

    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        build, _ = _build(tmp_path, compact=False)
        FlowService().check_scan(build.cfg)
        manifest = json.loads(build.cfg.scan_manifest_path.read_text("utf-8"))
    assert manifest["latest_check"]["status"] == "PASS"
