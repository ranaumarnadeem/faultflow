import json
import sqlite3
from pathlib import Path
import shutil
from types import SimpleNamespace

import pytest

from faultflow.atpg import VectorSet
from faultflow.cli import main
from faultflow.config import load_config
from faultflow.db import (
    connect,
    init_schema,
    record_reconvergent_stems,
    record_sat_outcomes,
)
from faultflow.db.campaign import SchemaError
from db_v3_helpers import insert_campaign, insert_fault_row, insert_run
from faultflow.reporter import CoverageError, write_reports
from faultflow.runner import Runner, RunnerError
from faultflow.scan.errors import ScanError
import faultflow.runner.runner as runner_mod


def _config(path: Path) -> None:
    path.write_text(
        """
[design]
netlist = missing.json
cell_lib = cells/sky130/sky130_fd_sc_hd.json

[fault_model]
collapsing = false
include_clock_faults = false
include_reset_faults = false

[simulation]
unsupported_cells = fail

[atpg]
mode = comb
output = patterns.test

[report]
threshold = 95.0
""".strip() + "\n",
        encoding="utf-8",
    )


def test_init_requires_top(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "config.ofs"
    _config(cfg)

    with pytest.raises(SystemExit):
        main(["init", "-c", str(cfg)])


def test_init_creates_top_output_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "config.ofs"
    _config(cfg)
    (tmp_path / "missing.json").write_text("{}", encoding="utf-8")

    assert main(["init", "--top", "demo", "-c", str(cfg)]) == 0
    assert (tmp_path / "output" / "demo" / ".faultflow" / "faultflow.sqlite").exists()


def test_sim_on_sequential_design_gives_clean_scan_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    require_cpp_core: None,
) -> None:
    """Plain (non-scan) `sim` on a design with flip-flops must fail with a clean,
    actionable CLI error pointing at --scan (exit 2), not leak the C++ engine's
    bare `progressive native ATPG is combinational-only` RuntimeError traceback --
    forgetting --scan on a sequential design is a very common mistake."""
    monkeypatch.chdir(tmp_path)
    repo = Path(__file__).resolve().parents[3]
    fixture = repo / "tests" / "cpp" / "fixtures" / "tiny_dff.json"
    cell_lib = repo / "cells" / "sky130" / "sky130_fd_sc_hd.json"
    cfg = tmp_path / "config.ofs"
    cfg.write_text(
        f"""
[design]
netlist = {fixture}
cell_lib = {cell_lib}

[fault_model]
collapsing = false

[simulation]
unsupported_cells = fail

[atpg]
mode = comb
compaction = none
""".strip() + "\n",
        encoding="utf-8",
    )

    assert main(["init", "--top", "tiny_dff", "-c", str(cfg)]) == 0
    capsys.readouterr()

    with pytest.raises(SystemExit) as exc:
        main(["sim", "--top", "tiny_dff", "-c", str(cfg)])

    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "sequential elements" in err
    assert "--scan" in err
    assert "Traceback" not in err
    assert "combinational-only" not in err  # the raw engine message is not leaked


def test_transition_sim_on_sequential_design_gives_clean_scan_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    require_cpp_core: None,
) -> None:
    """The broadside transition `sim` on a design with flip-flops reaches the
    same engine refusal as stuck-at, and must give the same clean --scan hint
    (exit 2) instead of the bare `combinational-only` RuntimeError."""
    monkeypatch.chdir(tmp_path)
    repo = Path(__file__).resolve().parents[3]
    fixture = repo / "tests" / "cpp" / "fixtures" / "tiny_dff.json"
    cell_lib = repo / "cells" / "sky130" / "sky130_fd_sc_hd.json"
    cfg = tmp_path / "config.ofs"
    cfg.write_text(
        f"""
[design]
netlist = {fixture}
cell_lib = {cell_lib}

[fault_model]
model = transition
collapsing = false

[simulation]
unsupported_cells = fail

[atpg]
mode = comb
compaction = none
""".strip() + "\n",
        encoding="utf-8",
    )

    assert main(["init", "--top", "tiny_dff", "-c", str(cfg)]) == 0
    capsys.readouterr()

    with pytest.raises(SystemExit) as exc:
        main(["sim", "--top", "tiny_dff", "-c", str(cfg)])

    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "sequential elements" in err
    assert "--scan" in err
    assert "Traceback" not in err
    assert "combinational-only" not in err  # the raw engine message is not leaked


def test_runner_transition_sim_on_sequential_design_raises_runner_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    require_cpp_core: None,
) -> None:
    """The Runner itself (also what the Tcl shell calls) raises a RunnerError
    pointing at --scan for transition ATPG on a flop design, not RuntimeError."""
    monkeypatch.chdir(tmp_path)
    repo = Path(__file__).resolve().parents[3]
    fixture = repo / "tests" / "cpp" / "fixtures" / "tiny_dff.json"
    cell_lib = repo / "cells" / "sky130" / "sky130_fd_sc_hd.json"
    cfg = tmp_path / "config.ofs"
    cfg.write_text(
        f"""
[design]
netlist = {fixture}
cell_lib = {cell_lib}

[fault_model]
model = transition
collapsing = false

[simulation]
unsupported_cells = fail

[atpg]
mode = comb
compaction = none
""".strip() + "\n",
        encoding="utf-8",
    )
    runner = Runner(load_config(cfg, "tiny_dff"))
    runner.init()

    with pytest.raises(RunnerError, match="sequential elements") as exc:
        runner.sim()
    assert "--scan" in str(exc.value)


