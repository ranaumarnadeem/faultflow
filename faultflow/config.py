from __future__ import annotations

import difflib
import logging
import os
import re
from collections.abc import Callable, Mapping, Sequence
from configparser import ConfigParser, InterpolationError
from configparser import Error as ParserError
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any, TypeVar

from faultflow.scan.ring_generator import (
    default_ring_width,
    default_warmup,
    lookup_polynomial,
)

FAULTFLOW_WORKSPACE = ".faultflow"

SKY130_CELL_LIB = Path("cells/sky130/sky130_fd_sc_hd.json")
SKY130_LIBERTY = Path("cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib")
SKY130_VERILOG_MODELS = Path("cells/sky130/sky130_fd_sc_hd.v")

log = logging.getLogger(__name__)

BENCHMARK_SYNTH_ROOTS = (
    Path("tests/benchmarks/iscas85/synth"),
    Path("tests/benchmarks/iscas89/synth"),
)


# [design] netlist where the config sets none: the file of that name, else a benchmark
# or an earlier synthesis of the top module (Runner._find_netlist).
DEFAULT_NETLIST = Path("design.json")


def benchmark_synth_json(top: str) -> list[Path]:
    return [root / f"{top}.json" for root in BENCHMARK_SYNTH_ROOTS]


def benchmark_synth_bench(top: str) -> list[Path]:
    return [root / f"{top}.bench" for root in BENCHMARK_SYNTH_ROOTS]


def benchmark_synth_test(top: str) -> list[Path]:
    return [root / f"{top}atpg.test" for root in BENCHMARK_SYNTH_ROOTS]


def benchmark_synth_gate_verilog(top: str) -> list[Path]:
    names = (f"{top}_gate.v", f"{top}_synth.v", f"{top}.nl.v", f"{top}.cut.v")
    return [root / name for root in BENCHMARK_SYNTH_ROOTS for name in names]


class ConfigError(RuntimeError):
    pass


def parse_bool_value(value: str, key: str = "boolean") -> bool:
    normalized = value.strip().lower()
    if normalized in {"1", "yes", "true", "on"}:
        return True
    if normalized in {"0", "no", "false", "off"}:
        return False
    raise ConfigError(f"{key} must be one of true/false, 1/0, yes/no, or on/off")


def parse_timeout_schedule(value: str, fallback: int) -> list[int]:
    """Parse the escalating SAT-timeout schedule string into a list of seconds.

    The schedule is a comma-separated list of positive integers, smallest first
    (e.g. ``"2,10,60"``): a fault is first attempted with the smallest timeout
    and only escalates to a longer one if it times out. An empty string means
    "no schedule" and yields a single tier equal to ``fallback`` (the plain
    ``sat_timeout_seconds``), which reproduces the original fixed-timeout
    behaviour exactly.
    """
    text = value.strip()
    if not text:
        return [fallback]
    tiers: list[int] = []
    for token in text.split(","):
        token = token.strip()
        try:
            seconds = int(token)
        except ValueError:
            raise ConfigError(
                f"sat_timeout_schedule entries must be integers, got {token!r}"
            )
        if seconds < 1:
            raise ConfigError(
                f"sat_timeout_schedule entries must be >= 1 second, got {seconds}"
            )
        if tiers and seconds <= tiers[-1]:
            # The escalation loop retries a timed-out fault at the NEXT tier;
            # a shorter or equal follow-up budget can never resolve anything
            # the previous tier could not (the solve is deterministic), so an
            # out-of-order schedule silently wastes the whole retry budget.
            raise ConfigError(
                "sat_timeout_schedule must be strictly increasing "
                f"(smallest first): got {seconds} after {tiers[-1]}"
            )
        tiers.append(seconds)
    return tiers


# The default SAT tiers: conflict caps, so a run gives the same patterns under
# any load. Measured 2026-11-27/28 on picorv32a (docs/plans/abort_limits.md):
# the 1,000,000 tier proves redundant the faults every 100,000-capped schedule
# (the old wall clock's included) leaves aborted.
DEFAULT_SAT_CONFLICT_SCHEDULE = "10000,100000,1000000"

# The keys that tune the wall-clock schedule; set explicitly, they select it.
WALL_CLOCK_SAT_KEYS = ("sat_timeout_schedule", "sat_conflict_limit")


def parse_conflict_schedule(value: str) -> list[int]:
    """Parse ``[atpg] sat_conflict_schedule`` into a list of conflict caps.

    A comma-separated list of positive integers, smallest first (e.g.
    ``"2000,20000,200000"``): each tier stops a SAT solve after that many CaDiCaL
    conflicts, so where a solve aborts does not depend on machine load. An empty
    string means "off" (the wall-clock ``sat_timeout_schedule`` applies).
    """
    text = value.strip()
    if not text:
        return []
    caps: list[int] = []
    for token in text.split(","):
        token = token.strip()
        try:
            conflicts = int(token)
        except ValueError:
            raise ConfigError(
                f"sat_conflict_schedule entries must be integers, got {token!r}"
            )
        if conflicts < 1:
            raise ConfigError(
                f"sat_conflict_schedule entries must be >= 1 conflict, got {conflicts}"
            )
        if caps and conflicts <= caps[-1]:
            # A conflict-capped solve is deterministic: an equal or smaller next
            # cap can never resolve what the previous one could not.
            raise ConfigError(
                "sat_conflict_schedule must be strictly increasing "
                f"(smallest first): got {conflicts} after {caps[-1]}"
            )
        caps.append(conflicts)
    return caps


def resolve_conflict_schedule(
    current: str, explicit: str | None, wall_keys: Sequence[str]
) -> str:
    """The ``sat_conflict_schedule`` a run uses, given what was set explicitly.

    `explicit` is the schedule the user set (None: not set; empty: off) and
    `wall_keys` the wall-clock keys (WALL_CLOCK_SAT_KEYS) they set. An explicit
    schedule wins, and a wall-clock key beside a non-empty one is a contradiction;
    a wall-clock key alone selects the wall clock (an existing config that tunes
    it runs as it did before the conflict schedule became the default); with
    neither, `current` stands (the default, or what a loaded config chose).
    """
    if explicit is not None:
        if parse_conflict_schedule(explicit) and wall_keys:
            raise ConfigError(
                f"[atpg] {wall_keys[0]} doesn't apply with sat_conflict_schedule "
                "(each tier is a conflict cap under sat_ceiling_seconds): "
                "set one or the other"
            )
        return explicit.strip()
    if wall_keys:
        return ""
    return current


@dataclass(frozen=True)
class SatTier:
    """One SAT escalation tier: the CaDiCaL conflict cap and the wall-clock limit
    (seconds) every solve at this tier runs under."""

    conflicts: int
    seconds: int


def sat_tiers(atpg: AtpgConfig) -> list[SatTier]:
    """The escalation tiers a progressive ATPG loop solves each fault at.

    With ``sat_conflict_schedule`` (the default) the tiers are its conflict caps,
    each under the ``sat_ceiling_seconds`` wall-clock backstop: reproducible under
    any load as long as the backstop never fires. Empty, the wall-clock tiers: the
    fixed ``sat_conflict_limit`` beside each ``sat_timeout_schedule`` entry.
    """
    caps = parse_conflict_schedule(atpg.sat_conflict_schedule)
    if caps:
        return [SatTier(conflicts=c, seconds=atpg.sat_ceiling_seconds) for c in caps]
    return [
        SatTier(conflicts=atpg.sat_conflict_limit, seconds=s)
        for s in parse_timeout_schedule(
            atpg.sat_timeout_schedule, atpg.sat_timeout_seconds
        )
    ]


def interleave_easy_hard(sorted_items: list, workers: int, easy_reserve: int) -> list:
    """Reorder a sorted fault list for mixed easy/hard parallel submission.

    ``sorted_items`` must be sorted easy→hard (e.g. by ``(is_reconv, cone_size)``
    ascending).  When ``workers >= 4`` and ``easy_reserve > 0``, each chunk of
    ``workers`` items in the returned list contains ``easy_reserve`` items from
    the front (easy/small-cone) and ``workers - easy_reserve`` items from the
    back (hard/reconvergent).  The executor then always has a mix of fast and
    slow faults running concurrently — easy slots free up quickly and are
    refilled from the remaining easy pool, while hard slots stay busy for
    their full SAT budget.

    Returns the input list unchanged when workers < 4, easy_reserve <= 0, or
    easy_reserve >= workers (degenerate cases that collapse to a single queue).
    """
    n = len(sorted_items)
    if n == 0 or workers < 4 or easy_reserve <= 0 or easy_reserve >= workers:
        return list(sorted_items)

    result: list = []
    front = 0
    back = n - 1
    hard_per_chunk = workers - easy_reserve

    while front <= back:
        easy_chunk: list = []
        while len(easy_chunk) < easy_reserve and front <= back:
            easy_chunk.append(sorted_items[front])
            front += 1
        # Pull hard items from the back; hardest (highest index) submitted first
        # so they start as early as possible within the worker pool.
        hard_chunk: list = []
        while len(hard_chunk) < hard_per_chunk and back >= front:
            hard_chunk.append(sorted_items[back])
            back -= 1
        result.extend(easy_chunk)
        result.extend(hard_chunk)

    return result


def _bool(parser: ConfigParser, section: str, key: str, default: bool) -> bool:
    if not parser.has_option(section, key):
        return default
    return parse_bool_value(parser.get(section, key), key)


_N = TypeVar("_N", int, float)


