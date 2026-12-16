"""Yosys under a long TMPDIR with no terminal (a service, cron, CI): it has to finish.

Yosys types `source <TMPDIR>/yosys-abc-XXXXXX/abc.script` into ABC and waits for ABC to
echo it. With TERM unset or "dumb", ABC's readline scrolls a line wider than the
terminal sideways, the echo loses its start, and Yosys waits forever."""

from __future__ import annotations

import ast
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from faultflow.integrations.autombist import invoke_autombist_convert
from faultflow.yosys import run_yosys

ROOT = Path(__file__).resolve().parents[2]
CELLS = ROOT / "cells/sky130"
LIBERTY = CELLS / "sky130_fd_sc_hd__tt_025C_1v80.lib"
RTL = "module xor2 (input a, b, output y); assign y = a ^ b; endmodule\n"
# A synthesis of one gate takes about two seconds; a hang never ends.
TIMEOUT = 120

needs_yosys = pytest.mark.skipif(
    shutil.which("yosys") is None, reason="needs Yosys on PATH"
)


def _long_tmpdir(tmp_path: Path) -> Path:
    path = tmp_path / ("t" * 100)
    path.mkdir()
    return path


def _environment(tmpdir: Path, term: str | None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("TERM", "COLUMNS")}
    env["TMPDIR"] = str(tmpdir)
    if term is not None:
        env["TERM"] = term
    return env


def _finishes(argv: list[str], cwd: Path, env: dict[str, str]) -> str:
    """Run a command to its end; its output. A hang fails the test, and takes the
    Yosys and the ABC it left waiting with it."""
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        text=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        out, _ = proc.communicate(timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        pytest.fail(f"still running after {TIMEOUT} s: {' '.join(argv)}")
    assert proc.returncode == 0, out
    return out


@needs_yosys
@pytest.mark.integration
@pytest.mark.parametrize("term", [None, "dumb", "no-such-terminal"])
def test_synthesis_finishes_without_a_terminal(
    tmp_path: Path, term: str | None
) -> None:
    (tmp_path / "xor2.v").write_text(RTL, encoding="utf-8")
    ofs = tmp_path / "xor2.ofs"
    ofs.write_text(
        f"[design]\ntop = xor2\nnetlist = {tmp_path / 'xor2.v'}\n"
        f"cell_lib = {CELLS / 'sky130_fd_sc_hd.json'}\nliberty = {LIBERTY}\n",
        encoding="utf-8",
    )
    _finishes(
        [sys.executable, str(ROOT / "ff.py"), "synth", "--top", "xor2", "-c", str(ofs)],
        tmp_path,
        _environment(_long_tmpdir(tmp_path), term),
    )
    assert list((tmp_path / "output/xor2").rglob("xor2.json"))


def test_the_width_is_set_over_the_users(monkeypatch: pytest.MonkeyPatch) -> None:
    """A narrow COLUMNS the shell exported would bring the hang back."""
    monkeypatch.setenv("COLUMNS", "80")
    proc = run_yosys(["sh", "-c", "echo $COLUMNS; echo problem >&2; exit 3"])
    assert (proc.returncode, proc.stdout) == (3, "10000\nproblem\n")
    assert os.environ["COLUMNS"] == "80"


def test_autombist_gets_yosyss_environment(tmp_path: Path) -> None:
    """autoMBIST runs Yosys itself, to size a controller."""
    code = "import os, sys; open(sys.argv[4], 'w').write(os.environ['COLUMNS'])"
    spec = tmp_path / "mbist.yml"
    invoke_autombist_convert(tmp_path / "c.yml", spec, (sys.executable, "-c", code))
    assert spec.read_text(encoding="utf-8") == "10000"


def _launches_yosys(call: ast.Call) -> bool:
    """Whether a call other than run_yosys's has a Yosys command line as its first
    argument."""
    if isinstance(call.func, ast.Name) and call.func.id == "run_yosys":
        return False
    if not call.args or not isinstance(call.args[0], ast.List) or not call.args[0].elts:
        return False
    first = call.args[0].elts[0]
    return (isinstance(first, ast.Constant) and first.value == "yosys") or (
        isinstance(first, ast.Name) and first.id.startswith("yosys")
    )


def test_only_run_yosys_starts_yosys() -> None:
    """A new launch site that skips run_yosys would bring the hang back, in a test
    as much as in FaultFlow."""
    found = [
        f"{path.relative_to(ROOT)}:{node.lineno}"
        for folder in ("faultflow", "tests")
        for path in sorted((ROOT / folder).rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and _launches_yosys(node)
    ]
    assert found == []
