"""Compaction of the patterns a run for both fault models makes
(faultflow.scan.combined): launch on capture (two-clock) and single capture (one-clock)
in one pass. A pattern goes only if neither model needs it.

The reverse-order pass is a plain campaign's (runner.compaction.compact_run,
detection_pipeline.compact_run_scan_transition), over the faults of both. The two-clock
patterns come first: the transition faults need most of them whatever the stuck-at ones
do, so a one-clock pattern is kept only for what they all leave.

Dynamic compaction then merges the kept patterns whose needed inputs agree, each kind
with its own, and the same pass keeps the set again from the merged patterns and the
ones before: whatever merging lost, a pattern from before gives back. Last, the patterns
the others make spare go (runner.compaction._drop_spares)."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from faultflow.config import resolve_sim_threads
from faultflow.db import connect
from faultflow.runner.compaction import (
    QStemCredit,
    _drop_spares,
    _insert_compacted_run,
    _order_cubes,
    _pack_cubes,
    _pattern,
)
from faultflow.runner.runner import ScanRun
from faultflow.scan.cell_map import resolve_scan_cell_map
from faultflow.scan.combined import fault_rows, kept_patterns, stuck_at_on_launch
from faultflow.scan.detection_pipeline import (
    ScanPipelineContext,
    _FaultRow,
    _grade_launch_candidate,
    _launch_capture,
    _launch_view_detections,
    q_stem_credit,
)
from faultflow.scan.site_resolution import build_site_key_index, fault_type_to_sa_code

log = logging.getLogger(__name__)

SOURCE = "compacted_scan_native_sat_atpg"


class Pattern(NamedTuple):
    load: dict[str, bool]  # a two-clock one's launch frame
    two_clock: bool


@dataclass(frozen=True)
class Patterns:
    """The grading of patterns of both kinds on the faults of both models. A fault's id
    says which model it is of: the two campaigns share one table."""

    core: Any
    ctx: ScanPipelineContext
    view: str
    cell_map: str
    order: list[str]
    transitions: Mapping[int, _FaultRow]
    stuck_ats: Mapping[int, _FaultRow]
    sites: dict[str, int]  # the generic netlist's
    q_stems: QStemCredit | None  # the stuck-ats at a scan flop's output
    ppo_nets: Mapping[str, int]  # each captured value's net in the view

    @classmethod
    def of(
        cls,
        core: Any,
        ctx: ScanPipelineContext,
        view: str | Path,
        order: list[str],
        transitions: Mapping[int, _FaultRow],
        stuck_ats: Mapping[int, _FaultRow],
    ) -> "Patterns":
        cell_map = str(resolve_scan_cell_map(ctx.cfg))
        policy = ctx.cfg.simulation.graph_policy
        modules = json.loads(Path(view).read_text(encoding="utf-8"))["modules"]
        ports = modules[ctx.cfg.top]["ports"]
        stems = {
            int(row["yosys_net_id"]): int(row["compiled_net_index"])
            for row in core.list_site_keys(str(view), cell_map, policy, [])
            if row["kind"] == "stem"
        }
        return cls(
            core,
            ctx,
            str(view),
            cell_map,
            order,
            transitions,
            stuck_ats,
            build_site_key_index(core, ctx.generic_json, cell_map, policy, ()),
            q_stem_credit(
                core,
                scan_ctx=ctx,
                reduced_json_path=str(view),
                reduced_cell_map=cell_map,
                generic_cell_map=cell_map,
                unsupported=policy,
                input_order=order,
                targets=list(stuck_ats.values()),
            ),
            {
                str(entry["ppo_port"]): stems[bit]
                for entry in ctx.pseudo_port_map.values()
                if entry.get("ppo_port") is not None
                # A constant is no net, and needs no input.
                for bit in ports[str(entry["ppo_port"])]["bits"]
                if isinstance(bit, int)
            },
        )

    @property
    def _policy(self) -> str:
        return self.ctx.cfg.simulation.graph_policy

    @property
    def _threads(self) -> int:
        return resolve_sim_threads(self.ctx.cfg.simulation.sim_threads)

    def capture(self, load: dict[str, bool]) -> dict[str, bool]:
        """The capture frame a two-clock pattern's load leads to."""
        frame, _ = _launch_capture(
            self.core,
            self.ctx,
            self.view,
            self.cell_map,
            load,
            self.order,
            self._policy,
            "loc",
            {},
        )
        return frame

    def _targets(
        self, rows: Mapping[int, _FaultRow], ids: Collection[int]
    ) -> list[tuple[int, int, int]]:
        return [
            (i, rows[i].net_index, fault_type_to_sa_code(rows[i].fault_type))
            for i in sorted(ids)
            if i in rows
        ]

    def _shown(self, frame: dict[str, bool], ids: Collection[int]) -> set[int]:
        """The stuck-ats that change an output of the view in one frame."""
        targets = self._targets(self.stuck_ats, ids)
        if not targets:
            return set()
        return set(
            self.core.simulate_tentative_preloaded(
                self.view,
                self.cell_map,
                targets,
                frame,
                self.order,
                self._policy,
                sim_threads=self._threads,
            )
        )

    def _launched(self, load: dict[str, bool], ids: Collection[int]) -> set[int]:
        """The transition faults a two-clock pattern detects on the view."""
        targets = self._targets(self.transitions, ids)
        if not targets:
            return set()
        shown, _ = _launch_view_detections(
            self.core,
            self.ctx,
            self.view,
            self.cell_map,
            load,
            self.order,
            self._policy,
            "loc",
            {},
            targets,
        )
        return shown

    def viewed(
        self, load: dict[str, bool], two_clock: bool, ids: Collection[int]
    ) -> set[int]:
        """The faults a pattern detects on the view, quickly but not exactly: of a
        stuck-at on a two-clock pattern, only the capture frame, launched from the good
        state."""
        if not two_clock:
            return self._shown(load, ids)
        shown = self._launched(load, ids)
        if any(i in self.stuck_ats for i in ids):
            shown |= self._shown(self.capture(load), ids)
        return shown

    def transitions_on_protocol(
        self, load: dict[str, bool], ids: Collection[int]
    ) -> set[int]:
        """The transition faults a two-clock pattern detects by the scan protocol."""
        ids = sorted(i for i in ids if i in self.transitions)
        if not ids:
            return set()
        return _grade_launch_candidate(
            self.core,
            scan_ctx=self.ctx,
            reduced_json_path=self.view,
            reduced_cell_map=self.cell_map,
            generic_cell_map=self.cell_map,
            vector=load,
            input_order=self.order,
            fault_ids=ids,
            row_by_id=dict(self.transitions),
            generic_site_index=self.sites,
            unsupported=self._policy,
            launch_mode="loc",
            los_head_scan_in=None,
        )

    def credited(
        self, load: dict[str, bool], two_clock: bool, ids: Collection[int]
    ) -> set[int]:
        """The faults a pattern detects: the stuck-ats as the full scan protocol says,
        and of the transition faults it detects those the view shows (a flop output's
        it may not: transitions_on_protocol)."""
        stuck_ats = {i for i in ids if i in self.stuck_ats}
        if two_clock:
            found = self.transitions_on_protocol(load, self._launched(load, ids))
            if stuck_ats:
                found |= stuck_at_on_launch(
                    self.core,
                    scan_ctx=self.ctx,
                    reduced_json_path=self.view,
                    reduced_cell_map=self.cell_map,
                    generic_cell_map=self.cell_map,
                    vector=load,
                    input_order=self.order,
                    rows=[self.stuck_ats[i] for i in sorted(stuck_ats)],
                    generic_site_index=self.sites,
                    unsupported=self._policy,
                )
            return found
        q_stems = set() if self.q_stems is None else stuck_ats & self.q_stems.fault_ids
        found = self._shown(load, stuck_ats - q_stems)
        if self.q_stems is not None and q_stems:
            # The unload can hide what the view shows of a stuck flop output: the
            # flop's own unload bit says, else the protocol.
            own, _ = self.q_stems.capture(load, q_stems)
            rest, _ = self.q_stems.protocol(load, q_stems - own)
            found |= own | rest
        return found

    def needed(
        self, contributions: Sequence[tuple[dict[str, bool], set[int]]], two_clock: bool
    ) -> list[set[int]]:
        """For each pattern and faults it detects on the view (``viewed``), the
        positions in ``order`` of the inputs it needs for them: with any values on the
        others it still does."""

        def inputs(
            frames: Sequence[dict[str, bool]],
            targets: Sequence[list[tuple[int, int, int]]],
            capture_from: dict[str, str] | None = None,
        ) -> list[set[int]]:
            # One without targets needs nothing.
            some = [k for k, wanted in enumerate(targets) if wanted]
            found: list[set[int]] = [set() for _ in frames]
            positions = self.core.compaction_needed_inputs(
                self.view,
                self.cell_map,
                [_pattern(frames[k], self.order) for k in some],
                self.order,
                [targets[k] for k in some],
                self._policy,
                threads=self._threads,
                capture_from=capture_from,
            )
            for k, needs in zip(some, positions):
                found[k] = set(needs)
            return found

        loads = [load for load, _ in contributions]
        stuck_ats = [self._targets(self.stuck_ats, ids) for _, ids in contributions]
        if not two_clock:
            return inputs(loads, stuck_ats)
        taken = {
            str(entry["ppi_port"]): str(entry["ppo_port"])
            for entry in self.ctx.pseudo_port_map.values()
            if entry.get("ppo_port") is not None
        }
        launched = inputs(
            loads,
            [self._targets(self.transitions, ids) for _, ids in contributions],
            taken,
        )
        # A stuck-at's: the inputs of its capture frame. One a flop captured in the
        # launch frame needs what sets it there, which are the inputs that show the
        # flop's data stuck at the other value.
        captures = [
            self.capture(load) if wanted else load
            for load, wanted in zip(loads, stuck_ats)
        ]
        held: list[set[int]] = []
        set_there: list[list[tuple[int, int, int]]] = []
        for frame, needs in zip(captures, inputs(captures, stuck_ats)):
            names = {i: self.order[i] for i in needs}
            held.append({i for i, name in names.items() if name not in taken})
            set_there.append(
                [
                    (i, self.ppo_nets[taken[name]], int(not frame[name]))
                    for i, name in sorted(names.items())
                    if name in taken and taken[name] in self.ppo_nets
                ]
            )
        return [
            of_transitions | same | launch
            for of_transitions, same, launch in zip(
                launched, held, inputs(loads, set_there)
            )
        ]


