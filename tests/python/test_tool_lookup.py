"""Where FaultFlow finds the programs it runs, and what it says without one."""

from __future__ import annotations

from pathlib import Path
from typing import Iterator

import pytest

from faultflow import external_tools as tools
from faultflow.cli import main
from faultflow.config import ConfigError, load_config
from faultflow.external_tools import TOOLS, ToolMissing
from faultflow.shell.help_text import COMMAND_HELP
from faultflow.shell.session import ProjectSession
from faultflow.shell.tcl_bridge import TclBridge

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def nothing_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """An empty PATH and no settings, whatever the machine has."""
    (tmp_path / "path").mkdir()
    monkeypatch.setenv("PATH", str(tmp_path / "path"))
    for tool in TOOLS.values():
        monkeypatch.delenv(tool.variable, raising=False)
    tools.set_tool_paths({})
    yield
    tools.set_tool_paths({})


def program(path: Path, says: str = "1.2") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\necho '{says}'\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def ofs(tmp_path: Path, text: str = "") -> Path:
    path = tmp_path / "config.ofs"
    path.write_text(f"[design]\nnetlist = d.json\n{text}", encoding="utf-8")
    return path


def bridge(tmp_path: Path) -> TclBridge:
    return TclBridge(ProjectSession(output_root=tmp_path / "output"))


def test_variable_then_setting_then_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_path = program(tmp_path / "path/yosys")
    assert tools.find_tool("yosys") == str(on_path)
    named = program(tmp_path / "a/yosys")
    tools.set_tool_paths({"yosys": str(named)})
    assert tools.find_tool("yosys") == str(named)
    variable = program(tmp_path / "b/yosys")
    monkeypatch.setenv("FAULTFLOW_YOSYS", str(variable))
    assert tools.find_tool("yosys") == str(variable)


@pytest.mark.parametrize("by", ["variable", "setting"])
def test_a_wrong_path_is_an_error_not_a_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, by: str
) -> None:
    program(tmp_path / "path/yosys")
    if by == "variable":
        monkeypatch.setenv("FAULTFLOW_YOSYS", "/no/such/yosys")
    else:
        tools.set_tool_paths({"yosys": "/no/such/yosys"})
    with pytest.raises(ToolMissing, match="/no/such/yosys") as error:
        tools.find_tool("yosys")
    named = "FAULTFLOW_YOSYS" if by == "variable" else "tools.yosys"
    assert named in str(error.value)


def test_the_error_says_what_to_do() -> None:
    assert tools.find_tool("ngspice") is None
    with pytest.raises(ToolMissing) as error:
        tools.need_tool("ngspice", "building defect tables")
    text = str(error.value)
    assert error.value.tool == "ngspice"
    for part in (
        "building defect tables requires ngspice",
        TOOLS["ngspice"].install,
        "set_option tools.ngspice",
        "[tools] ngspice",
        "FAULTFLOW_NGSPICE",
    ):
        assert part in text


def test_run_tool_starts_the_named_program(tmp_path: Path) -> None:
    named = program(tmp_path / "a/my-quaigh", "mine")
    tools.set_tool_paths({"quaigh": str(named)})
    assert tools.run_tool(["quaigh", "atpg"]).stdout == "mine\n"


def test_a_named_yosys_is_first_on_the_path_of_what_runs_it(tmp_path: Path) -> None:
    from faultflow.yosys import yosys_env

    before = yosys_env()["PATH"]
    tools.set_tool_paths({"yosys": str(program(tmp_path / "a/yosys"))})
    assert yosys_env()["PATH"] == f"{tmp_path / 'a'}:{before}"


