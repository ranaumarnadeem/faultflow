"""One cell's table: simulate every defect at every pattern, and say what is certain."""

from __future__ import annotations

import collections
import logging
from concurrent.futures import Executor
from dataclasses import dataclass, field
from typing import Any, Sequence

from faultflow.celldefects.defects import FLOATS, list_defects, undriven
from faultflow.celldefects.errors import CellDefectError
from faultflow.celldefects.library import LibraryCell
from faultflow.celldefects.spice import Bench, Copy, Defect, Seen, simulate
from faultflow.celldefects.tables import Row

log = logging.getLogger(__name__)

# Bump when the method changes, so finished cells are built again.
METHOD = "1"
BATCH = 32  # copies in one deck
_GROUP = 40_000  # copies held at a time, about
EXTRA_AMPS = 2e-5  # supply current that counts as extra
NEAR_VOLTS = 0.1  # this close to a limit, a voltage is marginal

Results = dict[Copy, Seen | None]
Levels = tuple[object, ...]


@dataclass
class Limits:
    low_below: float
    high_above: float

    def levels(self, seen: Seen) -> Levels:
        return tuple(
            0 if v < self.low_below else 1 if v > self.high_above else "X"
            for v in seen.volts
        )

    def near(self, runs: Sequence[Seen]) -> bool:
        return any(
            abs(v - limit) < NEAR_VOLTS
            for run in runs
            for v in run.volts
            for limit in (self.low_below, self.high_above)
        )


@dataclass
class Plan:
    """What decides one defect's pattern: its own runs, and those after each set-up
    pattern."""

    # A may-float pattern with a driven set-up pattern, or a floating one: its own
    # runs, which start from a made-up state, give no row.
    needs_setup: bool
    floats: bool
    first: list[int] = field(default_factory=list)


@dataclass
class Found:
    one: list[Row] = field(default_factory=list)
    two: list[Row] = field(default_factory=list)
    amps: float = 0.0
    undecided: int = 0
    failed: int = 0

    @property
    def shows(self) -> str:
        rows = [*self.one, *self.two]
        if any(set(row.then) & {"0", "1"} for row in rows):
            return "output"
        if rows:
            return "x_only"
        if self.failed:
            return "failed"
        if self.undecided:
            return "depends_on_earlier_state"
        return "current_only" if self.amps > EXTRA_AMPS else "none"


