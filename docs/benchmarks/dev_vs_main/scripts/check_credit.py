"""check_credit.py <work dir> <top> <checkout> <checker checkout or "">: one run's
coverage report, pattern counts and times, and `missed`: the faults it credits that its
exported scan patterns don't show again, by the checker checkout's
tests/python/scan_credit.py and cell library."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

CHECK = """
import sys
from pathlib import Path
import scan_credit
from faultflow.config import load_config
work, top, loc = Path(sys.argv[1]), sys.argv[2], sys.argv[3] == "1"
cfg = load_config(work / "check.ofs", top)
left = scan_credit.credit_not_reproduced(cfg, work / "patterns.json", loc=loc)
print("missed", len(left))
"""


def missed(work, top, loc, tree, checker):
    config = (work / "run.ofs").read_text().replace(f"{tree}/", f"{checker}/")
    (work / "check.ofs").write_text(config)
    env = {**os.environ, "PYTHONPATH": f"{checker}:{checker}/tests/python"}
    done = subprocess.run(
        [sys.executable, "-c", CHECK, str(work), top, str(int(loc))],
        env=env,
        cwd=work,
        capture_output=True,
        text=True,
    )
    found = re.search(r"^missed (\d+)$", done.stdout, re.MULTILINE)
    if not found:
        raise SystemExit(f"{checker}: {done.stderr.strip()[-250:]}")
    return int(found[1])


def main():
    work = Path(sys.argv[1])
    top, tree, checker = sys.argv[2:5]
    report = (work / "output" / top / "coverage.rpt").read_text()
    out = {}
    for name in ("denominator", "detected", "redundant", "protocol_unresolved"):
        found = re.search(rf"^{name}: +(\d+)", report, re.MULTILINE)
        out[name] = found[1] if found else "0"
    for name in ("test", "fault"):
        out[name] = re.search(rf"{name}_coverage_%: +([\d.]+)", report)[1]
    # What the run reports, and what it exports: main exports them uncompacted.
    log = (work / "run.log").read_text()
    out["vectors"] = re.findall(r"sim complete .* vectors=(\d+)", log)[-1]
    patterns = work / "patterns.json"
    if patterns.exists():
        out["exported"] = len(json.loads(patterns.read_text()))
        loc = "model = transition" in (work / "run.ofs").read_text()
        out["missed"] = missed(work, top, loc, tree, checker) if checker else "-"
    else:
        out["exported"] = out["missed"] = "-"
    wall, user, system = (work / "time.txt").read_text().split()[-3:]
    out["wall"], out["cpu"] = wall, f"{float(user) + float(system):.2f}"
    print(" ".join(f"{k}={v}" for k, v in out.items()))


if __name__ == "__main__":
    main()
