"""How FaultFlow finds and runs a program of someone else's (Yosys, Icarus Verilog,
nl2bench, autoMBIST, ...): to its end or a time limit, its whole process group with it.

A tool is the one its environment variable names (``FAULTFLOW_YOSYS``), else the one
``[tools]`` in the config or ``set_option tools.yosys`` in the shell names, else the one
on PATH. A named one that isn't there is an error: another copy is never run instead.

The limit only keeps a hung tool from holding a run forever, so it is long:
``FAULTFLOW_TOOL_TIMEOUT`` seconds, 4 hours unless set, 0 for none."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Mapping, Sequence

TIMEOUT_ENV = "FAULTFLOW_TOOL_TIMEOUT"
DEFAULT_TIMEOUT = 4 * 3600.0


class ToolError(RuntimeError):
    """A tool that couldn't be started, or ran past the time limit."""


class ToolMissing(ToolError):
    """A tool that isn't installed, or isn't where a setting says it is."""

    def __init__(self, tool: str, message: str) -> None:
        super().__init__(message)
        self.tool = tool


@dataclass(frozen=True)
class Tool:
    name: str
    title: str
    used_for: str
    install: str
    version: tuple[str, ...] = ("--version",)
    # What the program may be called on PATH, when not just `name`.
    also: tuple[str, ...] = ()

    @property
    def variable(self) -> str:
        return f"FAULTFLOW_{self.name.upper()}"


_IVERILOG = "apt install iverilog, or your system's Icarus Verilog package"
TOOLS: dict[str, Tool] = {
    tool.name: tool
    for tool in (
        Tool(
            "yosys",
            "Yosys",
            "synthesis, scan techmap, writing Verilog",
            "0.61 or later, e.g. from the OSS CAD Suite",
            ("-V",),
        ),
        Tool("iverilog", "Icarus Verilog", "verification", _IVERILOG, ("-V",)),
        Tool("vvp", "Icarus Verilog's vvp", "verification", _IVERILOG, ("-V",)),
        Tool(
            "opentest",
            "OpenTestability",
            "test points, ATPG preflight",
            "pip install it from github.com/ranaumarnadeem/OpenTestability",
            also=("opentest-cli",),
        ),
        Tool("autombist", "autoMBIST", "memory BIST", "pip install autombist"),
        Tool("nl2bench", "nl2bench", "BENCH files", "pip install nl2bench"),
        Tool("quaigh", "Quaigh", "comparison ATPG", "cargo install quaigh"),
        Tool(
            "ngspice",
            "ngspice",
            "building defect tables",
            "apt install ngspice, or your system's ngspice package",
        ),
        Tool(
            "xyce",
            "Xyce",
            "checking defect tables",
            "nix profile install nixpkgs#xyce, or xyce.sandia.gov",
            ("-v",),
            also=("Xyce",),
        ),
        Tool(
            "openvaf",
            "OpenVAF",
            "defect tables of IHP's cells",
            "OpenVAF-Reloaded's release, github.com/arpadbuermen/OpenVAF",
        ),
    )
}

# What the config or the Tcl session names, for this process.
_named: dict[str, str] = {}


def set_tool_paths(paths: Mapping[str, str]) -> None:
    """Use these programs, by tool name, in place of all that were named before."""
    _named.clear()
    _named.update({name: path for name, path in paths.items() if path})


def configured(cfg: Any) -> dict[str, str]:
    """The programs a config names: its [tools], and [testpoint] opentest."""
    named = {f.name: str(getattr(cfg.tools, f.name)) for f in fields(cfg.tools)}
    named["opentest"] = named["opentest"] or str(cfg.testpoint.opentest)
    if named["opentest"] == "opentest":
        named["opentest"] = ""
    return {name: path for name, path in named.items() if path}


def locate(name: str) -> tuple[str | None, str]:
    """Where a tool is (None: not on PATH) and what says so. ToolMissing if a setting
    names one that isn't there."""
    tool = TOOLS[name]
    variable = os.environ.get(tool.variable, "").strip()
    given = variable or _named.get(name, "")
    if given:
        source = tool.variable if variable else f"tools.{name}"
        found = shutil.which(os.path.expanduser(given))
        if found is None:
            raise ToolMissing(name, f"{source} is {given}: no such program")
        return found, source
    for program in (name, *tool.also):
        found = shutil.which(program)
        if found is not None:
            return found, "PATH"
    return None, "PATH"


def find_tool(name: str) -> str | None:
    return locate(name)[0]


def need_tool(name: str, what: str = "") -> str:
    """The tool's path; ToolMissing, with how to get it, if there is none."""
    found = find_tool(name)
    if found is not None:
        return found
    tool = TOOLS[name]
    missing = f"{what} requires {name} on PATH" if what else f"{name} not found on PATH"
    raise ToolMissing(
        name,
        f"{missing}. Install {tool.title} ({tool.install}), or say where it is: "
        f"set_option tools.{name} <path> in the shell, [tools] {name} in the config, "
        f"or {tool.variable}",
    )


def check_tools() -> tuple[str, bool]:
    """Each tool, where it is and its version; whether every named one is there."""
    lines, good = [], True
    for name, tool in TOOLS.items():
        try:
            path, source = locate(name)
        except ToolMissing as exc:
            lines.append(f"  {name:<10} WRONG    {exc} ({tool.used_for})")
            good = False
            continue
        if path is None:
            lines.append(f"  {name:<10} missing  needed for: {tool.used_for}")
            lines.append(f"  {'':<10}          install: {tool.install}")
            continue
        how = source if source == "PATH" or source == tool.variable else _setting(name)
        lines.append(
            f"  {name:<10} found    {path} ({how}): {tool_version(tool, path)}"
        )
    return "\n".join(["Tools", *lines]), good


def _setting(name: str) -> str:
    return f"[tools] {name}"


def tool_version(tool: Tool, path: str) -> str:
    try:
        said = subprocess.run(
            [path, *tool.version],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "didn't give its version"
    lines = (said.stdout + "\n" + said.stderr).splitlines()
    text = [line.strip(" *") for line in lines if line.strip(" *")]
    return text[0][:100] if text else "didn't give its version"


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
    seconds: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ``argv`` and return it completed, whatever its exit code; ``merge_stderr``
    puts its errors in ``stdout`` too; ``seconds`` is a shorter time limit of its own.
    ToolError if it isn't there or takes too long."""
    limit = tool_timeout() if seconds is None else seconds
    if argv[0] in TOOLS:
        argv = [need_tool(argv[0]), *argv[1:]]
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
