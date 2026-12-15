"""Print the README tables from results.log: python3 collect.py ../logs/results.log"""

import re
import statistics
import sys

DESIGNS = ["s27", "s298", "s344", "s382", "s526", "s820", "s1238", "s1423"]
TOOLS = ["faultflow", "prng", "quaigh"]
REPS = [1, 2, 3]


def load(path):
    runs = {}
    with open(path, encoding="utf-8") as log:
        for line in log:
            if not line.startswith("RESULT "):
                continue
            _, tool, rep, design, rest = line.split(None, 4)
            # run.sh greps "detected=" out of "undetected=" too: keep the first.
            fields = {}
            for key, value in re.findall(r"(\w+)=(\S+)", rest):
                fields.setdefault(key, value)
            if fields["rc"] != "0":
                raise SystemExit(f"failed run: {line.strip()}")
            runs[tool, design, int(rep)] = fields
    missing = [
        (t, d, r)
        for t in TOOLS
        for d in DESIGNS
        for r in REPS
        if (t, d, r) not in runs
    ]
    if missing:
        raise SystemExit(f"missing runs: {missing}")
    return runs


def main():
    runs = load(sys.argv[1])

    def values(tool, design, field):
        return [runs[tool, design, rep][field] for rep in REPS]

    def mean_wall(tool, design):
        return statistics.mean(float(v) for v in values(tool, design, "wall"))

    def span(tool, design, field):
        seen = sorted(set(values(tool, design, field)), key=float)
        return seen[0] if len(seen) == 1 else f"{seen[0]}-{seen[-1]}"

    print("Mean wall time (s), vectors and coverage per design:")
    for design in DESIGNS:
        ff, prng, quaigh = (mean_wall(tool, design) for tool in TOOLS)
        row = [design, f"{ff:.1f}", f"{prng:.1f}", f"{quaigh:.1f}"]
        row += [f"{prng / ff:.1f}x", f"{quaigh / ff:.2f}x"]
        row += [span(tool, design, "vectors") for tool in TOOLS]
        row += ["/".join(sorted(set(values("faultflow", design, "coverage"))))]
        row += [values("faultflow", design, "redundant")[0]]
        row += [f"{float(span(t, design, 'coverage')):.2f}%" for t in TOOLS[1:]]
        print("| " + " | ".join(row) + " |")

    print("\nTotals over the designs:")
    for tool in TOOLS:
        for label, fields in (("wall", ["wall"]), ("cpu", ["user", "sys"])):
            totals = [
                sum(float(runs[tool, d, rep][f]) for d in DESIGNS for f in fields)
                for rep in REPS
            ]
            print(
                f"{tool:10} {label:5} per rep {[round(t, 1) for t in totals]} "
                f"mean {statistics.mean(totals):.1f} sd {statistics.stdev(totals):.1f}"
            )


if __name__ == "__main__":
    main()
