"""A stuck scan flop output hides what the flops behind it captured.

The unload shifts every bit a flop captured out through the flops after it in its
chain, so a flop whose Q is stuck at v gives v for each flop before it (nearer the
scan-in) and for itself. The reduced ATPG view reads each capture directly: a stuck
Q whose only effect lands in a flop before it, where the good capture is v already,
shows on the view and never at the scan output. Such a stuck-at earns no credit;
one a primary output, a later flop of the chain or the flop's own captured bit
shows does."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

import faultflow.scan.detection_pipeline as dp
from faultflow.db import connect, init_schema
from faultflow.scan.site_resolution import build_site_key_index

ROOT = Path(__file__).resolve().parents[3]
CELL_MAP = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
LIBERTY = ROOT / "cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib"
TOP = "chip"
HD = "sky130_fd_sc_hd__"
CLK, D, E, S_Q, U_D, U_Q, Y, T_Q, Z = 2, 3, 4, 5, 6, 7, 8, 9, 10
Q_STEM = f"net:{S_Q}:stem"


def _cell(kind: str, **conns: int) -> dict[str, Any]:
    return {
        "hide_name": 0,
        "type": HD + kind,
        "parameters": {},
        "attributes": {},
        "port_directions": {
            p: "output" if p in ("Q", "X", "Y") else "input" for p in conns
        },
        "connections": {p: [n] for p, n in conns.items()},
    }


def _chip(shown_by: str) -> dict[str, Any]:
    """s captures d; u, before s in the chain, captures ~s; y = u & e. `shown_by`:
    what else reads s -- "" nothing, "output" the output z, "later" t, the flop
    after s in the chain, which captures ~s too."""
    cells = {
        "a_u": _cell("dfxtp_1", CLK=CLK, D=U_D, Q=U_Q),
        "b_s": _cell("dfxtp_1", CLK=CLK, D=D, Q=S_Q),
        "g_u": _cell("inv_1", A=S_Q, Y=U_D),
        "g_y": _cell("and2_1", A=U_Q, B=E, X=Y),
    }
    ports = {
        "clk": {"direction": "input", "bits": [CLK]},
        "d": {"direction": "input", "bits": [D]},
        "e": {"direction": "input", "bits": [E]},
        "y": {"direction": "output", "bits": [Y]},
    }
    if shown_by == "output":
        cells["g_z"] = _cell("xor2_1", A=S_Q, B=E, X=Z)
        ports["z"] = {"direction": "output", "bits": [Z]}
    elif shown_by == "later":
        cells["c_t"] = _cell("dfxtp_1", CLK=CLK, D=U_D, Q=T_Q)
        cells["g_z"] = _cell("and2_1", A=T_Q, B=E, X=Z)
        ports["z"] = {"direction": "output", "bits": [Z]}
    module = {"attributes": {"top": "1"}, "ports": ports, "cells": cells}
    return {"modules": {TOP: {**module, "netnames": {}}}}


@dataclass
class _Bench:
    """A chip after its scan campaign."""

    core: Any
    ctx: dp.ScanPipelineContext
    view: str
    cell_map: str
    unsupported: str
    inputs: list[str]
    campaign: int
    run: int
    faults: dict[tuple[str, str], int] = field(default_factory=dict)

    def vector(self, **values: int) -> dict[str, bool]:
        """A view vector: inputs by name, flops as u, s, t; 0 otherwise."""
        flops = {"u": "a_u", "s": "b_s", "t": "c_t"}
        ppi = {
            name: str(self.ctx.pseudo_port_map[inst]["ppi_port"])
            for name, inst in flops.items()
            if inst in self.ctx.pseudo_port_map
        }
        named = {ppi.get(name, name): bool(v) for name, v in values.items()}
        assert set(named) <= set(self.inputs), (named, self.inputs)
        return {name: named.get(name, False) for name in self.inputs}

    def grade(
        self, vector: dict[str, bool], target: tuple[str, str] | None = None
    ) -> set[tuple[str, str]]:
        """The faults a candidate with this vector is credited for, none detected
        before: a random one, or SAT's for `target`."""
        with connect(self.ctx.cfg.db_path) as conn:
            init_schema(conn)
            conn.execute("UPDATE faults SET status = 'undetected'")
            rows = dp._active_fault_rows(conn, self.campaign)
            (last,) = conn.execute(
                "SELECT COALESCE(MAX(candidate_id), 0) FROM atpg_candidates"
            ).fetchone()
            found: list[int] = []
            dp._process_scan_candidate(
                self.core,
                conn,
                scan_ctx=self.ctx,
                reduced_json_path=self.view,
                reduced_cell_map=self.cell_map,
                generic_cell_map=self.cell_map,
                db_path=str(self.ctx.cfg.db_path),
                campaign_id=self.campaign,
                run_id=self.run,
                candidate_id=int(last) + 1,
                vector_index=int(last) + 1000,
                vector=vector,
                input_order=self.inputs,
                source="random" if target is None else "sat",
                sat_target_fault_id=None if target is None else self.faults[target],
                active_rows=rows,
                generic_site_index=self.sites(),
                unsupported=self.unsupported,
                detections=found,
            )
        by_id = {fault_id: site for site, fault_id in self.faults.items()}
        return {by_id[fault_id] for fault_id in found}

    def sites(self) -> dict[str, int]:
        return build_site_key_index(
            self.core, self.ctx.generic_json, self.cell_map, self.unsupported, []
        )

    def view_shows(self, vector: dict[str, bool], kind: str) -> bool:
        with connect(self.ctx.cfg.db_path) as conn:
            net = conn.execute(
                "SELECT COALESCE(atpg_compiled_net_index, compiled_net_index) "
                "FROM faults WHERE id = ?",
                (self.faults[(Q_STEM, kind)],),
            ).fetchone()[0]
        spec = [(1, int(net), 0 if kind == "sa0" else 1)]
        args = (self.view, self.cell_map, vector, self.inputs, spec, self.unsupported)
        if self.unsupported.endswith("+x"):
            found = self.core.compaction_detections_preloaded_x(*args)["definite"]
        else:
            found = self.core.compaction_detections_preloaded(*args)
        return 1 in set(found)


