"""Print the README tables: python3 compression_table.py ../logs/results.log"""

import re
import sys

DESIGNS = ["s1423", "s5378", "s9234_1", "s13207", "s15850"]
MODELS = {"stuck_at": "stuck-at", "transition": "transition"}
SETUPS = ["reverse", "dynamic", "x4", "x8", "x16"]


def load(path):
    runs = {}
    with open(path, encoding="utf-8") as log:
        for line in log:
            design, model, setup, rest = line.split(None, 3)
            fields = re.findall(r"(\w+)=(\S+)", rest)
            # Of the two called load, the shifts per load come first.
            runs[design, model, setup] = dict(reversed(fields))
    want = {(d, m, s) for d in DESIGNS for m in MODELS for s in SETUPS}
    if set(runs) != want:
        raise SystemExit(f"missing or unknown runs: {sorted(set(runs) ^ want)}")
    for run, fields in runs.items():
        if fields["missed"] != "0" or fields["mismatches"] != "0":
            raise SystemExit(f"{run} fails its check: {fields}")
        assert fields["pins_in"] == fields["pins_out"] == "2", run
    return runs


def row(*cells):
    print("| " + " | ".join(map(str, cells)) + " |")


def main():
    runs = load(sys.argv[1])
    print("Flops, and shifts per load:")
    for design in DESIGNS:
        fields = [runs[design, "stuck_at", s] for s in SETUPS if s != "dynamic"]
        row(design, fields[0]["flops"], *(f["load"] for f in fields))
    for name in ("cycles", "patterns"):
        for model, title in MODELS.items():
            print(f"\n{name}, {title}:")
            totals = [0] * len(SETUPS)
            for design in DESIGNS:
                values = [int(runs[design, model, s][name]) for s in SETUPS]
                totals = [a + b for a, b in zip(totals, values)]
                row(design, *(f"{v:,}" for v in values))
            row("Total", *(f"{v:,}" for v in totals))
            for base in (0, 1):
                times = [f"{totals[base] / v:.1f}x" for v in totals]
                print(f"  fewer than {SETUPS[base]}:", *times)
    print("\nTest coverage, then faults out of reach of the channels and hidden:")
    for model, title in MODELS.items():
        for design in DESIGNS:
            fields = [runs[design, model, s] for s in SETUPS]
            lost = [f"{f['compression']}+{f['compaction']}" for f in fields[2:]]
            row(design, title, *(f["test"] for f in fields), *lost)
    print("\nTotals: test coverage, fault coverage, out of reach of the channels:")
    for model, title in MODELS.items():
        cells = []
        for setup in SETUPS:
            det, den, red, lost = (
                sum(int(runs[d, model, setup][name]) for d in DESIGNS)
                for name in ("detected", "denominator", "redundant", "compression")
            )
            cells.append(f"{100 * det / den:.3f} {100 * det / (den + red):.3f} {lost}")
        row(title, *cells)
    print("\nATPG seconds:")
    for model, title in MODELS.items():
        seconds = [
            sum(int(runs[d, model, s]["sim_s"]) for d in DESIGNS) for s in SETUPS
        ]
        row(title, *seconds)


if __name__ == "__main__":
    main()
