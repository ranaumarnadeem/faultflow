"""How FaultFlow runs a program of someone else's (Yosys, Icarus Verilog, nl2bench,
autoMBIST, ...): to its end or a time limit, its whole process group with it.

The limit only keeps a hung tool from holding a run forever, so it is long:
``FAULTFLOW_TOOL_TIMEOUT`` seconds, 4 hours unless set, 0 for none."""

from __future__ import annotations

import os
import signal
import subprocess
from pathlib import Path
from typing import Mapping, Sequence

TIMEOUT_ENV = "FAULTFLOW_TOOL_TIMEOUT"
DEFAULT_TIMEOUT = 4 * 3600.0


class ToolError(RuntimeError):
    """A tool that couldn't be started, or ran past the time limit."""


def tool_timeout() -> float | None:
    text = os.environ.get(TIMEOUT_ENV, "").strip()
    if not text:
        return DEFAULT_TIMEOUT
    try:
        seconds = float(text)
    except ValueError:
        raise ToolError(f"{TIMEOUT_ENV} must be a number of seconds, not '{text}'")
    return seconds if seconds > 0 else None


def run_tool(
    argv: Sequence[str],
    *,
    merge_stderr: bool = False,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ``argv`` and return it completed, whatever its exit code; ``merge_stderr``
    puts its errors in ``stdout`` too. ToolError if it isn't there or takes too long."""
    limit = tool_timeout()
    try:
        # A group of its own, so what it started (Yosys's ABC) ends with it.
        process = subprocess.Popen(
            list(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
            text=True,
            env=dict(env) if env is not None else None,
            cwd=cwd,
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        raise ToolError(f"{argv[0]} not found: is it installed and on PATH?") from exc
    except OSError as exc:
        raise ToolError(f"cannot run {argv[0]}: {exc}") from exc
    try:
        out, err = process.communicate(timeout=limit)
    except BaseException as exc:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate()
        if isinstance(exc, subprocess.TimeoutExpired):
            raise ToolError(
                f"{argv[0]} was stopped after {limit:g} s without finishing "
                f"({TIMEOUT_ENV} sets the limit in seconds, 0 for none)"
            ) from exc
        raise
    return subprocess.CompletedProcess(list(argv), process.returncode, out, err)
