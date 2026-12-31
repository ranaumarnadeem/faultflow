"""tests/README.md lists every test folder, and no other."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parents[1]


@pytest.mark.unit
def test_the_readme_lists_the_test_folders() -> None:
    text = (TESTS / "README.md").read_text(encoding="utf-8")
    table = text.split("## Where things are", 1)[1].split("\n\n", 2)[1]
    listed = {
        name
        for row in table.splitlines()[2:]
        for name in re.findall(r"`([^`]+)`", row.split("|")[1])
    }
    folders = {
        path.relative_to(TESTS).as_posix()
        for pattern in ("*", "cpp/*", "python/*")
        for path in TESTS.glob(pattern)
        if path.is_dir()
        and path.name not in ("__pycache__", "cpp", "python")
        and any(p.is_file() and p.suffix != ".pyc" for p in path.rglob("*"))
    }
    assert listed == folders
