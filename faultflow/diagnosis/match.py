"""The faults that explain a fail log, best first.

Every candidate is played on the full scan protocol, and what it would fail is compared
with the log bit by bit. A single fault shows on every pattern that failed, so the first
failing pattern gives the candidates. If none of them explains the whole log (two
defects, say), a failing pattern they leave unexplained gives more. They meet the next
few failing patterns one by one, which drops most of them, and what is left meets the
other patterns, failed and passed, in parallel."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from faultflow.diagnosis.fail_log import Bit, FailLog

# Candidates that don't explain the log so far, kept beside all of those that do.
KEPT = 50
# Failing patterns the candidates meet one by one.
SIEVE = 8
# Failing patterns that may give candidates.
SOURCES = 3

# What the faults of these indices would fail in a pattern.
Predict = Callable[[int, Sequence[int]], Sequence[Collection[Bit]]]
# Runs a function on each of many patterns, and gives the results in order.
Share = Callable[[Callable[[int], Any], Sequence[int]], Iterable[Any]]


@dataclass
class Suspect:
    """A candidate: the failing bits it explains, and how many it would have failed that
    passed. Those can be millions, so ``mark`` stands for which they are."""

    index: int
    explained: set[Bit] = field(default_factory=set)
    extra: int = 0
    mark: int = 0

    @property
    def rank(self) -> tuple[int, int]:
        return -len(self.explained), self.extra


@dataclass(frozen=True)
class Group:
    """Faults these patterns can't tell apart."""

    members: tuple[int, ...]
    explained: frozenset[Bit]
    extra: int

    def exact(self, log: FailLog) -> bool:
        return self.explained == log.bits and not self.extra


def _best(suspects: Collection[Suspect], failed: int) -> dict[int, Suspect]:
    """Those that explain all ``failed`` bits met and fail no other, and the next
    KEPT."""
    kept, others = [], 0
    for suspect in sorted(suspects, key=lambda s: (s.rank, s.index)):
        perfect = len(suspect.explained) == failed and not suspect.extra
        if perfect or others < KEPT:
            kept.append(suspect)
            others += not perfect
    return {suspect.index: suspect for suspect in kept}


def explain(
    log: FailLog,
    patterns: Sequence[int],
    faults: int,
    predict: Predict,
    when: Callable[[Bit], tuple[int, int, int]],
    share: Share = map,
) -> list[Group]:
    """``patterns``: the ones applied, in their order; ``when``: a bit's place in it.
    ``faults``: how many there are, by index."""
    failing = [n for n in patterns if any(bit.pattern == n for bit in log.bits)]
    observed = {n: {b for b in log.bits if b.pattern == n} for n in failing}
    end = max(when(bit) for bit in log.bits) if log.cut else None

    def seen(suspect: Suspect, bits: Collection[Bit]) -> None:
        suspect.explained |= log.bits.intersection(bits)
        extra = frozenset(
            bit
            for bit in bits
            if bit not in log.bits and (end is None or when(bit) < end)
        )
        if extra:
            suspect.extra += len(extra)
            suspect.mark ^= hash(extra)  # the patterns come in any order

    def meet(suspects: dict[int, Suspect], numbers: Sequence[int]) -> None:
        order = list(suspects)
        for found in share(lambda number: predict(number, order), numbers):
            for index, bits in zip(order, found):
                seen(suspects[index], bits)

    found: dict[int, Suspect] = {}
    source = failing[0]
    sources: list[int] = []
    for _ in range(SOURCES):
        sources.append(source)
        fresh = {}
        everyone = [i for i in range(faults) if i not in found]
        for index, bits in zip(everyone, predict(source, everyone)):
            if observed[source] & set(bits):
                fresh[index] = Suspect(index)
                seen(fresh[index], bits)
        met = len(observed[source])
        others = [n for n in failing if n != source]
        for pattern in others[:SIEVE]:
            fresh = _best(fresh.values(), met)
            meet(fresh, [pattern])
            met += len(observed[pattern])
        fresh = _best(fresh.values(), met)
        meet(fresh, others[SIEVE:])
        found = _best([*found.values(), *fresh.values()], len(log.bits))
        best = min(found.values(), key=lambda s: (s.rank, s.index), default=None)
        unexplained = log.bits - (best.explained if best else set())
        left = [n for n in failing if n not in sources and observed[n] <= unexplained]
        if not left:
            break
        source = left[0]
    passed = [n for n in patterns if n not in observed]
    meet(found, [n for n in passed if end is None or when(Bit(n, "")) < end])
    groups: dict[tuple[frozenset[Bit], int, int], list[int]] = {}
    for suspect in found.values():
        key = frozenset(suspect.explained), suspect.extra, suspect.mark
        groups.setdefault(key, []).append(suspect.index)
    return sorted(
        (Group(tuple(sorted(m)), *key[:2]) for key, m in groups.items()),
        key=lambda g: (-len(g.explained), g.extra, g.members),
    )
