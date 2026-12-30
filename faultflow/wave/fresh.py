"""A new pattern for one fault (``write-vcd --new``): ATPG for it alone, on the view
the scan campaign solved it on. The campaign, its database and its patterns stay as they
are: the solver reads the fault from a database of its own, made for it, where the fault
is open again.

The solver gives a load and input values. What the tester then compares is simulated on
the scanned netlist, and the pattern is played with the fault, as any other is: one the
tester wouldn't see it with is dropped, and the solver asked for another."""

from __future__ import annotations

import json
import random
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from faultflow.config import sat_tiers
from faultflow.db import connect, init_schema
from faultflow.scan.capture_sets import CAPTURE_SETS_ATTR
from faultflow.scan.pattern_export import scan_pattern_to_dict
from faultflow.scan.protocol import serialize_vector
from faultflow.wave.command import ScanBench, Target, WaveError
from faultflow.wave.trace import TRANSITION, Fault

# Solutions the full protocol may turn down before this gives up.
TRIES = 8
# Random ones tried for a fault on a scan flop's output.
RANDOM_TRIES = 64
_STORED = {"str": "sa0", "stf": "sa1"}


def _row(bench: ScanBench, target: Target) -> Any:
    """The fault in the latest scan campaign of its model."""
    model = "transition" if target.kind in TRANSITION else "stuck_at"
    with connect(bench.cfg.db_path) as conn:
        campaign = conn.execute(
            "SELECT MAX(id) FROM campaigns WHERE campaign_type IN "
            "('scan', 'scan_transition') AND fault_model = ?",
            (model,),
        ).fetchone()[0]
        if campaign is None:
            raise WaveError(
                f"a new pattern needs a {model} scan campaign's ATPG view: "
                "run one first"
            )
        row = conn.execute(
            "SELECT id, status, exclusion, hold_unresolved, "
            "atpg_compiled_net_index AS net FROM faults WHERE campaign_id = ? "
            "AND fault_site_key = ? AND lower(fault_type) = ?",
            (campaign, target.site_key, _STORED.get(target.kind, target.kind)),
        ).fetchone()
    if row is None:
        raise WaveError(f"the {model} campaign has no fault {target.text}")
    if row["exclusion"] != "none" or row["net"] is None:
        why = "" if row["exclusion"] == "none" else f" ({row['exclusion']})"
        raise WaveError(f"scan ATPG leaves this fault out{why}: it has no test for it")
    return row


@contextmanager
def _open_again(db_path: Path, fault_id: int) -> Iterator[Path]:
    """A database with this fault and its campaign alone, the fault undetected: the
    solver takes no other."""
    with tempfile.TemporaryDirectory(prefix="faultflow_new_") as folder:
        path = Path(folder) / "fault.sqlite"
        conn = connect(path)
        try:
            init_schema(conn)
            conn.execute("ATTACH DATABASE ? AS own", (str(db_path),))
            conn.execute(
                "INSERT INTO campaigns SELECT * FROM own.campaigns WHERE id = "
                "(SELECT campaign_id FROM own.faults WHERE id = ?)",
                (fault_id,),
            )
            conn.execute(
                "INSERT INTO faults SELECT * FROM own.faults WHERE id = ?", (fault_id,)
            )
            conn.execute(
                "UPDATE faults SET status = 'undetected', collapsed_into = NULL, "
                "collapsed_to = NULL"
            )
            conn.commit()
        finally:
            conn.close()
        yield path


def view_of(bench: ScanBench) -> tuple[Path, dict[str, Any], list[str]]:
    """The campaign's ATPG view, its flops' ports and its inputs."""
    folder = bench.cfg.intermediate_dir
    view, ports = folder / "scan_atpg_view.json", folder / "scan_pseudo_port_map.json"
    if not (view.exists() and ports.exists()):
        raise WaveError(f"the scan campaign's ATPG view is gone ({view}): run it again")
    module = json.loads(view.read_text(encoding="utf-8"))["modules"][bench.cfg.top]
    if CAPTURE_SETS_ATTR in module.get("attributes", {}):
        raise WaveError(
            "a new pattern isn't made yet for a design with several capture sets"
        )
    from faultflow.scan.tester_program import port_bits

    inputs = port_bits(module["ports"], "input")
    return view, json.loads(ports.read_text(encoding="utf-8")), inputs


def fresh_pattern(
    bench: ScanBench, target: Target, fault: Fault, manifest: Mapping[str, Any]
) -> dict[str, Any]:
    """An exported pattern that shows the fault."""
    row = _row(bench, target)
    solve = (
        bench.core.solve_scan_transition_fault_atpg
        if fault.kind in TRANSITION
        else bench.core.solve_fault_atpg
    )
    with _open_again(bench.cfg.db_path, int(row["id"])) as db_path:
        return _solved(bench, target, fault, manifest, row, solve, db_path)


