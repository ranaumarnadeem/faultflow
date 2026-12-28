from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from faultflow.db.campaign import EXPECTED_USER_VERSION, SchemaError, require_v3_schema

# The newest campaign type: a campaigns table whose CHECK has it has them all.
_NEWEST_CAMPAIGN_TYPE = "'scan_transition'"

SCHEMA_V3 = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS campaigns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_type TEXT NOT NULL
        CHECK (campaign_type IN
            ('comb', 'scan', 'scan_extest', 'scan_bypass', 'scan_transition')),
    top TEXT NOT NULL,
    netlist_hash TEXT NOT NULL,
    cell_lib_hash TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    template_hash TEXT NOT NULL,
    yosys_version TEXT NOT NULL,
    faultflow_version TEXT NOT NULL,
    collapsing INTEGER NOT NULL,
    unsupported_cells TEXT NOT NULL,
    include_clock_faults INTEGER NOT NULL,
    include_reset_faults INTEGER NOT NULL,
    redundancy_model_id TEXT NOT NULL DEFAULT '',
    manifest_hash TEXT NOT NULL DEFAULT '',
    atpg_view_schema_ver TEXT NOT NULL DEFAULT '',
    fault_model TEXT NOT NULL DEFAULT 'stuck_at',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER NOT NULL,
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    completed_at TEXT,
    status TEXT NOT NULL,
    vector_source TEXT,
    vector_count INTEGER NOT NULL DEFAULT 0,
    initial_ff_state TEXT NOT NULL DEFAULT 'all_zero',
    atpg_generation_seconds REAL NOT NULL DEFAULT 0.0,
    fault_simulation_seconds REAL NOT NULL DEFAULT 0.0,
    total_sim_seconds REAL NOT NULL DEFAULT 0.0,
    coverage REAL,
    atpg_terminal_reason TEXT,
    atpg_rounds INTEGER NOT NULL DEFAULT 0,
    atpg_sat INTEGER NOT NULL DEFAULT 0,
    atpg_unsat INTEGER NOT NULL DEFAULT 0,
    atpg_timeout INTEGER NOT NULL DEFAULT 0,
    atpg_unknown INTEGER NOT NULL DEFAULT 0,
    atpg_rejected_candidates INTEGER NOT NULL DEFAULT 0,
    atpg_generated_vectors INTEGER NOT NULL DEFAULT 0,
    atpg_accepted_vectors INTEGER NOT NULL DEFAULT 0,
    protocol_no_progress_rounds INTEGER NOT NULL DEFAULT 0,
    candidates_aborted INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (campaign_id) REFERENCES campaigns(id)
);

CREATE TABLE IF NOT EXISTS vectors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER NOT NULL,
    run_id INTEGER NOT NULL,
    source TEXT NOT NULL,
    vector_index INTEGER NOT NULL,
    pattern TEXT NOT NULL,
    launch_pattern TEXT NOT NULL DEFAULT '',
    inputs TEXT NOT NULL DEFAULT '{}',
    expected TEXT NOT NULL DEFAULT '{}',
    verified INTEGER NOT NULL DEFAULT 0,
    UNIQUE (campaign_id, id),
    UNIQUE (campaign_id, run_id, vector_index),
    FOREIGN KEY (campaign_id) REFERENCES campaigns(id),
    FOREIGN KEY (run_id) REFERENCES runs(id)
);

CREATE TABLE IF NOT EXISTS faults (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER NOT NULL,
    fault_site_key TEXT NOT NULL,
    net_id INTEGER NOT NULL,
    net_name TEXT NOT NULL,
    node_id INTEGER NOT NULL DEFAULT -1,
    compiled_net_index INTEGER NOT NULL,
    atpg_compiled_net_index INTEGER,
    type TEXT NOT NULL DEFAULT '',
    fault_type TEXT NOT NULL,
    status TEXT NOT NULL,
    excluded TEXT NOT NULL DEFAULT 'none',
    exclusion TEXT NOT NULL DEFAULT 'none',
    collapsed_to INTEGER,
    collapsed_into INTEGER,
    detected_by_vector INTEGER,
    redundancy_model_id TEXT,
    protocol_unresolved INTEGER NOT NULL DEFAULT 0,
    compression_unresolved INTEGER NOT NULL DEFAULT 0,
    compaction_unresolved INTEGER NOT NULL DEFAULT 0,
    blackbox_unresolved INTEGER NOT NULL DEFAULT 0,
    hold_unresolved INTEGER NOT NULL DEFAULT 0,
    UNIQUE (campaign_id, fault_site_key, fault_type),
    FOREIGN KEY (campaign_id) REFERENCES campaigns(id)
);