def _number(
    parser: ConfigParser, section: str, key: str, number: Callable[[str], _N], what: str
) -> _N:
    value = parser.get(section, key)
    try:
        return number(value)
    except ValueError:
        raise ConfigError(f"[{section}] {key} must be {what}, got '{value}'") from None


def _float(parser: ConfigParser, section: str, key: str, default: float) -> float:
    if not parser.has_option(section, key):
        return default
    return _number(parser, section, key, float, "a number")


def _int(parser: ConfigParser, section: str, key: str, default: int) -> int:
    if not parser.has_option(section, key):
        return default
    return _number(parser, section, key, int, "an integer")


def _optional_int(parser: ConfigParser, section: str, key: str) -> int | None:
    if not parser.get(section, key, fallback="").strip():
        return None
    return _number(parser, section, key, int, "an integer")


def _port_name(
    parser: ConfigParser, section: str, key: str, default: str, *, bit: bool = False
) -> str:
    """A port's name; with `bit`, a bit of a bus ("name[i]") too."""
    name = parser.get(section, key, fallback=default).strip()
    index = r"(\[[0-9]+\])?" if bit else ""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*" + index, name):
        raise ConfigError(f"[{section}] {key} must be a port name: {name!r}")
    return name


def _channel_port(parser: ConfigParser, section: str, default: str) -> str:
    return _port_name(parser, section, "channel_port", default)


def _setup_path(parser: ConfigParser, section: str, key: str) -> Path | None:
    """A test setup program's file, which must hold one (scan.setup), or None."""
    path = _optional_path(parser, section, key)
    if path is not None:
        from faultflow.scan.errors import ScanError
        from faultflow.scan.setup import load_setup

        try:
            load_setup(path)
        except ScanError as exc:
            raise ConfigError(str(exc)) from exc
    return path


def _compression_config(parser: ConfigParser) -> "CompressionConfig":
    cfg = CompressionConfig(
        enabled=_bool(parser, "compression", "enabled", False),
        channels=_int(parser, "compression", "channels", 8),
        scan_enable=parser.get("compression", "scan_enable", fallback=""),
        clock=parser.get("compression", "clock", fallback=""),
        channel_port=_channel_port(parser, "compression", "tdi"),
        ring_width=_optional_int(parser, "compression", "ring_width"),
        warmup=_optional_int(parser, "compression", "warmup"),
        bypass=_bool(parser, "compression", "bypass", False),
        # A bit of a bus where it is a shared pin ([scan] share_scan_in).
        bypass_port=_port_name(
            parser, "compression", "bypass_port", "comp_bypass", bit=True
        ),
        bypass_setup=_setup_path(parser, "compression", "bypass_setup"),
    )
    if cfg.enabled:
        if not 1 <= cfg.channels <= 64:
            raise ConfigError(
                f"[compression] channels must be 1 to 64, got {cfg.channels}"
            )
        if cfg.ring_width is not None:
            try:
                lookup_polynomial(cfg.ring_width)
            except ValueError as exc:
                raise ConfigError(f"[compression] ring_width: {exc}") from exc
            if cfg.ring_width < cfg.channels:
                raise ConfigError(
                    f"[compression] ring_width {cfg.ring_width} is narrower than "
                    f"its {cfg.channels} channels"
                )
        if cfg.warmup is not None and cfg.warmup < 1:
            raise ConfigError("[compression] warmup must be at least 1")
    return cfg


def _compaction_config(parser: ConfigParser) -> "CompactionConfig":
    cfg = CompactionConfig(
        enabled=_bool(parser, "compaction", "enabled", False),
        channels=_int(parser, "compaction", "channels", 8),
        channel_port=_channel_port(parser, "compaction", "tdo"),
        bypass=_bool(parser, "compaction", "bypass", False),
    )
    if cfg.enabled and cfg.channels <= 0:
        raise ConfigError("[compaction] channels must be positive")
    return cfg


# [fault_model] model: one test set for both fault models (faultflow.scan.combined).
BOTH_MODELS = "stuck_at,transition"
FAULT_MODELS = ("stuck_at", "transition", BOTH_MODELS)


@dataclass(frozen=True)
class FaultModelConfig:
    # One of FAULT_MODELS. With both, collapsing is the stuck-at list's alone.
    model: str = "stuck_at"
    launch: str = "loc"
    collapsing: bool = True
    include_clock_faults: bool = False
    include_reset_faults: bool = False
    # The coverage credit of a fault the X engine ([simulation] engine = x) only
    # possibly detected -- the good output known, the faulty one unknown -- in
    # percent of a detection. 50 is the usual vendor convention.
    possible_credit: float = 50.0


ENGINES = ("two_valued", "x")


@dataclass(frozen=True)
class SimulationConfig:
    unsupported_cells: str = "fail"
    # two_valued: the 0/1 engine. x: the X engine (0/1/X): an x or z bit of the
    # netlist is unknown, a fault seen only through an unknown is possibly
    # detected ([fault_model] possible_credit).
    engine: str = "two_valued"
    verify: bool = False
    verify_tool: str = "iverilog"
    # Sky130 behavioral models are `ifdef USE_POWER_PINS`-gated: the default (this
    # flag false) branch has no VPWR/VGND ports at all (implicit supply1/supply0
    # nets), which is what every model in cells/sky130/*.v uses out of the box, so
    # the verify testbench needs no power-pin wiring by default. When a selected
    # model set genuinely requires the power-pins variant, this drives VPWR=1 /
    # VGND=0 in the generated testbench and passes -DUSE_POWER_PINS to iverilog.
    verify_use_power_pins: bool = False
    # Threads used to parallelize fault GRADING (the dominant ATPG cost). 0 = auto
    # (cpu_count - 2, min 1; the default); 1 is serial; N uses N threads. Each
    # thread owns its SimState over the shared immutable graph; the detected-set
    # merge and the single SQLite writer stay on the calling thread, so coverage
    # is bit-identical for any value. See resolve_sim_threads().
    sim_threads: int = 0

    @property
    def graph_policy(self) -> str:
        """The policy string the core builds a netlist's graph by: the
        unsupported-cell policy, plus "+x" for the X engine's graph
        (src/core/ir/graph_policy.hpp)."""
        return self.unsupported_cells + ("+x" if self.engine == "x" else "")


def resolve_sim_threads(sim_threads: int) -> int:
    """Resolve a configured sim_threads value to a concrete worker count.

    1 (or any positive N) is taken literally; 0 means auto-detect, leaving two
    logical CPUs as headroom for the main loop / SAT waves, and at most
    FAULTFLOW_MAX_THREADS when that is set (a shared machine, or test workers
    running side by side). Always >= 1.
    """
    if sim_threads > 0:
        return sim_threads
    auto = max(1, (os.cpu_count() or 1) - 2)
    cap = os.environ.get("FAULTFLOW_MAX_THREADS", "").strip()
    if not cap:
        return auto
    try:
        limit = int(cap)
    except ValueError:
        limit = 0
    if limit < 1:
        raise ConfigError(
            f"FAULTFLOW_MAX_THREADS={cap!r} isn't a thread count: give 1 or more"
        )
    return min(auto, limit)


@dataclass(frozen=True)
class AtpgConfig:
    tool: str = "native"
    mode: str = "comb"
    output: Path = Path("patterns.test")
    random_vectors: int = 64
    # During each round's random-vector phase, stop grading further random
    # vectors and switch straight to SAT once fault coverage reaches this
    # percent -- or when all random_vectors are graded, whichever comes first.
    # This avoids burning time on random fill past the point where the easy
    # faults are already covered (SAT then targets the hard remainder). 0.0
    # disables the early switch (always grade the full random_vectors budget);
    # 100.0 only switches at full coverage (effectively the same).
    random_stop_coverage: float = 85.0
    # When true, stop after grading the random-fill batch (or hitting
    # random_stop_coverage early) and never dispatch SAT for the remainder --
    # a deliberately incomplete "pure random" terminal mode for methodology
    # comparisons against tools that only ever do random simulation.
    random_only: bool = False
    sat_conflict_limit: int = 100000
    max_rounds: int = 20
    sat_timeout_seconds: int = 10
    # Escalating per-fault SAT timeout. Empty string keeps the single fixed
    # sat_timeout_seconds (original behaviour). A comma-separated list like
    # "2,10,60" attempts each fault at the smallest timeout first and only
    # escalates a fault that times out, so easy faults clear fast and long
    # budgets are reserved for hard ones. Parsed by parse_timeout_schedule().
    sat_timeout_schedule: str = "2,10,60"
    # Reproducible SAT abort limits (the default). A comma-separated list of
    # CaDiCaL conflict caps replaces the wall-clock schedule above (and
    # sat_conflict_limit): where a solve stops doesn't depend on machine load, so
    # a run gives the same patterns every time. Empty selects the wall clock, as
    # does setting sat_timeout_schedule or sat_conflict_limit in a config
    # (resolve_conflict_schedule). Parsed by parse_conflict_schedule(); see
    # sat_tiers().
    sat_conflict_schedule: str = DEFAULT_SAT_CONFLICT_SCHEDULE
    # With sat_conflict_schedule, the wall-clock backstop per solve, only against
    # a pathological solve. A solve it stops depends on load again: the run warns.
    sat_ceiling_seconds: int = 300
    compaction: str = "reverse"
    # When true, an accepted+verified SAT pattern is fault-simulated against ALL
    # remaining undetected faults this round (dropping fortuitous detections),
    # not just its target fault. Coverage-identical; cuts SAT calls + raw vectors.
    fault_drop_sat: bool = True
    # When true, restrict each combinational stuck-at per-fault CNF to the fault's
    # cone of influence (provably verdict-equivalent; cuts SAT time). Applies to
    # the FUNCTIONAL stuck-at path only for now.
    cone_restrict: bool = True
    # When true, use the incremental fan-in cones (IFC) stuck-at solver: encode one
    # reached observable's cone at a time instead of the whole cone up front
    # (verdict-equivalent; cuts CNF-generation time on large designs). FUNCTIONAL
    # stuck-at path only. Verdict-identical like cone_restrict, so it has no resume
    # fingerprint column.
    incremental_sat: bool = False
    # Dynamic compaction (compaction=dynamic): number of secondary-fault packing
    # orders to try, keeping the fewest-vector result (PO-DTC). 1 = single order.
    pack_orders: int = 1
    # Order faults by ascending cone size (smallest structural cone first) so the
    # quickest SAT calls happen first and detect more faults incidentally early.
    # False keeps the original database (enumeration) order. Coverage-identical.
    order_by_cone_size: bool = True
    # Parallel SAT-ATPG worker processes (forked): each runs one fault's solve
    # at a time, and the coordinator alone writes the DB. 1 or less is serial
    # (there is no auto-detect); fault simulation threads are
    # [simulation] sim_threads.
    workers: int = 1
    # Run OT structural reconvergence analysis before ATPG (requires opentest on PATH).
    # Reconvergent-site faults are sorted last and skip the smallest SAT tier.
    # Ordering only: redundancy is still decided by SAT alone.
    # Falls back silently when opentest is unavailable.
    preflight: bool = True
    # PDK tech tag passed to opentest _preflight. Empty string = auto-detect from
    # the cell_lib path (sky130 unless the path contains "osu035" or "osu").
    preflight_tech: str = ""
    # When workers >= 4 and this is > 0, each parallel submission wave reserves
    # this many slots for easy faults (small-cone / non-reconvergent, from the
    # front of the sorted list) while the remaining workers - easy_fault_reserve
    # slots run hard faults (large-cone / reconvergent, from the back). This
    # keeps fast and slow faults running concurrently so easy slots cycle
    # quickly while hard slots use their full timeout budget. Has no effect
    # when workers < 4 or easy_fault_reserve <= 0 (degenerate: all one queue).
    easy_fault_reserve: int = 2


