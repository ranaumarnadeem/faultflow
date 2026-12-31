import json
from pathlib import Path

import pytest

from faultflow.cli import main
import faultflow.runner.runner as runner_mod


@pytest.mark.integration
@pytest.mark.slow
def test_c17_native_progressive_sim_flow(tmp_path: Path) -> None:
    if runner_mod._load_core() is None:
        pytest.skip("C++ extension _faultflow_core is required")
    if not Path("tests/benchmarks/iscas85/synth_sky130/c17.json").exists():
        pytest.skip("c17 netlist missing")

    cfg = Path("config.ofs.example")
    # Never the checkout's own output/c17: --clean would wipe the user's campaign.
    out = tmp_path / "output"
    args = ["sim", "--top", "c17", "-c", str(cfg), "--purge", "--clean"]
    args += ["--set", "design.netlist=tests/benchmarks/iscas85/synth_sky130/c17.json"]
    assert main([*args, "--set", f"design.output_root={out}"]) == 0
    assert (out / "c17/coverage.rpt").exists()
    report_path = out / "c17/.faultflow/intermediate/coverage_report.json"
    assert report_path.exists()

    report = json.loads(report_path.read_text(encoding="utf-8"))
    # config.ofs.example enables compaction (default reverse), so the reported
    # deliverable run is the compacted one.
    assert report["run"]["vector_source"] == "compacted_native_sat_atpg"
    assert report["run"]["atpg_terminal_reason"] in {
        "COMPLETE",
        "THRESHOLD_MET",
        "STALLED",
        "MAX_ROUNDS",
    }
    assert report["run"]["atpg_rounds"] >= 1