def _transition_config(path: Path) -> None:
    _config(path)
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "collapsing = false", "collapsing = false\nmodel = transition"
        ),
        encoding="utf-8",
    )


def test_sim_ext_refuses_the_transition_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """External vectors are graded for stuck-at faults only (each is one
    combinational vector, not a launch/capture pair). `sim --ext` with
    fault_model = transition used to grade sa0/sa1 and write a report saying
    "fault_model: transition" -- a stuck-at grade under a transition label. It
    is refused before anything runs."""
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "config.ofs"
    _transition_config(cfg)
    ext = tmp_path / "vectors.test"
    ext.write_text("1: 0\n", encoding="utf-8")

    with pytest.raises(RunnerError, match="stuck-at faults only"):
        Runner(load_config(cfg, "demo")).sim(ext=ext)
    assert not (tmp_path / "output" / "demo" / "coverage.rpt").exists()


def test_cli_sim_ext_refuses_model_transition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The CLI's --model transition reaches the same refusal (exit 2)."""
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "config.ofs"
    _config(cfg)
    ext = tmp_path / "vectors.test"
    ext.write_text("1: 0\n", encoding="utf-8")

    with pytest.raises(SystemExit) as exc:
        main(
            [
                "sim",
                "--top",
                "demo",
                "-c",
                str(cfg),
                "--model",
                "transition",
                "--ext",
                str(ext),
            ]
        )

    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "stuck-at faults only" in err
    assert "Traceback" not in err


def _fixture_config(path: Path, fixture: str, engine: str = "two_valued") -> None:
    repo = Path(__file__).resolve().parents[3]
    path.write_text(
        f"""
[design]
netlist = {repo / "tests" / "cpp" / "fixtures" / fixture}
cell_lib = {repo / "cells" / "sky130" / "sky130_fd_sc_hd.json"}

[fault_model]
collapsing = false

[simulation]
unsupported_cells = fail
engine = {engine}

[atpg]
mode = comb
compaction = none
""".strip() + "\n",
        encoding="utf-8",
    )


def _exhaustive_ext(tmp_path: Path, inputs: list[str]) -> Path:
    """Every input combination as an external .test file, plus the BENCH
    sidecar that fixes the primary-input order (the netlist's sorted inputs)."""
    width = len(inputs)
    ext = tmp_path / "vectors.test"
    ext.write_text(
        "".join(f"{i + 1}: {i:0{width}b}\n" for i in range(2**width)),
        encoding="utf-8",
    )
    ext.with_suffix(".bench").write_text(
        "".join(f"INPUT({name})\n" for name in inputs) + "OUTPUT(out)\n",
        encoding="utf-8",
    )
    return ext


def test_sim_ext_refuses_a_design_with_flip_flops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, require_cpp_core: None
) -> None:
    """Each external vector is graded on its own from power-up: flops start at
    the assumed all-zero state and the clock starts low, so a vector raising
    CLK clocks the flop. A tester applies the vectors in sequence, so on the
    chip a clock edge needs a vector before it that held CLK low, and a flop
    holds what earlier vectors left. On tiny_dff `sim --ext` credited 100%;
    with these vectors in this order a tester shows only the Q = 0 capture of
    vector 3 (D stuck-at-1, Q stuck-at-1). It refuses a design with flip-flops,
    as the ATPG `sim` does, pointing at --scan, before anything is graded or
    reported."""
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "config.ofs"
    _fixture_config(cfg, "tiny_dff.json")
    ext = _exhaustive_ext(tmp_path, ["CLK", "D"])
    runner = Runner(load_config(cfg, "tiny_dff"))
    runner.init()

    with pytest.raises(RunnerError, match="sequential elements") as exc:
        runner.sim(ext=ext)
    assert "--ext" in str(exc.value)
    assert "--scan" in str(exc.value)
    assert not runner.cfg.coverage_report_path.exists()
    conn = sqlite3.connect(runner.cfg.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    finally:
        conn.close()


def test_sim_ext_refuses_a_design_with_flip_flops_on_the_x_engine_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, require_cpp_core: None
) -> None:
    """The X engine powers every flop up unknown, but it still grades each
    external vector on its own with the clock low before it: a vector raising
    CLK clocks the flop. Let through, it credited all four of tiny_dff's
    non-clock faults (D and Q stuck-at 0 and 1, the stuck-at-0s by vector 4,
    CLK = 1 D = 1); a tester applying these vectors in order raises CLK only at
    vector 3, so it shows two. The X engine refuses a flop design too."""
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "config.ofs"
    _fixture_config(cfg, "tiny_dff.json", engine="x")
    ext = _exhaustive_ext(tmp_path, ["CLK", "D"])
    runner = Runner(load_config(cfg, "tiny_dff"))
    runner.init()

    with pytest.raises(RunnerError, match="sequential elements") as exc:
        runner.sim(ext=ext)
    assert "--scan" in str(exc.value)
    assert not runner.cfg.coverage_report_path.exists()


