"""A SAT solve that raises in a worker process stops the run, as it does with one
worker: it used to count as UNKNOWN, so a broken build ended STALLED with exit 0."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import faultflow.runner.runner as runner_mod
from faultflow.config import load_config
from faultflow.runner import Runner
from faultflow.runner.runner import RunnerError

ROOT = Path(__file__).resolve().parents[3]
C432 = ROOT / "tests/benchmarks/iscas85/synth_sky130/c432.json"


@pytest.mark.parametrize(
    ("model", "solver"),
    [
        ("stuck_at", "solve_fault_atpg"),
        ("transition", "solve_transition_fault_atpg"),
    ],
)
def test_a_solve_that_raises_in_a_worker_stops_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str, solver: str
) -> None:
    core = runner_mod._load_core()
    if core is None:
        pytest.skip("C++ extension _faultflow_core is required")

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("the binding changed")

    # The forked workers inherit the patched module.
    monkeypatch.setattr(core, solver, broken)
    path = tmp_path / "config.ofs"
    path.write_text(
        f"[design]\ntop = c432\nnetlist = {C432}\noutput_root = {tmp_path / 'o'}\n"
        f"[fault_model]\nmodel = {model}\ncollapsing = false\n"
        "[atpg]\nrandom_vectors = 1\nworkers = 2\n",
        encoding="utf-8",
    )
    with pytest.raises(RunnerError, match="the binding changed"):
        Runner(load_config(path, top="c432")).sim(max_rounds=2)
