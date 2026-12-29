"""write-patterns and write-testbench on a file that is there: an error by default,
-overwrite TRUE to write it again, -append to add the patterns it doesn't have
(faultflow.scan.appending)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from faultflow.cli import main
from faultflow.config import load_config
from faultflow.runner.runner import _load_core
from faultflow.scan.appending import blocks_of
from faultflow.scan.cell_map import resolve_scan_cell_map
from faultflow.scan.chain_test import chain_test
from faultflow.scan.tester_program import chip_of, pattern_blocks
from scan_replay import parser_verdict
from stil_expand import expand, model
from wave_design import campaign_of

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("yosys") is None, reason="needs Yosys on PATH"),
]
WRITERS = [("write-patterns", "w.stil"), ("write-testbench", "w.v")]


@pytest.fixture(scope="module", params=["stuck_at", "transition"])
def design(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> tuple[Path, list[str], list[Any]]:
    if _load_core() is None:
        pytest.skip("needs the C++ core")
    work = tmp_path_factory.mktemp(request.param)
    ofs, where = campaign_of(work, request.param)
    patterns = json.loads((work / "p.json").read_text(encoding="utf-8"))
    assert len(patterns) > 6
    return ofs, where, patterns


class Writer:
    def __init__(self, design: Any, work: Path, command: str, name: str) -> None:
        self.ofs, self._where, self.patterns = design
        self._source, self.out = work / "some.json", work / name
        self._command = command

    def __call__(self, patterns: list[Any], *flags: str) -> None:
        self._source.write_text(json.dumps(patterns), encoding="utf-8")
        given = ["--patterns", str(self._source), "-o", str(self.out), *flags]
        assert main([self._command, *given, *self._where]) == 0

    def refused(self, capsys: Any, patterns: list[Any], *flags: str) -> str:
        files = sorted(self.out.parent.glob("w.*"))
        before = [path.read_bytes() for path in files]
        capsys.readouterr()
        with pytest.raises(SystemExit):
            self(patterns, *flags)
        assert sorted(self.out.parent.glob("w.*")) == files
        assert [path.read_bytes() for path in files] == before
        return str(capsys.readouterr().err)


@pytest.mark.parametrize("command, name", WRITERS)
def test_a_file_that_is_there_is_an_error(
    design: Any, tmp_path: Path, capsys: Any, command: str, name: str
) -> None:
    write = Writer(design, tmp_path, command, name)
    write(write.patterns)
    text = write.out.read_text(encoding="utf-8")
    for flags in ([], ["--overwrite", "FALSE"]):
        said = write.refused(capsys, write.patterns[:3], *flags)
        assert f"{write.out} already exists" in said
        assert "choose a new filename or set -overwrite TRUE" in said
    assert "choose one" in write.refused(
        capsys, write.patterns, "--overwrite", "TRUE", "--append"
    )
    write(write.patterns[:3], "--overwrite", "TRUE")
    assert write.out.read_text(encoding="utf-8") != text
    write(write.patterns, "--overwrite", "true")
    assert write.out.read_text(encoding="utf-8") == text


@pytest.mark.parametrize("command", ["write-patterns", "write-testbench"])
def test_the_patterns_themselves_are_never_written_over(
    design: Any, tmp_path: Path, capsys: Any, command: str
) -> None:
    write = Writer(design, tmp_path, command, "some.json")
    # The source is written by the call itself: it must be there after it.
    said = write.refused(capsys, write.patterns, "--overwrite", "TRUE")
    assert "holds the patterns to write" in said
    text = write.out.read_text(encoding="utf-8")
    assert json.loads(text) == write.patterns
    write.out = tmp_path
    assert "is a folder" in write.refused(capsys, write.patterns)


def test_any_of_a_testbenchs_files_stops_it(
    design: Any, tmp_path: Path, capsys: Any
) -> None:
    write = Writer(design, tmp_path, "write-testbench", "w.v")
    (tmp_path / "w.sh").write_text("mine", encoding="utf-8")
    assert "w.sh already exists" in write.refused(capsys, write.patterns)


@pytest.mark.parametrize("command, name", WRITERS)
def test_append_adds_a_block_and_leaves_the_others(
    design: Any, tmp_path: Path, capsys: Any, command: str, name: str
) -> None:
    write = Writer(design, tmp_path, command, name)
    write(write.patterns[:3], "--append")  # a new file: all of them
    first = write.out.read_text(encoding="utf-8")
    write(write.patterns[:5], "--append")
    write(write.patterns, "--append")
    assert "nothing to append" in write.refused(capsys, write.patterns, "--append")
    cfg = load_config(write.ofs, "acc")
    chip = chip_of(json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8")))
    counts = (3, 2, len(write.patterns) - 5)
    blocks = blocks_of(chip, write.patterns, counts, overlap=True)
    assert list(blocks) == ["_pattern_", "added_1", "added_2"]
    assert (
        blocks["_pattern_"]
        == pattern_blocks(chip, write.patterns[:3], overlap=True)["_pattern_"]
    )
    text = write.out.read_text(encoding="utf-8")
    if command == "write-testbench":
        if shutil.which("iverilog"):
            done = subprocess.run(["sh", str(tmp_path / "w.sh")], capture_output=True)
            assert done.returncode == 0, done.stdout
        return
    assert 'PatList { "chain_test"; "_pattern_"; "added_1"; "added_2"; }' in text
    start = first.index('Pattern "chain_test"')
    assert first[start:].rstrip() in text
    numbers = [int(n) for n in re.findall(r'"pattern (\d+)":', text)]
    assert numbers == [0, *range(len(write.patterns))]  # the chain test's, then all
    program = chain_test(
        _load_core(), chip, write.patterns[0], resolve_scan_cell_map(cfg)
    )
    for block in blocks.values():
        program += block
    assert expand(text) == model(program)
    assert parser_verdict(write.out) == ""


@pytest.mark.parametrize("command, name", WRITERS)
def test_append_refuses_what_it_would_get_wrong(
    design: Any, tmp_path: Path, capsys: Any, command: str, name: str
) -> None:
    write = Writer(design, tmp_path, command, name)
    write(write.patterns[:4])
    dropped = [write.patterns[0], *write.patterns[2:]]
    said = write.refused(capsys, dropped, "--append")
    assert "patterns 0 to 3 changed since" in said and "-overwrite TRUE" in said
    assert "changed since" in write.refused(capsys, write.patterns[:2], "--append")
    said = write.refused(capsys, write.patterns, "--append", "--no-overlap")
    assert "isn't as FaultFlow wrote it" in said
    text = write.out.read_text(encoding="utf-8")
    write.out.write_text(text.replace("sha256", "sum"), encoding="utf-8")
    assert "doesn't say which" in write.refused(capsys, write.patterns, "--append")
    write.out.write_text(text + "\n", encoding="utf-8")
    assert "edited" in write.refused(capsys, write.patterns, "--append")


def test_the_shells_flags(tmp_path: Path) -> None:
    from faultflow.shell.errors import ShellError
    from faultflow.shell.session import ProjectSession
    from faultflow.shell.tcl_bridge import TclBridge

    bridge = TclBridge(ProjectSession(output_root=tmp_path / "output"))
    given = ["-patterns", "p.json", "-o", "x.stil", "-overwrite"]
    with pytest.raises(ValueError, match="TRUE or FALSE"):
        bridge.call("write_patterns", *given, "maybe")
    with pytest.raises(ShellError, match="scan"):
        bridge.call("write_patterns", *given, "TRUE", "-append")
