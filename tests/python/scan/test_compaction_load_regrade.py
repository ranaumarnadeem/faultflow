"""Scan stuck-at compaction decides a fault acting in the load as the forward pass
does. On the X engine the reduced view powers each latch and loop up unknown at
the capture, so it only possibly detects a fault the load leaves visible there;
the forward pass sends such a possible detection to the scan protocol, which
finds it definite, possible or none. Compaction regrades on the view, so it
must hand those faults to the protocol too, or it drops the only pattern that
credits one (tests/python/scan/test_x_engine_loop_bus_scan.py shows it on a
real loop). The view and the protocol are stubbed here."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import faultflow.scan.detection_pipeline as dp
from faultflow.config import FaultflowConfig
from faultflow.runner.compaction import ProtocolRegrade, _detector, _FaultTarget
from faultflow.scan.detection_pipeline import (
    ScanPipelineContext,
    _FaultRow,
    load_regrade,
)
from faultflow.scan.protocol import ScanPattern

_TARGETS = {i: _FaultTarget(i, i, 0) for i in (1, 2, 3, 4)}


class _View:
    """The reduced view's X grade of every vector: fixed definite and possible
    detections."""

    def __init__(self, definite: list[int], possible: list[int]) -> None:
        self.definite = definite
        self.possible = possible

    def compaction_detections_preloaded_x(self, *args: Any) -> dict[str, list[int]]:
        return {"definite": self.definite, "possible": self.possible}


def _detect(
    view: _View, protocol: ProtocolRegrade | None, possible_ids: set[int]
) -> Any:
    return _detector(
        view,
        json_path="view.json",
        cell_map_path="map.json",
        input_order=[],
        targets_by_id=_TARGETS,
        possible_ids=possible_ids,
        unsupported="fail+x",
        blackbox_instances=(),
        protocol=protocol,
    )


@pytest.mark.unit
def test_the_protocol_decides_what_the_view_only_possibly_detects() -> None:
    """1 (detected) and 2 (possible) act in the load; the view possibly detects
    both, the protocol shows 1 definitely and 2 not at all. 3 the view detects
    definitely; 4 (possible) doesn't act in the load, so the view's possible
    detection stands. The protocol is asked about 1 and 2 only."""
    asked: list[set[int]] = []

    def grade(vector: dict[str, bool], ids: set[int]) -> tuple[set[int], set[int]]:
        asked.append(set(ids))
        return {1}, set()

    protocol = ProtocolRegrade(frozenset({1, 2}), grade)
    detect = _detect(_View([3], [1, 2, 4]), protocol, possible_ids={2, 4})
    assert detect({}, {1, 2, 3, 4}) == {1, 3, 4}
    assert asked == [{1, 2}]


@pytest.mark.unit
def test_a_possible_outcome_keeps_only_a_possibly_detected_target() -> None:
    def grade(vector: dict[str, bool], ids: set[int]) -> tuple[set[int], set[int]]:
        return set(), set(ids)

    protocol = ProtocolRegrade(frozenset({1, 2}), grade)
    detect = _detect(_View([], [1, 2]), protocol, possible_ids={2})
    assert detect({}, {1, 2}) == {2}


@pytest.mark.unit
def test_without_a_protocol_regrade_the_view_decides() -> None:
    detect = _detect(_View([3], [1, 2, 4]), None, possible_ids={2, 4})
    assert detect({}, {1, 2, 3, 4}) == {2, 3, 4}


_ROWS = [
    _FaultRow(fault_id=1, fault_site_key="s1", fault_type="sa0", status="detected"),
    _FaultRow(fault_id=2, fault_site_key="s2", fault_type="sa1", status="detected"),
    _FaultRow(fault_id=3, fault_site_key="s3", fault_type="sa1", status="possible"),
]


def _ctx(engine: str) -> ScanPipelineContext:
    cfg = SimpleNamespace(
        simulation=SimpleNamespace(engine=engine, sim_threads=1),
        blackbox_instances=(),
    )
    return ScanPipelineContext(
        cfg=cast(FaultflowConfig, cfg),
        manifest={"max_chain_length": 2, "scan_inputs": ["si0"]},
        generic_json=Path("generic.json"),
        pseudo_port_map={},
        functional_output_order=[],
        q_stem_site_keys=frozenset(),
    )


class _Protocol:
    """s1 and s3 act in the load, s2 doesn't. The X protocol shows the fault at
    net 0 definitely and the one at net 2 possibly."""

    def __init__(self) -> None:
        self.graded: list[list[Any]] = []

    def scan_load_active_x(self, *args: Any, nets: list[int], **kwargs: Any) -> Any:
        return [net in (0, 2) for net in nets]

    def simulate_scan_protocol_faults_x(
        self, *args: Any, faults: list[Any], **kwargs: Any
    ) -> dict[str, Any]:
        self.graded.append(list(faults))
        outcome = {0: "definite", 2: "possible"}
        return {"lanes": [{"outcome": outcome.get(f[0], "none")} for f in faults]}


@pytest.fixture
def _stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        dp, "build_site_key_index", lambda *a, **k: {"s1": 0, "s2": 1, "s3": 2}
    )
    monkeypatch.setattr(
        dp, "_materialize_reduced_outputs_x", lambda *a, **k: ({}, frozenset())
    )
    monkeypatch.setattr(
        dp,
        "_serialize",
        lambda *a, **k: ScanPattern(
            load_seqs={}, capture_pi_values={}, expected_unload={}
        ),
    )
    monkeypatch.setattr(
        dp,
        "_protocol_fault_sim_kwargs",
        lambda ctx, pattern: {"max_chain_length": 2, "load_seqs": {}},
    )


def _regrade(core: Any, engine: str) -> ProtocolRegrade | None:
    return load_regrade(
        core,
        scan_ctx=_ctx(engine),
        reduced_json_path="view.json",
        reduced_cell_map="map.json",
        generic_cell_map="map.json",
        unsupported="fail+x",
        input_order=[],
        targets=_ROWS,
    )


@pytest.mark.unit
def test_the_load_regrade_grades_the_load_active_targets_on_the_protocol(
    _stubs: None,
) -> None:
    core = _Protocol()
    regrade = _regrade(core, "x")
    assert regrade is not None
    assert regrade.fault_ids == frozenset({1, 3})
    assert regrade.grade({}, {1, 2, 3}) == ({1}, {3})
    assert core.graded == [[(0, 0), (2, 1)]]  # s2 doesn't act in the load
    assert regrade.grade({}, {2}) == (set(), set())
    assert len(core.graded) == 1  # nothing to grade: no protocol run


@pytest.mark.unit
def test_no_load_regrade_on_the_two_valued_engine_or_without_load_faults(
    _stubs: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _regrade(object(), "two_valued") is None
    core = _Protocol()
    monkeypatch.setattr(core, "scan_load_active_x", lambda *a, **k: [False] * 3)
    assert _regrade(core, "x") is None
