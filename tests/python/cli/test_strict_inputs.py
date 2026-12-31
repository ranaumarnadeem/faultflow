"""Mistakes in a config or an install are named in one line, never passed over."""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import faultflow.config as config_mod
import faultflow.runner.runner as runner_mod
from faultflow.cli import main
from faultflow.config import CONFIG_KEYS, load_config

ROOT = Path(__file__).resolve().parents[3]
C17 = ROOT / "tests/benchmarks/iscas85/c17.v"
CELLS = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
LIBERTY = ROOT / "cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib"


def _config(folder: Path, text: str, netlist: Path = C17) -> Path:
    path = folder / "config.ofs"
    path.write_text(
        f"[design]\nnetlist = {netlist}\ncell_lib = {CELLS}\nliberty = {LIBERTY}\n"
        f"output_root = {folder / 'output'}\n{text}",
        encoding="utf-8",
    )
    return path


@pytest.mark.unit
def test_a_misspelt_key_or_section_warns_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = _config(tmp_path, "[fault_model]\ncolapsing = false\n[atgp]\nworkers = 2\n")
    with caplog.at_level(logging.WARNING):
        cfg = load_config(path, "c17")
        load_config(path, "c17")
    assert cfg.fault_model.collapsing is True
    assert [r.getMessage() for r in caplog.records] == [
        f"{path}: fault_model.colapsing is no option, ignored; "
        "did you mean fault_model.collapsing?",
        f"{path}: [atgp] is no option, ignored; did you mean [atpg]?",
    ]


@pytest.mark.unit
def test_the_shipped_example_and_every_known_key_pass_silently(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from configparser import ConfigParser

    everything = ConfigParser()
    everything.read_dict({s: {k: "1" for k in keys} for s, keys in CONFIG_KEYS.items()})
    with caplog.at_level(logging.WARNING):
        load_config(ROOT / "config.ofs.example", "c17")
        config_mod._warn_unknown_options(everything, tmp_path / "all.ofs")
    assert not caplog.records


@pytest.mark.unit
@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("[scan]\nscan_in = 50%\n", r"\[scan\] scan_in: write a % as %%"),
        ("[atpg]\nworkers = two\n", "'two'"),
        ("[atpg]\nworkers = 1\nworkers = 2\n", "workers.*already exists"),
        ("no section or value\n", "config.ofs"),
    ],
)
def test_a_broken_config_is_one_line_not_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str, said: str
) -> None:
    path = _config(tmp_path, text)
    with pytest.raises(SystemExit) as stopped:
        main(["status", "--top", "c17", "-c", str(path)])
    assert stopped.value.code == 2
    error = capsys.readouterr().err.strip()
    assert error.startswith("error: ") and error.count("\n") == 0
    import re

    assert re.search(said, error), error


@pytest.mark.unit
def test_a_missing_netlist_is_an_error_not_another_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A same-named benchmark and an earlier synthesis were both read in its place.
    monkeypatch.chdir(tmp_path)
    bench = tmp_path / "tests/benchmarks/iscas85"
    bench.mkdir(parents=True)
    shutil.copy(C17, bench)
    old = tmp_path / "output/c17/.faultflow/intermediate/c17.json"
    old.parent.mkdir(parents=True)
    old.write_text(json.dumps({"modules": {}}))
    for name in ("c71.v", "c71.json"):
        path = _config(tmp_path, "", netlist=tmp_path / name)
        for command in ("init", "sim"):
            with pytest.raises(SystemExit) as stopped:
                main([command, "--top", "c17", "-c", str(path)])
            assert stopped.value.code == 2
            assert f"netlist not found: {tmp_path / name}" in capsys.readouterr().err


@pytest.mark.integration
def test_a_design_in_a_folder_with_a_space_synthesizes(tmp_path: Path) -> None:
    if shutil.which("yosys") is None:
        pytest.skip("needs Yosys")
    folder = tmp_path / "my designs"
    folder.mkdir()
    netlist = folder / "c 17.v"
    shutil.copy(C17, netlist)
    runner = runner_mod.Runner(load_config(_config(folder, "", netlist), "c17"))
    made = runner.synth()
    assert json.loads(made.read_text())["modules"]["c17"]["cells"]
    assert "cells" in runner._yosys_stat(made)
    assert "unavailable" not in runner._yosys_stat(made)


@pytest.mark.unit
def test_commands_other_than_the_shell_need_no_tk() -> None:
    code = (
        "import sys; sys.modules['tkinter'] = None; import faultflow.cli; "
        "faultflow.cli._parser()"
    )
    subprocess.run([sys.executable, "-c", code], cwd=ROOT, check=True)


@pytest.mark.unit
def test_a_built_core_that_does_not_load_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    broken = tmp_path / "_faultflow_core.so"
    broken.write_bytes(b"not a library")
    monkeypatch.setattr(runner_mod, "_unloadable_core_reported", False)
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            runner_mod._report_unloadable_core([tmp_path], ImportError("wrong ABI"))
    assert len(caplog.records) == 1
    assert "wrong ABI" in caplog.text and str(broken) in caplog.text
    caplog.clear()
    monkeypatch.setattr(runner_mod, "_unloadable_core_reported", False)
    runner_mod._report_unloadable_core([tmp_path / "none"], ImportError("absent"))
    assert not caplog.records