class CellBuild:
    def __init__(self, cell: LibraryCell, bench: Bench, limits: Limits) -> None:
        self.cell, self.bench, self.limits = cell, bench, limits
        self.patterns = range(1 << len(cell.inputs))

    def table(self, pool: Executor) -> list[dict[str, Any]]:
        """The ``behaviours`` of the cell's file."""
        self._check_good(pool)
        defects = list_defects(self.cell.netlist, self.cell.inputs)
        size = max(1, _GROUP // (2 * len(self.patterns) ** 2))
        groups: dict[str, dict[str, Any]] = {}
        for i in range(0, len(defects), size):
            for defect, found in self._decide(defects[i : i + size], pool):
                self._add(groups, defect, found)
        return list(groups.values())

    def _run(self, copies: list[Copy], pool: Executor) -> Results:
        chunks = [copies[i : i + BATCH] for i in range(0, len(copies), BATCH)]
        done = pool.map(lambda chunk: simulate(self.bench, chunk), chunks)
        found: Results = {}
        for chunk, runs in zip(chunks, done):
            found.update(zip(chunk, runs))
        return found

    def _check_good(self, pool: Executor) -> None:
        """The cell without a defect does what the cell map says, after any pattern."""
        copies = [
            Copy(None, first, when, start)
            for when in self.patterns
            for first in self.patterns
            for start in (0, 1)
        ]
        for copy, seen in self._run(copies, pool).items():
            if seen is None:
                raise CellDefectError("the good cell doesn't simulate")
            if self.limits.levels(seen) != self.cell.truth[copy.when]:
                volts = ", ".join(f"{v:.2f}" for v in seen.volts)
                raise CellDefectError(
                    f"the good cell gives {volts} V at {self._bits(copy.when)} after "
                    f"{self._bits(copy.first)}, not {self.cell.truth[copy.when]}"
                )

    def _decide(
        self, defects: list[Defect], pool: Executor
    ) -> list[tuple[Defect, Found]]:
        holds = [
            Copy(defect, when, when, start)
            for defect in defects
            for when in self.patterns
            for start in (0, 1)
        ]
        results = self._run(holds, pool)
        plans = {defect: self._plan(defect, results) for defect in defects}
        results.update(
            self._run(
                [
                    Copy(defect, first, when, start)
                    for defect, plan in plans.items()
                    for when, at in enumerate(plan)
                    for first in at.first
                    for start in (0, 1)
                ],
                pool,
            )
        )
        return [(d, self._classify(d, plan, results)) for d, plan in plans.items()]

    def _plan(self, defect: Defect, holds: Results) -> list[Plan]:
        cell = self.cell
        state = undriven(cell.netlist, cell.inputs, cell.outputs, defect)
        plans = []
        for when in self.patterns:
            others = [p for p in self.patterns if p != when]
            # A set-up pattern must itself drive every net that matters; when none
            # does, any that doesn't float.
            driven = [p for p in others if not state[p]]
            first = driven or [p for p in others if state[p] != FLOATS]
            own = [holds[Copy(defect, when, when, start)] for start in (0, 1)]
            if state[when]:
                floats = state[when] == FLOATS
                plans.append(Plan(floats or bool(driven), floats, first))
            elif None in own or len({self.limits.levels(s) for s in own if s}) > 1:
                plans.append(Plan(False, False, first))
            else:
                plans.append(Plan(False, False))
        return plans

    def _classify(self, defect: Defect, plans: list[Plan], results: Results) -> Found:
        found = Found()
        for when, plan in enumerate(plans):
            good = self.cell.truth[when]
            runs = {
                first: [results[Copy(defect, first, when, start)] for start in (0, 1)]
                for first in (when, *plan.first)
            }
            own = runs[when]
            if plan.floats:
                found.undecided += 1
                del runs[when]
            elif plan.needs_setup and None not in own:
                # No row, but its current and its indecision count.
                levels = {self.limits.levels(s) for s in own if s}
                found.undecided += len(levels) > 1
                found.amps = max(found.amps, *(s.amps for s in own if s))
                del runs[when]
            if any(None in pair for pair in runs.values()):
                found.failed += 1
                if not plan.needs_setup:
                    continue
            whole = {f: [s for s in pair if s] for f, pair in runs.items()}
            whole = {f: pair for f, pair in whole.items() if len(pair) == 2}
            every = [seen for pair in whole.values() for seen in pair]
            found.amps = max([found.amps, *(seen.amps for seen in every)])
            if (
                not plan.needs_setup
                and len({self.limits.levels(s) for s in every}) == 1
            ):
                level = self.limits.levels(every[0])
                if level != good:
                    found.one.append(self._row(None, when, level, every))
                continue
            for first, pair in sorted(whole.items()):
                level = self.limits.levels(pair[0])
                if level != self.limits.levels(pair[1]):
                    found.undecided += 1
                elif level != good:
                    found.two.append(self._row(first, when, level, pair))
        return found

    def _bits(self, pattern: int) -> str:
        return "".join(str(pattern >> i & 1) for i in range(len(self.cell.inputs)))

    def _row(
        self, first: int | None, when: int, level: Levels, runs: list[Seen]
    ) -> Row:
        good = self.cell.truth[when]
        then = "".join("-" if v == g else str(v) for v, g in zip(level, good))
        before = None if first is None else self._bits(first)
        return Row(self._bits(when), then, before, self.limits.near(runs))

    @staticmethod
    def _add(groups: dict[str, dict[str, Any]], defect: Defect, found: Found) -> None:
        one, two = sorted(map(str, found.one)), sorted(map(str, found.two))
        key = repr((one, two, found.shows, found.failed))
        group = groups.setdefault(
            key,
            {
                "defects": [],
                "one": one,
                "two": two,
                "shows": found.shows,
                "supply_amps": 0.0,
                **({"failed_patterns": found.failed} if found.failed else {}),
            },
        )
        group["defects"].append(str(defect))
        amps = float(f"{found.amps:.2g}")
        group["supply_amps"] = max(group["supply_amps"], amps)


def shows_count(behaviours: list[dict[str, Any]]) -> dict[str, int]:
    count: collections.Counter[str] = collections.Counter()
    for behaviour in behaviours:
        count[behaviour["shows"]] += len(behaviour["defects"])
    return dict(sorted(count.items()))
