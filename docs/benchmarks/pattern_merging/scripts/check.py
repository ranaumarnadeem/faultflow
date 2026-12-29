"""check.py <work dir> <top> <model>: one run's coverage, pattern counts and compaction
time, and how many faults it credits that its exported patterns don't detect when each
is simulated again on the scanned netlist through the full scan protocol."""

import json
import pickle
import re
import sqlite3
import sys
from pathlib import Path
from typing import NamedTuple

from faultflow.config import load_config
from faultflow.runner.runner import _load_core
from faultflow.scan import detection_pipeline
from faultflow.scan.cell_map import resolve_scan_cell_map
from faultflow.scan.combined import _read_by
from faultflow.scan.pattern_export import scan_pattern_from_dict
from faultflow.scan.site_resolution import build_site_key_index, fault_type_to_sa_code
from scan_credit import credit_not_reproduced


class Fault(NamedTuple):
    fault_site_key: str
    fault_type: str


def missed_by_both(work, patterns):
    """The faults of either model that the patterns for it don't show."""
    core = _load_core()
    args, kwargs = pickle.loads((work / "ctx.pkl").read_bytes())
    ctx = detection_pipeline.build_scan_pipeline_context(*args, **kwargs)
    cells = str(resolve_scan_cell_map(ctx.cfg))
    sites = build_site_key_index(
        core, ctx.generic_json, cells, ctx.cfg.simulation.graph_policy, ()
    )
    flops = {cell for chain in ctx.manifest["chains"] for cell in chain["cells"]}
    conn = sqlite3.connect(ctx.cfg.db_path)
    missed = 0
    for model, campaign in (("stuck_at", "scan"), ("transition", "scan_transition")):
        rows = conn.execute(
            "SELECT fault_site_key, fault_type FROM faults"
            " WHERE status = 'detected' AND campaign_id ="
            " (SELECT MAX(id) FROM campaigns WHERE campaign_type = ?)",
            (campaign,),
        )
        left = [Fault(*row) for row in rows]
        assert left
        for entry in patterns:
            if model not in entry["models"]:
                continue
            pattern = scan_pattern_from_dict(entry)
            launch = bool(pattern.launch)
            rest = []
            # A stuck-at fault a flop reads: against the fault-free unload.
            for at_flop in (False, True):
                group = [
                    row
                    for row in left
                    if (model == "stuck_at" and _read_by(row) in flops) == at_flop
                ]
                if not group:
                    continue
                how = {"stuck_at": launch, "fault_free_unload": at_flop}
                result = core.simulate_scan_protocol_faults(
                    str(ctx.generic_json),
                    cells,
                    faults=[
                        (
                            sites[row.fault_site_key],
                            fault_type_to_sa_code(row.fault_type),
                        )
                        for row in group
                    ],
                    unsupported_policy="fail",
                    loc_two_capture=launch,
                    sim_threads=1,
                    **(how if model == "stuck_at" else {}),
                    **detection_pipeline._protocol_fault_sim_kwargs(ctx, pattern),
                )
                shown = {
                    lane["fault_index"]
                    for batch in result["batches"]
                    for lane in batch["lanes"]
                    if lane["outcome"] == "pass"
                }
                rest += [row for i, row in enumerate(group) if i not in shown]
            left = rest
        missed += len(left)
    return missed


def main():
    work, top, model = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
    log = (work / "sim.log").read_text(encoding="utf-8")
    patterns = json.loads((work / "patterns.json").read_text(encoding="utf-8"))
    out = {}
    for name in model.split(","):
        # A run for both writes the transition faults' report beside the other.
        both = "," in model and name == "transition"
        report = work / "ff" / top / f"coverage{'_transition' if both else ''}.rpt"
        for kind in ("test", "fault"):
            value = re.search(rf"{kind}_coverage_%: +([\d.]+)", report.read_text())
            out[f"{kind}_{name}"] = value[1]
    steps = re.findall(r"compact  (.*?): (\d+) -> (\d+)", log)
    if "," in model:
        merged = [s for s in steps if s[0] == "merging"][1:]  # the last pass's
        spares = [s for s in steps if s[0] == "spare patterns"][1:]
        missed = missed_by_both(work, patterns)
    else:
        merged = [s for s in steps if s[0] == "merging"]
        spares = [s for s in steps if s[0] == "spare patterns"]
        out["atpg"] = re.search(r"compact  (\d+) -> \d+ ", log)[1]
        cfg = load_config(work / "run.ofs", top)
        loc = {"loc": True} if model == "transition" else {}
        missed = len(credit_not_reproduced(cfg, work / "patterns.json", **loc))
    if merged:
        out["reversed"], out["merged"] = merged[0][1:]
        assert int(spares[0][2]) == len(patterns)
    out["patterns"] = len(patterns)
    out["two_clock"] = sum(bool(p.get("launch")) for p in patterns)
    # Of the compaction steps: a run for both has two.
    took = [float(s) for s in re.findall(r"compact  \d+ -> \d+ .*?([\d.]+)s\b", log)]
    out["compaction_s"] = f"{sum(took):.1f}"
    out["missed"] = missed
    out["warnings"] = log.count("reproduced by no")
    print(" ".join(f"{k}={v}" for k, v in out.items()))


if __name__ == "__main__":
    main()