CREATE TABLE IF NOT EXISTS fault_detections (
    fault_id INTEGER NOT NULL,
    campaign_id INTEGER NOT NULL,
    run_id INTEGER NOT NULL,
    vector_index INTEGER NOT NULL,
    obs_net INTEGER,
    PRIMARY KEY (fault_id, run_id, vector_index),
    FOREIGN KEY (campaign_id) REFERENCES campaigns(id),
    FOREIGN KEY (fault_id) REFERENCES faults(id),
    FOREIGN KEY (run_id) REFERENCES runs(id)
);

CREATE TABLE IF NOT EXISTS node_coverage (
    campaign_id INTEGER NOT NULL,
    net_id INTEGER NOT NULL,
    total INTEGER NOT NULL,
    detected INTEGER NOT NULL,
    coverage REAL NOT NULL,
    PRIMARY KEY (campaign_id, net_id),
    FOREIGN KEY (campaign_id) REFERENCES campaigns(id)
);

CREATE TABLE IF NOT EXISTS atpg_candidates (
    campaign_id INTEGER NOT NULL,
    run_id INTEGER NOT NULL,
    candidate_id INTEGER NOT NULL,
    pattern TEXT NOT NULL,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    sat_target_fault_id INTEGER,
    accepted_vector_id INTEGER,
    PRIMARY KEY (campaign_id, run_id, candidate_id),
    FOREIGN KEY (campaign_id) REFERENCES campaigns(id),
    FOREIGN KEY (run_id) REFERENCES runs(id),
    FOREIGN KEY (campaign_id, accepted_vector_id)
        REFERENCES vectors(campaign_id, id)
);

CREATE TABLE IF NOT EXISTS candidate_rejections (
    campaign_id INTEGER NOT NULL,
    run_id INTEGER NOT NULL,
    candidate_id INTEGER NOT NULL,
    fault_id INTEGER NOT NULL,
    reason_code TEXT NOT NULL,
    PRIMARY KEY (campaign_id, run_id, candidate_id, fault_id),
    FOREIGN KEY (campaign_id, run_id, candidate_id)
        REFERENCES atpg_candidates(campaign_id, run_id, candidate_id),
    FOREIGN KEY (fault_id) REFERENCES faults(id)
);

CREATE TABLE IF NOT EXISTS blocked_patterns (
    campaign_id INTEGER NOT NULL,
    fault_id INTEGER NOT NULL,
    pattern TEXT NOT NULL,
    PRIMARY KEY (campaign_id, fault_id, pattern),
    FOREIGN KEY (campaign_id) REFERENCES campaigns(id),
    FOREIGN KEY (fault_id) REFERENCES faults(id)
);

-- Per-fault SAT outcome for faults the solver could not detect this run
-- (TIMEOUT / UNKNOWN). The faults table only records detected/redundant/
-- undetected; the run-level atpg_timeout/atpg_unknown counts don't say WHICH
-- faults. This Python-managed side table fills that gap for the reason report
-- without a faults-table column (which would force a user_version bump across
-- the Python + C++ schemas). An undetected fault with no row was never
-- SAT-attempted. Idempotent CREATE; invisible to require_v3_schema.
CREATE TABLE IF NOT EXISTS fault_sat_outcome (
    campaign_id INTEGER NOT NULL,
    fault_id INTEGER NOT NULL,
    outcome TEXT NOT NULL,
    round INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (campaign_id, fault_id),
    FOREIGN KEY (campaign_id) REFERENCES campaigns(id),
    FOREIGN KEY (fault_id) REFERENCES faults(id)
);

