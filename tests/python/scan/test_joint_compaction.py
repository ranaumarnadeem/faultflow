"""Compaction of both kinds of pattern a run for both fault models makes
(faultflow.scan.joint_compaction): launch-on-capture (two-clock) and single-capture
(one-clock) patterns in one pass. A pattern goes only if neither model needs it, and
patterns merge only with their own kind."""

from __future__ import annotations

import itertools
import logging
import random
from pathlib import Path
from typing import Any

import pytest

from clock_designs import CELL_MAP_PATH
from faultflow.db import connect, latest_campaign_id
from stuck_at_campaign import DESIGNS, MERGING, Campaign, campaign_in
from stuck_at_campaign import detected_on_protocol, faults, finished_campaign
from stuck_at_campaign import launch_pattern, not_shown, patterns

BOTH = "model = stuck_at,transition\n"
CAMPAIGNS = ("scan_transition", "scan")


@pytest.fixture
def core() -> Any:
    from faultflow.runner.runner import _load_core

    found = _load_core()
    if found is None:
        pytest.skip("needs the C++ core")
    return found


def _options(compaction: str) -> list[str]:
    """Only SAT's patterns, which aim at one fault each."""
    return [
        *("--set", "atpg.random_vectors=0"),
        *("--set", f"atpg.compaction={compaction}"),
    ]


def _kinds(db: Path) -> tuple[int, int]:
    """How many two-clock and one-clock patterns the two campaigns keep in all."""
    kept = {p for campaign in CAMPAIGNS for p in patterns(db, campaign)}
    singles = sum(not launch for launch, _ in kept)
    return len(kept) - singles, singles


def _check(core: Any, work: Path, c: Campaign) -> None:
    """Each campaign's patterns show its faults, and each two-clock one's capture frame
    is what its launch leads to."""
    from faultflow.scan import detection_pipeline as pipeline

    db = work / c.cfg.db_path
    for campaign_type in CAMPAIGNS:
        half = campaign_in(work, core, c.name, c.cfg, c.ctx, campaign_type)
        kept = patterns(db, campaign_type)
        assert len(set(kept)) == len(kept)
        assert not_shown(core, half, db, campaign_type, kept) == []
        for launch, capture in kept:
            if launch:
                load = dict(zip(half.order, (bit == "1" for bit in launch)))
                frame, _ = pipeline._launch_capture(
                    core,
                    half.ctx,
                    half.view,
                    str(CELL_MAP_PATH),
                    load,
                    half.order,
                    "fail",
                    "loc",
                    {},
                )
                assert capture == "".join("01"[frame[name]] for name in half.order)


