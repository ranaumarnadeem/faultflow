"""Print the README tables: python3 dev_vs_main_table.py ../logs/results.log"""

import re
import sys

MODELS = {"stuck_at": "Stuck-at", "transition": "Transition"}
SIDES = ["main", "main-O0", "dev"]
RESULT = ("denominator", "detected", "redundant", "protocol_unresolved")
SUMS = [("main", "vectors"), ("dev", "vectors"), ("main", "exported")]
SUMS += [("dev", "exported"), ("main", "missed"), ("dev", "missed")]
SUMS += [(side, "cpu") for side in ("main-O0", "main", "dev")]


def order(design):
    number, _, _ = design[1:].partition("_")
    return design[0], int(number.rstrip("n")), design


def load(path):
    runs = {}
    with open(path, encoding="utf-8") as log:
        for line in log:
            design, model, side, rest = line.split(None, 3)
            runs[design, model, side] = dict(re.findall(r"(\w+)=(\S+)", rest))
    designs = sorted({design for design, _, _ in runs}, key=order)
    want = {(d, m, s) for d in designs for m in MODELS for s in SIDES}
    if set(runs) != want:
        raise SystemExit(f"missing or unknown runs: {sorted(want ^ set(runs))}")
    return designs, runs


def number(value):
    return 0.0 if value == "-" else float(value)


def main():
    designs, runs = load(sys.argv[1])
    for model, title in MODELS.items():
        print(f"\n{title}: test and fault coverage, redundant, then", *SUMS)
        totals = [0.0] * len(SUMS)
        for design in designs:
            run = {side: runs[design, model, side] for side in SIDES}
            for name in (*RESULT, "test", "fault"):
                values = {side: run[side][name] for side in SIDES}
                if len(set(values.values())) > 1:
                    print(f"DIFFERENT {design} {name}: {values}")
            assert run["main"]["vectors"] == run["main-O0"]["vectors"], design
            cells = [run[side][name] for side, name in SUMS]
            totals = [a + number(b) for a, b in zip(totals, cells)]
            cells = [f"{number(c):.1f}" if "." in c else c for c in cells]
            dev = run["dev"]
            print(
                f"| {design} | {dev['test']}% | {dev['fault']}% | {dev['redundant']} |",
                " | ".join(cells),
                "|",
            )
        found, faults, redundant = (
            sum(int(runs[design, model, "dev"][name]) for design in designs)
            for name in ("detected", "denominator", "redundant")
        )
        print(
            f"| **Total** | {100 * found / faults:.3f}%",
            f"| {100 * found / (faults + redundant):.3f}% | {redundant:,} |",
            " | ".join(f"{t:,.0f}" for t in totals),
            "|",
        )


if __name__ == "__main__":
    main()
