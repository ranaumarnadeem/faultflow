"""A finished scan campaign with its exported patterns, open to more: the campaign's
faults, the waiting list (``waiting_patterns``, a side table), and what the commands ask
of both."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from faultflow.config import BOTH_MODELS, FaultflowConfig
from faultflow.db import connect, init_schema
from faultflow.netlist.show import fault_kind
from faultflow.scan.reports import load_manifest
from faultflow.wave.command import ScanBench
from faultflow.wave.trace import Fault


class PatternError(RuntimeError):
    """A pattern or a campaign these commands can't take; the message says why."""


@dataclass(frozen=True)
class Graded:
    """A fault of the campaign that a pattern may detect."""

    id: int
    site_key: str
    detected: bool
    fault: Fault


@dataclass(frozen=True)
class Waiting:
    number: int
    made_for: str
    pattern: dict[str, Any]


class Campaign:
    """The latest scan campaign of the config's fault model and the file it exported."""

    def __init__(self, cfg: FaultflowConfig) -> None:
        from faultflow.runner.runner import Runner, _hash_file, _load_core

        if cfg.fault_model.model == BOTH_MODELS:
            raise PatternError(
                "new patterns don't go into a run for both fault models yet: set "
                "[fault_model] model to stuck_at or transition"
            )
        if not cfg.scan_manifest_path.exists() or not cfg.db_path.exists():
            raise PatternError("no scan campaign yet: run scan, then sim --scan")
        core = _load_core()
        if core is None:
            raise PatternError("C++ extension _faultflow_core is required")
        self.cfg = cfg
        self.manifest = load_manifest(cfg.scan_manifest_path)
        with self.db() as conn:
            row = conn.execute(
                "SELECT id, manifest_hash FROM campaigns WHERE campaign_type = 'scan' "
                "AND fault_model = ? ORDER BY id DESC LIMIT 1",
                (cfg.fault_model.model,),
            ).fetchone()
            newest = conn.execute(
                "SELECT campaign_type, fault_model FROM campaigns WHERE campaign_type "
                "!= 'comb' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if row is None:
                raise PatternError(
                    f"no {cfg.fault_model.model} scan campaign yet: run sim --scan"
                )
            if (newest[0], newest[1]) != ("scan", cfg.fault_model.model):
                raise PatternError(
                    f"the last scan campaign is a {newest[1]} {newest[0]} one: new "
                    "patterns go into the last"
                )
            self.id = int(row["id"])
            made = str(self.manifest.get("generic_json_hash", ""))
            if row["manifest_hash"] and made and str(row["manifest_hash"]) != made:
                raise PatternError(
                    "the design was scanned again since the campaign: run sim --scan"
                )
            exports = conn.execute(
                "SELECT path, digest FROM scan_exports WHERE campaign_id = ? "
                "ORDER BY rowid DESC",
                (self.id,),
            ).fetchall()
        if not exports:
            raise PatternError(
                "the scan campaign exported no patterns: run sim --scan with "
                "--export-patterns"
            )
        self.export = Path(str(exports[0]["path"]))
        if not self.export.exists():
            raise PatternError(f"{self.export}, the campaign's patterns, is gone")
        if _hash_file(self.export) != str(exports[0]["digest"]):
            raise PatternError(
                f"{self.export}, the campaign's patterns, changed since they were "
                "exported: run sim --scan again"
            )
        self.bench = ScanBench(
            cfg, core, Runner(cfg).netlist_graph(), self.manifest, self.export
        )
        self.patterns = list(self.bench.patterns)

    def db(self) -> "_Open":
        return _Open(self.cfg.db_path)

    def faults(self, conn: sqlite3.Connection) -> list[Graded]:
        """The faults that count and aren't proven untestable."""
        model = self.cfg.fault_model.model
        found = []
        for row in conn.execute(
            "SELECT id, fault_site_key, fault_type, status FROM faults "
            "WHERE campaign_id = ? AND exclusion = 'none' AND collapsed_into IS NULL "
            "AND status != 'redundant' ORDER BY id",
            (self.id,),
        ):
            key = str(row["fault_site_key"])
            if key not in self.bench.sites:
                raise PatternError(f"the scanned netlist has no fault site {key}")
            reader = key.split(":", 2)[2].removeprefix("branch:").rpartition(":")[0]
            fault = Fault(
                self.bench.sites[key],
                fault_kind(str(row["fault_type"]), model),
                reader in self.bench.flops,
            )
            found.append(
                Graded(int(row["id"]), key, str(row["status"]) == "detected", fault)
            )
        return found

    def waiting(self, conn: sqlite3.Connection) -> list[Waiting]:
        return [
            Waiting(int(r["number"]), str(r["made_for"]), json.loads(str(r["pattern"])))
            for r in conn.execute(
                "SELECT number, made_for, pattern FROM waiting_patterns "
                "WHERE campaign_id = ? ORDER BY number",
                (self.id,),
            )
        ]

    def check(self, pattern: Mapping[str, Any], what: str) -> None:
        """Refuse a pattern that isn't this chip's, or that the good chip fails."""
        chains = {str(chain) for chain in self.bench.chip.chain_lengths}
        shape = isinstance(pattern, Mapping) and all(
            isinstance(pattern.get(key), Mapping)
            for key in ("load_seqs", "capture_pi_values", "expected_unload")
        )
        if not shape or set(pattern["load_seqs"]) != chains:
            raise PatternError(f"{what} is no exported scan pattern of this design")
        length = pattern.get("shift_length") or self.bench.chip.max_chain_length
        if any(
            set(pattern[key]) != chains
            or any(len(bits) != length for bits in pattern[key].values())
            for key in ("load_seqs", "expected_unload")
        ):
            raise PatternError(
                f"{what} doesn't load and unload every chain with {length} bits"
            )
        if pattern.get("launch", "") not in ("", "loc") or pattern.get("access"):
            raise PatternError(f"{what}: only plain scan patterns are taken")
        if self.cfg.fault_model.model == "transition" and not pattern.get("launch"):
            raise PatternError(
                f"{what} has no launch, so it detects no transition fault"
            )
        ports = {*self.bench.chip.inputs, *self.bench.chip.outputs}
        strange = sorted(set(pattern["capture_pi_values"]) - ports)
        if strange:
            raise PatternError(f"{what}: the design has no pin {strange[0]}")
        shift = {**pattern["capture_pi_values"], **pattern.get("shift_pi_values", {})}
        for port, off in self.bench.resets.items():
            if bool(shift.get(port, False)) != off:
                raise PatternError(
                    f"{what} keeps {port} at {int(not off)} while the chains shift, "
                    "which resets scan flops"
                )
        self.bench.patterns.append(dict(pattern))
        try:
            number = len(self.bench.patterns) - 1
            program, _, _, _, failed = self.bench.play([number], (), None, strobes=True)
        finally:
            self.bench.patterns.pop()
        if failed:
            cycle = program[failed[0].cycle]
            raise PatternError(
                f"{what}: its {cycle.phase} expects another value at "
                f"{failed[0].output} than the fault-free design gives"
            )

    def add(
        self, conn: sqlite3.Connection, patterns: Sequence[tuple[str, dict[str, Any]]]
    ) -> list[int]:
        """Put patterns in the waiting list, each with what it was made for: their
        numbers. One that is there already, or in the campaign, is refused."""
        known = {_same(p): f"pattern {i}" for i, p in enumerate(self.patterns)}
        for waiting in self.waiting(conn):
            known[_same(waiting.pattern)] = f"new pattern {waiting.number}"
        numbers = []
        with conn:
            for made_for, pattern in patterns:
                if _same(pattern) in known:
                    raise PatternError(
                        f"the pattern {made_for} is there already: "
                        f"{known[_same(pattern)]}"
                    )
                last = conn.execute(
                    "SELECT COALESCE(MAX(number), 0) FROM waiting_patterns "
                    "WHERE campaign_id = ?",
                    (self.id,),
                ).fetchone()[0]
                number = int(last) + 1
                known[_same(pattern)] = f"new pattern {number}"
                conn.execute(
                    "INSERT INTO waiting_patterns(campaign_id, number, made_for, "
                    "pattern) VALUES (?, ?, ?, ?)",
                    (
                        self.id,
                        number,
                        made_for,
                        json.dumps(pattern, separators=(",", ":")),
                    ),
                )
                numbers.append(number)
        return numbers


def _same(pattern: Mapping[str, Any]) -> str:
    """What makes two patterns the same test: all but the models that need it."""
    return json.dumps(
        {k: v for k, v in pattern.items() if k != "models"}, sort_keys=True
    )


class _Open:
    def __init__(self, path: Path) -> None:
        self._path = path

    def __enter__(self) -> sqlite3.Connection:
        self._conn = connect(self._path)
        init_schema(self._conn)
        return self._conn

    def __exit__(self, *_: Any) -> None:
        self._conn.close()