@dataclass(frozen=True)
class ReportConfig:
    output: Path = Path("coverage.rpt")
    threshold: float = 95.0
    # What view-wave opens a waveform with; "": gtkwave, or surfer.
    wave_viewer: str = ""


@dataclass(frozen=True)
class ScanConfig:
    chains: int = 1
    max_chain_length: int | None = None
    scan_in: str = "scan_in"
    scan_out: str = "scan_out"
    scan_enable: str = "scan_en"
    run_techmap: bool = True
    # The test-mode input ff.py scan reads a falling-edge flop's clock through
    # (faultflow.scan.stitch, test-mode clock inversion): 1 in every scan test, 0
    # in function. Added only where such a flop is scanned; an input of the
    # design's name is used as is.
    test_mode_port: str = "scan_test_mode"
    # Scan on functional pins (faultflow.scan.sharing): input pin bits loading the
    # chains, output pin bits unloading them (chain 0 first), and an input pin bit as
    # the scan enable, gated with test_mode_port.
    share_scan_in: tuple[str, ...] = ()
    share_scan_out: tuple[str, ...] = ()
    share_scan_enable: str = ""
    # Flops left out of scan on purpose (instance-name globs) -- a JTAG TAP and its
    # IJTAG network, tested through TCK instead -- and inputs held at a constant in
    # every scan pattern (e.g. trst_n:0 keeping the TAP in reset).
    nonscan_cells: tuple[str, ...] = ()
    hold: tuple[tuple[str, int], ...] = ()
    # A scan flop whose clear or preset isn't held inactive during shift
    # (scan.shift_controls): scan-check fails ("fail"), or passes with a warning
    # ("warn": the user has checked those resets).
    shift_controls: str = "fail"
    # The IEEE 1500 wrapper's chains (faultflow.wrap): None, as many as keep each
    # no longer than the longest core chain.
    wrapper_chains: int | None = None
    # The test setup program applied before every scan pattern
    # (faultflow.scan.setup): a JSON file, checked when the config loads. None.
    test_setup: Path | None = None
    # The test instruments' flops -- a JTAG TAP, the IJTAG network -- are scan
    # flops on purpose (autombist-generate / mbist-insert --scan-tap). They are
    # tested through TCK by ff.py jtag; scan ATPG grading them is the opt-in.
    scan_test_access: bool = False
    # The engine the golden gate (faultflow.scan.verify) replays each candidate's
    # full scan protocol on, fault-free: "bit_parallel" (the default) or "scalar"
    # (the GoldenRefSim oracle, about 3x slower). Both give the same outputs and
    # unloads (shown on 20,707 candidates over genericfir_small, boxcar and
    # picorv32a, stuck-at/LOC/LOS, and the test suite), so results don't change.
    golden_engine: str = "bit_parallel"


@dataclass(frozen=True)
class CompressionConfig:
    """Scan test-pattern compression (the continuous-flow decompressor: a ring
    generator that takes ``channels`` channel bits on every shift, and a phase
    shifter, ``faultflow.scan.compression``). ``channels`` is the width of the
    channel input bus, 1 to 64; ``ring_width`` the ring's stages, one of the curated
    widths in ``faultflow.scan.ring_generator.PRIMITIVE_POLYNOMIALS`` at least as
    wide as the channels (default: the smallest at least twice the channels);
    ``warmup`` the shifts a load takes beyond the longest chain's (default: enough
    for a channel bit to reach every ring stage). All are validated at config-load
    time, not deferred to insertion. ``scan_enable``/``clock``
    empty means "reuse the design's existing scan-enable/clock port names"
    (``ScanConfig.scan_enable`` / the design's declared ``ClockSpec.port``).
    ``channel_port`` names the external channel input bus; it can't be a port of
    the design.
    """

    enabled: bool = False
    channels: int = 8
    scan_enable: str = ""
    clock: str = ""
    channel_port: str = "tdi"
    ring_width: int | None = None
    warmup: int | None = None
    # A bypass pin ``bypass_port`` (a new input of the composed chip): while 1, every
    # chain loads from a plain input port of its own, the decompressor out of the way.
    # Or an output port of the scanned core: a control behind the TAP (mbist-insert's
    # ``export``), which ``bypass_setup`` -- a test setup program -- sets to 1.
    bypass: bool = False
    bypass_port: str = "comp_bypass"
    bypass_setup: Path | None = None

    @property
    def effective_ring_width(self) -> int:
        """The ring's stages: ``ring_width``, else the default for the channels."""
        if self.ring_width is not None:
            return self.ring_width
        return default_ring_width(self.channels)

    @property
    def effective_warmup(self) -> int:
        """The warm-up shifts: ``warmup``, else the default for the ring."""
        if self.warmup is not None:
            return self.warmup
        return default_warmup(self.effective_ring_width, self.channels)


@dataclass(frozen=True)
class CompactionConfig:
    """Scan test-response compaction (static XOR-tree space compactor,
    ``faultflow.scan.compaction``). ``channels`` is the number of external
    compacted output channels -- independent of ``[compression]``'s channel
    count, since a design can decompress its inputs without compacting its
    outputs, or vice versa. ``channel_port`` names the compacted output bus; it
    can't be a port of the design.
    """

    enabled: bool = False
    channels: int = 8
    channel_port: str = "tdo"
    # Every chain's end is also a plain output port (the compactor out of the way),
    # with ``[compression] bypass`` too.
    bypass: bool = False


@dataclass(frozen=True)
class ClockSpec:
    """A declared scan clock (`add_clock` / `[clocks] ports`).

    ``off_state`` is the level the clock idles at between pulses (0: idles low,
    pulses high; 1: idles high, pulses low). ``ff.py scan`` records it in the
    scan manifest; the protocol, the STIL and the tester program apply it. A
    design with more than one scan clock must declare each
    (scan/clocks.py: resolve_declared_clocks).
    """

    port: str
    off_state: int = 0


@dataclass(frozen=True)
class ClockSpeeds:
    """How fast a tester runs the clocks, in MHz (``[clocks]``): ``test_mhz`` while the
    chains shift, and ``functional_mhz`` between a transition pattern's launch and
    capture, ``per_clock`` where a clock has its own. They set times in the STIL and in
    waveforms, and change no pattern and no coverage: not fingerprinted."""

    test_mhz: float = 10.0
    functional_mhz: float = 100.0
    per_clock: tuple[tuple[str, float], ...] = ()


@dataclass(frozen=True)
class JtagConfig:
    """``ff.py jtag`` ([jtag]): grading the scan campaign's faults with a JTAG
    network-integrity program played through the TAP and compared at TDO. The TAP
    ports; ``hold``, what to hold other inputs at (overriding the defaults the
    X-isolation proof settles); ``program``, a warptap-tck-program file, else one is
    built from the [autombist] manifest with warptap; the TAP's IR width and IDCODE
    (``None``: no IDCODE register; ``idcode_given``: set in the file, where a
    manifest that records the TAP's IDCODE otherwise wins); the program's sentinel
    ``margin``; and whether to test every unimplemented opcode. ``mbist_program``:
    the BIST run to grade with it (the X engine only), else the one the manifest
    names. Report-only: not fingerprinted -- a JTAG grade keys itself to its
    program, ports, holds and netlist."""

    tck: str = "tck"
    tms: str = "tms"
    tdi: str = "tdi"
    trst_n: str = "trst_n"
    tdo: str = "tdo"
    hold: tuple[tuple[str, int], ...] = ()
    program: Path | None = None
    mbist_program: Path | None = None
    ir_width: int = 4
    idcode: int | None = 0x1A5A5003
    idcode_given: bool = False
    margin: int = 8
    exhaustive_opcodes: bool = True


