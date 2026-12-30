"""check_compression_run.py <work dir> <top> <model>: one run's coverage, pattern count
and tester cycles, and two checks of its exported patterns on the whole chip, with its
decompressor and compactor when it has them: `missed`, the faults it credits that no
pattern shows at the pins, and `mismatches`, the output values that differ when Icarus
Verilog replays the patterns on the library's cell models."""

import itertools
import json
import re
import shutil
import sqlite3
import sys
from pathlib import Path

import scan_credit
from faultflow.config import load_config
from faultflow.scan.cell_map import resolve_scan_cell_map
from faultflow.scan.chip_replay import sim_rows
from faultflow.scan.site_resolution import build_site_key_index, fault_type_to_sa_code
from faultflow.scan.tester_program import chip_of, cycles
from scan_replay import replay_on_cells


class ThroughCompactor:
    """The C++ core, its scan protocol simulation comparing what the tester program
    does: the functional outputs and, of each pattern's unload, the compactor's
    channels. Transition faults only: the stuck-at ones run on the chip's cells."""

    def __init__(self, core, chip, program):
        self.core, self.chip = core, chip
        self.compared = {}  # pattern -> (shift, chains of a compared channel)
        shift = {}
        for cycle in program:
            if cycle.phase != "unload":
                continue
            t = shift[cycle.pattern] = shift.get(cycle.pattern, -1) + 1
            for pin, chains in zip(chip.channel_bits, chip.fanout):
                if cycle.expect.get(pin) is not None:
                    self.compared.setdefault(cycle.pattern, []).append((t, chains))
        self.pattern = -1

    def __getattr__(self, name):
        return getattr(self.core, name)

    def simulate_scan_protocol_faults(self, *args, **kwargs):
        self.pattern += 1  # credit_not_reproduced simulates each pattern once, in order
        # The mask is of single chains; here `compared` says what is compared.
        kwargs["capture_diffs"] = True
        result = self.core.simulate_scan_protocol_faults(*args, **kwargs)
        for batch in result["batches"]:
            for lane in batch["lanes"]:
                diff = lane["diff_unload_seqs"]
                if lane["outcome"] == "pass" and not (
                    lane["po_differs"]
                    or any(
                        sum(t < len(diff.get(c, ())) and diff[c][t] for c in chains) % 2
                        for t, chains in self.compared.get(self.pattern, ())
                    )
                ):
                    lane["outcome"] = "hidden"
        return result


def missed_on_chip(cfg, chip, program):
    """The credited stuck-at faults no pattern shows on the chip's own netlist: each
    pattern's cycles simulated alone, the fault there from the launch on, and what a
    cycle compares there compared. A fault once shown is not simulated again."""
    core = scan_credit._load_core()
    manifest = json.loads(cfg.scan_manifest_path.read_text())
    cells = str(resolve_scan_cell_map(cfg))
    conn = sqlite3.connect(cfg.db_path)
    credited = conn.execute(
        "SELECT fault_site_key, fault_type FROM faults WHERE status = 'detected'"
        " AND campaign_id ="
        " (SELECT MAX(id) FROM campaigns WHERE campaign_type = 'scan')"
    ).fetchall()
    conn.close()
    assert credited
    scanned = json.loads(Path(manifest["generic_json"]).read_text())
    nets = scan_credit._core_to_composed_nets(
        scanned["modules"][manifest["top"]], dict(chip.module), chip.instance_prefix
    )
    sites = build_site_key_index(core, chip.json_path, cells, "fail", [])
    left = {}
    for key, kind in credited:
        site = scan_credit._composed_site_key(key, nets, chip.instance_prefix)
        left[key, kind] = (sites[site], fault_type_to_sa_code(kind))
    for _, own in itertools.groupby(program, key=lambda cycle: cycle.pattern):
        own = list(own)
        rows = sim_rows(chip, own)[0]
        active, groups = [], {}
        for cycle in own:
            pins = frozenset(p for p, v in cycle.expect.items() if v is not None)
            if pins:
                groups.setdefault(pins, set()).add(len(active))
            live = cycle.phase in ("launch", "capture", "unload")
            active += [live] * (2 if cycle.pulse else 1)
        assert len(active) == len(rows)
        for pins, sampled in groups.items():
            if not left:
                return []
            faults = list(left)
            result = core.simulate_sequence_faults(
                str(chip.json_path),
                cells,
                list(chip.inputs),
                rows,
                [row in sampled for row in range(len(rows))],
                sorted(pins),
                [left[fault] for fault in faults],
                "fail",
                [],
                1,
                False,
                False,
                fault_active=active,
            )
            for fault, first in zip(faults, result["first_sample"]):
                if first >= 0:
                    del left[fault]
    return list(left)