def _kept(
    graded: Patterns, patterns: Sequence[Pattern], order: Iterable[int] | None = None
) -> dict[int, set[int]]:
    """The patterns kept going through them in ``order``, else from the last, by their
    index, and the faults each is kept for."""
    order = range(len(patterns) - 1, -1, -1) if order is None else list(order)
    remaining = {*graded.transitions, *graded.stuck_ats}
    kept: dict[int, set[int]] = {}

    def keep(index: int, found: set[int]) -> None:
        nonlocal remaining
        if found:
            kept.setdefault(index, set()).update(found)
            remaining -= found

    for index in order:
        if not remaining:
            break
        keep(index, graded.credited(*patterns[index], remaining) & remaining)
    # A transition fault the view shows on no pattern (at a flop's output, it can be):
    # by a kept pattern if the protocol shows it on one, else by the first other.
    for index in sorted(order, key=lambda i: i not in kept):
        if not remaining:
            break
        if patterns[index].two_clock:
            load = patterns[index].load
            keep(index, graded.transitions_on_protocol(load, remaining) & remaining)
    if remaining:
        log.warning("compact  %d credits are reproduced by no pattern", len(remaining))
    return kept


def _no_two_clock_shows(
    graded: Patterns, patterns: Iterable[Pattern], stuck_ats: set[int]
) -> set[int]:
    """Those of the detected ``stuck_ats`` none of the two-clock ``patterns`` shows."""
    for load, two_clock in patterns:
        if not stuck_ats:
            break
        if two_clock:
            stuck_ats = stuck_ats - graded.credited(load, two_clock, stuck_ats)
    return stuck_ats


