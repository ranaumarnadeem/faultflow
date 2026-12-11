"""`section.key` options: one run's (--set), the file's (set-option), the shell's."""

from __future__ import annotations

from configparser import ConfigParser
from pathlib import Path
from typing import Any

import pytest

from faultflow import config as config_module
from faultflow.cli import main
from faultflow.config import (
    CONFIG_KEYS,
    ConfigError,
    load_config,
    set_config_options,
    with_options,
)

TEXT = """\
# by hand
[design]
netlist = missing.json

[compression]
# eight pins
channels = 8

[scan]
chains = 2
"""


@pytest.fixture
def ofs(tmp_path: Path) -> Path:
    path = tmp_path / "config.ofs"
    path.write_text(TEXT, encoding="utf-8")
    return path


def test_every_key_the_loader_reads_is_known(
    ofs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read: set[tuple[str, str]] = set()

    class Recording(ConfigParser):
        def get(self, section: str, option: str, **kwargs: Any) -> Any:  # type: ignore
            read.add((section, option))
            return super().get(section, option, **kwargs)

        def has_option(self, section: str, option: str) -> bool:
            read.add((section, option))
            return super().has_option(section, option)

    monkeypatch.setattr(config_module, "ConfigParser", Recording)
    ofs.write_text(
        TEXT + "[jtag]\n[wsp]\n[clocks]\nports = c\n[blackbox]\n", encoding="utf-8"
    )
    load_config(ofs, "t")
    retired = {("wrap", "wbr_model"), ("wsp", "builder")}
    # Read only for a PDK's library, or (the top) by the shell and the oracle.
    known = {(s, k) for s, keys in CONFIG_KEYS.items() for k in keys}
    assert read - retired == known - {("design", "corner"), ("design", "top")}


def test_options_override_the_file_for_one_load(ofs: Path) -> None:
    cfg = load_config(
        ofs, "t", {"compression.enabled": "true", "compression.channels": "4"}
    )
    assert cfg.compression.enabled and cfg.compression.channels == 4
    assert cfg.scan.chains == 2
    assert ofs.read_text(encoding="utf-8") == TEXT


@pytest.mark.parametrize(
    "options, message",
    [
        ({"compression.channel": "4"}, "compression.channel"),
        ({"nosection.key": "4"}, "nosection.key"),
        ({"channels": "4"}, "section.key"),
        ({"scan.chains": "two"}, "chains must be an integer"),
        ({"compression.enabled": "true", "compression.channels": "65"}, "1 to 64"),
    ],
)
def test_a_bad_option_is_refused(
    ofs: Path, options: dict[str, str], message: str
) -> None:
    with pytest.raises(ConfigError, match=message):
        load_config(ofs, "t", options)


def test_the_file_keeps_everything_else(ofs: Path) -> None:
    set_config_options(
        ofs,
        {
            "compression.channels": "4",
            "compression.bypass": "true",
            "wrap.enabled": "true",
            "scan.chains": None,
        },
    )
    text = ofs.read_text(encoding="utf-8")
    cfg = load_config(ofs, "t")
    assert (cfg.compression.channels, cfg.compression.bypass) == (4, True)
    assert cfg.wrap.enabled and cfg.scan.chains == 1
    assert "# by hand" in text and "# eight pins" in text
    assert text.count("channels") == 1 and text.count("[compression]") == 1


def test_a_refused_value_leaves_the_file_alone(ofs: Path) -> None:
    with pytest.raises(ConfigError):
        set_config_options(
            ofs, {"compression.enabled": "true", "compression.channels": "0"}
        )
    assert ofs.read_text(encoding="utf-8") == TEXT


def test_set_and_unset_option_commands(
    ofs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["set-option", "scan.chains", "7", "-c", str(ofs)]) == 0
    assert load_config(ofs, "t").scan.chains == 7
    assert "[scan] chains = 7" in capsys.readouterr().out
    assert main(["unset-option", "scan.chains", "-c", str(ofs)]) == 0
    assert load_config(ofs, "t").scan.chains == 1
    with pytest.raises(SystemExit):
        main(["set-option", "scan.chain", "7", "-c", str(ofs)])
    assert "scan.chain" in capsys.readouterr().err


def test_an_option_on_a_config_changes_its_field_only(ofs: Path) -> None:
    from dataclasses import replace

    cfg = load_config(ofs, "t")
    session = replace(cfg, scan=replace(cfg.scan, run_techmap=False, chains=5))
    changed = with_options(session, {"scan.hold": "a:1", "jtag.idcode": "0x3"})
    assert changed.scan == replace(session.scan, hold=(("a", 1),))
    assert (changed.jtag.idcode, changed.jtag.idcode_given) == (3, True)
    # Set to the file's default, where the session has something else.
    assert with_options(session, {"scan.run_techmap": "true"}).scan.run_techmap
    with pytest.raises(ConfigError):
        with_options(cfg, {"compression.enabled": "true", "compression.channels": "99"})