-- Reconvergent fanout stems from the OpenTestability preflight (Yosys net IDs),
-- persisted once per campaign so the coverage report can name the reconvergent
-- bottleneck on a SAT-hard fault's cone without re-running OT. Pre-computed list
-- consumed as-is (no OT engine change). Python-managed side table; idempotent
-- CREATE, invisible to require_v3_schema. Empty when preflight did not run.
CREATE TABLE IF NOT EXISTS reconvergent_stems (
    campaign_id INTEGER NOT NULL,
    yosys_net_id INTEGER NOT NULL,
    PRIMARY KEY (campaign_id, yosys_net_id),
    FOREIGN KEY (campaign_id) REFERENCES campaigns(id)
);

-- The scan pattern files a campaign's runs exported (--export-patterns): the ATPG
-- runs whose patterns each holds (a JSON list of run ids) and the file's digest. A
-- resumed run extends a file holding every earlier run's patterns, and refuses one
-- that doesn't. Python-managed side table; idempotent CREATE.
CREATE TABLE IF NOT EXISTS scan_exports (
    campaign_id INTEGER NOT NULL,
    path TEXT NOT NULL,
    digest TEXT NOT NULL,
    runs TEXT NOT NULL,
    PRIMARY KEY (campaign_id, path),
    FOREIGN KEY (campaign_id) REFERENCES campaigns(id)
);

-- Short names for a netlist's cells (faultflow.netlist.cell_names), one row a cell:
-- C12 for _1234_, as a branch fault's site key names it. Keyed by the netlist file's
-- hash, not by a campaign, whose fault ids change while the cells don't. ``basis``: a
-- digest of what else the names depend on; rows with another are made again.
-- Python-managed side table; idempotent CREATE.
CREATE TABLE IF NOT EXISTS cell_names (
    netlist_hash TEXT NOT NULL,
    basis TEXT NOT NULL,
    instance TEXT NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    cell_type TEXT NOT NULL,
    block TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (netlist_hash, instance)
);

-- Patterns made for a finished scan campaign, waiting for commit-patterns
-- (faultflow.patterns): ``pattern``, as an export has it. Python-managed side table;
-- idempotent CREATE.
CREATE TABLE IF NOT EXISTS waiting_patterns (
    campaign_id INTEGER NOT NULL,
    number INTEGER NOT NULL,
    made_for TEXT NOT NULL,
    pattern TEXT NOT NULL,
    PRIMARY KEY (campaign_id, number),
    FOREIGN KEY (campaign_id) REFERENCES campaigns(id)
);
"""


# Secondary indices on the hot ATPG query columns. The faults table reaches
# 100k+ rows on large cores; every round scans it for active/detected/redundant
# counts, so these turn repeated full-table scans into index lookups. Kept
# separate from the table DDL so they can evolve independently.
SCHEMA_INDICES = """
CREATE INDEX IF NOT EXISTS idx_faults_campaign_status
    ON faults(campaign_id, status, exclusion, collapsed_into);
CREATE INDEX IF NOT EXISTS idx_faults_campaign_site
    ON faults(campaign_id, fault_site_key);
CREATE INDEX IF NOT EXISTS idx_fault_detections_fault
    ON fault_detections(fault_id);
CREATE INDEX IF NOT EXISTS idx_cell_names_name
    ON cell_names(netlist_hash, name);
