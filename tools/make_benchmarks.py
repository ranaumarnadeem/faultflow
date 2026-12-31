#!/usr/bin/env python3
"""Synthesize the ISCAS netlists the test suites read, with FaultFlow's own Yosys flow.

The Verilog under tests/benchmarks/ is tracked; the netlists made from it are not. Run
once after cloning, before ctest or pytest (needs Yosys, not the C++ core)::

    python3 tools/make_benchmarks.py

Each netlist goes to tests/benchmarks/<suite>/<synth_sky130 or synth>/<top>.json, with
its Verilog beside it as <top>_synth.v. One already there is kept; --force makes it
again. ``--root`` reads and writes another checkout's tests/benchmarks.
"""

from __future__ import annotations

import argparse
import logging
import shutil
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from faultflow.config import load_config  # noqa: E402
from faultflow.runner.runner import Runner, RunnerError  # noqa: E402


class Benchmark(NamedTuple):
    source: str  # under tests/benchmarks
    top: str
    library: str


BENCHMARKS = (
    Benchmark("iscas85/c17.v", "c17", "sky130"),
    Benchmark("iscas85/c432.v", "c432", "sky130"),
    Benchmark("iscas85/c499.v", "c499", "sky130"),
    Benchmark("iscas89/s1238.v", "s1238_bench", "sky130"),
    Benchmark("iscas85/c17.v", "c17", "osu035"),
)
# Library: (output folder, cell map, Liberty).
LIBRARIES = {
    "sky130": (
        "synth_sky130",
        "cells/sky130/sky130_fd_sc_hd.json",
        "cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib",
    ),
    "osu035": ("synth", "cells/osu/osu035.json", "cells/osu/osu035_stdcells.lib"),
}


def netlist_path(root: Path, bench: Benchmark) -> Path:
    folder = (root / "tests/benchmarks" / bench.source).parent
    return folder / LIBRARIES[bench.library][0] / f"{bench.top}.json"


def make(root: Path, bench: Benchmark) -> Path:
    """Synthesize ``bench`` as ``ff.py init`` would; the netlist's path."""
    _, cell_map, liberty = LIBRARIES[bench.library]
    target = netlist_path(root, bench)
    with tempfile.TemporaryDirectory() as work:
        config = Path(work) / "config.ofs"
        config.write_text(
            f"[design]\nnetlist = {root / 'tests/benchmarks' / bench.source}\n"
            f"top = {bench.top}\ncell_lib = {ROOT / cell_map}\n"
            f"liberty = {ROOT / liberty}\noutput_root = {work}/output\n",
            encoding="utf-8",
        )
        runner = Runner(load_config(config, bench.top))
        made = runner.synth()
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(
            made.with_name(f"{bench.top}_gate.v"),
            target.with_name(f"{bench.top}_synth.v"),
        )
        shutil.copyfile(made, target)
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--force", action="store_true", help="make existing ones again")
    parser.add_argument("--root", type=Path, default=ROOT, help="another checkout")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    root = args.root.resolve()
    for bench in BENCHMARKS:
        path = netlist_path(root, bench)
        if path.exists() and not args.force:
            print(f"kept {path}")
            continue
        try:
            print(f"made {make(root, bench)}")
        except (OSError, RunnerError) as exc:
            print(f"{bench.top} ({bench.library}): {exc}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
