"""Print the README tables: python3 table.py ../logs/results.log"""

import re
import sys

DESIGNS = ["s1196", "s1423", "s5378", "s9234_1", "s13207"]
MODELS = {
    "stuck_at": "stuck-at",
    "transition": "transition",
    "stuck_at,transition": "both",
}


def load(path):
    runs = {}
    with open(path, encoding="utf-8") as log:
        for line in log:
            design, model, mode, rest = line.split(None, 3)
            runs[design, model, mode] = dict(re.findall(r"(\w+)=(\S+)", rest))
    want = {(d, m, k) for d in DESIGNS for m in MODELS for k in ("reverse", "dynamic")}
    if set(runs) != want:
        raise SystemExit(f"missing or unknown runs: {sorted(set(runs) ^ want)}")
    for run, fields in runs.items():
        if fields["missed"] != "0" or fields["warnings"] != "0":
            raise SystemExit(f"{run} loses faults: {fields}")
    for design in DESIGNS:
        for model in MODELS:
            fields = [runs[design, model, k] for k in ("reverse", "dynamic")]
            for name in fields[0]:
                if name.startswith(("test_", "fault_")):
                    assert fields[0][name] == fields[1][name], (design, model, name)
    return runs


def main():
    runs = load(sys.argv[1])
    print("Patterns, reverse / dynamic:")
    rows = [
        [int(runs[d, m, k]["patterns"]) for m in MODELS for k in ("reverse", "dynamic")]
        for d in DESIGNS
    ]
    rows.append([sum(column) for column in zip(*rows)])
    for design, row in zip([*DESIGNS, "Total"], rows):
        print("| " + " | ".join([design, *map(str, row)]) + " |")
    total = rows[-1]
    print("Change:", [f"{b / a - 1:.1%}" for a, b in zip(total[::2], total[1::2])])

    print("\nSteps of dynamic compaction and its time, and that of reverse:")
    for model, name in MODELS.items():
        sums = [0.0] * 6
        for design in DESIGNS:
            dynamic = runs[design, model, "dynamic"]
            fields = [dynamic.get(k, "0") for k in ("atpg", "reversed", "merged")]
            fields += [dynamic["patterns"], dynamic["compaction_s"]]
            fields += [runs[design, model, "reverse"]["compaction_s"]]
            sums = [a + float(b) for a, b in zip(sums, fields)]
            print("| " + " | ".join([design, name, *fields]) + " |")
        print(f"| Total | {name} | " + " | ".join(f"{s:g}" for s in sums) + " |")

    print("\nCoverage, the same in both modes, stuck-at then transition:")
    for design in DESIGNS:
        both = runs[design, "stuck_at,transition", "dynamic"]
        for name in ("stuck_at", "transition"):
            for kind in ("test", "fault"):
                field = f"{kind}_{name}"
                assert both[field] == runs[design, name, "dynamic"][field]
        names = ["test_stuck_at", "fault_stuck_at", "test_transition"]
        row = [both[n] for n in [*names, "fault_transition"]]
        print("| " + " | ".join([design, *row]) + " |")


if __name__ == "__main__":
    main()