"""


def connect(path: str | Path) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA foreign_keys = ON")
    # synchronous=NORMAL (safe with the default rollback journal; only a host
    # power loss, not an app crash, risks the regenerable fault DB) avoids an
    # fsync on every commit, which is very expensive on /mnt/c (WSL). A 64 MB
    # page cache keeps the faults table resident across a round. WAL stays off
    # per project policy (/mnt/c does not support its shared memory).
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA cache_size = -65536")
    return conn


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone()
    return row is not None


def _is_legacy_schema(conn: sqlite3.Connection) -> bool:
    if not _table_exists(conn, "faults"):
        return False
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version < EXPECTED_USER_VERSION:
        return True
    if _table_exists(conn, "tier_b_rejections"):
        return True
    return not _table_exists(conn, "campaigns")


def _migrate_campaigns_constraint(conn: sqlite3.Connection) -> None:
    """Rebuild the campaigns table if its CHECK constraint predates a campaign type
    (scan_extest, scan_bypass, then scan_transition)."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='campaigns'"
    ).fetchone()
    if row is None or _NEWEST_CAMPAIGN_TYPE in row[0]:
        return
    # SQLite cannot ALTER a CHECK constraint; rebuild the table in-place.
    # foreign_keys must be OFF to DROP a table that other tables reference.
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.executescript(
        "BEGIN;"
        "CREATE TABLE campaigns_new ("
        "    id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "    campaign_type TEXT NOT NULL"
        "        CHECK (campaign_type IN"
        "            ('comb', 'scan', 'scan_extest', 'scan_bypass',"
        "             'scan_transition')),"
        "    top TEXT NOT NULL,"
        "    netlist_hash TEXT NOT NULL,"
        "    cell_lib_hash TEXT NOT NULL,"
        "    config_hash TEXT NOT NULL,"
        "    template_hash TEXT NOT NULL,"
        "    yosys_version TEXT NOT NULL,"
        "    faultflow_version TEXT NOT NULL,"
        "    collapsing INTEGER NOT NULL,"
        "    unsupported_cells TEXT NOT NULL,"
        "    include_clock_faults INTEGER NOT NULL,"
        "    include_reset_faults INTEGER NOT NULL,"
        "    redundancy_model_id TEXT NOT NULL DEFAULT '',"
        "    manifest_hash TEXT NOT NULL DEFAULT '',"
        "    atpg_view_schema_ver TEXT NOT NULL DEFAULT '',"
        "    fault_model TEXT NOT NULL DEFAULT 'stuck_at',"
        "    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP"
        ");"
        "INSERT INTO campaigns_new SELECT * FROM campaigns;"
        "DROP TABLE campaigns;"
        "ALTER TABLE campaigns_new RENAME TO campaigns;"
        "COMMIT;"
    )
    conn.execute("PRAGMA foreign_keys = ON")


def init_schema(conn: sqlite3.Connection) -> None:
    if _is_legacy_schema(conn):
        raise SchemaError(
            "Legacy database schema detected. Re-run with --clean to recreate "
            "faultflow.sqlite."
        )
    if _schema_is_current(conn) and _indices_exist(conn):
        # Already in place: the script and the PRAGMA below are writes, a journal
        # file on every call, and this is called per random vector and heartbeat.
        conn.commit()
        return
    conn.executescript(SCHEMA_V3)
    conn.executescript(SCHEMA_INDICES)
    _migrate_campaigns_constraint(conn)
    conn.execute(f"PRAGMA user_version = {EXPECTED_USER_VERSION}")
    conn.commit()


_SCHEMA_INDEX_NAMES = (
    "idx_faults_campaign_status",
    "idx_faults_campaign_site",
    "idx_fault_detections_fault",
    "idx_cell_names_name",
)


def _indices_exist(conn: sqlite3.Connection) -> bool:
    """True when every SCHEMA_INDICES index exists. Keep in sync with it."""
    placeholders = ",".join("?" * len(_SCHEMA_INDEX_NAMES))
    count = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='index' "
        f"AND name IN ({placeholders})",
        _SCHEMA_INDEX_NAMES,
    ).fetchone()[0]
    return bool(count == len(_SCHEMA_INDEX_NAMES))


# Every table SCHEMA_V3 creates, used by _schema_is_current to decide whether a
# read path can skip init_schema entirely. Keep in sync with SCHEMA_V3.
_SCHEMA_TABLE_NAMES = (
    "campaigns",
    "runs",
    "vectors",
    "faults",
    "fault_detections",
    "node_coverage",
    "atpg_candidates",
    "candidate_rejections",
    "blocked_patterns",
    "fault_sat_outcome",
    "reconvergent_stems",
    "scan_exports",
    "cell_names",
    "waiting_patterns",
)