@pytest.mark.integration
@pytest.mark.parametrize("name", [*DESIGNS, *MERGING])
def test_merged_patterns_show_every_credit(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    c = finished_campaign(tmp_path, monkeypatch, core, name, BOTH, _options("dynamic"))
    _check(core, tmp_path, c)


@pytest.mark.integration
def test_each_kind_merges_with_its_own(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three blocks that each need one load on a single capture, and launches of their
    own: merged, one pattern of a kind serves more than one block."""
    found = {}
    verdicts = []
    for compaction in ("none", "reverse", "dynamic"):
        work = tmp_path / compaction
        work.mkdir()
        c = finished_campaign(
            work, monkeypatch, core, "one load each", BOTH, _options(compaction)
        )
        db = work / c.cfg.db_path
        found[compaction] = _kinds(db)
        verdicts.append([faults(db, campaign) for campaign in CAMPAIGNS])
    assert verdicts[0] == verdicts[1] == verdicts[2]
    two_clock, one_clock = zip(*found.values())
    assert two_clock[0] >= two_clock[1] > two_clock[2]
    assert one_clock[0] >= one_clock[1] > one_clock[2] > 0


@pytest.mark.integration
@pytest.mark.parametrize("merge", [False, True])
def test_a_pattern_neither_model_needs_goes(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch, merge: bool
) -> None:
    """GIVEN the two campaigns of an uncompacted run
    WHEN their patterns are compacted together
    THEN fewer are left, each campaign keeps its faults, and what it had before is
    still in the database, in the run it was made in."""
    from faultflow.runner.runner import Runner
    from faultflow.scan.joint_compaction import compact_both

    runs: list[Any] = []
    sim_scan = Runner.sim_scan

    def recorded(self: Any, **kwargs: Any) -> Any:
        runs.append(sim_scan(self, **kwargs))
        return runs[-1]

    monkeypatch.setattr(Runner, "sim_scan", recorded)
    # Random patterns first, as a run has them by default: SAT's are all needed here.
    options = ["--set", "atpg.compaction=none"]
    c = finished_campaign(tmp_path, monkeypatch, core, "resets", BOTH, options)
    db = c.cfg.db_path
    before = [patterns(db, campaign) for campaign in CAMPAIGNS]
    total = sum(_kinds(db))
    after = compact_both(core, *runs, merge=merge, pack_orders=1)

    assert sum(_kinds(db)) < total
    _check(core, tmp_path, c)
    with connect(db) as conn:
        for old, new, had in zip(runs, (after.transition, after.stuck_at), before):
            assert new.run_id > old.run_id and new.campaign_id == old.campaign_id
            rows = conn.execute(
                "SELECT launch_pattern, pattern FROM vectors WHERE run_id = ? "
                "ORDER BY vector_index",
                (old.run_id,),
            ).fetchall()
            assert [(r["launch_pattern"], r["pattern"]) for r in rows] == had
            (count,) = conn.execute(
                "SELECT vector_count FROM runs WHERE id = ?", (new.run_id,)
            ).fetchone()
            kept = conn.execute(
                "SELECT COUNT(*) FROM vectors WHERE run_id = ?", (new.run_id,)
            ).fetchone()
            assert count == kept[0] > 0


@pytest.mark.integration
def test_the_patterns_the_others_make_spare_go(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GIVEN a run whose passes before the last keep every pattern that shows a fault
    THEN the last drops the spare ones, neither model loses a fault, and a one-clock
    pattern left shows a stuck-at no two-clock one does."""
    from faultflow.scan import joint_compaction as joint

    kept_by = joint._kept
    before: list[int] = []

    def all_kept(graded: Any, pool: Any, order: Any = None) -> dict[int, set[int]]:
        if order is not None:
            return kept_by(graded, pool, order)
        ids = {*graded.transitions, *graded.stuck_ats}
        found = {i: graded.credited(*p, ids) for i, p in enumerate(pool)}
        before.append(sum(bool(ids) for ids in found.values()))
        return {i: ids for i, ids in found.items() if ids}

    monkeypatch.setattr(joint, "_kept", all_kept)
    c = finished_campaign(
        tmp_path, monkeypatch, core, "one load each", BOTH, _options("dynamic")
    )
    db = tmp_path / c.cfg.db_path
    two_clock, one_clock = _kinds(db)
    assert 0 < one_clock < two_clock + one_clock < before[0]
    _check(core, tmp_path, c)
    launches = [p for p in patterns(db, "scan") if p[0]]
    left = {r.fault_id for r in not_shown(core, c, db, "scan", launches)}
    assert one_clock <= len(left)


def _graded(core: Any, c: Campaign, transitions: dict[int, Any], stuck_ats: Any) -> Any:
    from faultflow.scan.joint_compaction import Patterns

    return Patterns.of(core, c.ctx, c.view, c.order, transitions, stuck_ats)


@pytest.mark.integration
@pytest.mark.parametrize("name", ["ring", "two clocks", "one load each"])
def test_the_inputs_a_launch_does_not_need_can_take_any_value(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """For stuck-ats shown in the capture frame, one at a time: whatever the other
    inputs of the launch are set to, its capture frame still shows the fault. (What the
    fault does in the launch frame is left to the grading of the merged pattern.)"""
    c = finished_campaign(tmp_path, monkeypatch, core, name)
    ids = {r.fault_id for r in c.rows}
    graded = _graded(core, c, {}, {r.fault_id: r for r in c.rows})
    pairs = [
        (load, {fault_id})
        for load in c.loads[:6]
        for fault_id in sorted(graded.viewed(load, True, ids))
    ]
    assert len(pairs) > len(c.loads)
    rng = random.Random(4)
    dropped = 0
    for (load, target), needed in zip(pairs, graded.needed(pairs, True)):
        others = [pi for i, pi in enumerate(c.order) if i not in needed]
        dropped += len(others)
        for _ in range(4):
            filled = {**load, **{pi: rng.random() < 0.5 for pi in others}}
            assert graded.viewed(filled, True, target) == target
        if name in MERGING:
            # Two inputs and three flops: its own block's.
            assert len(needed) <= 5
    assert dropped > 0


@pytest.mark.integration
def test_what_a_pattern_is_kept_for_is_what_the_scan_protocol_shows(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every stuck-at on every load of a chain whose last flop feeds its first, as both
    kinds of pattern: the unload can hide what the view shows of a stuck flop output."""
    from faultflow.scan import detection_pipeline as pipeline

    c = finished_campaign(tmp_path, monkeypatch, core, "one chain")
    ids = {r.fault_id for r in c.rows}
    graded = _graded(core, c, {}, {r.fault_id: r for r in c.rows})
    hidden = 0
    for bits in itertools.product((False, True), repeat=len(c.order)):
        load = dict(zip(c.order, bits))
        if load != pipeline._applied_vector(c.ctx, load, c.order):
            continue
        single, _ = pipeline._vector_scan_pattern(
            core, c.ctx, c.view, str(CELL_MAP_PATH), load, c.order, "fail"
        )
        launch = launch_pattern(core, c, load)
        for pattern, two_clock in ((single, False), (launch, True)):
            shown = detected_on_protocol(core, c, pattern, c.rows)
            assert graded.credited(load, two_clock, ids) == shown
        hidden += len(
            graded.viewed(load, False, ids) - graded.credited(load, False, ids)
        )
    assert hidden > 0


@pytest.mark.integration
def test_a_transition_the_view_does_not_show_is_kept_by_the_protocol(
    tmp_path: Path,
    core: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The view can miss one at a scan flop's output. GIVEN a view that shows no
    transition fault at all THEN each is still kept, by patterns the stuck-ats need
    already as far as those show it."""
    from faultflow.scan.combined import fault_rows
    from faultflow.scan.joint_compaction import Pattern, Patterns, _kept

    c = finished_campaign(tmp_path, monkeypatch, core, "resets", BOTH)
    db = c.cfg.db_path
    with connect(db) as conn:
        transitions, stuck_ats = (
            {
                row.fault_id: row
                for row in fault_rows(
                    conn, int(latest_campaign_id(conn, campaign) or 0), "detected"
                )
            }
            for campaign in CAMPAIGNS
        )
    launches = dict.fromkeys(k for t in CAMPAIGNS for k, _ in patterns(db, t) if k)
    pool = [Pattern(dict(zip(c.order, (b == "1" for b in k))), True) for k in launches]
    graded = _graded(core, c, transitions, stuck_ats)
    monkeypatch.setattr(Patterns, "_launched", lambda self, load, ids: set())
    with caplog.at_level(logging.WARNING, logger="faultflow"):
        kept = _kept(graded, pool)
    assert {i for found in kept.values() for i in found} >= set(transitions)
    assert "reproduced by no pattern" not in caplog.text
    by_stuck_ats = _kept(_graded(core, c, {}, stuck_ats), pool)
    assert by_stuck_ats and set(by_stuck_ats) <= set(kept)
