"""[atpg] compaction = dynamic on a scan run: patterns whose needed inputs agree are
merged into one. The merged set is smaller than the reverse pass's, shows every
credit on the full scan protocol, and is what the export and the database hold."""

from __future__ import annotations

import itertools
import json
import logging
import os
from pathlib import Path
from typing import Any

import pytest
from scan_credit import credit_not_reproduced

ROOT = Path(__file__).resolve().parents[3]
CELL_MAP = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
LIBERTY = ROOT / "cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib"
TOP = "chip"
HD = "sky130_fd_sc_hd__"


@pytest.fixture
def core() -> Any:
    from faultflow.runner.runner import _load_core

    loaded = _load_core()
    if loaded is None:
        pytest.skip("needs the C++ core")
    return loaded


def _cell(kind: str, **conns: int) -> dict[str, Any]:
    outputs = ("Q", "X", "Y")
    return {
        "hide_name": 0,
        "type": HD + kind,
        "parameters": {},
        "attributes": {},
        "port_directions": {p: "output" if p in outputs else "input" for p in conns},
        "connections": {p: [n] for p, n in conns.items()},
    }


def _chip(blocks: int = 4) -> dict[str, Any]:
    """Separate blocks, each a four-input AND and OR into flops: one pattern can test
    a fault in every block, though ATPG's patterns aim at one at a time. One flop
    of each has an asynchronous reset, which scan holds inactive."""
    cells: dict[str, Any] = {}
    ports: dict[str, Any] = {
        "clk": {"direction": "input", "bits": [2]},
        "rst_n": {"direction": "input", "bits": [3]},
    }
    for k in range(blocks):
        a, b, c, d, x, y, q, r, z = range(10 * (k + 1), 10 * (k + 1) + 9)
        for name, bit in (("a", a), ("b", b), ("c", c), ("d", d)):
            ports[f"{name}{k}"] = {"direction": "input", "bits": [bit]}
        cells[f"and{k}"] = _cell("and4_1", A=a, B=b, C=c, D=d, X=x)
        cells[f"or{k}"] = _cell("or4_1", A=a, B=b, C=c, D=q, X=y)
        cells[f"p{k}"] = _cell("dfxtp_1", CLK=2, D=x, Q=q)
        cells[f"r{k}"] = _cell("dfrtp_1", CLK=2, D=y, RESET_B=3, Q=r)
        cells[f"xor{k}"] = _cell("xor2_1", A=r, B=d, X=z)
        ports[f"z{k}"] = {"direction": "output", "bits": [z]}
    module = {"attributes": {"top": "1"}, "ports": ports, "cells": cells}
    return {"modules": {TOP: {**module, "netnames": {}}}}


def _run(work: Path, compaction: str, extra: str = "", steps: tuple[str, ...] = ()):
    """In ``work``: init, scan, scan-check, ``steps``, sim --scan --export-patterns."""
    from faultflow.cli import main
    from faultflow.config import load_config
    from faultflow.db import connect, latest_campaign_id, summary

    work.mkdir()
    os.chdir(work)  # the output folder is made here; monkeypatch.chdir undoes it
    netlist = work / "chip.json"
    netlist.write_text(json.dumps(_chip()), encoding="utf-8")
    ofs = work / "chip.ofs"
    ofs.write_text(
        f"[design]\nnetlist = {netlist}\ncell_lib = {CELL_MAP}\nliberty = {LIBERTY}\n"
        f"[atpg]\nrandom_vectors = 0\ncompaction = {compaction}\n"
        f"[scan]\nchains = 2\n{extra}",
        encoding="utf-8",
    )
    patterns = work / "patterns.json"
    for step in ("init", "scan", "scan-check", *steps):
        assert main([step, "--top", TOP, "-c", str(ofs)]) == 0, step
    sim = ["sim", "--scan", "--export-patterns", str(patterns)]
    assert main([*sim, "--top", TOP, "-c", str(ofs)]) == 0
    cfg = load_config(ofs, TOP)
    with connect(cfg.db_path) as conn:
        campaign = latest_campaign_id(conn, "scan")
        (stored,) = conn.execute(
            "SELECT COUNT(*) FROM vectors WHERE run_id = "
            "(SELECT MAX(id) FROM runs WHERE campaign_id = ?)",
            (campaign,),
        ).fetchone()
        coverage = summary(conn, campaign_id=campaign)["coverage_percent"]
    exported = json.loads(patterns.read_text(encoding="utf-8"))
    assert len(exported) == stored
    return cfg, patterns, len(exported), coverage


