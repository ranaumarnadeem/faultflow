"""Print the README's large design and Random tables from the run logs:
python3 large_table.py ../logs/large.log    (or random.log)"""

import re
import sys

MODELS = {"stuck_at": "stuck-at", "transition": "transition"}
NAMES = ("test", "fault", "redundant", "vectors", "missed", "cpu")


def cell(run, name):
    if run is None:
        return "—"
    value = run[name]
    if value == "-":
        return "—"
    if name in ("test", "fault"):
        return f"{value}%"
    return f"{float(value):,.0f}"


def main():
    runs = {}
    with open(sys.argv[1], encoding="utf-8") as log:
        for line in log:
            design, model, side, rest = line.split(None, 3)
            runs[design, model, side] = dict(re.findall(r"(\w+)=(\S+)", rest))
    pairs = list(dict.fromkeys((design, model) for design, model, _ in runs))
    print("main, then dev, of each:", *NAMES)
    cpu = [0.0, 0.0]
    for design, model in pairs:
        both = [runs.get((design, model, side)) for side in ("main", "dev")]
        cells = [cell(run, name) for name in NAMES for run in both]
        print(f"| {design} | {MODELS[model]} |", " | ".join(cells), "|")
        if None not in both:
            cpu = [total + float(run["cpu"]) for total, run in zip(cpu, both)]
    print(f"CPU where both finished: {cpu[0]:,.0f} s against {cpu[1]:,.0f} s")


if __name__ == "__main__":
    main()
