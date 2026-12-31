"""FAULTFLOW_REQUIRE_CORE turns a core that doesn't load into a failed run."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import check_required_core

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.unit
def test_a_missing_core_ends_only_a_run_that_requires_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FAULTFLOW_REQUIRE_CORE", raising=False)
    check_required_core(None)
    monkeypatch.setenv("FAULTFLOW_REQUIRE_CORE", "1")
    check_required_core(object())
    with pytest.raises(pytest.UsageError, match="_faultflow_core"):
        check_required_core(None)


@pytest.mark.unit
def test_pytest_itself_fails_without_the_core(tmp_path: Path) -> None:
    # The package and the conftest alone: no build beside them to load.
    shutil.copytree(
        ROOT / "faultflow",
        tmp_path / "faultflow",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copy(ROOT / "VERSION", tmp_path)
    tests = tmp_path / "tests/python"
    tests.mkdir(parents=True)
    shutil.copy(ROOT / "tests/python/conftest.py", tests)
    (tests / "test_nothing.py").write_text("def test_nothing(): pass\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env["PYTHONPATH"] = ""
    for required, code in (("0", 0), ("1", 4)):
        run = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                "tests/python",
            ],
            cwd=tmp_path,
            env={**env, "FAULTFLOW_REQUIRE_CORE": required},
            capture_output=True,
            text=True,
        )
        assert run.returncode == code, run.stdout + run.stderr