def _schema_is_current(conn: sqlite3.Connection) -> bool:
    """True when the full v3 schema (all tables, current user_version, migrated
    campaigns CHECK) is already in place, so callers on read paths can skip
    init_schema -- whose executescript/PRAGMA are writes -- entirely."""
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version < EXPECTED_USER_VERSION:
        return False
    placeholders = ",".join("?" * len(_SCHEMA_TABLE_NAMES))
    count = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
        f"AND name IN ({placeholders})",
        _SCHEMA_TABLE_NAMES,
    ).fetchone()[0]
    if count != len(_SCHEMA_TABLE_NAMES):
        return False
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='campaigns'"
    ).fetchone()
    return row is not None and _NEWEST_CAMPAIGN_TYPE in row[0]


def record_sat_outcomes(
    conn: sqlite3.Connection,
    campaign_id: int,
    outcomes: dict[int, str],
    round_idx: int,
) -> None:
    """UPSERT per-fault SAT outcomes (``"timeout"`` / ``"unknown"``, or the X
    engine's ``"possible"``: a test only for some value of an unknown) for the
    reason report. Caller owns the transaction (commits). No-op when empty.
    A later detection leaves the stale row in place; the report only reads
    outcomes for faults that are still ``status='undetected'``."""
    if not outcomes:
        return
    conn.executemany(
        "INSERT INTO fault_sat_outcome (campaign_id, fault_id, outcome, round) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT(campaign_id, fault_id) DO UPDATE SET "
        "outcome = excluded.outcome, round = excluded.round",
        [(campaign_id, fid, oc, round_idx) for fid, oc in outcomes.items()],
    )


def record_reconvergent_stems(
    conn: sqlite3.Connection, campaign_id: int, yosys_ids: "frozenset[int] | set[int]"
) -> None:
    """Persist the OT preflight's reconvergent stem Yosys net IDs for the campaign
    (for the coverage report's bottleneck_net join). Caller owns the transaction.
    No-op when empty (preflight did not run / OT unavailable)."""
    if not yosys_ids:
        return
    conn.executemany(
        "INSERT OR IGNORE INTO reconvergent_stems (campaign_id, yosys_net_id) "
        "VALUES (?, ?)",
        [(campaign_id, int(nid)) for nid in yosys_ids],
    )


DEFAULT_POSSIBLE_CREDIT = 50.0


