"""The chip number of a faultflow_project_v2 SoC (faultflow.project.soc_aggregate):
faults counted once by their identities, and the guards."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from faultflow.db import connect, init_schema
from faultflow.project.identity import SOC, Identity
from faultflow.project.soc_aggregate import AggregateError, Scope, aggregate_soc

# (site key, fault type, status, exclusion, collapsed)
Fault = tuple[str, str, str, str, bool]


def _db(path: Path, campaign_type: str, faults: list[Fault]) -> Path:
    with connect(path) as conn:
        init_schema(conn)
        cursor = conn.execute(
            "INSERT INTO campaigns (campaign_type, top, netlist_hash, cell_lib_hash, "
            "config_hash, template_hash, yosys_version, faultflow_version, "
            "collapsing, unsupported_cells, include_clock_faults, "
            "include_reset_faults) VALUES (?, 't', '', '', '', '', '', '', 0, "
            "'fail', 0, 0)",
            (campaign_type,),
        )
        campaign = cursor.lastrowid
        for key, fault_type, status, exclusion, collapsed in faults:
            conn.execute(
                "INSERT INTO faults (campaign_id, fault_site_key, net_id, net_name, "
                "compiled_net_index, fault_type, status, exclusion, collapsed_into) "
                "VALUES (?, ?, 0, '', 0, ?, ?, ?, ?)",
                (
                    campaign,
                    key,
                    fault_type,
                    status,
                    exclusion,
                    1 if collapsed else None,
                ),
            )
        conn.commit()
    return path


def _block(tmp_path: Path, name: str, faults: list[Fault]) -> Scope:
    path = _db(tmp_path / f"{name}.sqlite", "scan", faults)
    return Scope(name, path, "scan", lambda key: [(name, key)])


def _soc(
    tmp_path: Path, faults: list[Fault], identities: dict[str, list[Identity]]
) -> Scope:
    path = _db(tmp_path / "soc.sqlite", "scan_extest", faults)
    return Scope(
        SOC, path, "scan_extest", lambda key: identities.get(key, [(SOC, key)])
    )


def test_a_wire_between_two_blocks_is_one_fault_both_blocks_leave_to_the_soc(
    tmp_path: Path,
) -> None:
    """A's port y and B's port a are one SoC net, 9: each block leaves its port
    stem to EXTEST, which grades it once."""
    block_a = _block(
        tmp_path,
        "A",
        [
            ("net:1:stem", "sa0", "detected", "none", False),
            ("net:2:stem", "sa0", "excluded", "wbr_decoupled", False),
        ],
    )
    block_b = _block(
        tmp_path,
        "B",
        [
            ("net:3:stem", "sa0", "undetected", "none", False),
            ("net:4:stem", "sa0", "excluded", "wbr_decoupled", False),
            ("net:5:stem", "sa0", "excluded", "clock", False),
        ],
    )
    soc = _soc(
        tmp_path,
        [
            ("net:9:stem", "sa0", "detected", "none", False),
            ("net:10:stem", "sa0", "detected", "none", False),
            ("net:11:stem", "sa0", "excluded", "wbr_decoupled", False),
        ],
        {
            "net:9:stem": [("A", "net:2:stem"), ("B", "net:4:stem")],
            "net:11:stem": [("A", "net:1:stem")],
        },
    )
    chip = aggregate_soc("soc2", [block_a, block_b, soc])
    assert (chip.chip_denominator, chip.chip_detected) == (4, 3)
    assert chip.chip_coverage_percent == 75.0
    assert [s.owned for s in chip.scopes] == [1, 1, 2]
    assert chip.guards["no_fault_counted_twice"]


def test_a_fault_counted_twice_or_left_to_no_one_is_refused(tmp_path: Path) -> None:
    block = _block(tmp_path, "A", [("net:1:stem", "sa0", "detected", "none", False)])
    both = _soc(
        tmp_path,
        [("net:9:stem", "sa0", "detected", "none", False)],
        {"net:9:stem": [("A", "net:1:stem")]},
    )
    with pytest.raises(AggregateError, match="counted by two scopes"):
        aggregate_soc("soc2", [block, both])
    left = tmp_path / "left"
    left.mkdir()
    block = _block(
        left, "A", [("net:2:stem", "sa1", "excluded", "wbr_decoupled", False)]
    )
    nobody = _soc(left, [("net:9:stem", "sa1", "detected", "none", False)], {})
    with pytest.raises(AggregateError, match="no other scope grades"):
        aggregate_soc("soc2", [block, nobody])
    # Unless the glue ties it, or the SoC accounts for it by design.
    assert aggregate_soc("soc2", [block, nobody], tied=[("A", "net:2:stem")])
    excluded = left / "excluded"
    excluded.mkdir()
    by_design = _soc(
        excluded,
        [
            ("net:9:stem", "sa1", "detected", "none", False),
            ("net:8:stem", "sa1", "excluded", "clock", False),
        ],
        {"net:8:stem": [("A", "net:2:stem")]},
    )
    assert aggregate_soc("soc2", [block, by_design]).chip_denominator == 1
    with pytest.raises(AggregateError, match="aren't distinct"):
        aggregate_soc("soc2", [block, block])


def test_a_scope_without_its_campaign_is_refused(tmp_path: Path) -> None:
    path = _db(tmp_path / "x.sqlite", "scan", [])
    scope = Scope("A", path, "scan_extest", lambda key: [("A", key)])
    with pytest.raises(AggregateError, match="no scan_extest run"):
        aggregate_soc("soc2", [scope])
    assert sqlite3.connect(path)


def _jtag_run(path: Path, detected: list[tuple[str, str]]) -> None:
    """A grade of the integrity program on the one campaign of the database `path`
    that detects the faults `detected`."""
    from faultflow.jtag.store import ensure_tables

    with connect(path) as conn:
        ensure_tables(conn)
        (campaign,) = conn.execute("SELECT MAX(id) FROM campaigns").fetchone()
        run = conn.execute(
            "INSERT INTO jtag_runs (campaign_id, run_key, program_digest, tests, "
            "periods, graded, reset_path, holds) VALUES (?, 'k', 'd', '[]', 7, 5, 0, "
            "'{}')",
            (campaign,),
        ).lastrowid
        for key, fault_type in detected:
            conn.execute(
                "INSERT INTO jtag_detections (run_id, fault_id, test, period) "
                "SELECT ?, id, 't', 0 FROM faults WHERE fault_site_key = ? AND "
                "fault_type = ?",
                (run, key, fault_type),
            )
        conn.commit()


def test_the_taps_faults_join_the_combined_number_once(tmp_path: Path) -> None:
    """The TAP's faults scan leaves to JTAG are added, but for one another scope
    grades (a mode pin's stem, which is also the block's), and what JTAG detects beside
    them counts as detected: an undetected fault of the SoC's EXTEST, and one scan took
    for redundant."""
    block = _block(
        tmp_path,
        "A",
        [
            ("net:1:stem", "sa0", "undetected", "none", False),
            ("net:2:stem", "sa0", "detected", "none", False),
        ],
    )
    faults: list[Fault] = [
        ("net:9:stem", "sa0", "excluded", "jtag", False),  # A's net 1
        ("net:20:stem", "sa0", "excluded", "jtag", False),
        ("net:21:stem", "sa0", "excluded", "jtag", False),
        ("net:22:stem", "sa0", "excluded", "jtag", True),
        ("net:23:stem", "sa0", "undetected", "none", False),
        ("net:24:stem", "sa0", "redundant", "none", False),
        ("net:25:stem", "sa0", "redundant", "none", False),
        ("net:26:stem", "sa0", "excluded", "clock", False),
    ]
    soc = _soc(tmp_path, faults, {"net:9:stem": [("A", "net:1:stem")]})
    alone = aggregate_soc("soc2", [block, soc])
    assert alone.tap is None and alone.combined is None
    assert (alone.chip_denominator, alone.chip_detected) == (3, 1)
    found = ("net:9:stem", "net:20:stem", "net:23:stem", "net:24:stem")
    _jtag_run(soc.db_path, [(key, "sa0") for key in found])
    chip = aggregate_soc("soc2", [block, soc])
    # Scan's number is what it was.
    assert (chip.chip_denominator, chip.chip_detected) == (3, 1)
    assert chip.tap is not None
    # Owned: nets 20 and 21, and net 24, which the program detects.
    assert (chip.tap.owned, chip.tap.owned_detected) == (3, 2)
    # Beside them: net 23, and A's net 1 through its SoC stem.
    assert chip.tap.also_detected == 2
    assert chip.combined == (6, 5)
