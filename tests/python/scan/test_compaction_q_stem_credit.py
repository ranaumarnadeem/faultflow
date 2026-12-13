"""Scan stuck-at compaction keeps a scan flop's Q-stem credit as the forward pass
gave it. The forward pass credits a Q-stem stuck-at the reduced view doesn't show
by the scan unload: a stuck Q corrupts its own unload bit, so stuck at 0 is
detected when the flop captures 1 and stuck at 1 when it captures 0 (where that
value is unknown, and for the SAT target, the full protocol decides). Compaction
regrades on the view, so such a credit used to keep no pattern: every pattern
capturing the needed value could be dropped. The kept patterns must still show
it on the full protocol."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, cast

import pytest
from scan_credit import credit_not_reproduced

import faultflow.scan.detection_pipeline as dp
from faultflow.config import FaultflowConfig
from faultflow.runner.compaction import QStemCredit, _keep_q_stem_credits
from faultflow.scan.detection_pipeline import (
    ScanPipelineContext,
    _FaultRow,
    q_stem_credit,
)
from faultflow.scan.protocol import ScanPattern
from faultflow.scan.x_mask import XMask

ROOT = Path(__file__).resolve().parents[3]
CELL_MAP = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
LIBERTY = ROOT / "cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib"
TOP = "chip"
DFXTP = "sky130_fd_sc_hd__dfxtp_1"


def _cell(kind: str, **conns: int) -> dict[str, Any]:
    outputs = ("Q", "X", "dout")
    return {
        "hide_name": 0,
        "type": kind,
        "parameters": {},
        "attributes": {},
        "port_directions": {p: "output" if p in outputs else "input" for p in conns},
        "connections": {p: [n] for p, n in conns.items()},
    }


def _chip() -> dict[str, Any]:
    """r0 = d0 ^ d1, read by u_mem (a blackbox) alone: nothing the view observes
    reads its Q, so its Q-stem's credit is the unload's. r1 = d0 & d1; y = r1 & d0."""
    cells = {
        "g_x": _cell("sky130_fd_sc_hd__xor2_1", A=4, B=5, X=14),
        "r0": _cell(DFXTP, CLK=2, D=14, Q=15),
        "u_mem": _cell("sram_like", din=15, dout=13),
        "g_a": _cell("sky130_fd_sc_hd__and2_1", A=4, B=5, X=16),
        "r1": _cell(DFXTP, CLK=2, D=16, Q=17),
        "g_y": _cell("sky130_fd_sc_hd__and2_1", A=17, B=4, X=20),
    }
    ports = {
        **{n: {"direction": "input", "bits": [b]} for n, b in (("clk", 2), ("d0", 4))},
        "d1": {"direction": "input", "bits": [5]},
        "y": {"direction": "output", "bits": [20]},
    }
    module = {"attributes": {"top": "1"}, "ports": ports, "cells": cells}
    return {"modules": {TOP: {**module, "netnames": {}}}}


@pytest.fixture
def flow_tools() -> None:
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")


@pytest.mark.integration
def test_compaction_keeps_a_pattern_for_each_q_stem_credit_the_view_misses(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compaction is left only the Q-stem credits the view shows under no
    pattern (r0's, stuck at 0 and at 1), so a pattern stays only for them: the
    kept patterns must still show each of them on the full protocol."""
    import faultflow.runner.compaction as compaction
    from faultflow.cli import main
    from faultflow.config import load_config
    from faultflow.runner.runner import _load_core

    monkeypatch.chdir(tmp_path)
    netlist = tmp_path / "chip.json"
    netlist.write_text(json.dumps(_chip()), encoding="utf-8")
    ofs = tmp_path / "chip.ofs"
    ofs.write_text(
        f"[design]\nnetlist = {netlist}\ncell_lib = {CELL_MAP}\nliberty = {LIBERTY}\n"
        "[fault_model]\ncollapsing = false\n"
        "[blackbox]\ninstances = u_mem\n[scan]\nchains = 1\n",
        encoding="utf-8",
    )
    original_targets = compaction._compaction_targets
    original_compact = compaction.compact_run
    chosen: set[int] = set()

    def q_stems_only(**kwargs: Any) -> Any:
        core = _load_core()
        assert core is not None
        unsupported = str(kwargs["unsupported"])
        with compaction.connect(kwargs["db_path"]) as conn:
            targets, _ = original_targets(conn, int(kwargs["campaign_id"]), unsupported)
            keys = dict(
                conn.execute("SELECT id, fault_site_key FROM faults").fetchall()
            )
        vectors = kwargs["vectors"]
        seen: set[int] = set()
        for vector in vectors.vectors:
            seen.update(
                core.compaction_detections_preloaded(
                    str(kwargs["json_path"]),
                    str(kwargs["cell_map_path"]),
                    vector,
                    vectors.input_order,
                    compaction._triples(set(targets), targets),
                    unsupported,
                    [],
                )
            )
        chosen.update(i for i in set(targets) - seen if keys[i] in _q_stems(tmp_path))
        monkeypatch.setattr(
            compaction,
            "_compaction_targets",
            lambda *_: ({i: targets[i] for i in chosen}, set()),
        )
        return original_compact(**kwargs)

    monkeypatch.setattr(compaction, "compact_run", q_stems_only)
    patterns = tmp_path / "patterns.json"
    for step in (["init"], ["scan"], ["scan-check"]):
        assert main([*step, "--top", TOP, "-c", str(ofs)]) == 0, step
    sim = ["sim", "--scan", "--export-patterns", str(patterns)]
    assert main([*sim, "--top", TOP, "-c", str(ofs)]) == 0
    cfg = load_config(ofs, TOP)
    sites = _sites(cfg, chosen)
    assert {kind for _, kind in sites} == {"sa0", "sa1"}, sites
    kept = _compacted_export(cfg, patterns, tmp_path / "kept.json")
    assert [s for s in credit_not_reproduced(cfg, kept) if s in sites] == []