def test_cli_sim_ext_on_a_flip_flop_design_gives_clean_scan_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    require_cpp_core: None,
) -> None:
    """The CLI reaches the same refusal: exit 2, the --scan hint, no traceback."""
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "config.ofs"
    _fixture_config(cfg, "tiny_dff.json")
    ext = _exhaustive_ext(tmp_path, ["CLK", "D"])
    assert main(["init", "--top", "tiny_dff", "-c", str(cfg)]) == 0
    capsys.readouterr()

    with pytest.raises(SystemExit) as exc:
        main(["sim", "--top", "tiny_dff", "-c", str(cfg), "--ext", str(ext)])

    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "sequential elements" in err
    assert "--scan" in err
    assert "Traceback" not in err


def test_sim_ext_still_grades_a_combinational_design(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, require_cpp_core: None
) -> None:
    """A design without flip-flops still runs under --ext: every combination of
    an and2's inputs detects every stuck-at fault on it."""
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "config.ofs"
    _fixture_config(cfg, "tiny_and2.json")
    ext = _exhaustive_ext(tmp_path, ["A", "B"])
    runner = Runner(load_config(cfg, "tiny_and2"))
    runner.init()

    runner.sim(ext=ext)

    report = json.loads(runner.cfg.coverage_json_path.read_text(encoding="utf-8"))
    assert report["summary"]["detected"] == report["summary"]["denominator"] > 0


def test_sim_ext_after_atpg_on_the_same_campaign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, require_cpp_core: None
) -> None:
    """An ATPG run leaves rows that name the campaign's faults (blocked patterns,
    candidate rejections); --ext on the same campaign rewrites its faults, so
    those rows go with them instead of failing the rewrite on a foreign key."""
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "config.ofs"
    _fixture_config(cfg, "tiny_and2.json")
    ext = _exhaustive_ext(tmp_path, ["A", "B"])
    runner = Runner(load_config(cfg, "tiny_and2"))
    runner.init()
    runner.sim()
    conn = sqlite3.connect(runner.cfg.db_path)
    try:
        campaign, fault = conn.execute(
            "SELECT campaign_id, id FROM faults ORDER BY id LIMIT 1"
        ).fetchone()
        conn.execute(
            "INSERT INTO blocked_patterns (campaign_id, fault_id, pattern) "
            "VALUES (?, ?, '00')",
            (campaign, fault),
        )
        conn.commit()
    finally:
        conn.close()

    runner.sim(ext=ext)

    report = json.loads(runner.cfg.coverage_json_path.read_text(encoding="utf-8"))
    assert report["summary"]["detected"] == report["summary"]["denominator"] > 0
    conn = sqlite3.connect(runner.cfg.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM blocked_patterns").fetchone()[0] == 0
    finally:
        conn.close()


@pytest.mark.parametrize(
    "raised",
    [
        SchemaError("Legacy database schema detected. Re-run with --clean."),
        CoverageError("coverage report failed schema validation"),
        ScanError("scan chain validation failed"),
        sqlite3.OperationalError("database is locked"),
    ],
    ids=["schema", "coverage", "scan", "sqlite"],
)
def test_cli_maps_every_domain_error_to_clean_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raised: Exception,
) -> None:
    """Every faultflow domain error (they all subclass RuntimeError by convention)
    and sqlite3 errors carry user-actionable messages -- e.g. SchemaError's
    "Re-run with --clean" hint -- and must reach the user as a clean `error: ...`
    with exit code 2, never as a raw traceback."""
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "config.ofs"
    _config(cfg)
    import faultflow.cli as cli_mod

    def boom(_self: object, _cfg: object, **_kwargs: object) -> object:
        raise raised

    monkeypatch.setattr(cli_mod.FlowService, "run_atpg", boom)

    with pytest.raises(SystemExit) as exc:
        main(["sim", "--top", "demo", "-c", str(cfg)])

    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert str(raised) in err
    assert "Traceback" not in err