@dataclass(frozen=True)
class WspConfig:
    """``ff.py wsp`` ([wsp]): the integrity program the faults a block's scan test
    leaves to its IEEE 1500 WSP are graded with. ``program``: a
    warptap-wsp-program file; else warptap builds one from the wrapper's ICL (the
    program's sentinel ``margin``, and whether to test every code of the WIR, not only
    the instructions' own). Report-only: not fingerprinted -- a WSP grade keys itself
    to its program and netlist."""

    program: Path | None = None
    margin: int = 8
    exhaustive_opcodes: bool = True


@dataclass(frozen=True)
class WrapConfig:
    """``[wrap]``: the IEEE 1500 wrapper ``ff.py wrap`` puts on the design's ports
    (``faultflow.wrap``); ``enabled``: ``ff.py scan`` puts it on before inserting
    scan. ``clock``: the port the wrapper's flops run on ("": the
    design's one clock; a block without flops gets it as a new input). The two mode
    pins it adds; ``exclude``, port or "port[bit]" globs it leaves unwrapped; and
    ``control``, how the mode is set: "pins", the two mode pins, or "wsp", an IEEE
    1500 wrapper serial port's instruction (faultflow.wrap.wsp; the wrapper then
    runs on its WRCK, so ``clock`` stays empty). ``extest_instruction``, with a
    WSP: the instruction EXTEST runs in -- WP_EXTEST, the wrapper chains shifted on
    their own ports, or WS_EXTEST, the boundary register shifted from WSI to WSO
    (faultflow.wrap.serial). ``wir_reset``, with a WSP: WRSTN clears the WIR's shift
    stage too, not only its update stage -- what a WSP behind a SoC's TAP needs, its
    WIR then read through TDO from a known state."""

    enabled: bool = False
    clock: str = ""
    intest_pin: str = "wbr_intest"
    extest_pin: str = "wbr_extest"
    exclude: tuple[str, ...] = ()
    control: str = "pins"
    extest_instruction: str = "WP_EXTEST"
    wir_reset: bool = False


@dataclass(frozen=True)
class ToolsConfig:
    """The programs to run, by path; empty: the one on PATH (external_tools)."""

    yosys: str = ""
    iverilog: str = ""
    vvp: str = ""
    opentest: str = ""
    autombist: str = ""
    nl2bench: str = ""
    quaigh: str = ""
    ngspice: str = ""
    xyce: str = ""
    openvaf: str = ""


@dataclass(frozen=True)
class TestpointConfig:
    opentest: Path = Path("opentest")
    metric: str = "scoap"
    threshold: int = 50
    max_points: int = 10


@dataclass(frozen=True)
class FaultflowConfig:
    path: Path
    top: str
    netlist: Path
    cell_lib: Path
    liberty: Path | None
    verilog_models: Path | None
    yosys_ver: str
    fault_model: FaultModelConfig
    simulation: SimulationConfig
    atpg: AtpgConfig
    report: ReportConfig
    scan: ScanConfig
    compression: CompressionConfig = CompressionConfig()
    compaction: CompactionConfig = CompactionConfig()
    # [design] output_root: the campaign's outputs go to <output_root>/<top>.
    output_root: Path = Path("output")
    clocks: tuple[ClockSpec, ...] = ()
    # [clocks] groups: clocks a tester pulses together, at speed -- one domain to
    # the transition test (scan.domain_reach).
    clock_groups: tuple[tuple[str, ...], ...] = ()
    clock_speeds: ClockSpeeds = ClockSpeeds()
    blackbox_instances: tuple[str, ...] = ()
    # [blackbox] output_value: (instance, value) for each listed instance --
    # what its outputs hold during a scan test. "x" (the default): unknown,
    # so every observation point they reach is masked (scan.x_mask). "0": the
    # design guarantees 0, e.g. gated in test mode.
    blackbox_output_values: tuple[tuple[str, str], ...] = ()
    # Not read from the file: the cells a scan run's netlist has that
    # unsupported_cells = blackbox leaves out (missing from the cell map, or
    # mapped "unsupported"), set by the run itself. Their outputs are unknown:
    # the scan test models them like [blackbox] instances whose outputs are
    # "x" (scan_boundary_instances), while every load of the netlist keeps
    # them out of the model and their nets excluded (Policy 1/3).
    unknown_cells: tuple[str, ...] = ()
    testpoint: TestpointConfig = TestpointConfig()
    tools: ToolsConfig = ToolsConfig()
    # IEEE 1500 wrapper test mode: "functional" | "intest" | "extest". INTEST and
    # EXTEST hold the wrapper's mode pins in a scan test of the wrapped block
    # (faultflow.wrap), so they are distinct runs (part of the fingerprint).
    test_mode: str = "functional"
    # Not read from the file: a scan run through the compression bypass (ff.py sim
    # --scan --bypass), whose patterns load and unload the chains through plain pins
    # (faultflow.scan.bypass). A campaign of its own (part of the fingerprint).
    scan_bypass: bool = False
    wrap: WrapConfig = WrapConfig()
    # [autombist] manifest: the autoMBIST instance manifest the netlist was
    # built from (ff.py autombist-generate). The coverage report then breaks
    # coverage down by instance category. Report-only: not fingerprinted.
    autombist_manifest: Path | None = None
    jtag: JtagConfig = JtagConfig()
    wsp: WspConfig = WspConfig()
    # [design] pdk / std_cell_library: the PDK and standard-cell library the design
    # is on (faultflow.pdk.resolve); empty for the shipped Sky130 HD map.
    pdk: str = ""
    std_cell_library: str = ""
    pdk_root: Path | None = None
    # Cells synthesis must not use: those the library's generated cell map doesn't
    # model, and [design] dont_use's globs.
    dont_use: tuple[str, ...] = ()
    # [design] extra_libraries: more libraries of the PDK the design instantiates
    # cells of (Sky130 hvl's level shifters and flops beside hd), each at its
    # nominal corner. Synthesis maps onto std_cell_library alone; cell_lib and
    # verilog_models cover them all (faultflow.pdk.resolve.combine_libraries).
    extra_libraries: tuple[str, ...] = ()
    # Every Liberty file of the design's libraries, which synthesis reads as cell
    # libraries (for the cells the design instantiates): empty for just `liberty`.
    liberty_files: tuple[Path, ...] = ()

    @property
    def synthesis_libraries(self) -> tuple[Path, ...]:
        """The Liberty files synthesis reads as cell libraries."""
        if self.liberty_files:
            return self.liberty_files
        return (self.liberty,) if self.liberty is not None else ()

    @property
    def blackbox_x_instances(self) -> tuple[str, ...]:
        """The blackbox instances whose outputs are unknown in a scan test, the
        unknown cells among them."""
        values = dict(self.blackbox_output_values)
        listed = tuple(i for i in self.blackbox_instances if values.get(i, "x") == "x")
        return listed + tuple(i for i in self.unknown_cells if i not in listed)

    @property
    def scan_boundary_instances(self) -> tuple[str, ...]:
        """The cells a scan test models opaque: the [blackbox] instances and
        the unknown cells."""
        return self.blackbox_instances + tuple(
            i for i in self.unknown_cells if i not in self.blackbox_instances
        )

    @property
    def output_dir(self) -> Path:
        return self.output_root / self.top

    @property
    def workspace_dir(self) -> Path:
        return self.output_dir / FAULTFLOW_WORKSPACE

    @property
    def db_path(self) -> Path:
        return self.workspace_dir / "faultflow.sqlite"

    @property
    def logs_dir(self) -> Path:
        return self.workspace_dir / "logs"

    @property
    def manifests_dir(self) -> Path:
        return self.workspace_dir / "manifests"

    @property
    def intermediate_dir(self) -> Path:
        return self.workspace_dir / "intermediate"

    @property
    def verification_dir(self) -> Path:
        return self.workspace_dir / "verification"

    @property
    def generated_scripts_dir(self) -> Path:
        return self.workspace_dir / "generated_scripts"

    @property
    def scan_json_path(self) -> Path:
        return self.output_dir / f"{self.top}_scan.json"

    @property
    def scan_verilog_path(self) -> Path:
        return self.output_dir / f"{self.top}_scan.v"

    @property
    def scan_report_path(self) -> Path:
        return self.output_dir / "scan.rpt"

    @property
    def scan_manifest_path(self) -> Path:
        return self.manifests_dir / "scan_manifest.json"

    @property
    def coverage_report_path(self) -> Path:
        if self.report.output.is_absolute():
            return self.report.output
        if self.report.output.parent == Path("."):
            return self.output_dir / self.report.output.name
        return self.report.output

    @property
    def coverage_json_path(self) -> Path:
        return self.intermediate_dir / "coverage_report.json"

    @property
    def patterns_path(self) -> Path:
        path = self.atpg.output
        if path.is_absolute():
            return path
        if path.parent == Path("."):
            return self.output_dir / path.name
        return path

    def ensure_workspace(self) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        for directory in (
            self.logs_dir,
            self.manifests_dir,
            self.intermediate_dir,
            self.verification_dir,
            self.generated_scripts_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)


LEGACY_SCAN_DB_NAME = "faultflow_scan.sqlite"


def _path(parser: ConfigParser, section: str, key: str, default: str) -> Path:
    return Path(parser.get(section, key, fallback=default))


def _optional_path(parser: ConfigParser, section: str, key: str) -> Path | None:
    value = parser.get(section, key, fallback="").strip()
    return Path(value) if value else None


