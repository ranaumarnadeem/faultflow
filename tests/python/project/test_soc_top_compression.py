"""A SoC with scan compression of its own.

The base config's ``[compression]`` is the SoC's: its decompressor serves the SoC's
chains -- all wrapper chains, loaded by EXTEST -- and the composed chip is what a tester
connects to. EXTEST's patterns are channel words (no plain ports: the SoC's chains have
no core to bypass); they replay on the composed SoC's cells, and every credit is
reproduced in the full protocol and on the composed chip. A fault the decompressor can't
load for is unresolved, never detected: what the SoC's compressed run detects, the plain
run does too. The blocks have decompressors of their own: the SoC's serves its wrapper
chains alone, the blocks' own chains being behind theirs."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from faultflow.config import load_config
from faultflow.project.manifest import load_soc_project
from soc_v2_fixtures import write_soc_v2
from wrap_flow import faults

COMPRESSION = "[compression]\nenabled = true\nchannels = 2\nclock = clk\n"


@pytest.fixture
def flow_tools() -> None:
    from faultflow.runner.runner import _load_core

    if shutil.which("yosys") is None or _load_core() is None:
        pytest.skip("needs Yosys on PATH and the C++ core")
    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")


def _run(work: Path, base: str = "") -> tuple[Any, Path]:
    from faultflow.project.soc_flow import project_output, run_soc_project
    from faultflow.service.flow import FlowService

    patterns = work / "soc_extest.json"
    project = load_soc_project(write_soc_v2(work, base=base, compressed=True))
    service = FlowService()
    scopes = run_soc_project(
        project,
        load_config(project.base_config, project.soc.top),
        run_atpg=service.run_atpg,
        check_scan=service.check_scan,
        compress=service.scan_compress,
        compact=service.scan_compact,
        out=project_output(project),
        soc_patterns=patterns,
    )
    return scopes, patterns


def _extest(cfg: Any) -> dict[tuple[str, str], str]:
    return {
        (str(r["fault_site_key"]), str(r["type"])): str(r["status"])
        for r in faults(cfg, "scan_extest")
    }


@pytest.mark.integration
def test_the_socs_own_decompressor_loads_its_wrapper_chains(
    tmp_path: Path, flow_tools: None
) -> None:
    from scan_credit import compressed_credit_not_reproduced, credit_not_reproduced
    from scan_replay import replay_on_cells

    with pytest.MonkeyPatch.context() as patch:
        plain_dir, comp_dir = tmp_path / "plain", tmp_path / "comp"
        plain_dir.mkdir()
        comp_dir.mkdir()
        patch.chdir(plain_dir)
        plain, _ = _run(plain_dir)
        plain_status = _extest(plain.soc)
        patch.chdir(comp_dir)
        scopes, patterns = _run(comp_dir, COMPRESSION)
        soc = scopes.soc
        manifest = json.loads(soc.scan_manifest_path.read_text("utf-8"))
        exported = json.loads(patterns.read_text("utf-8"))
        status = _extest(soc)
        replayed = replay_on_cells(soc, patterns, comp_dir / "replay")
        reproduced = credit_not_reproduced(soc, patterns, campaign_type="scan_extest")
        on_chip = compressed_credit_not_reproduced(
            soc, patterns, campaign_type="scan_extest"
        )
        blocks = {
            n: json.loads(c.scan_manifest_path.read_text("utf-8"))
            for n, c in scopes.blocks.items()
        }
    assert (
        manifest["compression"]["enabled"] and manifest["compression"]["composed_json"]
    )
    # The blocks' own chains are behind their decompressors: the SoC's are wrappers'.
    assert [c["kind"] for c in manifest["chains"]] == ["wrapper"]
    assert exported and all(p["channel_seqs"] for p in exported)
    assert replayed == [] and reproduced == []
    assert on_chip == {"not_reproduced": [], "golden": []}
    # Nothing the decompressor makes up: what the compressed run detects, the plain run
    # does too, and the same faults are in each.
    assert set(status) == set(plain_status)
    detected = {k for k, s in status.items() if s == "detected"}
    assert detected and detected <= {
        k for k, s in plain_status.items() if s == "detected"
    }
    # Each block runs its INTEST with its own decompressor, not the SoC's.
    assert all(m["compression"]["enabled"] for m in blocks.values())
    assert manifest["compression"]["num_channels"] == 2
