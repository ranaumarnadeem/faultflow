"""A core compiled without optimisation is several times slower; ff.py says so."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from faultflow import cli
from faultflow.runner.runner import _load_core


def test_core_says_whether_it_is_optimised() -> None:
    core = _load_core()
    assert core is not None
    assert isinstance(core.optimized, bool)


@pytest.mark.parametrize(
    "optimized, command, warned",
    [(False, "sim", True), (True, "sim", False), (False, "status", False)],
)
def test_warning(
    optimized: bool,
    command: str,
    warned: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "_load_core", lambda: SimpleNamespace(optimized=optimized))
    cli.warn_unoptimised_core(command)
    err = capsys.readouterr().err
    assert ("CMAKE_BUILD_TYPE=Release" in err) is warned


def test_no_core_is_not_this_warnings_business(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "_load_core", lambda: None)
    cli.warn_unoptimised_core("sim")
    assert capsys.readouterr().err == ""