def test_status_command_smoke(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`status` is wired via argparse -> FlowService.status -> Runner.status. A
    dest= typo on --scan or the `status` subparser itself would go undetected
    without an actual `main([...])` invocation (FlowService.status is otherwise
    only exercised directly, never through the CLI)."""
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "config.ofs"
    _config(cfg)
    (tmp_path / "missing.json").write_text("{}", encoding="utf-8")

    assert main(["init", "--top", "demo", "-c", str(cfg)]) == 0
    capsys.readouterr()

    # No campaign run yet -> status reports coverage=n/a, but must still exit 0
    # and correctly thread the --scan flag through to FlowService/Runner (the
    # printed scan_mode reflects the actual arg, proving argparse wiring works).
    assert main(["status", "--top", "demo", "-c", str(cfg)]) == 0
    assert "scan_mode=false" in capsys.readouterr().out

    assert main(["status", "--top", "demo", "-c", str(cfg), "--scan"]) == 0
    assert "scan_mode=true" in capsys.readouterr().out


def test_init_rejects_fingerprint_mismatch_by_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "config.ofs"
    _config(cfg)
    (tmp_path / "missing.json").write_text("{}", encoding="utf-8")

    assert main(["init", "--top", "demo", "-c", str(cfg)]) == 0
    cfg.write_text(
        cfg.read_text(encoding="utf-8").replace(
            "unsupported_cells = fail", "unsupported_cells = blackbox"
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc:
        main(["init", "--top", "demo", "-c", str(cfg)])

    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "changed" in err
    assert "--clean" in err


def test_init_rejects_stale_pi_enumeration_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A campaign fingerprinted by pre-fix code (the pipeline-version marker
    bumped when ordered_pis()'s PI-naming scheme changed) must be rejected
    cleanly on the next init/sim -- not silently resumed against a
    blocked_patterns table sized for the OLD (collapsed, one-PI-per-port)
    enumeration, which would trip the internal C++ "blocked pattern length
    mismatch" exception mid-round instead of failing fast with a clear,
    actionable error.
    """
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "config.ofs"
    _config(cfg)
    (tmp_path / "missing.json").write_text("{}", encoding="utf-8")

    real_version = runner_mod.FAULTFLOW_PIPELINE_VERSION

    # Simulate a campaign created by pre-fix code.
    monkeypatch.setattr(runner_mod, "FAULTFLOW_PIPELINE_VERSION", "pipeline-v1")
    assert main(["init", "--top", "demo", "-c", str(cfg)]) == 0

    # Restore the real (current) version and try to init/resume the same DB.
    monkeypatch.setattr(runner_mod, "FAULTFLOW_PIPELINE_VERSION", real_version)
    with pytest.raises(SystemExit) as exc:
        main(["init", "--top", "demo", "-c", str(cfg)])

    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "faultflow_version" in err
    assert "--clean" in err


def test_sim_model_override_selects_transition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg_path = tmp_path / "config.ofs"
    _config(cfg_path)
    import faultflow.cli as cli_mod

    captured: dict[str, str] = {}

    def fake_run_atpg(_self: object, cfg: object, **_kwargs: object) -> object:
        captured["model"] = cfg.fault_model.model  # type: ignore[attr-defined]
        return SimpleNamespace(message="ok")

    monkeypatch.setattr(cli_mod.FlowService, "run_atpg", fake_run_atpg)

    assert (
        main(["sim", "--top", "demo", "-c", str(cfg_path), "--model", "transition"])
        == 0
    )
    assert captured["model"] == "transition"

    # No flag -> config default (stuck_at).
    assert main(["sim", "--top", "demo", "-c", str(cfg_path)]) == 0
    assert captured["model"] == "stuck_at"


def test_sim_model_transition_rejects_collapsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg_path = tmp_path / "config.ofs"
    _config(cfg_path)
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8").replace(
            "collapsing = false", "collapsing = true"
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc:
        main(["sim", "--top", "demo", "-c", str(cfg_path), "--model", "transition"])
    assert exc.value.code == 2


def test_sim_requires_cpp_extension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "config.ofs"
    _config(cfg_path)
    cfg = load_config(cfg_path, "demo")
    runner = Runner(cfg)
    monkeypatch.setattr(runner_mod, "_load_core", lambda: None)

    with pytest.raises(RunnerError, match="_faultflow_core is required"):
        runner._simulate_with_core(
            Path("missing.json"),
            VectorSet(source="vectors.test", input_order=[], vectors=[]),
            "vectors.test",
            1,
        )


def test_clean_workspace_removes_internal_state_keeps_deliverables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg_path = tmp_path / "config.ofs"
    _config(cfg_path)
    runner = Runner(load_config(cfg_path, "demo"))
    out = tmp_path / "output" / "demo"
    workspace = out / ".faultflow"
    workspace.mkdir(parents=True)
    keep = out / "coverage.rpt"
    keep.write_text("deliverable", encoding="utf-8")
    db_files = [
        workspace / "faultflow.sqlite",
        workspace / "faultflow.sqlite-wal",
        workspace / "faultflow.sqlite-shm",
        workspace / "faultflow.sqlite-journal",
    ]
    for path in db_files:
        path.write_text("db", encoding="utf-8")

    assert runner._clean_workspace() >= 1

    assert keep.exists()
    assert not (workspace / "faultflow.sqlite").exists()


def test_missing_nl2bench_fails_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "config.ofs"
    _config(cfg)
    cfg.write_text(
        cfg.read_text(encoding="utf-8").replace(
            "cell_lib = cells/sky130/sky130_fd_sc_hd.json",
            f"cell_lib = {tmp_path / 'cells.json'}\nliberty = {tmp_path / 'cells.lib'}",
        ),
        encoding="utf-8",
    )
    (tmp_path / "cells.json").write_text("{}", encoding="utf-8")
    (tmp_path / "cells.lib").write_text("", encoding="utf-8")
    out = tmp_path / "output" / "demo"
    out.mkdir(parents=True)
    intermediate = out / ".faultflow" / "intermediate"
    intermediate.mkdir(parents=True)
    (intermediate / "demo_gate.v").write_text(
        "module demo; endmodule\n", encoding="utf-8"
    )
    monkeypatch.setattr(runner_mod.shutil, "which", lambda _name: None)

    with pytest.raises(RunnerError, match="nl2bench"):
        Runner(load_config(cfg, "demo"))._run_nl2bench()


def test_quaigh_receives_bench_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "config.ofs"
    _config(cfg)
    out = tmp_path / "output" / "demo"
    out.mkdir(parents=True)
    intermediate = out / ".faultflow" / "intermediate"
    intermediate.mkdir(parents=True)
    (intermediate / "demo.bench").write_text(
        "INPUT(a)\nOUTPUT(y)\ny = BUFF(a)\n", encoding="utf-8"
    )
    seen: dict[str, list[str]] = {}

    def fake_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        seen["cmd"] = cmd
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(runner_mod.subprocess, "run", fake_run)

    vector_path = Runner(load_config(cfg, "demo"))._run_quaigh()

    assert vector_path == Path("output/demo/patterns.test")
    assert seen["cmd"][2].endswith(".bench")
    assert all(not arg.endswith(".blif") for arg in seen["cmd"])


def test_run_quaigh_missing_binary_raises_runner_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing quaigh binary (optional external tool, per CLAUDE.md) must
    surface as a RunnerError, not a raw FileNotFoundError. _scan_vector_source
    catches exactly (PatternError, RunnerError) around _find_vectors() to fall
    through to its deterministic smoke-vector fallback when no vector source
    is available; an uncaught FileNotFoundError bypasses that fallback and
    hard-fails scan-check outright on any fresh workspace with no prior
    patterns.test and no quaigh installed (confirmed: this exact scenario
    broke scan-check for boxcar/genericfir in a real rerun)."""
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "config.ofs"
    _config(cfg)
    out = tmp_path / "output" / "demo"
    out.mkdir(parents=True)
    intermediate = out / ".faultflow" / "intermediate"
    intermediate.mkdir(parents=True)
    (intermediate / "demo.bench").write_text(
        "INPUT(a)\nOUTPUT(y)\ny = BUFF(a)\n", encoding="utf-8"
    )

    def fake_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        raise FileNotFoundError(2, "No such file or directory", "quaigh")

    monkeypatch.setattr(runner_mod.subprocess, "run", fake_run)

    with pytest.raises(RunnerError, match="[Qq]uaigh"):
        Runner(load_config(cfg, "demo"))._run_quaigh()


def test_verilog_netlist_runs_yosys_instead_of_simulating_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "config.ofs"
    _config(cfg)
    verilog = tmp_path / "demo.v"
    verilog.write_text("module demo(input a, output y); assign y = a; endmodule\n")
    cfg.write_text(
        cfg.read_text(encoding="utf-8").replace(
            "netlist = missing.json", f"netlist = {verilog}"
        ),
        encoding="utf-8",
    )
    runner = Runner(load_config(cfg, "demo"))
    generated = Path("output/demo/.faultflow/intermediate/demo.json")
    monkeypatch.setattr(runner, "_run_yosys", lambda: generated)

    assert runner._find_netlist() == generated


def test_init_without_json_defers_fingerprint_until_sim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "config.ofs"
    _config(cfg)
    verilog = tmp_path / "demo.v"
    verilog.write_text("module demo(input a, output y); assign y = a; endmodule\n")
    cfg.write_text(
        cfg.read_text(encoding="utf-8").replace(
            "netlist = missing.json", f"netlist = {verilog}"
        ),
        encoding="utf-8",
    )

    assert main(["init", "--top", "demo", "-c", str(cfg)]) == 0
    with connect(tmp_path / "output/demo/.faultflow/faultflow.sqlite") as conn:
        init_schema(conn)
        row = conn.execute("SELECT COUNT(*) FROM campaigns").fetchone()

    assert row is not None
    assert row[0] == 0


def test_yosys_version_extraction_ignores_banner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "config.ofs"
    _config(cfg)
    runner = Runner(load_config(cfg, "demo"))
    runner.cfg.ensure_workspace()
    (runner.cfg.logs_dir / "yosys.log").write_text(
        """
 /----------------------------------------------------------------------------\\
 |  yosys -- Yosys Open SYnthesis Suite                                       |
 \\----------------------------------------------------------------------------/
 Yosys 0.61+129 (git sha1 6dbe03f0f, g++ 13.3.0 -fPIC -O3)
""",
        encoding="utf-8",
    )

    assert runner._extract_yosys_version().startswith("0.61+129")


def test_coverage_report_schema_and_denominator_invariant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    schema_dir = tmp_path / "schemas"
    schema_dir.mkdir(parents=True)
    shutil.copy(
        Path(__file__).resolve().parents[3] / "schemas/coverage.schema.json",
        schema_dir / "coverage.schema.json",
    )
    cfg_path = tmp_path / "config.ofs"
    _config(cfg_path)
    cfg = load_config(cfg_path, "demo")
    db_path = cfg.db_path
    conn = connect(db_path)
    try:
        init_schema(conn)
        campaign_id = insert_campaign(conn)
        insert_run(
            conn,
            campaign_id,
            vector_count=3,
            atpg_terminal_reason="THRESHOLD_MET",
            atpg_rounds=2,
            atpg_sat=4,
            atpg_unsat=1,
        )
        insert_fault_row(
            conn,
            campaign_id,
            net_id=1,
            net_name="a",
            compiled_net_index=1,
            fault_type="sa0",
            status="detected",
        )
        insert_fault_row(
            conn,
            campaign_id,
            net_id=1,
            net_name="a",
            compiled_net_index=1,
            fault_type="sa1",
            status="undetected",
        )
        insert_fault_row(
            conn,
            campaign_id,
            net_id=2,
            net_name="b",
            compiled_net_index=2,
            fault_type="sa0",
            status="undetected",
            collapsed_into=1,
        )
        insert_fault_row(
            conn,
            campaign_id,
            net_id=3,
            net_name="clk",
            compiled_net_index=3,
            fault_type="sa0",
            status="excluded",
            exclusion="clock",
        )
        conn.commit()

        json_path, txt_path, report = write_reports(conn, cfg, campaign_id=campaign_id)

        assert json_path.exists()
        assert txt_path.exists()
        assert report["policy"]["unsupported_cells"] == "fail"
        assert report["summary"]["denominator"] == 2
        assert report["undetected_faults"][0]["fault_site_key"] == "net:1:stem"
        assert report["undetected_faults"][0]["protocol_unresolved"] is False
        assert report["run"]["atpg_terminal_reason"] == "THRESHOLD_MET"
        assert report["run"]["atpg_rounds"] == 2
        assert report["run"]["atpg_sat"] == 4
    finally:
        conn.close()


def _parse_coverage_rpt(text: str) -> dict[str, float]:
    """Pull the numeric summary fields out of coverage.rpt's ``key: value`` lines.

    Field names in the .rpt use a shorthand (``fault_coverage_%`` instead of
    ``fault_coverage_percent``) — map them to their coverage_report.json keys.
    """
    rename = {
        "fault_coverage_%": "fault_coverage_percent",
        "test_coverage_%": "test_coverage_percent",
        "coverage_percent": "coverage_percent",
    }
    values: dict[str, float] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, _, raw = line.partition(":")
        key = key.strip()
        if key not in (
            "total_raw_faults",
            "structural_eligible",
            "denominator",
            "detected",
            "undetected",
            "redundant",
            "collapsed",
            "excluded_blackbox",
            "excluded_clock",
            "excluded_reset",
            "fault_coverage_%",
            "test_coverage_%",
            "coverage_percent",
        ):
            continue
        values[rename.get(key, key)] = float(raw.strip())
    return values


def test_coverage_rpt_and_json_agree_on_summary_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """coverage.rpt (text) and coverage_report.json are both written by
    write_reports() from the SAME in-memory `data`/`report` dict (see
    faultflow/reporter/coverage.py::write_reports) — never computed
    independently. Parse the .rpt's numeric summary fields and assert they
    match coverage_report.json's `summary` numerically, for a real generated
    report, so any future refactor that lets them drift apart is caught."""
    monkeypatch.chdir(tmp_path)
    schema_dir = tmp_path / "schemas"
    schema_dir.mkdir(parents=True)
    shutil.copy(
        Path(__file__).resolve().parents[3] / "schemas/coverage.schema.json",
        schema_dir / "coverage.schema.json",
    )
    cfg_path = tmp_path / "config.ofs"
    _config(cfg_path)
    cfg = load_config(cfg_path, "demo")
    conn = connect(cfg.db_path)
    try:
        init_schema(conn)
        campaign_id = insert_campaign(conn)
        insert_run(conn, campaign_id, vector_count=5)
        insert_fault_row(
            conn,
            campaign_id,
            net_id=1,
            net_name="a",
            compiled_net_index=1,
            fault_type="sa0",
            status="detected",
        )
        insert_fault_row(
            conn,
            campaign_id,
            net_id=1,
            net_name="a",
            compiled_net_index=1,
            fault_type="sa1",
            status="undetected",
        )
        insert_fault_row(
            conn,
            campaign_id,
            net_id=2,
            net_name="b",
            compiled_net_index=2,
            fault_type="sa0",
            status="undetected",
            collapsed_into=1,
        )
        insert_fault_row(
            conn,
            campaign_id,
            net_id=3,
            net_name="clk",
            compiled_net_index=3,
            fault_type="sa0",
            status="excluded",
            exclusion="clock",
        )
        conn.commit()

        json_path, txt_path, report = write_reports(conn, cfg, campaign_id=campaign_id)

        json_summary = json.loads(json_path.read_text(encoding="utf-8"))["summary"]
        rpt_values = _parse_coverage_rpt(txt_path.read_text(encoding="utf-8"))

        assert rpt_values, "expected numeric summary fields in coverage.rpt"
        for key, rpt_value in rpt_values.items():
            assert key in json_summary, f"{key} in .rpt but not in .json summary"
            assert rpt_value == pytest.approx(
                json_summary[key]
            ), f"{key} mismatch: rpt={rpt_value} json={json_summary[key]}"
    finally:
        conn.close()


def test_coverage_report_text_includes_protocol_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    schema_dir = tmp_path / "schemas"
    schema_dir.mkdir(parents=True)
    shutil.copy(
        Path(__file__).resolve().parents[3] / "schemas/coverage.schema.json",
        schema_dir / "coverage.schema.json",
    )
    cfg_path = tmp_path / "config.ofs"
    _config(cfg_path)
    cfg = load_config(cfg_path, "scan_top")
    db_path = cfg.db_path
    conn = connect(db_path)
    try:
        init_schema(conn)
        campaign_id = insert_campaign(conn, campaign_type="scan", top="scan_top")
        insert_run(conn, campaign_id)
        insert_fault_row(
            conn,
            campaign_id,
            net_id=9,
            net_name="__ppo_u0",
            compiled_net_index=9,
            fault_type="sa0",
            status="undetected",
            fault_site_key="net:9:stem",
        )
        fault_id = int(conn.execute("SELECT id FROM faults").fetchone()[0])
        conn.execute(
            "UPDATE faults SET protocol_unresolved = 1 WHERE id = ?",
            (fault_id,),
        )
        conn.commit()

        _, txt_path, report = write_reports(conn, cfg, campaign_id=campaign_id)
        text = txt_path.read_text(encoding="utf-8")
        assert report["summary"]["protocol_unresolved"] == 1
        assert "protocol_unresolved: 1" in text
        assert "fault_coverage_%:" in text
        assert "test_coverage_%:" in text
        # The per-fault undetected line now surfaces protocol-unresolved as its
        # reason; the structured report carries the reason + a gap breakdown.
        undetected_section = text.split("undetected faults:")[-1]
        assert "reason=structurally_unresolved" in undetected_section
        assert report["undetected_faults"][0]["reason"] == "structurally_unresolved"
        assert report["reason_summary"]["structurally_unresolved"] == 1
    finally:
        conn.close()


def test_coverage_report_classifies_sat_timeout_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    schema_dir = tmp_path / "schemas"
    schema_dir.mkdir(parents=True)
    shutil.copy(
        Path(__file__).resolve().parents[3] / "schemas/coverage.schema.json",
        schema_dir / "coverage.schema.json",
    )
    cfg_path = tmp_path / "config.ofs"
    _config(cfg_path)
    cfg = load_config(cfg_path, "scan_top")
    conn = connect(cfg.db_path)
    try:
        init_schema(conn)
        campaign_id = insert_campaign(conn, campaign_type="scan", top="scan_top")
        insert_run(conn, campaign_id)
        insert_fault_row(
            conn,
            campaign_id,
            net_id=9,
            net_name="__ppo_u0",
            compiled_net_index=9,
            fault_type="sa0",
            status="undetected",
            fault_site_key="net:9:stem",
        )
        fault_id = int(conn.execute("SELECT id FROM faults").fetchone()[0])
        # What the ATPG loop does at round end for a fault the solver timed out on.
        record_sat_outcomes(conn, campaign_id, {fault_id: "timeout"}, round_idx=1)
        conn.commit()

        _, txt_path, report = write_reports(conn, cfg, campaign_id=campaign_id)
        text = txt_path.read_text(encoding="utf-8")
        fault = report["undetected_faults"][0]
        assert fault["reason"] == "sat_timeout"
        assert fault["sat_outcome"] == "timeout"
        assert report["reason_summary"]["sat_timeout"] == 1
        assert "reason=sat_timeout" in text.split("undetected faults:")[-1]
    finally:
        conn.close()


def test_coverage_report_names_reconvergent_bottleneck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end: a SAT-hard (timed-out) undetected fault whose cone contains a
    persisted reconvergent stem gets that stem named as its bottleneck_net."""
    monkeypatch.chdir(tmp_path)
    core = runner_mod._load_core()
    if core is None:
        pytest.skip("C++ extension required")
    root = Path(__file__).resolve().parents[3]
    c17 = root / "tests/benchmarks/iscas85/synth_sky130/c17.json"
    sky = root / "cells/sky130/sky130_fd_sc_hd.json"
    if not c17.exists():
        pytest.skip("c17 netlist missing")
    schema_dir = tmp_path / "schemas"
    schema_dir.mkdir(parents=True)
    shutil.copy(
        root / "schemas/coverage.schema.json", schema_dir / "coverage.schema.json"
    )

    site = next(
        s
        for s in core.list_site_keys(str(c17), str(sky), "fail")
        if int(s["yosys_net_id"]) >= 0
    )
    net_id = int(site["yosys_net_id"])
    cidx = int(site["compiled_net_index"])

    cfg_path = tmp_path / "c17.ofs"
    cfg_path.write_text(
        f"[design]\nnetlist = {c17}\ncell_lib = {sky}\n"
        "[simulation]\nunsupported_cells = fail\n"
        "[atpg]\nmode = comb\n[report]\nthreshold = 95.0\n",
        encoding="utf-8",
    )
    cfg = load_config(cfg_path, "c17")
    conn = connect(cfg.db_path)
    try:
        init_schema(conn)
        campaign_id = insert_campaign(conn, campaign_type="comb", top="c17")
        insert_run(conn, campaign_id)
        insert_fault_row(
            conn,
            campaign_id,
            net_id=net_id,
            net_name="n_bott",
            compiled_net_index=cidx,
            fault_type="sa0",
            status="undetected",
            fault_site_key=f"net:{net_id}:stem",
        )
        fault_id = int(conn.execute("SELECT id FROM faults").fetchone()[0])
        record_sat_outcomes(conn, campaign_id, {fault_id: "timeout"}, round_idx=1)
        # The fault's own net is a reconvergent stem -> it is its own bottleneck.
        record_reconvergent_stems(conn, campaign_id, {net_id})
        conn.commit()

        _, _txt, report = write_reports(conn, cfg, campaign_id=campaign_id)
        fault = report["undetected_faults"][0]
        assert fault["reason"] == "sat_timeout"
        assert fault["bottleneck_net"] == "n_bott"
    finally:
        conn.close()


def test_ext_without_bench_sidecar_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "config.ofs"
    netlist = tmp_path / "demo.json"
    netlist.write_text(
        '{"creator":"yosys","modules":{"demo":{"attributes":{"top":1},'
        '"ports":{"a":{"direction":"input","bits":[2]},'
        '"y":{"direction":"output","bits":[3]}},"cells":{}}}}',
        encoding="utf-8",
    )
    cfg.write_text(
        f"""
[design]
netlist = {netlist}
cell_lib = {Path(__file__).resolve().parents[3] / "cells/sky130/sky130_fd_sc_hd.json"}

[simulation]
unsupported_cells = fail
""".strip() + "\n",
        encoding="utf-8",
    )
    ext = tmp_path / "vectors.test"
    ext.write_text("vector\na=0\n", encoding="utf-8")

    runner = Runner(load_config(cfg, "demo"))
    runner.cfg.ensure_workspace()
    runner.cfg.db_path.write_bytes(b"")

    with pytest.raises(RunnerError, match="BENCH sidecar"):
        runner.sim(ext=ext)


def test_coverage_report_rejects_denominator_invariant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg_path = tmp_path / "config.ofs"
    _config(cfg_path)
    cfg = load_config(cfg_path, "demo")
    db_path = cfg.db_path
    conn = connect(db_path)
    try:
        init_schema(conn)
        campaign_id = insert_campaign(conn)
        insert_fault_row(
            conn,
            campaign_id,
            net_id=1,
            net_name="a",
            compiled_net_index=1,
            fault_type="sa0",
            status="detected",
        )
        insert_fault_row(
            conn,
            campaign_id,
            net_id=2,
            net_name="bb",
            compiled_net_index=2,
            fault_type="sa0",
            status="excluded",
            exclusion="blackbox",
        )
        insert_fault_row(
            conn,
            campaign_id,
            net_id=3,
            net_name="mystery",
            compiled_net_index=3,
            fault_type="sa0",
            status="excluded",
            exclusion="other",
        )
        conn.commit()

        with pytest.raises(CoverageError, match="denominator invariant"):
            write_reports(conn, cfg, campaign_id=campaign_id)
    finally:
        conn.close()


def test_coverage_report_rejects_zero_denominator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Policy 3: a campaign whose entire fault population is excluded (or
    # collapsed) has a zero denominator and MUST raise rather than emit a
    # NaN / None coverage number.
    monkeypatch.chdir(tmp_path)
    cfg_path = tmp_path / "config.ofs"
    _config(cfg_path)
    cfg = load_config(cfg_path, "demo")
    conn = connect(cfg.db_path)
    try:
        init_schema(conn)
        campaign_id = insert_campaign(conn)
        insert_fault_row(
            conn,
            campaign_id,
            net_id=1,
            net_name="clk",
            compiled_net_index=1,
            fault_type="sa0",
            status="excluded",
            exclusion="clock",
        )
        insert_fault_row(
            conn,
            campaign_id,
            net_id=2,
            net_name="bb",
            compiled_net_index=2,
            fault_type="sa0",
            status="excluded",
            exclusion="blackbox",
        )
        conn.commit()

        with pytest.raises(CoverageError, match="denominator is zero"):
            write_reports(conn, cfg, campaign_id=campaign_id)
    finally:
        conn.close()
