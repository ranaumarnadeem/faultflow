"""Print the README tables: python3 library_table.py ../logs/results.log"""

import re
import sys

LIBRARIES = {
    "sky130_fd_sc_hd": "Sky130 HD",
    "sky130_fd_sc_hdll": "Sky130 HDLL",
    "sky130_fd_sc_hs": "Sky130 HS",
    "sky130_fd_sc_ms": "Sky130 MS",
    "sky130_fd_sc_ls": "Sky130 LS",
    "sky130_fd_sc_lp": "Sky130 LP",
    "sky130_fd_sc_hvl": "Sky130 HVL",
    "gf180mcu_fd_sc_mcu7t5v0": "GF180MCU 7-track",
    "gf180mcu_fd_sc_mcu9t5v0": "GF180MCU 9-track",
    "sg13g2_stdcell": "IHP SG13G2",
}
DESIGNS = ["s1196", "s1423", "s5378", "s9234_1", "s13207"]
MODELS = ["stuck_at", "transition"]


def load(path):
    runs = {}
    with open(path, encoding="utf-8") as log:
        for line in log:
            library, design, model, rest = line.split(None, 3)
            runs[library, design, model] = {
                k: float(v) for k, v in re.findall(r"(\w+)=(\S+)", rest)
            }
    want = {(lib, d, m) for lib in LIBRARIES for d in DESIGNS for m in MODELS}
    if set(runs) != want:
        raise SystemExit(f"missing or unknown runs: {sorted(set(runs) ^ want)}")
    for run, r in runs.items():
        if r["missed"] or r["mismatches"]:
            raise SystemExit(f"{run} fails a check: {r}")
        # The report's percentages, from its own counts.
        total = r["denominator"] + r["redundant"]
        assert abs(100 * r["detected"] / r["denominator"] - r["test"]) < 1e-3, run
        assert abs(100 * r["detected"] / total - r["fault"]) < 1e-3, run
    return runs


def row(*fields):
    print("| " + " | ".join(str(f) for f in fields) + " |")


def main():
    runs = load(sys.argv[1])
    print("All five designs together:")
    for library, name in LIBRARIES.items():
        fields = [name]
        sizes = set()
        for model in MODELS:
            of = [runs[library, d, model] for d in DESIGNS]
            total = {k: sum(r[k] for r in of) for k in of[0]}
            faults = total["denominator"] + total["redundant"]
            if model == "stuck_at":
                fields += [f"{total['cells']:,.0f}", f"{faults:,.0f}"]
            sizes.add(faults)
            fields += [
                f"{100 * total['detected'] / total['denominator']:.3f}%",
                f"{100 * total['detected'] / faults:.3f}%",
                f"{total['patterns']:,.0f}",
            ]
        assert len(sizes) == 1, library  # the same faults for both models
        row(*fields)
    for model in MODELS:
        for what in ("test", "fault", "patterns"):
            print(f"\n{model}, {what}, by design:")
            for library, name in LIBRARIES.items():
                of = [runs[library, d, model][what] for d in DESIGNS]
                row(
                    name,
                    *(f"{v:.0f}" if what == "patterns" else f"{v:.3f}" for v in of),
                )
    print("\nFaults left undetected:")
    for (library, design, model), r in runs.items():
        left = r["denominator"] - r["detected"]
        if left:
            print(library, design, model, f"{left:.0f}", end=" ")
            print(f"of them protocol_unresolved {r['protocol_unresolved']:.0f}")


if __name__ == "__main__":
    main()
