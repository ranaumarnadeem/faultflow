"""Queries over many fault sites stay under SQLite's limit of 32766 variables a
statement: a large core has more scan flops than that."""

from __future__ import annotations

from pathlib import Path

import pytest

from faultflow.db.sqlite import connect, init_schema
from faultflow.scan.detection_pipeline import _termination_sweep_q_stems


@pytest.mark.unit
def test_the_q_stem_sweep_takes_more_sites_than_sqlite_variables(
    tmp_path: Path,
) -> None:
    keys = frozenset(f"net{i}:Q" for i in range(40_000))
    with connect(tmp_path / "faults.sqlite") as conn:
        init_schema(conn)
        assert _termination_sweep_q_stems(conn, 1, keys) == 0
