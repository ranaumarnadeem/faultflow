"""When things happen in a tester cycle: the one timing the STIL and a waveform share.

Two speeds ([clocks] test_mhz, functional_mhz). A test cycle is one period of the test
clock: inputs change at its start, outputs are compared at 40% of it, the clocks rise at
50% and fall at 80%. A transition pattern's launch and capture run at speed, so that a
clock's launch and capture edges are one of its functional periods apart.

Where a pattern captures several domains at speeds of their own, both cycles are as long
as the slowest clock's period P. A clock of period T launches at P - T/2 and captures at
T/2: T apart, and with one speed the 50% of a test cycle. No path joins the domains (one
that did would keep them out of one capture set), so the order of their edges changes
nothing. Clocks one [clocks] group joins do have paths between them, and must have one
speed."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from faultflow.config import ClockSpeeds
from faultflow.scan.errors import ScanError
from faultflow.scan.tester_program import Cycle

PS_PER_US = 1_000_000


def in_ns(ps: int) -> str:
    """A time as STIL writes it: 100ns, 2.5ns."""
    whole, part = divmod(ps, 1000)
    return f"{whole}{f'.{part:03d}'.rstrip('0') if part else ''}ns"


@dataclass(frozen=True)
class CycleTiming:
    """A cycle's period, its compare, and each clock's edges, in ps: ``edges`` of the
    clocks that don't share ``rise`` and ``fall``."""

    period: int
    strobe: int
    rise: int
    fall: int
    edges: tuple[tuple[str, int, int], ...] = ()

    def __post_init__(self) -> None:
        for rise, fall in [(self.rise, self.fall), *(e[1:] for e in self.edges)]:
            if not 0 < self.strobe < rise < fall < self.period:
                raise ScanError(
                    "tester timing: the compare, then a clock's rise and fall, must "
                    "come in that order within the period; give a lower [clocks] "
                    "test_mhz or functional_mhz"
                )

    def of(self, clock: str) -> tuple[int, int]:
        """When a clock rises and falls."""
        for name, rise, fall in self.edges:
            if name == clock:
                return rise, fall
        return self.rise, self.fall


def _plain(period: int) -> CycleTiming:
    return CycleTiming(period, period * 2 // 5, period // 2, period * 4 // 5)


@dataclass(frozen=True)
class Timing:
    """A chip's cycles' timing at ``speeds``. ``clocks``: its scan clocks; ``groups``:
    [clocks] groups."""

    speeds: ClockSpeeds = field(default_factory=ClockSpeeds)
    clocks: tuple[str, ...] = ()
    groups: tuple[tuple[str, ...], ...] = ()

    def __post_init__(self) -> None:
        if not self.clocks:
            return
        for name, _ in self.speeds.per_clock:
            if not any(_is_of(clock, name) for clock in self.clocks):
                raise ScanError(
                    f"[clocks] functional_mhz: {name} is not a scan clock "
                    f"({', '.join(self.clocks)})"
                )
        for group in self.groups:
            speeds = {
                name: self._mhz(clock)
                for name in group
                for clock in self.clocks
                if _is_of(clock, name)
            }
            if len(set(speeds.values())) > 1:
                shown = ", ".join(f"{name} at {mhz:g}" for name, mhz in speeds.items())
                raise ScanError(
                    f"[clocks] groups pulses {' and '.join(group)} together, so they "
                    f"need one functional_mhz, not {shown}"
                )

    def _mhz(self, clock: str) -> float:
        for name, mhz in self.speeds.per_clock:
            if clock == name:
                return mhz
        for name, mhz in self.speeds.per_clock:
            if _is_of(clock, name):
                return mhz
        return self.speeds.functional_mhz

    @property
    def test(self) -> CycleTiming:
        return _plain(round(PS_PER_US / self.speeds.test_mhz))

    def at_speed(self, phase: str, pulsed: Iterable[str]) -> CycleTiming:
        """The ``launch`` or ``capture`` of a transition pattern that pulses these."""
        period = {c: round(PS_PER_US / self._mhz(c)) for c in pulsed}
        if not period:
            period = {"": round(PS_PER_US / self.speeds.functional_mhz)}
        longest, shortest = max(period.values()), min(period.values())
        if longest == shortest:
            return _plain(longest)
        edges = []
        for clock, own in sorted(period.items()):
            rise = own // 2 if phase == "capture" else longest - (own - own // 2)
            edges.append((clock, rise, rise + own * 3 // 10))
        return CycleTiming(
            longest, shortest * 2 // 5, longest // 2, longest * 4 // 5, tuple(edges)
        )

    def of_cycles(self, program: Sequence[Cycle]) -> list[CycleTiming]:
        """Each cycle's: a launch, and the capture after it, at speed."""
        timings: list[CycleTiming] = []
        launched: int | None = None
        for cycle in program:
            fast = cycle.phase == "launch" or (
                cycle.phase == "capture" and cycle.pattern == launched
            )
            pulsed = self.clocks if cycle.clocks is None else cycle.clocks
            timings.append(self.at_speed(cycle.phase, pulsed) if fast else self.test)
            launched = cycle.pattern if cycle.phase == "launch" else None
        return timings


def _is_of(clock: str, name: str) -> bool:
    """Whether a clock is the port named, or a bit of it."""
    return clock == name or clock.startswith(f"{name}[")
