"""A core compiled before its C++ sources last changed is refused, with a rebuild hint.

A stale core once ran the old cell-map parser on a new cell map and died deep in
scan-check ("Unknown FF trigger: LOW"); ff.py now says the core is out of date first.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from faultflow import cli


def _touch(path: Path, mtime: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x")
    os.utime(path, (mtime, mtime))
    return path


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A core built at t=1000 and a source tree the guard reads."""
    core = _touch(tmp_path / "build" / "_faultflow_core.so", 1000.0)
    sources = tmp_path / "src" / "core"
    _touch(sources / "sim" / "old.cpp", 900.0)
    monkeypatch.setattr(cli, "_load_core", lambda: SimpleNamespace(__file__=str(core)))
    monkeypatch.setattr(cli, "_CORE_SOURCES", sources)
    monkeypatch.delenv("FAULTFLOW_ALLOW_STALE_CORE", raising=False)
    return sources


def test_a_newer_source_refuses_the_core(
    tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _touch(tree / "ir" / "cell_map.cpp", 2000.0)
    assert cli.refuse_stale_core() is True
    err = capsys.readouterr().err
    assert "cell_map.cpp" in err
    assert "cmake --build build" in err


@pytest.mark.parametrize("name", ["types.hpp", "x.h", "CMakeLists.txt"])
def test_headers_and_cmake_count_too(
    tree: Path, name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _touch(tree / "common" / name, 2000.0)
    assert cli.refuse_stale_core() is True


def test_sources_all_older_pass(tree: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.refuse_stale_core() is False
    assert capsys.readouterr().err == ""


def test_a_newer_non_source_file_is_ignored(
    tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _touch(tree / "README.md", 2000.0)
    assert cli.refuse_stale_core() is False
    assert capsys.readouterr().err == ""


def test_override_warns_instead(
    tree: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _touch(tree / "ir" / "cell_map.cpp", 2000.0)
    monkeypatch.setenv("FAULTFLOW_ALLOW_STALE_CORE", "1")
    assert cli.refuse_stale_core() is False
    err = capsys.readouterr().err
    assert err.startswith("warning:")
    assert "cell_map.cpp" in err


def test_no_source_tree_is_not_checked(
    tree: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # An installed FaultFlow has no src/core beside it: nothing to compare.
    monkeypatch.setattr(cli, "_CORE_SOURCES", tree.parent / "missing")
    assert cli.refuse_stale_core() is False
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("core", [None, SimpleNamespace()])
def test_no_core_file_is_not_checked(
    tree: Path,
    core: object,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _touch(tree / "ir" / "cell_map.cpp", 2000.0)
    monkeypatch.setattr(cli, "_load_core", lambda: core)
    assert cli.refuse_stale_core() is False
    assert capsys.readouterr().err == ""


def test_main_stops_before_the_command(
    tree: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _touch(tree / "ir" / "cell_map.cpp", 2000.0)
    ran: list[bool] = []

    def fake_shell(**_: object) -> int:
        ran.append(True)
        return 0

    monkeypatch.setattr(cli, "run_shell", fake_shell)
    assert cli.main(["shell"]) == 2
    assert ran == []