def test_the_config_names_tools(tmp_path: Path) -> None:
    cfg = load_config(ofs(tmp_path, "[tools]\nyosys = /opt/yosys\n"), "t")
    assert tools.configured(cfg) == {"yosys": "/opt/yosys"}
    old = load_config(ofs(tmp_path, "[testpoint]\nopentest = /opt/ot\n"), "t")
    assert tools.configured(old) == {"opentest": "/opt/ot"}
    with pytest.raises(ConfigError, match="tools.yosis"):
        load_config(ofs(tmp_path), "t", {"tools.yosis": "/opt/yosys"})


def test_missing_tool_on_the_command_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "d.v").write_text("module t; endmodule\n", encoding="utf-8")
    config = tmp_path / "config.ofs"
    config.write_text(
        f"[design]\nnetlist = d.v\ncell_lib = {ROOT}/cells/sky130/"
        "sky130_fd_sc_hd.json\n",
        encoding="utf-8",
    )
    for command, tool in (("synth", "yosys"), ("sim", "yosys")):
        with pytest.raises(SystemExit) as stop:
            main([command, "--top", "t", "-c", str(config)])
        error = capsys.readouterr().err
        assert stop.value.code == 2
        assert f"requires {tool}" in error and "Traceback" not in error
    # Refused before any work: no campaign was started.
    assert not (tmp_path / "output").exists()


def test_add_tp_asks_for_opentest_before_it_synthesizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    config = ofs(tmp_path)
    database = load_config(config, "t").db_path
    database.parent.mkdir(parents=True)
    database.touch()
    with pytest.raises(SystemExit) as stop:
        main(["add-tp", "--top", "t", "-c", str(config)])
    error = capsys.readouterr().err
    assert stop.value.code == 2 and "add-tp requires opentest" in error


def test_missing_tool_in_the_shell(tmp_path: Path) -> None:
    shell = bridge(tmp_path)
    source = tmp_path / "d.v"
    source.write_text("module t; endmodule\n", encoding="utf-8")
    script = f"""
        read_netlist {source} -top t
        use_lib_cells sky130
        list [catch {{synth}} message] $message $errorCode
    """
    caught, message, code = shell.interp.splitlist(shell.interp.eval(script))
    assert int(caught) == 1 and "set_option tools.yosys" in message
    assert shell.interp.splitlist(code) == ("FAULTFLOW", "TOOL", "MISSING", "yosys")
    assert shell.session.top == "t"


def test_the_shell_sets_and_unsets_a_path(tmp_path: Path) -> None:
    named = program(tmp_path / "a/ngspice")
    shell = bridge(tmp_path)
    shell.interp.eval(f"set_option tools.ngspice {named}")
    assert tools.find_tool("ngspice") == str(named)
    shell.interp.eval("unset_option tools.ngspice")
    assert tools.find_tool("ngspice") is None
    shell.interp.eval(f"set_option tools.ngspice {named}")
    shell.interp.eval("reset")
    assert tools.find_tool("ngspice") is None


def test_check_tools_on_both(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    named = program(tmp_path / "a/yosys", "Yosys 0.61")
    config = ofs(tmp_path, f"[tools]\nyosys = {named}\n")
    assert main(["check-tools", "-c", str(config)]) == 0
    text = capsys.readouterr().out
    assert str(named) in text and "Yosys 0.61" in text and "[tools] yosys" in text
    assert all(name in text for name in TOOLS)

    shell = bridge(tmp_path)
    shell.interp.eval(f"set_option tools.yosys {named}")
    assert str(named) in str(shell.call("check_tools").message)

    config.write_text("[tools]\nyosys = /no/such/yosys\n", encoding="utf-8")
    assert main(["check-tools", "-c", str(config)]) == 1
    assert "/no/such/yosys" in capsys.readouterr().out


def test_help_names_the_tools(tmp_path: Path) -> None:
    listed = COMMAND_HELP["set_option"].details
    assert all(f"tools.{name}" in listed for name in TOOLS)
    assert "Yosys" in COMMAND_HELP["synth"].requires
    assert "OpenTestability" in COMMAND_HELP["add_tp"].requires
    assert "check_tools" in str(bridge(tmp_path).call("help"))
