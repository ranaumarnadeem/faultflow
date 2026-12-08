"""A test setup program ([scan] test_setup): a chip whose test mode is a register a
program loads before the scan test, through ports of its own. The register stays out
of scan ([scan] nonscan_cells) and holds its value through every pattern, so scan
ties it there (a programmed non-scan flop). Every exported pattern starts with the
program; on the sky130 cells, applied alone or overlapped (the program given once,
first), the patterns unload as FaultFlow expects, their STIL's test_setup macro
expands to the same cycles, and the full scan protocol reproduces every credit.

The chip: mode, u_cfg__q, loads cfg_in when cfg_en is 1, else keeps its value. The
ring r0 -> r1 -> r2 reads d1 in place of d0 when mode is 1 (setup_designs.py)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from faultflow.config import ConfigError, load_config
from faultflow.scan.setup import SETUP_FORMAT
from scan_credit import credit_not_reproduced
from scan_replay import replay_on_cells
from setup_designs import OWN_CLOCK, SCAN_CLOCK, TOP, run_flow


@pytest.fixture
def flow_tools() -> None:
    from faultflow.runner.runner import _load_core

    if shutil.which("yosys") is None or _load_core() is None:
        pytest.skip("needs Yosys on PATH and the C++ core")
    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")


def _flow(work: Path, cfg_clock: str, program: list[Any], hold: str) -> Any:
    """init, scan, scan-check and sim --scan with the test setup program; the
    config and the exported patterns' path."""
    return run_flow(work, cfg_clock, program, hold)


@pytest.mark.integration
@pytest.mark.parametrize(
    "cfg_clock, program, hold",
    [("cfg_clk", OWN_CLOCK, "cfg_clk:0"), ("clk", SCAN_CLOCK, "cfg_en:0")],
)
def test_patterns_with_a_setup_program_unload_on_real_cells(
    tmp_path: Path, flow_tools: None, cfg_clock: str, program: Any, hold: str
) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        cfg, patterns = _flow(tmp_path, cfg_clock, program, hold)
        exported = json.loads(patterns.read_text(encoding="utf-8"))
        assert exported and all(p["setup"] == program for p in exported)
        assert replay_on_cells(cfg, patterns, tmp_path / "replay") == []
        assert credit_not_reproduced(cfg, patterns) == []
        # Without the program the mode register powers up unknown on the cells,
        # and the patterns no longer unload as expected.
        bare = tmp_path / "bare.json"
        bare.write_text(
            json.dumps(
                [{k: v for k, v in p.items() if k != "setup"} for p in exported]
            ),
            encoding="utf-8",
        )
        assert replay_on_cells(cfg, bare, tmp_path / "bare_replay") != []


@pytest.mark.integration
def test_the_mode_register_is_programmed(tmp_path: Path, flow_tools: None) -> None:
    from faultflow.runner import Runner

    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        cfg, _ = _flow(tmp_path, "clk", SCAN_CLOCK, "cfg_en:0")
        manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
        nonscan = Runner(cfg)._nonscan_setup(
            manifest, Path(str(manifest["generic_json"]))
        )
    assert nonscan is not None
    assert [(f.instance, f.value, f.programmed) for f in nonscan.flops] == [
        ("u_cfg__q", 1, True)
    ]


@pytest.mark.unit
def test_a_malformed_setup_file_is_refused_when_the_config_loads(
    tmp_path: Path,
) -> None:
    setup = tmp_path / "setup.json"
    ofs = tmp_path / "chip.ofs"
    ofs.write_text(f"[scan]\ntest_setup = {setup}\n", encoding="utf-8")
    setup.write_text(json.dumps({"cycles": []}), encoding="utf-8")
    with pytest.raises(ConfigError, match="not a test setup file"):
        load_config(ofs, TOP)
    setup.write_text(
        json.dumps({"format": SETUP_FORMAT, "cycles": [{"inputs": {"a": 2}}]}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="not 0 or 1"):
        load_config(ofs, TOP)
    setup.write_text(json.dumps({"format": SETUP_FORMAT, "cycles": []}))
    with pytest.raises(ConfigError, match="no cycles"):
        load_config(ofs, TOP)
