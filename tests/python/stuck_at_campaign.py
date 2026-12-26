"""Finished scan campaigns of small sky130 designs, for the tests of one test set for
both fault models (tests/python/scan/test_stuck_at_on_launch.py,
test_stuck_at_top_up.py, test_both_models.py, test_joint_compaction.py,
test_both_models_export.py), and the full scan protocol as their reference."""

from __future__ import annotations

import random
from collections.abc import Collection, Sequence
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from clock_designs import CELL_MAP_PATH, DFXTP, TOP
from clock_designs import cell, chip, crossing_domains, gate, ring, run_steps
from clock_designs import write_design
from faultflow.config import load_config
from faultflow.db import connect, latest_campaign_id

DFRTP = "sky130_fd_sc_hd__dfrtp_1"
DFSTP = "sky130_fd_sc_hd__dfstp_1"
CLOCKS_AB = "[clocks]\nports = clk_a, clk_b\n\n"
RESET_FAULTS = "include_reset_faults = true\n"


def resets() -> dict[str, Any]:
    """ring with a reset flop and a set flop in the loop: rst_n 3 clears r1 and
    sets r2, whose outputs then change before the launch clock."""
    cells = {
        "g_x": gate("xor2", 4, 19, 14),
        "r0": cell(DFXTP, CLK=2, D=14, Q=15),
        "g_a": gate("and2", 15, 5, 16),
        "r1": cell(DFRTP, CLK=2, D=16, RESET_B=3, Q=17),
        "g_o": gate("or2", 17, 4, 18),
        "r2": cell(DFSTP, CLK=2, D=18, SET_B=3, Q=19),
        "g_y": gate("xor2", 19, 15, 20),
    }
    return chip(cells, {"clk": 2, "rst_n": 3, "d0": 4, "d1": 5}, {"y": 20})


def against_the_shift() -> dict[str, Any]:
    """One chain r0 to r3. r3 feeds r0, so what a stuck r3 does is captured
    upstream of it and must shift out through it; r1 takes r0 as a shift register
    does, its data and its scan in one net."""
    cells = {
        "g_i": cell("sky130_fd_sc_hd__inv_1", A=19, Y=14),
        "r0": cell(DFXTP, CLK=2, D=14, Q=15),
        "r1": cell(DFXTP, CLK=2, D=15, Q=16),
        "g_a": gate("and2", 16, 4, 17),
        "r2": cell(DFXTP, CLK=2, D=17, Q=18),
        "g_o": gate("or2", 18, 5, 20),
        "r3": cell(DFXTP, CLK=2, D=20, Q=19),
        "g_y": gate("and2", 15, 5, 21),
    }
    return chip(cells, {"clk": 2, "d0": 4, "d1": 5}, {"y": 21})


def one_load() -> dict[str, Any]:
    """t = r0 & ~d0 & r1 & d1 & ~r2 is 1 for one load only, and never after a launch
    clock, which sets r0 to d0. What sticks t low shows at y on a single capture of
    that load alone; at r2, which r1 takes, on its launch on capture too."""
    cells = {
        "r0": cell(DFXTP, CLK=2, D=4, Q=15),
        "r1": cell(DFXTP, CLK=2, D=23, Q=18),
        "g_0": cell("sky130_fd_sc_hd__inv_1", A=4, Y=16),
        "g_2": cell("sky130_fd_sc_hd__inv_1", A=23, Y=24),
        "g_a": gate("and2", 15, 16, 17),
        "g_b": gate("and2", 18, 5, 19),
        "g_c": gate("and2", 19, 24, 25),
        "g_t": gate("and2", 17, 25, 20),
        "r2": cell(DFXTP, CLK=2, D=20, Q=23),
        "g_y": cell("sky130_fd_sc_hd__inv_1", A=20, Y=21),
    }
    return chip(cells, {"clk": 2, "d0": 4, "d1": 5}, {"y": 21})


def one_load_each() -> dict[str, Any]:
    """Three one_loads side by side: one pattern can be the load each of them needs,
    though ATPG's patterns aim at one at a time."""
    cells: dict[str, Any] = {}
    inputs: dict[str, int] = {"clk": 2}
    outputs: dict[str, int] = {}
    for k in range(3):
        one = one_load()["modules"][TOP]

        def net(bit: int, k: int = k) -> int:
            return bit if bit == 2 else bit + 30 * k

        for name, found in one["cells"].items():
            pins = {pin: net(bits[0]) for pin, bits in found["connections"].items()}
            cells[f"{name}_{k}"] = cell(found["type"], **pins)
        for name, port in one["ports"].items():
            if name != "clk":
                side = inputs if port["direction"] == "input" else outputs
                side[f"{name}_{k}"] = net(port["bits"][0])
    return chip(cells, inputs, outputs)