def summary(
    conn: sqlite3.Connection,
    campaign_id: int | None = None,
    possible_credit: float = DEFAULT_POSSIBLE_CREDIT,
) -> dict[str, Any]:
    """The campaign's coverage. `possible` counts the faults the X engine only
    possibly detected; each counts `possible_credit` percent of a detection
    ([fault_model] possible_credit) in both percentages. A two-valued campaign
    has none, so the credit changes nothing there."""
    # summary() sits on read paths (status, reports) that may run beside a live
    # ATPG writer: only touch DDL when the schema is genuinely absent or stale,
    # so on any current DB this is a pure read that never contends for the
    # write lock (init_schema's executescript + PRAGMA are writes).
    if not _schema_is_current(conn):
        init_schema(conn)
    require_v3_schema(conn)
    if campaign_id is None:
        row = conn.execute(
            "SELECT id FROM campaigns ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return {
                "total_raw_faults": 0,
                "structural_eligible": 0,
                "denominator": 0,
                "detected": 0,
                "undetected": 0,
                "possible": 0,
                "possible_credit_percent": possible_credit,
                "redundant": 0,
                "collapsed": 0,
                "excluded_blackbox": 0,
                "excluded_clock": 0,
                "excluded_reset": 0,
                "excluded_scan": 0,
                "excluded_scan_internal": 0,
                "excluded_scan_chain": 0,
                "excluded_cross_domain": 0,
                "excluded_wbr_decoupled": 0,
                "excluded_jtag": 0,
                "excluded_wsp": 0,
                "protocol_unresolved": 0,
                "compression_unresolved": 0,
                "compaction_unresolved": 0,
                "blackbox_unresolved": 0,
                "hold_unresolved": 0,
                "coverage_percent": None,
                "fault_coverage_percent": None,
                "test_coverage_percent": None,
            }
        campaign_id = int(row["id"])

    row = conn.execute(
        """
        SELECT
          COUNT(*) AS total_raw_faults,
          SUM(CASE WHEN exclusion = 'none' AND collapsed_into IS NULL
                    THEN 1 ELSE 0 END) AS structural_eligible,
          SUM(CASE WHEN exclusion = 'none' AND collapsed_into IS NULL
                    AND status != 'redundant' THEN 1 ELSE 0 END) AS denominator,
          SUM(CASE WHEN status = 'detected' AND exclusion = 'none'
                    AND collapsed_into IS NULL THEN 1 ELSE 0 END) AS detected,
          SUM(CASE WHEN status = 'undetected' AND exclusion = 'none'
                    AND collapsed_into IS NULL THEN 1 ELSE 0 END) AS undetected,
          SUM(CASE WHEN status = 'possible' AND exclusion = 'none'
                    AND collapsed_into IS NULL THEN 1 ELSE 0 END) AS possible,
          SUM(CASE WHEN status = 'redundant' AND exclusion = 'none'
                    AND collapsed_into IS NULL THEN 1 ELSE 0 END) AS redundant,
          SUM(CASE WHEN collapsed_into IS NOT NULL THEN 1 ELSE 0 END) AS collapsed,
          SUM(CASE WHEN exclusion = 'blackbox' THEN 1 ELSE 0 END) AS excluded_blackbox,
          SUM(CASE WHEN exclusion = 'clock' THEN 1 ELSE 0 END) AS excluded_clock,
          SUM(CASE WHEN exclusion = 'reset' THEN 1 ELSE 0 END) AS excluded_reset,
          SUM(CASE WHEN exclusion IN ('scan', 'scan_internal', 'scan_chain')
                    THEN 1 ELSE 0 END) AS excluded_scan,
          SUM(CASE WHEN exclusion = 'scan_internal'
                    THEN 1 ELSE 0 END) AS excluded_scan_internal,
          SUM(CASE WHEN exclusion = 'scan_chain'
                    THEN 1 ELSE 0 END) AS excluded_scan_chain,
          SUM(CASE WHEN exclusion = 'cross_domain'
                    THEN 1 ELSE 0 END) AS excluded_cross_domain,
          SUM(CASE WHEN exclusion = 'wbr_decoupled'
                    THEN 1 ELSE 0 END) AS excluded_wbr_decoupled,
          SUM(CASE WHEN exclusion = 'jtag' AND collapsed_into IS NULL
                    THEN 1 ELSE 0 END) AS excluded_jtag,
          SUM(CASE WHEN exclusion = 'wsp' AND collapsed_into IS NULL
                    THEN 1 ELSE 0 END) AS excluded_wsp,
          SUM(CASE WHEN protocol_unresolved = 1 AND exclusion = 'none'
                    AND collapsed_into IS NULL AND status != 'detected'
                    THEN 1 ELSE 0 END) AS protocol_unresolved,
          SUM(CASE WHEN compression_unresolved = 1 AND exclusion = 'none'
                    AND collapsed_into IS NULL AND status != 'detected'
                    THEN 1 ELSE 0 END) AS compression_unresolved,
          SUM(CASE WHEN compaction_unresolved = 1 AND exclusion = 'none'
                    AND collapsed_into IS NULL AND status != 'detected'
                    THEN 1 ELSE 0 END) AS compaction_unresolved,
          SUM(CASE WHEN blackbox_unresolved = 1 AND exclusion = 'none'
                    AND collapsed_into IS NULL AND status != 'detected'
                    THEN 1 ELSE 0 END) AS blackbox_unresolved,
          SUM(CASE WHEN hold_unresolved = 1 AND exclusion = 'none'
                    AND collapsed_into IS NULL AND status != 'detected'
                    THEN 1 ELSE 0 END) AS hold_unresolved
        FROM faults
        WHERE campaign_id = ?
        """,
        (campaign_id,),
    ).fetchone()
    data: dict[str, Any] = {key: int(row[key] or 0) for key in row.keys()}
    structural = data["structural_eligible"]
    denom = data["denominator"]
    data["possible_credit_percent"] = possible_credit
    credited = data["detected"] + data["possible"] * possible_credit / 100.0
    data["fault_coverage_percent"] = (
        100.0 * credited / structural if structural else None
    )
    data["test_coverage_percent"] = 100.0 * credited / denom if denom else None
    data["coverage_percent"] = data["test_coverage_percent"]
    return data