def _parse_clocks(parser: ConfigParser) -> tuple[ClockSpec, ...]:
    if not parser.has_section("clocks"):
        return ()

    ports_raw = parser.get("clocks", "ports", fallback="").strip()
    if not ports_raw:
        return ()

    ports = [p.strip() for p in ports_raw.split(",") if p.strip()]

    seen: set[str] = set()
    for p in ports:
        if p in seen:
            raise ConfigError(f"[clocks] duplicate port '{p}'")
        seen.add(p)

    off_states: dict[str, int] = {}
    off_raw = parser.get("clocks", "off", fallback="").strip()
    if off_raw:
        for token in off_raw.split(","):
            token = token.strip()
            if not token:
                continue
            if ":" not in token:
                raise ConfigError(
                    f"[clocks] off entry '{token}' must be '<port>:<0|1>'"
                )
            port, _, val = token.partition(":")
            port = port.strip()
            val = val.strip()
            if port not in seen:
                raise ConfigError(f"[clocks] off references undeclared port '{port}'")
            if val not in {"0", "1"}:
                raise ConfigError(
                    f"[clocks] off_state for '{port}' must be 0 or 1, got '{val}'"
                )
            off_states[port] = int(val)

    return tuple(ClockSpec(port=p, off_state=off_states.get(p, 0)) for p in ports)


def _mhz(text: str, key: str) -> float:
    try:
        value = float(text)
    except ValueError:
        value = 0.0
    # Above 100 GHz a cycle has no room for its edges in whole ps.
    if not 0.0 < value <= 100_000.0:
        raise ConfigError(f"[clocks] {key}: '{text.strip()}' is no speed in MHz")
    return value


def _parse_clock_speeds(parser: ConfigParser) -> ClockSpeeds:
    """``[clocks] test_mhz = 10`` and ``functional_mhz = 100``, or by clock,
    ``functional_mhz = clk_a:200, clk_b:50``; a plain number there is every other
    clock's."""
    speeds = ClockSpeeds()
    test = parser.get("clocks", "test_mhz", fallback="").strip()
    if test:
        speeds = replace(speeds, test_mhz=_mhz(test, "test_mhz"))
    per_clock: dict[str, float] = {}
    plain = False
    for token in parser.get("clocks", "functional_mhz", fallback="").split(","):
        if not token.strip():
            continue
        port, colon, value = token.strip().rpartition(":")
        mhz = _mhz(value, "functional_mhz")
        port = port.strip()
        if (colon and not port) or port in per_clock or (not colon and plain):
            raise ConfigError(
                "[clocks] functional_mhz takes <port>:<MHz> for each clock once, and "
                f"one plain number for the others, not '{token.strip()}'"
            )
        if port:
            per_clock[port] = mhz
        else:
            speeds, plain = replace(speeds, functional_mhz=mhz), True
    return replace(speeds, per_clock=tuple(per_clock.items()))


def with_clock_speed(value: str, port: str, mhz: float) -> str:
    """A ``functional_mhz`` value with one clock's speed set."""
    kept = [t.strip() for t in value.split(",") if t.strip()]
    kept = [t for t in kept if t.rpartition(":")[0].strip() != port or ":" not in t]
    return ", ".join([*kept, f"{port}:{mhz:g}"])


def _parse_clock_groups(parser: ConfigParser) -> tuple[tuple[str, ...], ...]:
    """``[clocks] groups = clk wrck; clk2 clk3``: each group, clocks a tester pulses
    together."""
    raw = parser.get("clocks", "groups", fallback="").strip()
    groups: list[tuple[str, ...]] = []
    seen: set[str] = set()
    for chunk in raw.split(";"):
        group = tuple(name for name in chunk.replace(",", " ").split() if name)
        if not group:
            continue
        if len(group) < 2:
            raise ConfigError(f"[clocks] groups: '{chunk.strip()}' names one clock")
        repeated = sorted(seen & set(group)) or sorted(
            {n for n in group if group.count(n) > 1}
        )
        if repeated:
            raise ConfigError(f"[clocks] groups names {repeated[0]} twice")
        seen.update(group)
        groups.append(group)
    return tuple(groups)


def _parse_holds(parser: ConfigParser, section: str) -> tuple[tuple[str, int], ...]:
    """``[<section>] hold = <input>:<0|1>, ...``: inputs held at a constant."""
    hold: list[tuple[str, int]] = []
    for token in parser.get(section, "hold", fallback="").split(","):
        token = token.strip()
        if not token:
            continue
        port, _, value = token.partition(":")
        if not port.strip() or value.strip() not in {"0", "1"}:
            raise ConfigError(
                f"[{section}] hold entry '{token}' must be '<input>:<0|1>'"
            )
        hold.append((port.strip(), int(value)))
    if len({p for p, _ in hold}) != len(hold):
        raise ConfigError(f"[{section}] hold names an input twice")
    return tuple(hold)


def _names(parser: ConfigParser, section: str, key: str) -> tuple[str, ...]:
    """A comma-separated list of names."""
    text = parser.get(section, key, fallback="")
    return tuple(name.strip() for name in text.split(",") if name.strip())


def _parse_scan(parser: ConfigParser) -> ScanConfig:
    nonscan_cells = tuple(
        glob.strip()
        for glob in parser.get("scan", "nonscan_cells", fallback="").split(",")
        if glob.strip()
    )
    shift_controls = parser.get("scan", "shift_controls", fallback="fail").strip()
    if shift_controls not in {"fail", "warn"}:
        raise ConfigError(
            f"[scan] shift_controls must be fail or warn, got '{shift_controls}'"
        )
    golden_engine = parser.get("scan", "golden_engine", fallback="bit_parallel").strip()
    if golden_engine not in {"bit_parallel", "scalar"}:
        raise ConfigError(
            "[scan] golden_engine must be bit_parallel or scalar, "
            f"got '{golden_engine}'"
        )
    test_setup = _setup_path(parser, "scan", "test_setup")
    return ScanConfig(
        chains=_int(parser, "scan", "chains", 1),
        max_chain_length=_optional_int(parser, "scan", "max_chain_length"),
        scan_in=parser.get("scan", "scan_in", fallback="scan_in"),
        scan_out=parser.get("scan", "scan_out", fallback="scan_out"),
        scan_enable=parser.get("scan", "scan_enable", fallback="scan_en"),
        run_techmap=_bool(parser, "scan", "run_techmap", True),
        test_mode_port=(
            parser.get("scan", "test_mode_port", fallback="").strip()
            or "scan_test_mode"
        ),
        share_scan_in=_names(parser, "scan", "share_scan_in"),
        share_scan_out=_names(parser, "scan", "share_scan_out"),
        share_scan_enable=parser.get("scan", "share_scan_enable", fallback="").strip(),
        nonscan_cells=nonscan_cells,
        hold=_parse_holds(parser, "scan"),
        shift_controls=shift_controls,
        wrapper_chains=_optional_int(parser, "scan", "wrapper_chains"),
        test_setup=test_setup,
        scan_test_access=_bool(parser, "scan", "scan_test_access", False),
        golden_engine=golden_engine,
    )


def _parse_wrap(parser: ConfigParser) -> WrapConfig:
    control = parser.get("wrap", "control", fallback="pins").strip().lower()
    if control not in ("pins", "wsp"):
        raise ConfigError(f"[wrap] control must be pins or wsp, got '{control}'")
    if control == "wsp" and parser.get("wrap", "clock", fallback="").strip():
        raise ConfigError(
            "[wrap] clock: with control = wsp the wrapper runs on the WSP's WRCK"
        )
    intest = parser.get("wrap", "intest_pin", fallback="wbr_intest").strip()
    extest = parser.get("wrap", "extest_pin", fallback="wbr_extest").strip()
    if not intest or not extest or intest == extest:
        raise ConfigError("[wrap] intest_pin and extest_pin must be two names")
    exclude = tuple(
        glob.strip()
        for glob in parser.get("wrap", "exclude", fallback="").split(",")
        if glob.strip()
    )
    instruction = (
        parser.get("wrap", "extest_instruction", fallback="WP_EXTEST").strip().upper()
    )
    if instruction not in ("WP_EXTEST", "WS_EXTEST"):
        raise ConfigError(
            "[wrap] extest_instruction must be WP_EXTEST or WS_EXTEST, got "
            f"'{instruction}'"
        )
    # Whether a WSP controls the wrapper is the scan manifest's to say (a SoC's
    # config wraps nothing itself): EXTEST refuses WS_EXTEST without one.
    return WrapConfig(
        enabled=_bool(parser, "wrap", "enabled", False),
        clock=parser.get("wrap", "clock", fallback="").strip(),
        intest_pin=intest,
        extest_pin=extest,
        exclude=exclude,
        control=control,
        extest_instruction=instruction,
        wir_reset=_bool(parser, "wrap", "wir_reset", False),
    )


def _parse_tools(parser: ConfigParser) -> ToolsConfig:
    names = [f.name for f in fields(ToolsConfig)]
    return ToolsConfig(
        **{n: parser.get("tools", n, fallback="").strip() for n in names}
    )


def _parse_testpoint(parser: ConfigParser) -> TestpointConfig:
    return TestpointConfig(
        opentest=Path(parser.get("testpoint", "opentest", fallback="opentest")),
        metric=parser.get("testpoint", "metric", fallback="scoap"),
        threshold=_int(parser, "testpoint", "threshold", 50),
        max_points=_int(parser, "testpoint", "max_points", 10),
    )


