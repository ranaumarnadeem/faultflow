"""write-vcd --new (faultflow.wave.fresh): a pattern made for one fault.

- For every kind of fault the campaign detects, the new pattern is one the fault grader
  detects it with, and what it compares is what the sky130 cells give.
- The campaign's database and patterns aren't touched, and a fault it proved untestable,
  or leaves out, is refused with the reason."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from faultflow.cli import main
from faultflow.config import load_config
from faultflow.runner.runner import Runner, _load_core
from faultflow.wave.command import ScanBench
from faultflow.wave.trace import Fault
from scan_replay import replay_on_cells
from wave_design import campaign_of

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("yosys") is None, reason="needs Yosys on PATH"),
]


@pytest.fixture(scope="module", params=["stuck_at", "transition"])
def campaign(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> tuple[str, Path, list[str]]:
    if _load_core() is None:
        pytest.skip("needs the C++ core")
    work = tmp_path_factory.mktemp(request.param)
    ofs, where = campaign_of(work, request.param)
    return request.param, ofs, where


def _faults(where: list[str], capsys: Any, *more: str) -> list[dict[str, Any]]:
    capsys.readouterr()
    assert main(["list-faults", "--limit", "9999", "--json", *more, *where]) == 0
    return list(json.loads(capsys.readouterr().out)["faults"])


def _digest(*paths: Path) -> list[str]:
    return [hashlib.sha256(path.read_bytes()).hexdigest() for path in paths]


def test_a_new_pattern_shows_its_fault(
    campaign: tuple[str, Path, list[str]],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    model, ofs, where = campaign
    cfg = load_config(ofs, "acc")
    exported = ofs.parent / "p.json"
    made = []
    # Listing them stores the cells' names, a table of its own.
    faults = _faults(where, capsys, "--status", "detected")[::6]
    before = _digest(cfg.db_path, exported)
    assert len(faults) > 10
    for fault in faults:
        out = tmp_path / f"{fault['id']}.vcd"
        command = ["write-vcd", "--fault", str(fault["id"]), "--new", "-o", str(out)]
        assert main([*command, *where]) == 0
        said = capsys.readouterr().out
        assert "a new pattern, made for it" in said and "first seen in the" in said
        (pattern,) = json.loads(out.with_suffix(".json").read_text(encoding="utf-8"))
        assert (pattern.get("launch") == "loc") == (model == "transition")
        made.append(pattern)
    assert _digest(cfg.db_path, exported) == before

    # As a file of their own they are an export like any other.
    new = tmp_path / "new.json"
    new.write_text(json.dumps(made), encoding="utf-8")
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    graph = Runner(cfg).netlist_graph()
    bench = ScanBench(cfg, _load_core(), graph, manifest, new)
    for number, fault in enumerate(faults):
        capsys.readouterr()
        assert main(["show-fault", str(fault["id"]), "--json", *where]) == 0
        key = json.loads(capsys.readouterr().out)["site_key"]
        reader = key.split(":", 2)[2].removeprefix("branch:").rpartition(":")[0]
        shown = Fault(bench.sites[key], fault["type"], reader in bench.flops)
        assert bench.play([number], (), shown)[4], fault
    if shutil.which("iverilog"):
        assert replay_on_cells(cfg, new, tmp_path / "cells") == []


def test_by_node_and_what_is_refused(
    campaign: tuple[str, Path, list[str]],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    model, _, where = campaign
    out = ["-o", str(tmp_path / "w.vcd")]
    own, other = ("--str", "--sa0") if model == "transition" else ("--sa0", "--str")

    def refused(*command: str) -> str:
        capsys.readouterr()
        with pytest.raises(SystemExit):
            main(["write-vcd", "--new", *command, *out, *where])
        return capsys.readouterr().err

    assert main(["write-vcd", "--new", "--node", "FF2/D", own, *out, *where]) == 0
    assert "made for it" in capsys.readouterr().out
    assert "run one first" in refused("--node", "FF2/D", other)
    assert "name one" in refused()
    assert "leave out -pattern" in refused("--node", "FF2/D", own, "--pattern", "0")
    for fault in _faults(where, capsys, "--status", "redundant")[:3]:
        assert "as the campaign proved" in refused("--fault", str(fault["id"]))
    left = _faults(where, capsys, "--status", "excluded")
    assert left
    assert "leaves this fault out" in refused("--fault", str(left[0]["id"]))


def test_a_new_pattern_keeps_the_reset_off(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Without the reset's faults, the default, nothing else holds it while the chains
    # shift: a pattern that captures with it on would wipe its own load.
    if _load_core() is None:
        pytest.skip("needs the C++ core")
    ofs, where = campaign_of(tmp_path, "stuck_at", resets=False)
    made = []
    for fault in _faults(where, capsys, "--status", "detected")[::3]:
        out = tmp_path / "new.vcd"
        command = ["write-vcd", "--fault", str(fault["id"]), "--new", "-o", str(out)]
        assert main([*command, *where]) == 0
        made += json.loads(out.with_suffix(".json").read_text(encoding="utf-8"))
    assert len(made) > 10
    assert all(pattern["capture_pi_values"]["rst_n"] for pattern in made)
    new = tmp_path / "all.json"
    new.write_text(json.dumps(made), encoding="utf-8")
    if shutil.which("iverilog"):
        cfg = load_config(ofs, "acc")
        assert replay_on_cells(cfg, new, tmp_path / "cells") == []

    # It is written beside the waveform: never over the campaign's own patterns.
    export = tmp_path / "p.json"
    before = export.read_bytes()
    capsys.readouterr()
    beside = ["--new", "-o", str(tmp_path / "p.vcd")]
    with pytest.raises(SystemExit):
        main(["write-vcd", "--fault", str(fault["id"]), *beside, *where])
    assert "choose another -o" in capsys.readouterr().err
    assert export.read_bytes() == before

    made[0]["capture_pi_values"]["rst_n"] = False
    new.write_text(json.dumps(made[:1]), encoding="utf-8")
    capsys.readouterr()
    with pytest.raises(SystemExit):
        main(["new-pattern", "--patterns", str(new), *where])
    said = capsys.readouterr().err
    assert "keeps rst_n at 0 while the chains shift" in said
