"""The stuck-at tests a launch-on-capture set still needs (faultflow.scan.combined).

The scan stuck-at ATPG, given launch-on-capture patterns, first grades those, then
solves what they leave: each test it finds is applied as launch on capture if that
still detects its target, and as the single capture it was solved for if not. No
stuck-at that a plain stuck-at campaign detects may be lost, and every credit must
be one the exported patterns show, each applied as its own kind."""

from __future__ import annotations

import itertools
import json
from dataclasses import replace
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from clock_designs import CELL_MAP_PATH
from faultflow.db import connect, init_schema
from faultflow.db.campaign import ensure_campaign
from stuck_at_campaign import DESIGNS, Campaign, detected_on_protocol
from stuck_at_campaign import finished_campaign, launch_pattern


@pytest.fixture
def core() -> Any:
    from faultflow.runner.runner import _load_core

    found = _load_core()
    if found is None:
        pytest.skip("needs the C++ core")
    return found


@pytest.fixture(params=DESIGNS)
def campaign(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    core: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> Campaign:
    """A finished plain stuck-at campaign of each design."""
    return finished_campaign(tmp_path, monkeypatch, core, request.param)


class _Test(NamedTuple):
    """An accepted pattern of the top-up's campaign."""

    launch: str  # "loc", or "" for a single capture
    load: dict[str, bool]
    target: int | None  # the fault SAT solved it for; None for a given pattern
    pattern: Any  # as exported


class _TopUp(NamedTuple):
    status: dict[int, str]
    tests: list[_Test]
    stats: Any


def _top_up(
    c: Campaign,
    launches: list[dict[str, bool]],
    *,
    workers: int = 1,
    ctx: Any = None,
    cfg: Any = None,
) -> _TopUp:
    """The stuck-at ATPG on top of `launches`, in a database of its own."""
    from faultflow.runner.progressive_atpg import redundancy_model_id
    from faultflow.scan import detection_pipeline as pipeline

    cfg = cfg or replace(c.cfg, atpg=replace(c.cfg.atpg, workers=workers))
    with connect(c.cfg.db_path) as conn:
        plain = dict(
            conn.execute(
                "SELECT * FROM campaigns WHERE campaign_type = 'scan'"
            ).fetchone()
        )
    fingerprint = {
        k: v for k, v in plain.items() if k not in ("id", "campaign_type", "created_at")
    }
    out = c.cfg.db_path.parent
    db = out / f"top_up_{len(list(out.glob('top_up_*.db')))}.db"
    exported = db.with_suffix(".json")
    with connect(db) as conn:
        init_schema(conn)
        campaign_id = ensure_campaign(conn, "scan", fingerprint)
    _, stats, run_id, _, _ = pipeline.run_progressive_scan_atpg(
        cfg,
        Path(c.view),
        redundancy_model_id(fingerprint),
        campaign_id=campaign_id,
        scan_ctx=ctx or c.ctx,
        db_path=db,
        scan_pattern_out=exported,
        launches=launches,
    )
    sites: list[tuple[int, str, str]] = []
    with connect(db) as conn:
        status: dict[int, str] = {}
        for r in conn.execute(
            "SELECT id, status, fault_site_key, fault_type FROM faults"
        ):
            status[int(r["id"])] = str(r["status"])
            sites.append((int(r["id"]), str(r["fault_site_key"]), str(r["fault_type"])))
        kept = conn.execute(
            "SELECT v.pattern, v.launch_pattern, a.sat_target_fault_id, a.source "
            "FROM atpg_candidates a JOIN vectors v ON v.id = a.accepted_vector_id "
            "WHERE a.run_id = ? AND a.status = 'accepted' ORDER BY v.vector_index",
            (run_id,),
        ).fetchall()
    # The plain campaign numbers the same faults the same way.
    assert {(r.fault_id, r.fault_site_key, r.fault_type) for r in c.rows} <= set(sites)
    patterns = json.loads(exported.read_text(encoding="utf-8")) if kept else []
    assert len(patterns) == len(kept)
    tests = [
        _Test(
            "loc" if row["launch_pattern"] else "",
            dict(
                zip(
                    c.order,
                    (bit == "1" for bit in row["launch_pattern"] or row["pattern"]),
                )
            ),
            row["sat_target_fault_id"],
            pattern,
        )
        for row, pattern in zip(kept, patterns)
    ]
    return _TopUp(status, tests, stats)


def _shown(core: Any, c: Campaign, exported: Any, rows: list[Any]) -> set[int]:
    """The stuck-ats an exported pattern detects, compared where it carries an
    expected value."""
    from faultflow.scan.pattern_export import scan_pattern_from_dict

    pattern = scan_pattern_from_dict(exported)
    return detected_on_protocol(core, c, pattern, rows, set(pattern.capture_pi_values))


def _plain_status(c: Campaign) -> dict[int, str]:
    with connect(c.cfg.db_path) as conn:
        return {
            int(r["id"]): str(r["status"])
            for r in conn.execute("SELECT id, status FROM faults")
        }


def _of(status: dict[int, str], what: str) -> set[int]:
    return {fault_id for fault_id, now in status.items() if now == what}


@pytest.mark.integration
@pytest.mark.parametrize("given", [0, 3])
def test_nothing_a_plain_stuck_at_campaign_detects_is_lost(
    campaign: Campaign, core: Any, given: int
) -> None:
    """GIVEN a few launch-on-capture patterns, or none
    THEN the faults get the plain campaign's verdicts, and the exported patterns
    show every detected one."""
    plain = _plain_status(campaign)
    found = _top_up(campaign, campaign.loads[:given])
    assert _of(plain, "detected")
    assert _of(found.status, "detected") == _of(plain, "detected")
    assert _of(found.status, "redundant") == _of(plain, "redundant")
    left = [r for r in campaign.rows if found.status[r.fault_id] == "detected"]
    for test in found.tests:
        shown = _shown(core, campaign, test.pattern, left)
        left = [r for r in left if r.fault_id not in shown]
    assert left == []


@pytest.mark.integration
def test_a_test_is_a_single_capture_only_where_launch_on_capture_loses_its_target(
    campaign: Campaign, core: Any
) -> None:
    """Every solved test, replayed as launch on capture: one kept as such shows its
    target, one kept as a single capture does not."""
    tests = _top_up(campaign, []).tests
    by_id = {r.fault_id: r for r in campaign.rows}
    assert tests and all(test.target is not None for test in tests)
    for test in tests:
        assert test.pattern.get("launch", "") == test.launch
        two_clocks = launch_pattern(core, campaign, test.load)
        target = by_id[int(test.target or 0)]
        lost = not detected_on_protocol(core, campaign, two_clocks, [target])
        assert lost == (test.launch == "")
    if campaign.name == "one load":
        assert {test.launch for test in tests} == {"", "loc"}


@pytest.mark.integration
@pytest.mark.parametrize("given", [True, False])
def test_a_load_applied_with_two_clocks_is_still_tried_with_one(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch, given: bool
) -> None:
    """GIVEN the one load that shows a fault on a single capture, kept as launch on
    capture for the other faults it detects (given, or solved for one of them)
    THEN solving that fault gives the load again, and it is kept as a single capture
    too, not taken for one already tried (the fault would end up redundant)."""
    from faultflow.scan.detection_pipeline import _vector_outputs

    c = finished_campaign(tmp_path, monkeypatch, core, "one load")
    loads = [
        dict(zip(c.order, values))
        for values in itertools.product((False, True), repeat=len(c.order))
    ]
    (load,) = [
        load
        for load in loads
        if not _vector_outputs(
            core, c.ctx, c.view, str(CELL_MAP_PATH), load, c.order, "fail"
        )[0]["y"]
    ]
    # In net order, t is solved for before y.
    in_order = replace(c.cfg, atpg=replace(c.cfg.atpg, order_by_cone_size=False))
    found = _top_up(c, [load] if given else [], cfg=in_order)
    assert [test.launch for test in found.tests if test.load == load] == ["loc", ""]
    assert _of(found.status, "detected") == _of(_plain_status(c), "detected")


@pytest.mark.integration
def test_two_clock_patterns_carry_the_outputs_they_are_credited_at(
    campaign: Campaign, core: Any
) -> None:
    """Every kept pattern says what the outputs give at its capture, and the
    fault-free chip gives it."""
    from faultflow.scan import detection_pipeline as pipeline

    found = _top_up(campaign, campaign.loads[:3])
    assert any(test.launch == "loc" for test in found.tests)
    for test in found.tests:
        frame = test.load
        values: dict[str, bool] = {}
        for _ in range(2 if test.launch else 1):
            values, _ = pipeline._vector_outputs(
                core,
                campaign.ctx,
                campaign.view,
                str(CELL_MAP_PATH),
                frame,
                campaign.order,
                "fail",
            )
            frame = pipeline._derive_loc_capture(
                values, frame, campaign.ctx.pseudo_port_map
            )
        for name in pipeline._observed_outputs(campaign.ctx):
            assert test.pattern["capture_pi_values"][name] == values[name]


@pytest.mark.integration
@pytest.mark.sequential
def test_solving_in_parallel_gives_the_same_verdicts(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = finished_campaign(tmp_path, monkeypatch, core, "one load")
    serial = _top_up(c, c.loads[:1])
    parallel = _top_up(c, c.loads[:1], workers=2)
    assert parallel.status == serial.status


@pytest.mark.integration
def test_a_run_it_does_not_model_is_refused_before_it_starts(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from faultflow.runner.runner import RunnerError

    c = finished_campaign(tmp_path, monkeypatch, core, "ring")
    x_engine = replace(c.cfg, simulation=replace(c.cfg.simulation, engine="x"))
    with pytest.raises(RunnerError, match="X engine"):
        _top_up(c, [], ctx=replace(c.ctx, cfg=x_engine))
    random_only = replace(c.cfg, atpg=replace(c.cfg.atpg, random_only=True))
    with pytest.raises(RunnerError, match="random_only"):
        _top_up(c, [], cfg=random_only)