def _parse_jtag(parser: ConfigParser) -> JtagConfig:
    if not parser.has_section("jtag"):
        return JtagConfig()
    defaults = JtagConfig()
    ports = {
        name: parser.get("jtag", name, fallback=getattr(defaults, name)).strip()
        for name in ("tck", "tms", "tdi", "trst_n", "tdo")
    }
    if len(set(ports.values())) != len(ports) or not all(ports.values()):
        raise ConfigError(f"[jtag] TAP ports must be distinct and non-empty: {ports}")
    hold = _parse_holds(parser, "jtag")
    idcode_raw = parser.get("jtag", "idcode", fallback="").strip().lower()
    idcode: int | None = defaults.idcode
    if idcode_raw == "none":
        idcode = None
    elif idcode_raw:
        try:
            idcode = int(idcode_raw, 0)
        except ValueError:
            raise ConfigError(
                f"[jtag] idcode must be an integer or 'none': {idcode_raw}"
            )
        if not 0 <= idcode < (1 << 32) or not idcode & 1:
            raise ConfigError("[jtag] idcode must be a 32-bit value with bit 0 set")
    config = JtagConfig(
        hold=hold,
        program=_optional_path(parser, "jtag", "program"),
        mbist_program=_optional_path(parser, "jtag", "mbist_program"),
        ir_width=_int(parser, "jtag", "ir_width", defaults.ir_width),
        idcode=idcode,
        idcode_given=bool(idcode_raw),
        margin=_int(parser, "jtag", "margin", defaults.margin),
        exhaustive_opcodes=_bool(
            parser, "jtag", "exhaustive_opcodes", defaults.exhaustive_opcodes
        ),
        **ports,
    )
    if config.ir_width < 2:
        raise ConfigError("[jtag] ir_width must be at least 2")
    if config.margin < 1:
        raise ConfigError("[jtag] margin must be at least 1")
    return config


def _parse_wsp(parser: ConfigParser) -> WspConfig:
    if not parser.has_section("wsp"):
        return WspConfig()
    defaults = WspConfig()
    if parser.has_option("wsp", "builder"):
        raise ConfigError(
            "[wsp] builder is retired: warptap builds the WSP's integrity program "
            "from the wrapper's ICL ([wsp] program plays a program file instead)"
        )
    config = WspConfig(
        program=_optional_path(parser, "wsp", "program"),
        margin=_int(parser, "wsp", "margin", defaults.margin),
        exhaustive_opcodes=_bool(
            parser, "wsp", "exhaustive_opcodes", defaults.exhaustive_opcodes
        ),
    )
    if config.margin < 2:
        raise ConfigError("[wsp] margin must be at least 2")
    return config


def add_clock_to_config(
    path: str | Path, port: str, *, off_state: int = 0, mhz: float | None = None
) -> None:
    """Declare a clock in a config.ofs file's ``[clocks]`` section, in place.

    Mirrors the Tcl shell's ``add_clock`` (dedup by port; redeclaring a port
    replaces its off_state), but persists directly to the config file since a
    one-shot CLI invocation has no interactive session to hold the declaration
    in (set_config_options: the rest of the file stays as it is). ``mhz``: its
    functional speed, [clocks] functional_mhz.
    """
    if off_state not in (0, 1):
        raise ConfigError(f"add_clock: off_state must be 0 or 1, got {off_state}")
    port = port.strip()
    if not port:
        raise ConfigError("add_clock: port must not be empty")

    cfg_path = Path(path)
    if not cfg_path.exists():
        raise ConfigError(f"config file not found: {cfg_path}")

    parser = ConfigParser()
    if not parser.read(cfg_path):
        raise ConfigError(f"config file not found: {cfg_path}")
    existing = _parse_clocks(parser)
    updated = tuple(cs for cs in existing if cs.port != port) + (
        ClockSpec(port=port, off_state=off_state),
    )

    off = [f"{cs.port}:{cs.off_state}" for cs in updated if cs.off_state != 0]
    set_config_options(
        cfg_path,
        {
            "clocks.ports": ", ".join(cs.port for cs in updated),
            "clocks.off": ", ".join(off) or None,
            **(
                {
                    "clocks.functional_mhz": with_clock_speed(
                        parser.get("clocks", "functional_mhz", fallback=""), port, mhz
                    )
                }
                if mhz is not None
                else {}
            ),
        },
    )


def add_blackbox_to_config(path: str | Path, instance: str) -> None:
    """Add an instance to a config.ofs file's ``[blackbox] instances``, in place."""
    parser = ConfigParser()
    if not parser.read(path):
        raise ConfigError(f"config file not found: {path}")
    instances = _parse_blackbox(parser)
    if instance.strip() not in instances:
        instances += (instance.strip(),)
    set_config_options(path, {"blackbox.instances": ", ".join(instances)})


def _parse_blackbox(parser: ConfigParser) -> tuple[str, ...]:
    """Parse the optional ``[blackbox]`` section.

    ``instances = u_sram, u_pll`` — each named instance is modeled as a test
    boundary (inputs observable, outputs controllable). Empty/duplicate entries
    are rejected.
    """
    if not parser.has_section("blackbox"):
        return ()

    raw = parser.get("blackbox", "instances", fallback="").strip()
    if not raw:
        return ()

    instances = [name.strip() for name in raw.split(",") if name.strip()]
    seen: set[str] = set()
    for name in instances:
        if name in seen:
            raise ConfigError(f"[blackbox] duplicate instance '{name}'")
        seen.add(name)
    return tuple(instances)


def _blackbox_output_value(value: str) -> str:
    value = value.strip().lower()
    if value == "1":
        raise ConfigError(
            "[blackbox] output_value 1 is not supported yet: the scan protocol "
            "simulator holds an undriven blackbox output at 0"
        )
    if value not in {"x", "0"}:
        raise ConfigError(f"[blackbox] output_value must be x or 0, got '{value}'")
    return value


def _parse_blackbox_output_values(
    parser: ConfigParser, instances: tuple[str, ...]
) -> tuple[tuple[str, str], ...]:
    """Parse ``[blackbox] output_value``: what each listed instance's outputs
    hold during a scan test. A bare value sets the default for every
    instance; ``<instance>:<value>`` overrides it for one::

        output_value = x, u_rom:0

    ``x`` (the default) is unknown, like an SRAM's output, which holds its
    last read; ``0`` asserts the design holds the output at 0 in test mode.
    """
    raw = parser.get("blackbox", "output_value", fallback="").strip()
    if not raw:
        return tuple((inst, "x") for inst in instances)
    if not instances:
        raise ConfigError("[blackbox] output_value needs [blackbox] instances")
    default: str | None = None
    overrides: dict[str, str] = {}
    for item in (part.strip() for part in raw.split(",")):
        if not item:
            continue
        inst, sep, value = item.rpartition(":")
        if not sep:
            if default is not None:
                raise ConfigError("[blackbox] output_value gives two defaults")
            default = _blackbox_output_value(item)
            continue
        inst = inst.strip()
        if inst not in instances:
            raise ConfigError(
                f"[blackbox] output_value names '{inst}', which is not in instances"
            )
        if inst in overrides:
            raise ConfigError(f"[blackbox] output_value repeats '{inst}'")
        overrides[inst] = _blackbox_output_value(value)
    return tuple((inst, overrides.get(inst, default or "x")) for inst in instances)


def _verilog_models(parser: ConfigParser) -> Path | None:
    """[simulation] (or [design]) verilog_models, or None."""
    value = parser.get("simulation", "verilog_models", fallback="").strip()
    if not value:
        value = parser.get("design", "verilog_models", fallback="").strip()
    return Path(value) if value else None


def _library(parser: ConfigParser) -> tuple[str, str, Any, list[Any]]:
    """[design] pdk and std_cell_library, the library they name (resolved from the
    PDK root, faultflow.pdk.resolve) and [design] extra_libraries', or
    ("", "", None, [])."""
    pdk = parser.get("design", "pdk", fallback="").strip()
    library = parser.get("design", "std_cell_library", fallback="").strip()
    extra_names = [
        name.strip()
        for name in parser.get("design", "extra_libraries", fallback="").split(",")
        if name.strip()
    ]
    if not library:
        if extra_names:
            raise ConfigError(
                "[design] extra_libraries needs [design] pdk and std_cell_library "
                "(the library synthesis maps onto)"
            )
        return pdk, "", None, []
    if not pdk:
        raise ConfigError(
            "[design] std_cell_library needs [design] pdk (the PDK it is in, e.g. "
            "sky130A)"
        )
    from faultflow.pdk.resolve import resolve_library
    from faultflow.pdk.roles import PdkError

    root = _optional_path(parser, "design", "pdk_root")
    try:
        resolved = resolve_library(
            pdk,
            library,
            corner=parser.get("design", "corner", fallback="").strip() or None,
            root=root,
        )
        extras = [resolve_library(pdk, name, root=root) for name in extra_names]
    except PdkError as exc:
        raise ConfigError(str(exc)) from exc
    return pdk, library, resolved, extras