def _solved(
    bench: ScanBench,
    target: Target,
    fault: Fault,
    manifest: Mapping[str, Any],
    row: Any,
    solve: Callable[..., Any],
    db_path: Path,
) -> dict[str, Any]:
    from faultflow.runner.progressive_atpg import pattern_key, transition_pattern_key

    view, ports, inputs = view_of(bench)
    launched = fault.kind in TRANSITION
    # Resets are held off, as the campaign holds them, unless it grades them.
    held: dict[str, bool] = {}
    if not bench.cfg.fault_model.include_reset_faults:
        held = {n: v for n, v in bench.resets.items() if n in inputs}

    def shown(vector: dict[str, bool]) -> dict[str, Any] | None:
        """The vector as a pattern, if the tester sees the fault with it."""
        found = _pattern(bench, {**vector, **held}, ports, manifest, launched)
        bench.patterns.append(found)
        try:
            number = len(bench.patterns) - 1
            seen = bench.play([number], (), fault, strobes=True)[4]
        finally:
            bench.patterns.pop()
        return found if seen else None

    blocked: list[str] = []
    result = "UNKNOWN"
    for _ in range(TRIES):
        for tier in sat_tiers(bench.cfg.atpg):
            solved = solve(
                str(view),
                str(bench.cell_map),
                str(db_path),
                int(row["id"]),
                blocked,
                tier.conflicts,
                tier.seconds,
                bench.policy,
                held_inputs=held,
            )
            result = str(solved["result"])
            if result in ("SAT", "UNSAT"):
                break
        if result != "SAT":
            break
        solution = solved["launch" if launched else "vector"]
        vector = {str(k): bool(v) for k, v in solution.items()}
        found = shown(vector)
        if found is not None:
            return found
        blocked.append(
            transition_pattern_key(vector, dict(solved["capture"]), inputs)
            if launched
            else pattern_key(vector, inputs)
        )
    if _at_flop_output(bench, target):
        # The chain shifts out through the fault, which the view doesn't model: it may
        # be seen, or hidden, whatever the view says. The fault's number is the seed.
        draw = random.Random(int(row["id"]))
        for _ in range(RANDOM_TRIES):
            found = shown({name: draw.random() < 0.5 for name in inputs})
            if found is not None:
                return found
        raise WaveError(
            f"{target.text}: neither ATPG nor {RANDOM_TRIES} random patterns give one "
            "that shows it"
        )
    if result == "UNSAT" and not blocked:
        if row["status"] == "detected":
            raise WaveError(
                f"{target.text}: the ATPG view finds no test, but the campaign detects "
                "it: the view is another run's; run the campaign again"
            )
        when = (
            "as the campaign proved"
            if row["status"] == "redundant"
            else (
                "as the campaign proved: only with a held input free could one"
                if row["hold_unresolved"]
                else "ATPG proves now; the campaign stopped at its limits before that"
            )
        )
        raise WaveError(f"{target.text}: no pattern can detect it, {when}")
    tried = f", and {len(blocked)} it found don't show it" if blocked else ""
    raise WaveError(
        f"{target.text}: ATPG found no pattern within its limits ([atpg] "
        f"sat_conflict_schedule){tried}"
    )


def _at_flop_output(bench: ScanBench, target: Target) -> bool:
    """Whether the fault is on a scan flop's output net itself, not on a branch."""
    place = target.place
    if place is None or not target.site_key.endswith(":stem"):
        return False
    drivers = (
        bench.graph.drivers.get(place.net, []) if isinstance(place.net, int) else []
    )
    return any(instance in bench.flops for instance, _ in drivers)


def _pattern(
    bench: ScanBench,
    vector: Mapping[str, bool],
    ports: dict[str, dict[str, Any]],
    manifest: Mapping[str, Any],
    launched: bool,
) -> dict[str, Any]:
    """The solver's vector as an exported pattern: applied as the campaign's are, and
    comparing what the good chip gives."""
    # An input the view ties at the value the test holds isn't in the vector.
    template = bench.patterns[0]
    outputs = set(bench.chip.outputs)
    pattern = scan_pattern_to_dict(
        serialize_vector(dict(vector), ports, dict(manifest))
    )
    values = {
        name: value
        for name, value in template["capture_pi_values"].items()
        if name not in outputs
    }
    observed = [n for n in template["capture_pi_values"] if n in outputs]
    values.update(pattern["capture_pi_values"])
    for key in ("preamble_cycles", "shift_pi_values", "setup", "shift_length"):
        if key in template:
            pattern[key] = template[key]
    if launched:
        pattern["launch"] = "loc"
    pattern["capture_pi_values"] = {**values, **dict.fromkeys(observed, False)}

    bench.patterns.append(pattern)
    try:
        number = len(bench.patterns) - 1
        nets = [bench.nets[bench.output_nets[port]] for port in bench.chip.outputs]
        program, steps, rows, place, _ = bench.play([number], nets, None, strobes=True)
    finally:
        bench.patterns.pop()
    column = dict(zip(bench.chip.outputs, (place[net] for net in nets)))
    shift = 0
    unknown: dict[str, list[bool]] = {
        chain: [True] * len(bits) for chain, bits in pattern["expected_unload"].items()
    }
    for index, cycle in enumerate(program):
        row = rows[steps.first[index]]

        def seen(port: str) -> tuple[bool, bool]:
            """The good chip's value, and whether it is known."""
            byte = row[column[port]]
            return bool(byte & 1), (byte & 1) == (byte >> 2 & 1)

        if cycle.phase == "capture":
            for port in observed:
                value, known = seen(port)
                if known:
                    pattern["capture_pi_values"][port] = value
                else:
                    del pattern["capture_pi_values"][port]
        elif cycle.phase == "unload":
            for chain, out in enumerate(bench.chip.scan_outs):
                value, known = seen(out)
                pattern["expected_unload"][str(chain)][shift] = value
                unknown[str(chain)][shift] = known
            shift += 1
    if not all(all(bits) for bits in unknown.values()):
        pattern["unload_mask"] = unknown
    return pattern
