"""Every feature has a command on both surfaces, or a stated reason not to."""

from __future__ import annotations

import argparse
from pathlib import Path

from faultflow.cli import _parser
from faultflow.shell.session import ProjectSession
from faultflow.shell.tcl_bridge import TclBridge

# CLI command -> the Tcl commands that do it, where the name isn't the CLI's with
# underscores.
OTHER_NAMES = {
    "sim": {"run_atpg"},
    "intest": {"set_testmode", "run_atpg"},
    "extest": {"set_testmode", "run_atpg"},
    "scan": {"add_scan"},
    "scan-check": {"check_scan"},
    "scan-status": {"status"},
    "scan-techmap": {"write_netlist"},
    "jtag": {"run_jtag"},
    "wsp": {"run_wsp"},
    "list-cell-defects": {"report_cell_defects"},
}
CLI_ONLY = {
    "shell": "starts the shell",
    "init": "the shell makes the campaign's directory when it needs one",
    "run": "OpenTestability calls it: a config in, a response file out",
}
TCL_ONLY = {
    "read_netlist": "[design] netlist",
    "load_json": "[design] netlist",
    "use_lib_cells": "[design] cell_lib, liberty or pdk",
    "report_clocks": "the file shows them",
    "report_blackbox": "the file shows them",
    "show_config": "the file shows it",
    "set_testmode": "intest, extest",
    "report_testmode": "the command run says it",
    "WORKERS": "--set atpg.workers=N",
    "clean": "sim --clean",
    "save_session": "a session is the shell's",
    "load_session": "a session is the shell's",
    "resume": "a session is the shell's",
    "reset": "a session is the shell's",
    "help": "--help",
    "quit": "leaves the shell",
    "exit": "leaves the shell",
}


def cli_commands() -> set[str]:
    actions = _parser()._subparsers._group_actions  # type: ignore[union-attr]
    (sub,) = [a for a in actions if isinstance(a, argparse._SubParsersAction)]
    return set(sub.choices)


def test_every_command_has_its_counterpart(tmp_path: Path) -> None:
    cli = cli_commands()
    tcl = set(TclBridge(ProjectSession(output_root=tmp_path)).command_names)
    counterpart = {
        name: OTHER_NAMES.get(name, {name.replace("-", "_")})
        for name in cli - set(CLI_ONLY)
    }
    assert {n: t - tcl for n, t in counterpart.items() if t - tcl} == {}
    assert tcl - set().union(*counterpart.values()) - set(TCL_ONLY) == set()
    assert set(CLI_ONLY) <= cli and set(TCL_ONLY) <= tcl


def test_the_docs_map_every_command() -> None:
    page = Path(__file__).parents[3] / "docs/user_guide/running_without_shell.md"
    table = page.read_text(encoding="utf-8").split("## Shell ↔ CLI mapping")[1]
    missing = [name for name in cli_commands() - {"shell"} if f"`{name}" not in table]
    assert sorted(missing) == []