def check_loads(cfg, chip, program, patterns, work):
    """The channel words must make the decompressor's gates shift in each pattern's
    load_seqs: the loads the scan protocol simulation starts from."""
    netlist = json.loads(Path(chip.json_path).read_text())
    module = next(m for m in netlist["modules"].values() if "tdi" in m["ports"])
    pins = [f"scan_in_{chain}" for chain in sorted(chip.chain_lengths)]
    for pin in pins:
        bits = module["netnames"][pin]["bits"]
        module["ports"][pin] = {"direction": "output", "bits": bits}
    probed = work / "probed.json"
    probed.write_text(json.dumps(netlist))
    rows = sim_rows(chip, program)[0]
    sample, owners = [], []
    for cycle in program:
        loading = cycle.phase == "load"
        sample += [loading, False] if cycle.pulse else [loading]
        owners += [cycle.pattern] * loading
    assert len(sample) == len(rows)
    golden = scan_credit._load_core().simulate_sequence_faults(
        str(probed),
        str(resolve_scan_cell_map(cfg)),
        list(chip.inputs),
        rows,
        sample,
        pins,
        [],
        "fail",
        [],
        1,
        False,
        False,
    )["golden"]
    probed.unlink()
    loads = {}
    for owner, values in zip(owners, golden, strict=True):
        loads.setdefault(owner, []).append(values)
    assert len(loads) == len(patterns)
    for number, pattern in enumerate(patterns):
        shifted = list(zip(*loads[number][chip.warmup :]))
        want = [tuple(pattern["load_seqs"][pin.split("_")[-1]]) for pin in pins]
        assert shifted == want, f"pattern {number}: the chip loads something else"


def missed(cfg, path, model, chip, program):
    if model == "stuck_at":
        if chip.channel_ins:
            return missed_on_chip(cfg, chip, program)
        return scan_credit.credit_not_reproduced(cfg, path)
    if not chip.channel_bits:
        return scan_credit.credit_not_reproduced(cfg, path, loc=True)
    check_loads(cfg, chip, program, json.loads(path.read_text()), path.parent)
    core = ThroughCompactor(scan_credit._load_core(), chip, program)
    scan_credit._load_core = lambda: core
    return scan_credit.credit_not_reproduced(cfg, path, loc=True)


def main():
    work, top, model = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
    cfg = load_config(work / "run.ofs", top)
    manifest = json.loads(cfg.scan_manifest_path.read_text())
    path = work / "patterns.json"
    patterns = json.loads(path.read_text())
    chip = chip_of(manifest)
    out = {
        "flops": sum(chip.chain_lengths.values()),
        "chains": len(chip.chain_lengths),
        "longest": chip.max_chain_length,
        "load": chip.warmup + chip.max_chain_length,
        "pins_in": len(chip.channel_ins or chip.scan_ins),
        "pins_out": len(chip.channel_bits or chip.scan_outs),
    }
    report = (work / "ff" / top / "coverage.rpt").read_text()
    for name in ("denominator", "detected", "redundant"):
        out[name] = re.search(rf"^{name}: +(\d+)", report, re.MULTILINE)[1]
    for name in ("protocol", "compression", "compaction"):
        out[name] = re.search(rf"^{name}_unresolved: +(\d+)", report, re.MULTILINE)[1]
    for name in ("test", "fault"):
        out[name] = re.search(rf"{name}_coverage_%: +([\d.]+)", report)[1]
    out["patterns"] = len(patterns)
    # The tester program, each load over the unload before.
    out["cycles"] = len(cycles(chip, patterns, overlap=True))
    program = cycles(chip, patterns)
    out["missed"] = len(missed(cfg, path, model, chip, program))
    problems = replay_on_cells(cfg, path, work / "replay")
    (work / "replay.log").write_text("\n".join(problems))
    shutil.rmtree(work / "replay")  # testbenches and STIL, large
    out["mismatches"] = len(problems)
    print(" ".join(f"{k}={v}" for k, v in out.items()))


if __name__ == "__main__":
    main()
