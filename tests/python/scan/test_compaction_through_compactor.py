"""Pattern compaction sees a design's detections as the forward pass credits them:
through the XOR response compactor (scan-compact).

The forward pass rejects a detection whose unload differences cancel in the
compactor (_check_compaction_distinguishable). Compaction regrades every pattern to
keep the ones that still detect something; a regrade that compared raw unload bits
would credit such a detection, take the fault off its list, and drop the pattern
that really detects it. Each regrade -- the transition one on the scan protocol, on
either engine, and the stuck-at one on the reduced view (compactor_visibility) --
now goes through the same check. The protocol and the view are stubbed: the check's
own fold is what is tested."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import faultflow.scan.detection_pipeline as dp
from faultflow.config import FaultflowConfig
from faultflow.scan.compaction import CompactionMap
from faultflow.scan.detection_pipeline import (
    ScanPipelineContext,
    _compaction_fold_x,
    _FaultRow,
    _grade_launch_candidate,
    compactor_visibility,
)
from faultflow.scan.protocol import ScanPattern
from stuck_at_campaign import finished_campaign

_PATTERN = ScanPattern(load_seqs={}, capture_pi_values={}, expected_unload={})
# Fault 1's differences cancel in the compactor (both chains, same cycle, one
# output); fault 2's show (chain 0 alone).
_ALIASED = {0: [True, False], 1: [True, False]}
_SEEN = {0: [True, False], 1: [False, False]}
_ROWS = [
    _FaultRow(fault_id=1, fault_site_key="s1", fault_type="sa0", status="detected"),
    _FaultRow(fault_id=2, fault_site_key="s2", fault_type="sa1", status="detected"),
]


def _ctx(engine: str) -> ScanPipelineContext:
    cfg = SimpleNamespace(
        simulation=SimpleNamespace(engine=engine, sim_threads=1),
        blackbox_instances=(),
    )
    return ScanPipelineContext(
        cfg=cast(FaultflowConfig, cfg),
        manifest={"max_chain_length": 2, "scan_inputs": ["si0", "si1"]},
        generic_json=Path("generic.json"),
        pseudo_port_map={},
        functional_output_order=[],
        q_stem_site_keys=frozenset(),
        compaction_map=CompactionMap(1, [[0, 1]]),
    )


class _Core:
    """The scan protocol on both engines: every fault passes (definite), with
    `diffs` per fault (by its place in the call) as its unload differences."""

    def __init__(self, diffs: list[dict[int, list[bool]]]) -> None:
        self.diffs = diffs

    def simulate_scan_protocol_faults(
        self, *args: Any, faults: list[Any], **kwargs: Any
    ) -> dict[str, Any]:
        lanes = [
            {
                "fault_index": i,
                "outcome": "pass",
                "diff_unload_seqs": self.diffs[i],
                "po_differs": False,
            }
            for i in range(len(faults))
        ]
        return {"batches": [{"batch_index": 0, "lanes": lanes}]}

    def simulate_scan_protocol_faults_x(
        self, *args: Any, faults: list[Any], **kwargs: Any
    ) -> dict[str, Any]:
        lanes = [
            {
                "outcome": "definite",
                "po_outcome": "none",
                "diff_unload_seqs": self.diffs[i],
                "faulty_unknown_seqs": {0: [False, False], 1: [False, False]},
            }
            for i in range(len(faults))
        ]
        return {"lanes": lanes, "golden_unload_seqs": {0: [0, 0], 1: [0, 0]}}


@pytest.fixture
def _stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reduced view and the pattern build, stubbed: the regrades under test
    reach the protocol (_Core) with a fixed pattern."""
    monkeypatch.setattr(dp, "_materialize_reduced_outputs", lambda *a, **k: {})
    monkeypatch.setattr(
        dp, "_materialize_reduced_outputs_x", lambda *a, **k: ({}, frozenset())
    )
    monkeypatch.setattr(dp, "_derive_loc_capture", lambda *a, **k: {})
    monkeypatch.setattr(dp, "_serialize", lambda *a, **k: _PATTERN)
    monkeypatch.setattr(
        dp,
        "_protocol_fault_sim_kwargs",
        lambda ctx, pattern: {"max_chain_length": 2, "load_seqs": {}},
    )


@pytest.mark.unit
@pytest.mark.parametrize("engine", ["two_valued", "x"])
def test_the_transition_regrade_keeps_no_detection_the_compactor_hides(
    _stubs: None, engine: str
) -> None:
    possible: set[int] = set()
    detected = _grade_launch_candidate(
        _Core([_ALIASED, _SEEN]),
        scan_ctx=_ctx(engine),
        reduced_json_path="view.json",
        reduced_cell_map="map.json",
        generic_cell_map="map.json",
        vector={},
        input_order=[],
        fault_ids=[1, 2],
        row_by_id={row.fault_id: row for row in _ROWS},
        generic_site_index={"s1": 0, "s2": 1},
        unsupported="fail",
        launch_mode="loc",
        los_head_scan_in=None,
        possible_out=possible,
    )
    assert detected == {2}
    assert possible == set()