@pytest.fixture
def bench(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, require_cpp_core: None
) -> Callable[..., _Bench]:
    from faultflow.cli import main
    from faultflow.runner.runner import _atpg_pi_names, _load_core

    def build(shown_by: str = "", engine: str = "two_valued") -> _Bench:
        monkeypatch.chdir(tmp_path)
        netlist = tmp_path / "chip.json"
        netlist.write_text(json.dumps(_chip(shown_by)), encoding="utf-8")
        ofs = tmp_path / "chip.ofs"
        ofs.write_text(
            f"[design]\nnetlist = {netlist}\ncell_lib = {CELL_MAP}\n"
            f"liberty = {LIBERTY}\n[fault_model]\ncollapsing = false\n"
            f"[simulation]\nengine = {engine}\n[scan]\nchains = 1\n"
            "[atpg]\ncompaction = none\n",
            encoding="utf-8",
        )
        contexts: list[dp.ScanPipelineContext] = []
        original = dp.build_scan_pipeline_context

        def recorded(*args: Any, **kwargs: Any) -> dp.ScanPipelineContext:
            contexts.append(original(*args, **kwargs))
            return contexts[-1]

        monkeypatch.setattr(dp, "build_scan_pipeline_context", recorded)
        for step in (["init"], ["scan"], ["scan-check"], ["sim", "--scan"]):
            assert main([*step, "--top", TOP, "-c", str(ofs)]) == 0, step
        ctx = contexts[-1]
        order = {
            name: int(entry["position_in_chain"])
            for name, entry in ctx.pseudo_port_map.items()
        }
        assert order["a_u"] < order["b_s"] < order.get("c_t", 99), order
        view = ctx.cfg.intermediate_dir / "scan_atpg_view.json"
        with connect(ctx.cfg.db_path) as conn:
            init_schema(conn)
            campaign, run = conn.execute(
                "SELECT campaign_id, id FROM runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            faults = {
                (str(key), str(kind)): int(fault_id)
                for fault_id, key, kind in conn.execute(
                    "SELECT id, fault_site_key, fault_type FROM faults "
                    "WHERE campaign_id = ?",
                    (campaign,),
                )
            }
            conn.commit()
        return _Bench(
            core=_load_core(),
            ctx=ctx,
            view=str(view),
            cell_map=str(dp.resolve_scan_cell_map(ctx.cfg)),
            unsupported=ctx.cfg.simulation.graph_policy,
            inputs=_atpg_pi_names(view, TOP),
            campaign=int(campaign),
            run=int(run),
            faults=faults,
        )

    return build