def _merged(
    graded: Patterns,
    contributions: Sequence[tuple[dict[str, bool], set[int]]],
    two_clock: bool,
    pack_orders: int,
) -> list[Pattern]:
    """Fewer patterns of one kind for the same faults, as far as the view shows them
    (runner.compaction._merged_vectors)."""

    def detect(load: dict[str, bool], ids: set[int]) -> set[int]:
        return graded.viewed(load, two_clock, ids)

    shown = [(load, detect(load, ids)) for load, ids in contributions]
    shown = [(load, ids) for load, ids in shown if ids]
    if len(shown) < 2:
        return []
    cubes = [
        {
            "spec": {graded.order[k]: bool(load[graded.order[k]]) for k in sorted(at)},
            "vector": load,
            "newly": ids,
        }
        for (load, ids), at in zip(shown, graded.needed(shown, two_clock))
    ]
    orders = [2, 0, 1, *range(3, pack_orders)][: max(1, pack_orders)]
    packings = (_pack_cubes(detect, _order_cubes(cubes, order)) for order in orders)
    return [Pattern(load, two_clock) for load in min(packings, key=len)]


class Compacted(NamedTuple):
    transition: ScanRun
    stuck_at: ScanRun
    only_on_one_clock: int  # the detected stuck-ats no two-clock pattern shows