# Every key of a config.ofs, by section (test_config_options holds it to what
# load_config reads).
CONFIG_KEYS: dict[str, frozenset[str]] = {
    section: frozenset(keys.split())
    for section, keys in {
        "design": "top netlist cell_lib liberty verilog_models yosys_ver output_root "
        "pdk std_cell_library pdk_root corner extra_libraries dont_use",
        "fault_model": "model type launch collapsing include_clock_faults "
        "include_reset_faults possible_credit",
        "simulation": "engine unsupported_cells verify verify_tool "
        "verify_use_power_pins verilog_models sim_threads",
        "atpg": "tool mode output random_vectors random_stop_coverage random_only "
        "sat_conflict_limit max_rounds sat_timeout_seconds sat_timeout_schedule "
        "sat_conflict_schedule sat_ceiling_seconds compaction fault_drop_sat "
        "cone_restrict incremental_sat pack_orders order_by_cone_size workers "
        "preflight preflight_tech easy_fault_reserve",
        "report": "output threshold wave_viewer",
        "scan": "chains max_chain_length scan_in scan_out scan_enable run_techmap "
        "test_mode_port share_scan_in share_scan_out share_scan_enable nonscan_cells "
        "hold shift_controls wrapper_chains test_setup scan_test_access golden_engine",
        "compression": "enabled channels scan_enable clock channel_port ring_width "
        "warmup bypass bypass_port bypass_setup",
        "compaction": "enabled channels channel_port bypass",
        "clocks": "ports off groups test_mhz functional_mhz",
        "blackbox": "instances output_value",
        "testpoint": "opentest metric threshold max_points",
        "tools": "yosys iverilog vvp opentest autombist nl2bench quaigh ngspice "
        "xyce openvaf",
        "testmode": "mode",
        "wrap": "enabled clock intest_pin extest_pin exclude control "
        "extest_instruction wir_reset",
        "autombist": "manifest",
        "jtag": "tck tms tdi trst_n tdo hold program mbist_program ir_width idcode "
        "margin exhaustive_opcodes",
        "wsp": "program margin exhaustive_opcodes",
    }.items()
}


def option_key(name: str) -> tuple[str, str]:
    """A `section.key` name's section and key; ConfigError unless CONFIG_KEYS has it."""
    section, dot, key = name.partition(".")
    if not dot:
        raise ConfigError(f"an option is section.key, e.g. scan.chains: '{name}'")
    if key not in CONFIG_KEYS.get(section, ()):
        near = difflib.get_close_matches(
            name, [f"{s}.{k}" for s, keys in CONFIG_KEYS.items() for k in keys], 1
        )
        hint = f" (did you mean {near[0]}?)" if near else ""
        raise ConfigError(f"no option {name}{hint}")
    return section, key


_warned_options: set[tuple[Path, str]] = set()


def _warn_unknown_options(parser: ConfigParser, cfg_path: Path) -> None:
    """Warn, once per file, of each section or key nothing reads: a misspelt one would
    otherwise leave its default in force with no sign of it."""
    known = [f"{s}.{k}" for s, keys in CONFIG_KEYS.items() for k in keys]
    for section in parser.sections():
        keys = CONFIG_KEYS.get(section)
        if keys is None:
            names, candidates = [f"[{section}]"], [f"[{s}]" for s in CONFIG_KEYS]
        else:
            written = [k for k in parser[section] if k not in parser.defaults()]
            names = [f"{section}.{k}" for k in written if k not in keys]
            candidates = known
        for name in names:
            if (cfg_path, name) in _warned_options:
                continue
            _warned_options.add((cfg_path, name))
            near = difflib.get_close_matches(name, candidates, 1)
            hint = f"; did you mean {near[0]}?" if near else ""
            log.warning("%s: %s is no option, ignored%s", cfg_path, name, hint)


def _apply_options(parser: ConfigParser, options: Mapping[str, str | None]) -> None:
    """Set `section.key` options on a parsed file; None removes one."""
    for name, value in options.items():
        section, key = option_key(name)
        if value is None:
            if parser.has_section(section):
                parser.remove_option(section, key)
            continue
        if not parser.has_section(section):
            parser.add_section(section)
        parser.set(section, key, value.replace("%", "%%"))


def set_config_options(path: str | Path, options: Mapping[str, str | None]) -> None:
    """Set `section.key` options in a config.ofs, in place (None removes one): only
    their lines change, so comments and everything else stay. The result is checked
    first; a file it would break is left as it was."""
    cfg_path = Path(path)
    parser = ConfigParser()
    if not parser.read(cfg_path):
        raise ConfigError(f"config file not found: {cfg_path}")
    _apply_options(parser, options)
    _parse_config(parser, cfg_path, parser.get("design", "top", fallback="top"))
    text = cfg_path.read_text(encoding="utf-8")
    lines = text.splitlines()
    for name, value in options.items():
        section, key = option_key(name)
        header = re.compile(rf"^\s*\[{re.escape(section)}\]\s*$")
        start = next((i for i, ln in enumerate(lines) if header.match(ln)), None)
        line = [] if value is None else [f"{key} = " + value.replace("%", "%%")]
        if start is None:
            if line:
                lines += ["", f"[{section}]", *line]
            continue
        end = start + 1
        while end < len(lines) and not re.match(r"^\s*\[[^\]]+\]\s*$", lines[end]):
            end += 1
        at = next(
            (
                i
                for i in range(start + 1, end)
                if re.match(rf"^\s*{re.escape(key)}\s*[=:]", lines[i], re.IGNORECASE)
            ),
            None,
        )
        if at is None:
            lines[start + 1 : start + 1] = line
            continue
        # The value's continuation lines go with it.
        after = at + 1
        while after < end and re.match(r"^\s+\S", lines[after]):
            after += 1
        lines[at:after] = line
    cfg_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# The sections with_options sets, and what reads each.
OPTION_SECTIONS: dict[str, Callable[[ConfigParser], Any]] = {
    "scan": _parse_scan,
    "compression": _compression_config,
    "compaction": _compaction_config,
    "wrap": _parse_wrap,
    "jtag": _parse_jtag,
    "wsp": _parse_wsp,
    "testpoint": _parse_testpoint,
    "tools": _parse_tools,
    "clocks": _parse_clock_speeds,
}
# The options of [clocks] that OPTION_SECTIONS reads; the others are add_clock's.
CLOCK_SPEED_KEYS = ("clocks.test_mhz", "clocks.functional_mhz")


def with_options(cfg: FaultflowConfig, options: Mapping[str, str]) -> FaultflowConfig:
    """`cfg` with options of OPTION_SECTIONS set, each read and checked as its file
    would be. Only what an option says changes: a value the Tcl session gave `cfg`
    stays."""
    before, after = ConfigParser(), ConfigParser()
    before.read(cfg.path)
    after.read(cfg.path)
    _apply_options(after, options)
    set_keys: dict[str, set[str]] = {}
    for name in options:
        section, key = option_key(name)
        set_keys.setdefault(section, set()).add(key)
    for section, keys in set_keys.items():
        read = OPTION_SECTIONS[section]
        old, new = read(before), read(after)
        changed = {
            f.name: getattr(new, f.name)
            for f in fields(new)
            if f.name in keys or getattr(new, f.name) != getattr(old, f.name)
        }
        held = "clock_speeds" if section == "clocks" else section
        value = replace(getattr(cfg, held), **changed)
        cfg = replace(cfg, **{held: value})
    return cfg


def load_config(
    path: str | Path, top: str, options: Mapping[str, str] | None = None
) -> FaultflowConfig:
    """Read a config.ofs; `options` (`section.key`) override it for this load."""
    cfg_path = Path(path)
    parser = ConfigParser()
    try:
        read = parser.read(cfg_path)
    except ParserError as exc:
        # Its message names the file and line.
        raise ConfigError(" ".join(str(exc).split())) from exc
    if not read:
        raise ConfigError(f"Cannot read config: {cfg_path}")
    _warn_unknown_options(parser, cfg_path)

    if not top:
        raise ConfigError("--top is required")
    if any(option_key(name) == ("design", "top") for name in options or {}):
        raise ConfigError("design.top isn't an option: give the top module by --top")
    _apply_options(parser, options or {})
    return _parse_config(parser, cfg_path, top)


def _parse_config(parser: ConfigParser, cfg_path: Path, top: str) -> FaultflowConfig:
    try:
        return _build_config(parser, cfg_path, top)
    except InterpolationError as exc:
        raise ConfigError(
            f"{cfg_path}: [{exc.section}] {exc.option}: write a % as %%"
        ) from exc
    except ValueError as exc:
        raise ConfigError(f"{cfg_path}: {exc}") from exc


