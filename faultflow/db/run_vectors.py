"""The vectors a combinational campaign's credit rests on, across its runs.

Detections add up over a campaign's runs, but a run's rows in ``vectors`` are its own.
A resumed run therefore starts from the earlier ones (:func:`carry_vectors`), so every
completed run holds, on its own, a set that detects all the campaign credits."""

from __future__ import annotations

import sqlite3
from typing import Any


def earlier_vectors(
    conn: sqlite3.Connection, campaign_id: int
) -> list[tuple[str, str]]:
    """The (launch pattern, pattern) pairs of the campaign's last completed run, then
    those of the runs cut off after it, each once; the launch is empty but in a
    transition campaign."""
    rows = conn.execute(
        "SELECT launch_pattern, pattern FROM vectors WHERE campaign_id = ? "
        "AND run_id >= COALESCE((SELECT MAX(id) FROM runs WHERE campaign_id = ? "
        "AND status = 'complete'), 0) ORDER BY run_id, vector_index",
        (campaign_id, campaign_id),
    ).fetchall()
    return list(dict.fromkeys((str(row[0]), str(row[1])) for row in rows))


def carry_vectors(
    core: Any,
    db_path: str,
    campaign_id: int,
    run_id: int,
    source: str,
    earlier: list[tuple[str, str]],
) -> None:
    """Write ``earlier`` as the first vectors of the new run ``run_id``."""
    if not earlier:
        return
    core.append_vectors(
        db_path,
        campaign_id,
        run_id,
        source,
        [pattern for _, pattern in earlier],
        1,
        [launch for launch, _ in earlier],
    )
    core.update_run_vector_count(db_path, run_id, len(earlier))


def finished_run(
    conn: sqlite3.Connection, campaign_id: int, *, compacted: bool
) -> sqlite3.Row | None:
    """The campaign's last run where it left nothing to do: completed by ATPG (and
    ``compacted``, where the config asks for it) with no fault to target."""
    run: sqlite3.Row | None = conn.execute(
        "SELECT * FROM runs WHERE campaign_id = ? ORDER BY id DESC LIMIT 1",
        (campaign_id,),
    ).fetchone()
    if run is None or run["status"] != "complete" or not run["atpg_terminal_reason"]:
        return None
    if compacted and not str(run["vector_source"]).startswith("compacted"):
        return None
    left = conn.execute(
        "SELECT 1 FROM faults WHERE campaign_id = ? AND status IN "
        "('undetected', 'possible') AND exclusion = 'none' "
        "AND collapsed_into IS NULL AND protocol_unresolved = 0 "
        "AND blackbox_unresolved = 0 LIMIT 1",
        (campaign_id,),
    ).fetchone()
    return run if left is None else None