def _q_stems(work: Path) -> set[str]:
    """Every scan flop's Q-stem site key."""
    manifest_path = next(work.rglob("scan_manifest.json"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    return {
        f"net:{record['q_net']}:stem"
        for chain in manifest["chains"]
        for record in chain["cell_records"]
    }


def _sites(cfg: Any, fault_ids: set[int]) -> set[tuple[str, str]]:
    conn = sqlite3.connect(cfg.db_path)
    try:
        rows = conn.execute(
            "SELECT id, fault_site_key, fault_type FROM faults"
        ).fetchall()
    finally:
        conn.close()
    return {(str(key), str(kind)) for i, key, kind in rows if i in fault_ids}


def _compacted_export(cfg: Any, patterns: Path, out: Path) -> Path:
    """The exported patterns the compacted run kept, written to ``out``. The export
    holds every pattern the forward pass accepted, in the raw run's order."""
    conn = sqlite3.connect(cfg.db_path)
    try:
        (campaign_id,) = conn.execute(
            "SELECT MAX(id) FROM campaigns WHERE campaign_type = 'scan'"
        ).fetchone()
        runs = conn.execute(
            "SELECT id, vector_source FROM runs WHERE campaign_id = ? ORDER BY id",
            (campaign_id,),
        ).fetchall()
        by_run = {
            int(run): [
                str(p)
                for (p,) in conn.execute(
                    "SELECT pattern FROM vectors WHERE run_id = ? "
                    "ORDER BY vector_index",
                    (run,),
                )
            ]
            for run, _ in runs
        }
    finally:
        conn.close()
    kept_run = [i for i, source in runs if str(source).startswith("compacted_")]
    raw_run = [i for i, source in runs if not str(source).startswith("compacted_")]
    assert kept_run and raw_run, runs
    raw, kept = by_run[int(raw_run[-1])], by_run[int(kept_run[-1])]
    every = json.loads(patterns.read_text(encoding="utf-8"))
    assert len(every) == len(raw)
    out.write_text(json.dumps([every[raw.index(p)] for p in kept]), encoding="utf-8")
    return out


# The repair pass, on stubbed credits, over four vectors.

_VECTORS = [{f"v{i}": True} for i in range(4)]


def _index(vector: dict[str, bool]) -> int:
    return _VECTORS.index(vector)


def _grade(
    credits: dict[int, tuple[set[int], set[int]]], asked: list[int] | None = None
) -> Callable[[dict[str, bool], set[int]], tuple[set[int], set[int]]]:
    """A credit by vector index: (definite, possible) of the faults asked about."""

    def grade(vector: dict[str, bool], ids: set[int]) -> tuple[set[int], set[int]]:
        if asked is not None:
            asked.append(_index(vector))
        definite, possible = credits.get(_index(vector), (set(), set()))
        return definite & ids, possible & ids

    return grade


def _never(vector: dict[str, bool], ids: set[int]) -> tuple[set[int], set[int]]:
    raise AssertionError("not asked")


def _keep(
    kept: list[int],
    left: set[int],
    capture: Any,
    protocol: Any = _never,
    possible_ids: frozenset[int] = frozenset(),
    visible: Any = None,
) -> tuple[list[int], set[int]]:
    return _keep_q_stem_credits(
        _VECTORS,
        kept,
        left,
        set(possible_ids),
        QStemCredit(frozenset({1, 2, 3}), capture, protocol),
        visible,
    )


@pytest.mark.unit
def test_a_kept_vector_that_credits_the_q_stem_keeps_it() -> None:
    asked: list[int] = []
    assert _keep([3, 1], {1}, _grade({1: ({1}, set())}, asked)) == ([1, 3], set())
    assert asked == [3, 1]


@pytest.mark.unit
def test_else_the_latest_vector_crediting_it_is_added() -> None:
    capture = _grade({0: ({1}, set()), 2: ({1, 2}, set())})
    assert _keep([3], {1, 2}, capture) == ([2, 3], set())


@pytest.mark.unit
def test_the_protocol_decides_what_no_captured_value_credits() -> None:
    asked: list[int] = []
    capture = _grade({2: ({1}, set())})
    protocol = _grade({0: ({2}, set())}, asked)
    assert _keep([3], {1, 2}, capture, protocol) == ([0, 2, 3], set())
    assert asked == [3, 2, 1, 0]  # the kept ones first, 2 kept by now


@pytest.mark.unit
def test_a_detected_q_stem_needs_a_definite_credit() -> None:
    """2 is possibly detected: a possible credit keeps it, not 1."""
    capture = _grade({1: (set(), {1, 2})})
    protocol = _grade({})
    kept = _keep([3], {1, 2}, capture, protocol, possible_ids=frozenset({2}))
    assert kept == ([1, 3], {1})


@pytest.mark.unit
def test_a_credit_the_compactor_hides_keeps_nothing() -> None:
    capture = _grade({2: ({1}, set()), 1: ({1}, set())})

    def visible(vector: dict[str, bool], found: set[int]) -> set[int]:
        return set() if _index(vector) == 2 else found

    assert _keep([3], {1}, capture, visible=visible) == ([1, 3], set())


@pytest.mark.unit
def test_with_nothing_left_the_kept_vectors_are_as_they_were() -> None:
    assert _keep([2, 0], set(), _never) == ([0, 2], set())


# q_stem_credit's rule, on a stubbed view and protocol.

_ROWS = [
    _FaultRow(fault_id=1, fault_site_key="q0", fault_type="sa0", status="detected"),
    _FaultRow(fault_id=2, fault_site_key="q0", fault_type="sa1", status="detected"),
    _FaultRow(fault_id=3, fault_site_key="q1", fault_type="sa0", status="detected"),
    _FaultRow(fault_id=4, fault_site_key="q2", fault_type="sa1", status="possible"),
    _FaultRow(fault_id=5, fault_site_key="n7", fault_type="sa0", status="detected"),
]


def _ctx(engine: str, masked: frozenset[str] = frozenset()) -> ScanPipelineContext:
    cfg = SimpleNamespace(
        simulation=SimpleNamespace(engine=engine, sim_threads=1),
        blackbox_instances=(),
    )
    return ScanPipelineContext(
        cfg=cast(FaultflowConfig, cfg),
        manifest={"max_chain_length": 3, "scan_inputs": ["si0"]},
        generic_json=Path("generic.json"),
        pseudo_port_map={},
        functional_output_order=[],
        q_stem_site_keys=frozenset({"q0", "q1", "q2"}),
        q_stem_to_ppo={"q0": "p0", "q1": "p1", "q2": "p2"},
        x_mask=XMask(ppo_ports=masked),
    )


class _Core:
    """The protocol detects the fault at net 1 (q1); the X protocol shows net 1
    definitely and net 2 (q2) possibly."""

    def __init__(self) -> None:
        self.graded: list[list[Any]] = []

    def simulate_scan_protocol_faults(
        self, *args: Any, faults: list[Any], **kwargs: Any
    ) -> dict[str, Any]:
        self.graded.append(list(faults))
        lanes = [
            {"fault_index": i, "outcome": "pass" if f[0] == 1 else "fail"}
            for i, f in enumerate(faults)
        ]
        return {"batches": [{"lanes": lanes}]}

    def simulate_scan_protocol_faults_x(
        self, *args: Any, faults: list[Any], **kwargs: Any
    ) -> dict[str, Any]:
        self.graded.append(list(faults))
        outcome = {1: "definite", 2: "possible"}
        return {"lanes": [{"outcome": outcome.get(f[0], "none")} for f in faults]}


@pytest.fixture
def _stubs(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The view captures p0 = 1, p1 = 0 and p2 = 1; on the X engine p2 is
    unknown."""
    outputs = {"p0": True, "p1": False, "p2": True}
    monkeypatch.setattr(
        dp, "build_site_key_index", lambda *a, **k: {"q0": 0, "q1": 1, "q2": 2}
    )
    monkeypatch.setattr(dp, "_materialize_reduced_outputs", lambda *a, **k: outputs)
    monkeypatch.setattr(
        dp,
        "_materialize_reduced_outputs_x",
        lambda *a, **k: (outputs, frozenset({"p2"})),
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
        lambda ctx, pattern: {"max_chain_length": 3, "load_seqs": {}},
    )
    return outputs


def _credit(core: Any, ctx: ScanPipelineContext) -> QStemCredit | None:
    return q_stem_credit(
        core,
        scan_ctx=ctx,
        reduced_json_path="view.json",
        reduced_cell_map="map.json",
        generic_cell_map="map.json",
        unsupported="fail",
        input_order=[],
        targets=_ROWS,
    )


@pytest.mark.unit
def test_the_captured_value_credits_a_q_stem(_stubs: dict[str, Any]) -> None:
    """q0 captures 1: its stuck-at 0 shows in the unload, not its stuck-at 1. q1
    captures 0, and its stuck-at 0 is the protocol's to show; q2's stuck-at 1
    captured 1 nothing. n7 is no Q-stem."""
    core = _Core()
    credit = _credit(core, _ctx("two_valued"))
    assert credit is not None
    assert credit.fault_ids == frozenset({1, 2, 3, 4})
    assert credit.capture({}, {1, 2, 3, 4, 5}) == ({1}, set())
    assert core.graded == []
    assert credit.protocol({}, {2, 3, 4, 5}) == ({3}, set())
    assert core.graded == [[(0, 1), (1, 0), (2, 1)]]


@pytest.mark.unit
def test_an_unknown_capture_goes_to_the_protocol(_stubs: dict[str, Any]) -> None:
    """p1 is masked (a blackbox output reaches it): q1's credit is the
    protocol's."""
    core = _Core()
    credit = _credit(core, _ctx("two_valued", masked=frozenset({"p1"})))
    assert credit is not None
    assert credit.capture({}, {1, 3}) == ({1, 3}, set())
    assert core.graded == [[(1, 0)]]


@pytest.mark.unit
def test_on_the_x_engine_an_unknown_capture_may_credit_possibly(
    _stubs: dict[str, Any],
) -> None:
    """p2 is unknown on the X engine: the X protocol shows q2 possibly."""
    core = _Core()
    credit = _credit(core, _ctx("x"))
    assert credit is not None
    assert credit.capture({}, {1, 2, 4}) == ({1}, {4})
    assert core.graded == [[(2, 1)]]
    assert credit.protocol({}, {3}) == ({3}, set())


@pytest.mark.unit
def test_no_q_stem_credit_without_a_q_stem_target(_stubs: dict[str, Any]) -> None:
    ctx = _ctx("two_valued")
    assert (
        q_stem_credit(
            _Core(),
            scan_ctx=ctx,
            reduced_json_path="view.json",
            reduced_cell_map="map.json",
            generic_cell_map="map.json",
            unsupported="fail",
            input_order=[],
            targets=[_ROWS[-1]],
        )
        is None
    )