def _build_config(parser: ConfigParser, cfg_path: Path, top: str) -> FaultflowConfig:

    unsupported = parser.get("simulation", "unsupported_cells", fallback="fail")
    if unsupported not in {"fail", "blackbox"}:
        raise ConfigError("unsupported_cells must be 'fail' or 'blackbox'")

    verify_tool = parser.get("simulation", "verify_tool", fallback="iverilog")
    if verify_tool != "iverilog":
        raise ConfigError("verify_tool must be 'iverilog'")

    engine = parser.get("simulation", "engine", fallback="two_valued").strip()
    if engine not in ENGINES:
        raise ConfigError("simulation.engine must be 'two_valued' or 'x'")
    try:
        possible_credit = _float(parser, "fault_model", "possible_credit", 50.0)
    except ValueError:
        raise ConfigError("fault_model.possible_credit must be a number (a percent)")
    if not 0.0 <= possible_credit <= 100.0:
        raise ConfigError("fault_model.possible_credit must be a percent, 0 to 100")

    try:
        sim_threads = parser.getint("simulation", "sim_threads", fallback=0)
    except ValueError:
        raise ConfigError("sim_threads must be an integer")
    if sim_threads < 0:
        raise ConfigError("sim_threads must be >= 0 (0 = auto)")

    atpg_tool = parser.get("atpg", "tool", fallback="native")
    if atpg_tool not in {"native", "sat_atpg", "quaigh"}:
        raise ConfigError("atpg.tool must be native, sat_atpg, or quaigh")

    atpg_mode = parser.get("atpg", "mode", fallback="comb")
    if atpg_mode != "comb":
        raise ConfigError("Only atpg.mode=comb is supported")

    atpg_compaction = parser.get("atpg", "compaction", fallback="reverse")
    if atpg_compaction not in {"none", "reverse", "dynamic"}:
        raise ConfigError("atpg.compaction must be 'none', 'reverse', or 'dynamic'")

    atpg_sat_timeout_schedule = parser.get(
        "atpg", "sat_timeout_schedule", fallback="2,10,60"
    ).strip()
    # Validate eagerly so a malformed schedule fails at config load, not mid-run.
    parse_timeout_schedule(
        atpg_sat_timeout_schedule, _int(parser, "atpg", "sat_timeout_seconds", 10)
    )
    atpg_sat_conflict_schedule = resolve_conflict_schedule(
        DEFAULT_SAT_CONFLICT_SCHEDULE,
        (
            parser.get("atpg", "sat_conflict_schedule")
            if parser.has_option("atpg", "sat_conflict_schedule")
            else None
        ),
        [key for key in WALL_CLOCK_SAT_KEYS if parser.has_option("atpg", key)],
    )
    atpg_sat_ceiling_seconds = _int(parser, "atpg", "sat_ceiling_seconds", 300)
    if atpg_sat_ceiling_seconds < 1:
        raise ConfigError(
            "[atpg] sat_ceiling_seconds must be >= 1, "
            f"got {atpg_sat_ceiling_seconds}"
        )

    # Fault model: `model` is canonical; `type` is a back-compat alias (older
    # configs carried `type = stuck_at`). Prefer `model` when both are present.
    given_model = parser.get(
        "fault_model",
        "model",
        fallback=parser.get("fault_model", "type", fallback="stuck_at"),
    )
    # Both models may be given in either order.
    fault_model = ",".join(sorted(name.strip() for name in given_model.split(",")))
    if fault_model not in FAULT_MODELS:
        raise ConfigError(
            f"fault_model.model must be 'stuck_at', 'transition' or '{BOTH_MODELS}'"
        )

    fault_launch = parser.get("fault_model", "launch", fallback="loc").strip()
    if fault_launch not in {"loc", "los"}:
        raise ConfigError("fault_model.launch must be 'loc' or 'los'")

    fault_collapsing = _bool(parser, "fault_model", "collapsing", True)
    if fault_model == "transition" and fault_collapsing:
        raise ConfigError(
            "fault collapsing is not supported for the transition model "
            "(stuck-at equivalence rules do not hold for transition faults)"
        )

    clocks = _parse_clocks(parser)
    blackbox_instances = _parse_blackbox(parser)
    blackbox_output_values = _parse_blackbox_output_values(parser, blackbox_instances)

    test_mode = parser.get("testmode", "mode", fallback="functional").strip().lower()
    if test_mode not in {"functional", "intest", "extest"}:
        raise ConfigError("testmode.mode must be 'functional', 'intest', or 'extest'")

    if parser.has_option("wrap", "wbr_model"):
        raise ConfigError(
            "[wrap] wbr_model went with the abstract $wbc_* wrapper: [wrap] enabled "
            "puts the IEEE 1500 wrapper of sky130 cells on (ff.py wrap)"
        )

    libraries = design_libraries(parser)
    return FaultflowConfig(
        path=cfg_path,
        top=top,
        netlist=_path(parser, "design", "netlist", str(DEFAULT_NETLIST)),
        cell_lib=libraries.cell_lib,
        liberty=libraries.liberty,
        verilog_models=libraries.verilog_models,
        yosys_ver=parser.get("design", "yosys_ver", fallback=""),
        fault_model=FaultModelConfig(
            model=fault_model,
            launch=fault_launch,
            collapsing=fault_collapsing,
            include_clock_faults=_bool(
                parser, "fault_model", "include_clock_faults", False
            ),
            include_reset_faults=_bool(
                parser, "fault_model", "include_reset_faults", False
            ),
            possible_credit=possible_credit,
        ),
        simulation=SimulationConfig(
            unsupported_cells=unsupported,
            engine=engine,
            verify=_bool(parser, "simulation", "verify", False),
            verify_tool=verify_tool,
            verify_use_power_pins=_bool(
                parser, "simulation", "verify_use_power_pins", False
            ),
            sim_threads=sim_threads,
        ),
        atpg=AtpgConfig(
            tool=atpg_tool,
            mode=atpg_mode,
            output=_path(parser, "atpg", "output", "patterns.test"),
            random_vectors=_int(parser, "atpg", "random_vectors", 64),
            random_stop_coverage=_float(parser, "atpg", "random_stop_coverage", 85.0),
            random_only=_bool(parser, "atpg", "random_only", False),
            sat_conflict_limit=_int(parser, "atpg", "sat_conflict_limit", 100000),
            max_rounds=_int(parser, "atpg", "max_rounds", 20),
            sat_timeout_seconds=_int(parser, "atpg", "sat_timeout_seconds", 10),
            sat_timeout_schedule=atpg_sat_timeout_schedule,
            sat_conflict_schedule=atpg_sat_conflict_schedule,
            sat_ceiling_seconds=atpg_sat_ceiling_seconds,
            compaction=atpg_compaction,
            fault_drop_sat=_bool(parser, "atpg", "fault_drop_sat", True),
            cone_restrict=_bool(parser, "atpg", "cone_restrict", True),
            incremental_sat=_bool(parser, "atpg", "incremental_sat", False),
            pack_orders=_int(parser, "atpg", "pack_orders", 1),
            order_by_cone_size=_bool(parser, "atpg", "order_by_cone_size", True),
            workers=_int(parser, "atpg", "workers", 1),
            preflight=_bool(parser, "atpg", "preflight", True),
            preflight_tech=parser.get("atpg", "preflight_tech", fallback="").strip(),
            easy_fault_reserve=_int(parser, "atpg", "easy_fault_reserve", 2),
        ),
        report=ReportConfig(
            output=_path(parser, "report", "output", "coverage.rpt"),
            threshold=_float(parser, "report", "threshold", 95.0),
            wave_viewer=parser.get("report", "wave_viewer", fallback="").strip(),
        ),
        scan=_parse_scan(parser),
        compression=_compression_config(parser),
        compaction=_compaction_config(parser),
        clocks=clocks,
        clock_groups=_parse_clock_groups(parser),
        clock_speeds=_parse_clock_speeds(parser),
        blackbox_instances=blackbox_instances,
        blackbox_output_values=blackbox_output_values,
        testpoint=_parse_testpoint(parser),
        tools=_parse_tools(parser),
        test_mode=test_mode,
        wrap=_parse_wrap(parser),
        autombist_manifest=_autombist_manifest(parser),
        jtag=_parse_jtag(parser),
        wsp=_parse_wsp(parser),
        output_root=_optional_path(parser, "design", "output_root") or Path("output"),
        pdk=libraries.pdk,
        std_cell_library=libraries.std_cell_library,
        pdk_root=_optional_path(parser, "design", "pdk_root"),
        dont_use=libraries.dont_use,
        extra_libraries=libraries.extra_libraries,
        liberty_files=libraries.liberty_files,
    )


@dataclass(frozen=True)
class DesignLibraries:
    """The cell libraries an .ofs's [design] names, resolved (FaultflowConfig's
    fields of the same names)."""

    pdk: str
    std_cell_library: str
    extra_libraries: tuple[str, ...]
    cell_lib: Path
    liberty: Path
    verilog_models: Path
    liberty_files: tuple[Path, ...]
    dont_use: tuple[str, ...]


def design_libraries(parser: ConfigParser) -> DesignLibraries:
    """The libraries of a parsed .ofs: [design] pdk, std_cell_library and
    extra_libraries resolved from the PDK, unless cell_lib, liberty or
    verilog_models name the files; the shipped Sky130 HD without them."""
    pdk, std_cell_library, resolved, extras = _library(parser)
    library_map = resolved.cell_map if resolved else SKY130_CELL_LIB
    library_models = resolved.verilog_models if resolved else SKY130_VERILOG_MODELS
    user_liberty = _optional_path(parser, "design", "liberty")
    liberty_files: tuple[Path, ...] = ()
    if resolved and not user_liberty:
        liberty_files = resolved.liberty_files
    if extras:
        from faultflow.pdk.resolve import combine_libraries
        from faultflow.pdk.roles import PdkError

        try:
            library_map, library_models = combine_libraries(resolved, extras)
        except PdkError as exc:
            raise ConfigError(str(exc)) from exc
        liberty_files = (
            *(liberty_files or (user_liberty,)),
            *(path for extra in extras for path in extra.liberty_files),
        )
    user_dont_use = tuple(
        item.strip()
        for item in parser.get("design", "dont_use", fallback="").split(",")
        if item.strip()
    )
    return DesignLibraries(
        pdk=pdk,
        std_cell_library=std_cell_library,
        extra_libraries=tuple(extra.library for extra in extras),
        cell_lib=_optional_path(parser, "design", "cell_lib") or library_map,
        liberty=user_liberty or (resolved.liberty if resolved else SKY130_LIBERTY),
        verilog_models=_verilog_models(parser) or library_models,
        liberty_files=tuple(p for p in liberty_files if p is not None),
        dont_use=(resolved.dont_use if resolved else ()) + user_dont_use,
    )


def _autombist_manifest(parser: ConfigParser) -> Path | None:
    """``[autombist] manifest``, checked now: the coverage report reads it
    only once a campaign has run."""
    path = _optional_path(parser, "autombist", "manifest")
    if path is not None and not path.is_file():
        raise ConfigError(f"[autombist] manifest not found: {path}")
    return path