# Each design, its config's extra sections and [fault_model] lines, its chains.
DESIGNS = {
    "ring": (ring, "", "", 2),
    "resets": (resets, "", RESET_FAULTS, 2),
    "two clocks": (crossing_domains, CLOCKS_AB, "", 2),
    "one chain": (against_the_shift, "", "", 1),
    "one load": (one_load, "", "", 1),
}
MERGING = {"one load each": (one_load_each, "", "", 1)}


class Campaign(NamedTuple):
    name: str
    cfg: Any
    ctx: Any  # the scan run's ScanPipelineContext
    view: str
    order: list[str]
    rows: list[Any]  # every gradable fault, a stuck-at or a transition
    sites: dict[str, int]  # the generic netlist's index of each site
    loads: list[dict[str, bool]]  # random launch vectors, as applied


def scanned(work: Path, monkeypatch: pytest.MonkeyPatch, name: str, model: str) -> Path:
    """A design's config file with the [fault_model] lines ``model``, the design
    scanned and checked, and the current directory in ``work``, its workspace."""
    monkeypatch.chdir(work)
    design, sections, faults, chains = {**DESIGNS, **MERGING}[name]
    ofs = write_design(
        work,
        design(),
        f"{sections}[fault_model]\n{model}{faults}\n[scan]\nchains = {chains}\n",
    )
    assert run_steps(ofs, ["init"], ["scan"], ["scan-check"]) == [0, 0, 0]
    return ofs


def finished_campaign(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    core: Any,
    name: str,
    model: str = "model = stuck_at\ncollapsing = false\n",
    options: Sequence[str] = (),
) -> Campaign:
    """A design's finished `sim --scan`, its [fault_model] lines ``model`` and its
    command line's ``options``: the stuck-at campaign it leaves."""
    from faultflow.scan import detection_pipeline as pipeline

    ofs = scanned(work, monkeypatch, name, model)
    contexts: list[Any] = []
    build = pipeline.build_scan_pipeline_context

    def recorded(*args: Any, **kwargs: Any) -> Any:
        contexts.append(build(*args, **kwargs))
        return contexts[-1]

    monkeypatch.setattr(pipeline, "build_scan_pipeline_context", recorded)
    assert run_steps(ofs, ["sim", "--scan", *options]) == [0]
    return campaign_in(work, core, name, load_config(ofs, TOP), contexts[-1], "scan")


def campaign_in(
    work: Path, core: Any, name: str, cfg: Any, ctx: Any, campaign_type: str
) -> Campaign:
    """The newest campaign of a type in ``work``'s database."""
    from faultflow.runner.runner import _atpg_pi_names
    from faultflow.scan import detection_pipeline as pipeline
    from faultflow.scan.site_resolution import build_site_key_index

    view = work / cfg.intermediate_dir / "scan_atpg_view.json"
    order = _atpg_pi_names(view, TOP)
    with connect(work / cfg.db_path) as conn:
        found = conn.execute(
            "SELECT id, fault_site_key, fault_type, net_id, "
            "COALESCE(atpg_compiled_net_index, compiled_net_index) AS net "
            "FROM faults WHERE campaign_id = ? AND exclusion = 'none'",
            (latest_campaign_id(conn, campaign_type),),
        ).fetchall()
    rows = [
        pipeline._FaultRow(
            int(r["id"]),
            str(r["fault_site_key"]),
            str(r["fault_type"]),
            int(r["net"]),
            int(r["net_id"]),
        )
        for r in found
    ]
    sites = build_site_key_index(core, ctx.generic_json, str(CELL_MAP_PATH), "fail", ())
    rng = random.Random(14)
    loads = [
        pipeline._applied_vector(ctx, {pi: rng.random() < 0.5 for pi in order}, order)
        for _ in range(24)
    ]
    return Campaign(name, cfg, ctx, str(view), order, rows, sites, loads)


def flop_pin(row: Any) -> bool:
    """Whether the fault is on a pin of a scan flop (each named r<n>)."""
    return ":branch:r" in row.fault_site_key


