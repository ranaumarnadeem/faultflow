"""reset_check.py <random runs folder> <ISCAS design>: does holding the reset off
explain what dev's and main's random patterns detect differently? Replays main's
patterns, its reset input held inactive as dev holds it, against the faults each version
credits. PYTHONPATH: dev's checkout and its tests/python."""

import json
import os
import sys
import tempfile
from pathlib import Path

import scan_credit

from faultflow.config import load_config

RESET = "blif_reset_net"


def replay(work, top, patterns):
    """The faults the run credits, and those of them `patterns` don't detect."""
    os.chdir(work)
    config = load_config(work / "check.ofs", top)
    grader = scan_credit._grader(config, patterns, loc=False, preamble=None)
    left = set(range(len(grader.credited)))
    for number in range(len(grader.patterns)):
        if left:
            left -= grader.detect(number, {}, only=left)
    return set(grader.credited), {grader.credited[i] for i in left}


def main():
    runs = Path(sys.argv[1]).resolve() / sys.argv[2] / "stuck_at"
    patterns = json.loads((runs / "main" / "patterns.json").read_text())
    active = sum(bool(p["capture_pi_values"][RESET]) for p in patterns)
    for pattern in patterns:
        pattern["capture_pi_values"][RESET] = False
    with tempfile.TemporaryDirectory() as folder:
        held = Path(folder) / "held.json"
        held.write_text(json.dumps(patterns))
        top = f"{sys.argv[2]}_bench"
        dev, dev_left = replay(runs / "dev", top, held)
        ours, main_left = replay(runs / "main", top, held)
    print(
        f"{sys.argv[2]} patterns={len(patterns)} reset_active={active}",
        f"only_dev={len(dev - ours)} only_main={len(ours - dev)}",
        f"dev_left={len(dev_left)} main_left={len(main_left)}",
        f"main_left_is_only_main={main_left == ours - dev}",
    )


if __name__ == "__main__":
    main()
