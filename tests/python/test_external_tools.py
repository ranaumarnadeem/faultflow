"""faultflow.external_tools: a missing or hung tool ends in one clear error."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

from faultflow.external_tools import TIMEOUT_ENV, ToolError, run_tool, tool_timeout
from faultflow.yosys import run_yosys


@pytest.mark.unit
def test_a_tool_runs_to_its_end_and_keeps_its_exit_code(tmp_path: Path) -> None:
    code = (
        "import os, sys; print(os.getcwd()); print('no', file=sys.stderr); sys.exit(3)"
    )
    done = run_tool([sys.executable, "-c", code], cwd=tmp_path)
    assert (done.returncode, done.stdout.strip()) == (3, str(tmp_path.resolve()))
    assert done.stderr == "no\n"
    assert "no\n" in run_tool([sys.executable, "-c", code], merge_stderr=True).stdout


@pytest.mark.unit
def test_a_missing_tool_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ToolError, match="no-such-tool not found"):
        run_tool(["no-such-tool"])
    monkeypatch.setenv("PATH", "")
    with pytest.raises(ToolError, match="yosys not found"):
        run_yosys(["yosys", "-V"])


@pytest.mark.unit
def test_a_tool_past_the_limit_is_stopped_with_what_it_started(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(TIMEOUT_ENV, "2")
    pid = tmp_path / "pid"
    # The child holds the tool's output open, as Yosys's ABC does.
    child = "import time; time.sleep(600)"
    tool = (
        "import pathlib, subprocess, sys, time; "
        f"p = subprocess.Popen([sys.executable, '-c', {child!r}]); "
        f"pathlib.Path({str(pid)!r}).write_text(str(p.pid)); time.sleep(600)"
    )
    with pytest.raises(ToolError, match=f"stopped after 2 s.*{TIMEOUT_ENV}"):
        run_tool([sys.executable, "-c", tool])
    child_pid = int(pid.read_text())
    for _ in range(100):  # a killed orphan stays until init reaps it
        try:
            os.kill(child_pid, 0)
            if "Z" in Path(f"/proc/{child_pid}/stat").read_text().split(") ")[-1][:1]:
                return
        except (ProcessLookupError, FileNotFoundError):
            return
        time.sleep(0.05)
    pytest.fail("the tool's own child still runs")


@pytest.mark.unit
def test_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(TIMEOUT_ENV, raising=False)
    assert tool_timeout() == 4 * 3600
    monkeypatch.setenv(TIMEOUT_ENV, "0")
    assert tool_timeout() is None
    monkeypatch.setenv(TIMEOUT_ENV, "soon")
    with pytest.raises(ToolError, match=TIMEOUT_ENV):
        tool_timeout()