def detected_on_protocol(
    core: Any,
    c: Campaign,
    pattern: Any,
    rows: Sequence[Any],
    outputs: Collection[str] | None = None,
) -> set[int]:
    """The stuck-ats `rows` a scan pattern detects by the full scan protocol, applied
    as the kind it is (launch on capture or a single capture), comparing `outputs`
    (the observed ones) at the capture. One on a scan flop's data (or control) pin
    doesn't act in the unload, where the flop reads its scan in."""
    from faultflow.scan import detection_pipeline as pipeline
    from faultflow.scan.site_resolution import fault_type_to_sa_code

    assert pattern.launch in ("", "loc")
    kwargs: dict[str, Any] = pipeline._protocol_fault_sim_kwargs(c.ctx, pattern)
    if outputs is not None:
        kwargs["functional_output_ports"] = [
            name for name in kwargs["functional_output_ports"] if name in outputs
        ]
    passed: set[int] = set()
    for at_flop in (False, True):
        group = [r for r in rows if flop_pin(r) == at_flop]
        if not group:
            continue
        result = core.simulate_scan_protocol_faults(
            str(c.ctx.generic_json),
            str(CELL_MAP_PATH),
            faults=[
                (c.sites[r.fault_site_key], fault_type_to_sa_code(r.fault_type))
                for r in group
            ],
            unsupported_policy="fail",
            loc_two_capture=pattern.launch == "loc",
            stuck_at=pattern.launch == "loc",
            fault_free_unload=at_flop,
            **kwargs,
        )
        passed |= {
            group[lane["fault_index"]].fault_id
            for batch in result["batches"]
            for lane in batch["lanes"]
            if lane["outcome"] == "pass"
        }
    return passed


def launch_pattern(core: Any, c: Campaign, load: dict[str, bool]) -> Any:
    """The launch-on-capture pattern of `load`."""
    from faultflow.scan import detection_pipeline as pipeline

    pattern, _ = pipeline._launch_scan_pattern(
        core, c.ctx, c.view, str(CELL_MAP_PATH), load, c.order, "fail", "loc", {}
    )
    return pattern


class Fault(NamedTuple):
    status: str
    exclusion: str
    collapsed: bool


def faults(db: Path, campaign_type: str) -> dict[tuple[str, str], Fault]:
    with connect(db) as conn:
        rows = conn.execute(
            "SELECT fault_site_key, fault_type, status, exclusion, collapsed_into "
            "FROM faults WHERE campaign_id = ?",
            (latest_campaign_id(conn, campaign_type),),
        ).fetchall()
    return {
        (str(r["fault_site_key"]), str(r["fault_type"])): Fault(
            str(r["status"]), str(r["exclusion"]), r["collapsed_into"] is not None
        )
        for r in rows
    }


def patterns(db: Path, campaign_type: str) -> list[tuple[str, str]]:
    """(launch, capture frame) of each pattern a campaign keeps; no launch: a single
    capture."""
    with connect(db) as conn:
        campaign_id = latest_campaign_id(conn, campaign_type)
        rows = conn.execute(
            "SELECT launch_pattern, pattern FROM vectors WHERE campaign_id = ? AND "
            "run_id = (SELECT MAX(id) FROM runs WHERE campaign_id = ?) "
            "ORDER BY vector_index",
            (campaign_id, campaign_id),
        ).fetchall()
    return [(str(r["launch_pattern"]), str(r["pattern"])) for r in rows]


def transitions_shown(
    core: Any, c: Campaign, pattern: Any, rows: list[Any]
) -> set[int]:
    """The transition faults ``rows`` a launch-on-capture pattern detects by the full
    scan protocol."""
    from faultflow.scan import detection_pipeline as pipeline
    from faultflow.scan.site_resolution import fault_type_to_sa_code

    result = core.simulate_scan_protocol_faults(
        str(c.ctx.generic_json),
        str(CELL_MAP_PATH),
        faults=[
            (c.sites[r.fault_site_key], fault_type_to_sa_code(r.fault_type))
            for r in rows
        ],
        unsupported_policy="fail",
        loc_two_capture=True,
        **pipeline._protocol_fault_sim_kwargs(c.ctx, pattern),
    )
    return {
        rows[lane["fault_index"]].fault_id
        for batch in result["batches"]
        for lane in batch["lanes"]
        if lane["outcome"] == "pass"
    }


def pattern_of(core: Any, c: Campaign, launch: str, capture: str) -> Any:
    from faultflow.scan import detection_pipeline as pipeline

    load = dict(zip(c.order, (bit == "1" for bit in launch or capture)))
    args = (core, c.ctx, c.view, str(CELL_MAP_PATH), load, c.order, "fail")
    if launch:
        return pipeline._launch_scan_pattern(*args, "loc", {})[0]
    return pipeline._vector_scan_pattern(*args)[0]


def not_shown(
    core: Any,
    c: Campaign,
    db: Path,
    campaign_type: str,
    kept: Sequence[tuple[str, str]],
) -> list[Any]:
    """The faults the campaign ``c`` of a run for both models credits that the patterns
    ``kept`` don't detect on the full scan protocol."""
    verdicts = faults(db, campaign_type)
    left = [
        r
        for r in c.rows
        if verdicts[r.fault_site_key, r.fault_type].status == "detected"
    ]
    assert left
    for launch, capture in kept:
        pattern = pattern_of(core, c, launch, capture)
        if campaign_type == "scan":
            shown = detected_on_protocol(core, c, pattern, left)
        elif launch and left:
            shown = transitions_shown(core, c, pattern, left)
        else:
            continue
        left = [r for r in left if r.fault_id not in shown]
    return left
