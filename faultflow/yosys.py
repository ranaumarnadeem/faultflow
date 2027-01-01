"""How FaultFlow starts Yosys: every launch goes through :func:`run_yosys`.

Yosys drives ABC over a pipe. It types ``source <TMPDIR>/yosys-abc-XXXXXX/abc.script``
and waits until ABC echoes that line. ABC echoes through readline, and on a terminal
that can't move its cursor (``TERM`` unset, ``dumb`` or unknown: a service, cron, CI)
readline scrolls a line wider than the terminal sideways: the echo loses its start and
Yosys waits forever. A ``TMPDIR`` over 35 characters is enough. ``COLUMNS`` is the width
readline takes when its input is a pipe, whatever the terminal, so it is set wider than
any path; ``TERM=xterm`` would do only where that terminal is installed."""

from __future__ import annotations

import os
import subprocess
from typing import Sequence

from faultflow.external_tools import locate, run_tool

# Wider than Linux's longest path (4096) and the command around it.
_COLUMNS = "10000"


def yosys_env() -> dict[str, str]:
    """This process's environment, for a command that is Yosys or runs it: a Yosys a
    setting names comes first on its PATH."""
    env = {**os.environ, "COLUMNS": _COLUMNS}
    path, source = locate("yosys")
    if path is not None and source != "PATH":
        env["PATH"] = f"{os.path.dirname(path)}{os.pathsep}{env.get('PATH', '')}"
    return env


def run_yosys(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """Run a Yosys command line to its end; ``stdout`` holds its errors too."""
    return run_tool(argv, merge_stderr=True, env=yosys_env())