@pytest.mark.integration
@pytest.mark.parametrize("engine", ["", "[simulation]\nengine = x\n"])
def test_merged_patterns_are_fewer_and_show_every_credit(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    monkeypatch.chdir(tmp_path)
    _, _, reverse, before = _run(tmp_path / "reverse", "reverse", engine)
    cfg, patterns, merged, after = _run(tmp_path / "dynamic", "dynamic", engine)
    assert merged < reverse
    assert after == before
    assert credit_not_reproduced(cfg, patterns) == []


@pytest.mark.integration
def test_merged_patterns_show_every_credit_through_the_compactor(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    extra = "[compaction]\nenabled = true\nchannels = 1\n"
    steps = ("scan-compact",)
    _, _, reverse, before = _run(tmp_path / "reverse", "reverse", extra, steps)
    cfg, patterns, merged, after = _run(tmp_path / "dynamic", "dynamic", extra, steps)
    assert merged <= reverse
    assert after == before
    assert credit_not_reproduced(cfg, patterns) == []


TRANSITION = "[fault_model]\nmodel = transition\ncollapsing = false\n"


@pytest.mark.integration
@pytest.mark.parametrize("engine", ["", "[simulation]\nengine = x\n"])
def test_merged_launches_are_fewer_and_show_every_credit(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    """Launch on capture: each merged pattern is a launch whose own capture follows."""
    monkeypatch.chdir(tmp_path)
    extra = TRANSITION + engine
    _, _, reverse, before = _run(tmp_path / "reverse", "reverse", extra)
    cfg, patterns, merged, after = _run(tmp_path / "dynamic", "dynamic", extra)
    assert merged < reverse
    assert after == before
    assert {p["launch"] for p in json.loads(patterns.read_text("utf-8"))} == {"loc"}
    assert credit_not_reproduced(cfg, patterns, loc=True) == []


@pytest.mark.integration
def test_launches_on_shift_are_not_merged_and_the_run_says_so(
    tmp_path: Path,
    core: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.chdir(tmp_path)
    extra = TRANSITION + "launch = los\n"
    _, _, reverse, _ = _run(tmp_path / "reverse", "reverse", extra)
    with caplog.at_level(logging.WARNING, logger="faultflow"):
        _, _, kept, _ = _run(tmp_path / "dynamic", "dynamic", extra)
    assert kept == reverse
    assert "only cut in reverse order" in caplog.text


@pytest.mark.parametrize("launch", [False, True])
def test_the_inputs_a_vector_does_not_need_can_take_any_value(
    tmp_path: Path, core: Any, launch: bool
) -> None:
    """Logic whose paths meet again (a six-gate c17), every vector: whatever the other
    inputs are set to, the vector still detects its targets. ``launch``: the vector is
    a launch frame, and two inputs take the outputs' values in the capture frame."""
    from faultflow.runner.compaction import _pattern

    order = ["n1", "n2", "n3", "n6", "n7"]
    capture_from = {"n2": "y0", "n6": "y1"} if launch else None
    nand = "nand2_1"
    module = {
        "attributes": {"top": "1"},
        "ports": {
            **{n: {"direction": "input", "bits": [i + 2]} for i, n in enumerate(order)},
            "y0": {"direction": "output", "bits": [11]},
            "y1": {"direction": "output", "bits": [12]},
        },
        "cells": {
            "g0": _cell(nand, A=2, B=4, Y=7),
            "g1": _cell(nand, A=4, B=5, Y=8),
            "g2": _cell(nand, A=3, B=8, Y=9),
            "g3": _cell(nand, A=8, B=6, Y=10),
            "g4": _cell(nand, A=7, B=9, Y=11),
            "g5": _cell(nand, A=9, B=10, Y=12),
        },
        "netnames": {},
    }
    netlist = tmp_path / "c17.json"
    netlist.write_text(json.dumps({"modules": {"c17": module}}), encoding="utf-8")
    args = (str(netlist), str(CELL_MAP))
    # Every net is a target, by its index in the compiled graph.
    nets = range(11)
    faults = [(2 * n + kind, n, kind) for n in nets for kind in (0, 1)]

    def detected(vector: dict[str, bool], targets: Any) -> set[int]:
        if capture_from is None:
            found = core.compaction_detections_preloaded(*args, vector, order, targets)
            return set(found)
        (out,) = core.fault_free_outputs(*args, [vector], order, ["y0", "y1"], "fail")
        capture = {**vector, **{i: bool(out[net]) for i, net in capture_from.items()}}
        return set(
            core.compaction_pair_detections_preloaded(
                *args, vector, capture, order, targets
            )
        )

    vectors = [
        dict(zip(order, bits))
        for bits in itertools.product((False, True), repeat=len(order))
    ]
    pairs = [
        (vector, [fault])
        for vector in vectors
        for fault in faults
        if fault[0] in detected(vector, faults)
    ]
    assert len(pairs) > len(vectors)
    needed = core.compaction_needed_inputs(
        *args,
        [_pattern(v, order) for v, _ in pairs],
        order,
        [t for _, t in pairs],
        capture_from=capture_from,
    )
    dropped = 0
    for (vector, targets), positions in zip(pairs, needed):
        others = [n for i, n in enumerate(order) if i not in positions]
        dropped += len(others)
        for bits in itertools.product((False, True), repeat=len(others)):
            filled = {**vector, **dict(zip(others, bits))}
            assert detected(filled, targets) == {targets[0][0]}
    assert dropped > 0


def test_a_pattern_the_later_choices_made_spare_is_dropped() -> None:
    """Latest first, 3 and 2 are kept before 1, which shows all they do."""
    from faultflow.runner.compaction import _drop_spares

    shows = {0: {5}, 1: {1, 2, 3, 4}, 2: {2}, 3: {1}}

    def select(order: list[int]) -> tuple[list[int], dict[int, set[int]]]:
        remaining = {1, 2, 3, 4, 5}
        kept_for: dict[int, set[int]] = {}
        for i in order:
            if shows[i] & remaining:
                kept_for[i] = shows[i] & remaining
                remaining -= shows[i]
        return sorted(kept_for), kept_for

    kept, _ = select([3, 2, 1, 0])
    assert kept == [0, 1, 2, 3]
    assert _drop_spares(select, kept) == ([0, 1], {0: {5}, 1: {1, 2, 3, 4}})
    # Forward keeps all three; with 0 and 2 first, 1 is spare.
    shows = {0: {1, 2}, 1: {1, 3}, 2: {2, 3, 4, 5}}
    assert select([2, 1, 0])[0] == [1, 2]
    assert _drop_spares(select, [0, 1, 2])[0] == [0, 2]


def test_a_merged_pattern_follows_the_kept_ones_in_the_export(tmp_path: Path) -> None:
    from faultflow.runner.runner import _keep_exported_patterns

    path = tmp_path / "patterns.json"
    path.write_text(json.dumps([{"n": i} for i in range(4)]), encoding="utf-8")
    _keep_exported_patterns(path, [1, 5, 6], 4, [{"n": "a"}, {"n": "b"}])
    assert json.loads(path.read_text(encoding="utf-8")) == [
        {"n": 1},
        {"n": "a"},
        {"n": "b"},
    ]