@pytest.mark.unit
@pytest.mark.parametrize("engine", ["two_valued", "x"])
def test_the_stuck_at_regrade_keeps_what_the_compactor_shows(
    _stubs: None, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    monkeypatch.setattr(dp, "build_site_key_index", lambda *a, **k: {"s1": 0, "s2": 1})
    visible = compactor_visibility(
        _Core([_ALIASED, _SEEN]),
        scan_ctx=_ctx(engine),
        reduced_json_path="view.json",
        reduced_cell_map="map.json",
        generic_cell_map="map.json",
        unsupported="fail",
        input_order=[],
        targets=_ROWS,
    )
    assert visible is not None
    assert visible({}, {1, 2}) == {2}


@pytest.mark.unit
def test_no_compactor_no_visibility_check() -> None:
    ctx = replace(_ctx("two_valued"), compaction_map=None)
    assert (
        compactor_visibility(
            object(),
            scan_ctx=ctx,
            reduced_json_path="view.json",
            reduced_cell_map="map.json",
            generic_cell_map="map.json",
            unsupported="fail",
            input_order=[],
            targets=_ROWS,
        )
        is None
    )


@pytest.mark.unit
def test_a_lane_the_launch_check_credits_nothing_folds_to_nothing() -> None:
    """The X protocol zeroes the outcome of a transition lane whose launch the
    good machine doesn't hold known; its unload differences stay in the lane.
    The compactor fold credits nothing for it either."""
    lane = {
        "outcome": "none",
        "po_outcome": "none",
        "diff_unload_seqs": _SEEN,
        "faulty_unknown_seqs": {0: [False, True], 1: [False, False]},
    }
    golden_unknown = {0: [False, False], 1: [False, False]}
    assert _compaction_fold_x(lane, golden_unknown, [[0]], 2, None) == "none"


@pytest.mark.unit
@pytest.mark.parametrize("engine", ["two_valued", "x"])
@pytest.mark.parametrize("compressed", [False, True])
def test_no_credit_past_a_shorter_chains_end_with_a_decompressor(
    _stubs: None, engine: str, compressed: bool
) -> None:
    """Chain 1 is one flop long, chain 0 two. In the unload's second shift chain 1 shows
    what was shifted into it: a 0 the tester knows without a decompressor, and the
    decompressor's own bits with one, so no compacted bit it feeds is compared then
    (tester_program._unloaded). A fault seen only there is not detected."""
    decompressor: Any = object() if compressed else None
    ctx = replace(
        _ctx(engine),
        manifest={
            "max_chain_length": 2,
            "scan_inputs": ["si0", "si1"],
            "chains": [{"index": 0, "length": 2}, {"index": 1, "length": 1}],
        },
        decompressor=decompressor,
    )
    late = {0: [False, True], 1: [False, False]}
    early = {0: [True, False], 1: [False, False]}
    seen, possible, lost = dp._seen_through_compactor(
        _Core([late, early]),
        ctx,
        _PATTERN,
        "map.json",
        "fail",
        _ROWS,
        {"s1": 0, "s2": 1},
        [1, 2],
    )
    assert seen == ([2] if compressed else [1, 2])
    assert lost == ([1] if compressed else []) and possible == set()


@pytest.mark.integration
def test_the_protocol_says_which_faults_an_output_shows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """po_differs is what the same pattern detects with no unload bit compared."""
    from clock_designs import CELL_MAP_PATH
    from faultflow.runner.runner import _load_core
    from faultflow.scan.site_resolution import fault_type_to_sa_code

    core = _load_core()
    if core is None:
        pytest.skip("needs the C++ core")
    c = finished_campaign(tmp_path, monkeypatch, core, "resets")
    specs = [
        (c.sites[r.fault_site_key], fault_type_to_sa_code(r.fault_type)) for r in c.rows
    ]
    kinds = set()
    for load in c.loads[:8]:
        pattern, _ = dp._vector_scan_pattern(
            core, c.ctx, c.view, str(CELL_MAP_PATH), load, c.order, "fail"
        )
        nothing = {k: [False] * len(v) for k, v in pattern.expected_unload.items()}

        def lanes(mask: dict[int, list[bool]]) -> list[dict[str, Any]]:
            kwargs = dp._protocol_fault_sim_kwargs(
                c.ctx, replace(pattern, unload_mask=mask)
            )
            result = core.simulate_scan_protocol_faults(
                str(c.ctx.generic_json),
                str(CELL_MAP_PATH),
                faults=specs,
                unsupported_policy="fail",
                capture_diffs=True,
                **kwargs,
            )
            return [lane for batch in result["batches"] for lane in batch["lanes"]]

        for whole, outputs_only in zip(lanes({}), lanes(nothing)):
            assert whole["po_differs"] == (outputs_only["outcome"] == "pass")
            unload = any(any(bits) for bits in whole["diff_unload_seqs"].values())
            kinds.add((whole["po_differs"], unload))
    assert len(kinds) == 4  # each alone, both, and neither