# s's stuck value, and the vector that hides it: u's good capture ~s and s's own
# capture d are both the stuck value.
HIDDEN = [("sa0", {"s": 1, "d": 0}), ("sa1", {"s": 0, "d": 1})]
ENGINES = ["two_valued", "x"]


@pytest.mark.integration
@pytest.mark.parametrize("engine", ENGINES)
def test_a_stuck_q_the_unload_hides_is_not_credited(
    bench: Callable[..., _Bench], engine: str
) -> None:
    b = bench(engine=engine)
    for kind, values in HIDDEN:
        vector = b.vector(**values)
        assert b.view_shows(vector, kind)
        credited = b.grade(vector)
        assert credited, "the vector detects other faults"
        assert (Q_STEM, kind) not in credited


@pytest.mark.integration
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("shown_by", ["output", "later"])
def test_a_stuck_q_seen_elsewhere_keeps_its_credit(
    bench: Callable[..., _Bench], shown_by: str, engine: str
) -> None:
    b = bench(shown_by, engine)
    for kind, values in HIDDEN:
        assert (Q_STEM, kind) in b.grade(b.vector(**values))


@pytest.mark.integration
@pytest.mark.parametrize("engine", ENGINES)
def test_a_stuck_q_its_own_bit_shows_keeps_its_credit(
    bench: Callable[..., _Bench], engine: str
) -> None:
    b = bench(engine=engine)
    for kind, values in HIDDEN:
        shown = b.vector(**{**values, "d": 1 - values["d"]})
        assert (Q_STEM, kind) in b.grade(shown)


@pytest.mark.integration
@pytest.mark.parametrize("engine", ENGINES)
def test_a_sat_pattern_the_unload_hides_is_blocked_for_its_target(
    bench: Callable[..., _Bench], engine: str
) -> None:
    """SAT solves the view, so it can hand such a pattern back: blocked for that
    fault, it gives another."""
    b = bench(engine=engine)
    vector = b.vector(s=1, d=0)
    assert (Q_STEM, "sa0") not in b.grade(vector, target=(Q_STEM, "sa0"))
    with connect(b.ctx.cfg.db_path) as conn:
        blocked = conn.execute(
            "SELECT fault_id, pattern FROM blocked_patterns WHERE campaign_id = ?",
            (b.campaign,),
        ).fetchall()
    pattern = "".join("1" if vector[name] else "0" for name in b.inputs)
    assert [tuple(row) for row in blocked] == [(b.faults[(Q_STEM, "sa0")], pattern)]


@pytest.mark.integration
@pytest.mark.parametrize("engine", ENGINES)
def test_compaction_keeps_the_pattern_that_shows_the_stuck_q(
    bench: Callable[..., _Bench], engine: str
) -> None:
    """Of two patterns whose view shows the stuck Q, the later one the unload
    hides: compaction, which takes the latest first, keeps the other."""
    from faultflow.atpg import VectorSet
    from faultflow.runner.compaction import compact_run

    b = bench(engine=engine)
    vectors = [b.vector(s=1, d=1), b.vector(s=1, d=0)]
    assert all(b.view_shows(v, "sa0") for v in vectors)
    with connect(b.ctx.cfg.db_path) as conn:
        conn.execute(
            "UPDATE faults SET status = iif(id = ?, 'detected', 'undetected')",
            (b.faults[(Q_STEM, "sa0")],),
        )
        conn.commit()
    kept: list[int] = []
    db_path = str(b.ctx.cfg.db_path)
    compact_run(
        json_path=b.view,
        cell_map_path=b.cell_map,
        db_path=db_path,
        campaign_id=b.campaign,
        run_id=b.run,
        vectors=VectorSet("two", b.inputs, vectors),
        unsupported=b.unsupported,
        q_stems=dp.campaign_q_stem_credit(
            b.core,
            scan_ctx=b.ctx,
            reduced_json_path=b.view,
            reduced_cell_map=b.cell_map,
            generic_cell_map=b.cell_map,
            unsupported=b.unsupported,
            input_order=b.inputs,
            db_path=db_path,
            campaign_id=b.campaign,
        ),
        kept_out=kept,
    )
    assert kept == [0]
