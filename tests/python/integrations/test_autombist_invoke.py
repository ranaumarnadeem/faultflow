"""Tests for `faultflow.integrations.autombist.invoke_autombist_convert`: the
`autombist convert <config> --out <spec> --force [--algo A]` that mbist-insert
runs to turn a one-controller collar config into an autoMBIST spec (mbist.yml),
which `autombist generate` then builds. (`ff.py autombist-generate` runs the spec
flow on a spec of the user's: see test_autombist_spec_generate.py.)

Pure unit tests via `monkeypatch.setattr(subprocess, "run", ...)` -- no real
autoMBIST invocation, no external tools.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import faultflow.integrations.autombist as autombist
from faultflow.integrations.autombist import (
    AutombistRunError,
    invoke_autombist_convert,
)


def _fake_run(returncode: int = 0, stderr: str = "", writes: Path | None = None):
    calls: list[list[str]] = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        if writes is not None:
            writes.write_text("name: mbist_top\n", encoding="utf-8")
        return SimpleNamespace(returncode=returncode, stdout="", stderr=stderr)

    return run, calls


def test_convert_runs_autombist_convert_on_the_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = tmp_path / "mbist.yml"
    run, argv = _fake_run(writes=spec)
    monkeypatch.setattr(subprocess, "run", run)

    written = invoke_autombist_convert(tmp_path / "sram.yml", spec)

    assert written == spec
    # --force: a rerun into the same directory converts again.
    assert argv == [
        ["autombist", "convert", str(tmp_path / "sram.yml"), "--out", str(spec)]
        + ["--force"]
    ]


def test_convert_passes_the_algorithm_and_the_command_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = tmp_path / "mbist.yml"
    run, argv = _fake_run(writes=spec)
    monkeypatch.setattr(subprocess, "run", run)

    invoke_autombist_convert(
        tmp_path / "sram.yml",
        spec,
        cmd=("python3", "-m", "autombist.cli"),
        algo="march-x",
    )

    assert argv[0][:4] == ["python3", "-m", "autombist.cli", "convert"]
    assert argv[0][-2:] == ["--algo", "march-x"]


def test_a_failed_convert_is_refused_with_its_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, _ = _fake_run(returncode=1, stderr="Error: ports is missing csb")
    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(AutombistRunError, match="convert failed.*ports is missing"):
        invoke_autombist_convert(tmp_path / "sram.yml", tmp_path / "mbist.yml")


def test_a_convert_that_writes_no_spec_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, _ = _fake_run()
    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(AutombistRunError, match="wrote no spec"):
        invoke_autombist_convert(tmp_path / "sram.yml", tmp_path / "mbist.yml")


def test_the_old_per_memory_generate_is_gone() -> None:
    # autoMBIST's command line has no `generate --config ... --emit-manifest`.
    assert not hasattr(autombist, "invoke_autombist_generate")