def _graded(
    core: Any, transition: ScanRun, stuck_at: ScanRun
) -> tuple[Patterns, dict[int, _FaultRow], dict[int, _FaultRow]]:
    """The grading of the two campaigns' patterns, and each one's detected faults."""
    with connect(stuck_at.ctx.cfg.db_path) as conn:
        transitions, stuck_ats = (
            {row.fault_id: row for row in fault_rows(conn, run.campaign_id, "detected")}
            for run in (transition, stuck_at)
        )
    graded = Patterns.of(
        core, stuck_at.ctx, stuck_at.view, stuck_at.input_order, transitions, stuck_ats
    )
    return graded, transitions, stuck_ats


def _patterns(keys: Iterable[tuple[str, str]], order: Sequence[str]) -> list[Pattern]:
    return [
        Pattern(
            dict(zip(order, (bit == "1" for bit in launch or capture))), bool(launch)
        )
        for launch, capture in keys
    ]


def only_on_one_clock(core: Any, transition: ScanRun, stuck_at: ScanRun) -> int:
    """How many detected stuck-ats no two-clock pattern shows, of an uncompacted run
    for both fault models."""
    db_path = stuck_at.ctx.cfg.db_path
    keys = dict.fromkeys(
        [*kept_patterns(db_path, transition), *kept_patterns(db_path, stuck_at)]
    )
    if all(launch for launch, _ in keys):
        return 0
    graded, _, stuck_ats = _graded(core, transition, stuck_at)
    patterns = _patterns(keys, stuck_at.input_order)
    return len(_no_two_clock_shows(graded, patterns, set(stuck_ats)))


def compact_both(
    core: Any, transition: ScanRun, stuck_at: ScanRun, *, merge: bool, pack_orders: int
) -> Compacted:
    """Compact the patterns the two campaigns of a run for both fault models keep,
    together. Each campaign gets a new run with the patterns its own faults need, and
    keeps the ones before. Returns the campaigns as they then are. ``merge``: dynamic
    compaction, with ``pack_orders`` orders tried."""
    started = time.perf_counter()
    db_path = stuck_at.ctx.cfg.db_path
    order = stuck_at.input_order
    keys = dict.fromkeys(
        [*kept_patterns(db_path, transition), *kept_patterns(db_path, stuck_at)]
    )
    graded, *rows = _graded(core, transition, stuck_at)

    def pool(patterns: Iterable[Pattern]) -> list[Pattern]:
        """In the pass's order, which starts at the end: the two-clock ones last."""
        return sorted(patterns, key=lambda pattern: pattern.two_clock)

    patterns = pool(_patterns(keys, order))
    kept = _kept(graded, patterns)
    if merge:
        merged = [
            pattern
            for two_clock in (False, True)
            for pattern in _merged(
                graded,
                [
                    (patterns[index].load, found)
                    for index, found in kept.items()
                    if patterns[index].two_clock == two_clock
                ],
                two_clock,
                pack_orders,
            )
        ]
        candidates = pool([*patterns, *merged])
        with_merged = _kept(graded, candidates)
        log.info("compact  merging: %d -> %d patterns", len(kept), len(with_merged))
        if len(with_merged) < len(kept):
            patterns, kept = candidates, with_merged

        def select(indices: list[int]) -> tuple[list[int], dict[int, set[int]]]:
            found = _kept(graded, patterns, indices)
            return sorted(found), found

        # The one-clock ones last here too.
        _, kept = _drop_spares(
            select, sorted(kept), last=lambda i: not patterns[i].two_clock
        )

    after = []
    for run, own in zip((transition, stuck_at), rows):
        mine = [patterns[i] for i in sorted(kept) if not kept[i].isdisjoint(own)]
        loads = [_pattern(pattern.load, order) for pattern in mine]
        with connect(db_path) as conn:
            run_id = _insert_compacted_run(conn, run.run_id, SOURCE, len(mine))
            conn.commit()
        core.append_vectors(
            str(db_path),
            run.campaign_id,
            run_id,
            SOURCE,
            [
                _pattern(graded.capture(p.load), order) if p.two_clock else load
                for p, load in zip(mine, loads)
            ],
            1,
            [load if p.two_clock else "" for p, load in zip(mine, loads)],
        )
        after.append(run._replace(run_id=run_id))
    log.info(
        "compact  %d -> %d patterns for both fault models  %.2fs",
        len(keys),
        len(kept),
        time.perf_counter() - started,
    )
    single = [found for i, found in kept.items() if not patterns[i].two_clock]
    only = _no_two_clock_shows(
        graded, [patterns[i] for i in kept], set().union(*single) & rows[1].keys()
    )
    return Compacted(after[0], after[1], len(only))
