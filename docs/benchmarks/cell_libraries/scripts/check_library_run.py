"""check_library_run.py <work dir> <top> <model>: one run's netlist size, coverage and
pattern counts, and two checks of its exported patterns: `missed`, the faults it credits
that no pattern detects when simulated again on the scanned netlist through the full
scan protocol, and `mismatches`, the output values that differ when Icarus Verilog
replays the patterns on the library's own cell models."""

import json
import re
import shutil
import sys
from pathlib import Path

from faultflow.cell_map import load_cell_map, lookup_cell
from faultflow.config import load_config
from scan_credit import credit_not_reproduced
from scan_replay import replay_on_cells

INSTANCE = re.compile(r"^\s+([A-Za-z_]\w*)\s+(?:\\\S+|\w+)\s*\(", re.MULTILINE)


def main():
    work, top, model = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
    cfg = load_config(work / "run.ofs", top)
    cells = INSTANCE.findall((cfg.output_dir / f"{top}_scan.v").read_text())
    cells = [c for c in cells if c != "module"]
    entries = load_cell_map(cfg.cell_lib)
    kinds = {c: lookup_cell(c, entries)["node_type"] for c in set(cells)}
    out = {
        "cells": len(cells),
        "types": len(kinds),
        "flops": sum(kinds[c] == "FF" for c in cells),
    }
    report = (work / "ff" / top / "coverage.rpt").read_text()
    for name in ("denominator", "detected", "redundant", "protocol_unresolved"):
        out[name] = re.search(rf"^{name}: +(\d+)", report, re.MULTILINE)[1]
    for name in ("test", "fault"):
        out[name] = re.search(rf"{name}_coverage_%: +([\d.]+)", report)[1]
    log = (work / "sim.log").read_text()
    out["atpg"] = re.search(r" raw_vectors=(\d+)", log)[1]
    patterns = work / "patterns.json"
    out["patterns"] = len(json.loads(patterns.read_text()))
    loc = {"loc": True} if model == "transition" else {}
    out["missed"] = len(credit_not_reproduced(cfg, patterns, **loc))
    problems = replay_on_cells(cfg, patterns, work / "replay")
    (work / "replay.log").write_text("\n".join(problems))
    shutil.rmtree(work / "replay")  # testbenches and STIL, large
    out["mismatches"] = len(problems)
    print(" ".join(f"{k}={v}" for k, v in out.items()))


if __name__ == "__main__":
    main()
