"""tools/make_benchmarks.py makes the netlists the suites read, as the flow would."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools/make_benchmarks.py"


@pytest.mark.integration
def test_a_fresh_checkout_gets_every_netlist(tmp_path: Path) -> None:
    if shutil.which("yosys") is None:
        pytest.skip("needs Yosys")
    for source in ("iscas85/c17.v", "iscas85/c432.v", "iscas85/c499.v"):
        target = tmp_path / "tests/benchmarks" / source
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / "tests/benchmarks" / source, target)
    s1238 = tmp_path / "tests/benchmarks/iscas89/s1238.v"
    s1238.parent.mkdir()
    shutil.copy(ROOT / "tests/benchmarks/iscas89/s1238.v", s1238)

    command = [sys.executable, str(TOOL), "--root", str(tmp_path)]
    subprocess.run(command, check=True, cwd=tmp_path)
    made = sorted(tmp_path.glob("tests/benchmarks/*/synth*/*.json"))
    assert [p.relative_to(tmp_path / "tests/benchmarks").as_posix() for p in made] == [
        "iscas85/synth/c17.json",
        "iscas85/synth_sky130/c17.json",
        "iscas85/synth_sky130/c432.json",
        "iscas85/synth_sky130/c499.json",
        "iscas89/synth_sky130/s1238_bench.json",
    ]
    for path in made:
        module = json.loads(path.read_text())["modules"][path.stem]
        prefix = "sky130_fd_sc_hd__" if "sky130" in path.parent.name else ""
        assert module["cells"]
        assert all(c["type"].startswith(prefix) for c in module["cells"].values())
        assert path.with_name(f"{path.stem}_synth.v").exists()

    again = subprocess.run(command, check=True, capture_output=True, text=True)
    assert again.stdout.count("kept ") == len(made)


@pytest.mark.unit
def test_every_benchmark_netlist_the_suites_name_is_made() -> None:
    """A test reading a netlist nobody makes would skip on every fresh checkout."""
    made = set(
        re.findall(r'Benchmark\("(\w+)/\w+\.v", "(\w+)", "(\w+)"\)', TOOL.read_text())
    )
    folder = {"sky130": "synth_sky130", "osu035": "synth"}
    paths = {f"{suite}/{folder[lib]}/{top}.json" for suite, top, lib in made}
    named = set()
    for source in [
        *ROOT.glob("tests/cpp/**/*.cpp"),
        *ROOT.glob("tests/python/**/*.py"),
    ]:
        named |= set(
            re.findall(
                r"tests/benchmarks/(iscas\d+/synth(?:_sky130)?/\w+\.json)",
                source.read_text(encoding="utf-8"),
            )
        )
    assert named and named <= paths, sorted(named - paths)
