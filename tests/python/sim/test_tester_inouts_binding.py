"""Tester drivers on inout pads (X2a): the "+io" graph policy gives each inout pad bit a
tristate buffer drives a value and an enable input the sequence simulators can drive, as
a tester does while the chip's own driver is off.
Fixture tests/cpp/fixtures/tiny_pad.json: pad = ebufn(d, oe_n) with y = pad & c;
v[0], v[1] driven by two ebufn; p_in an inout nothing drives."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = ROOT / "tests/cpp/fixtures/tiny_pad.json"
CELL_MAP = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
IO = "fail+io+x"
INPUTS = ["d", "oe_n", "c", "pad.tester_value", "pad.tester_enable"]


def _index(core: Any, policy: str, key: str) -> int:
    (found,) = [
        int(row["compiled_net_index"])
        for row in core.list_site_keys(str(FIXTURE), str(CELL_MAP), policy, [])
        if row["site_key"] == key
    ]
    return found


@pytest.mark.unit
def test_every_inout_bit_a_tristate_buffer_drives_is_listed(
    require_cpp_core: None,
) -> None:
    import _faultflow_core as core  # type: ignore[import-not-found]

    found = core.tester_inouts(str(FIXTURE), str(CELL_MAP), IO, [])
    # (label, value input, enable input)
    assert sorted(found) == [
        ("pad", "pad.tester_value", "pad.tester_enable"),
        ("v[0]", "v[0].tester_value", "v[0].tester_enable"),
        ("v[1]", "v[1].tester_value", "v[1].tester_enable"),
    ]
    assert core.tester_inouts(str(FIXTURE), str(CELL_MAP), "fail+x", []) == []


@pytest.mark.unit
def test_every_site_of_the_plain_graph_is_still_there(require_cpp_core: None) -> None:
    """The graph with tester drivers has the same sites and nine nets more (a value,
    an enable and a private driver net for each of three pads). Compiled indices may
    differ between the two, so a fault is found by its site key."""
    import _faultflow_core as core  # type: ignore[import-not-found]

    def keys(policy: str) -> set[str]:
        return {
            str(row["site_key"])
            for row in core.list_site_keys(str(FIXTURE), str(CELL_MAP), policy, [])
        }

    plain, io = keys("fail+x"), keys(IO)
    assert plain < io
    assert len(io - plain) == 9


@pytest.mark.unit
def test_a_tester_driven_pad_is_graded_where_the_chip_leaves_it_floating(
    require_cpp_core: None,
) -> None:
    import _faultflow_core as core  # type: ignore[import-not-found]

    # Chip off (oe_n high); the tester drives 0, then 1, onto the pad: the pad reads
    # what it drives, so a pad stuck at 1 shows in the first sample and one stuck at 0
    # in the second. With the tester off the pad floats: X, never a detection.
    cycles = [
        [False, True, True, False, True],
        [False, True, True, True, True],
        [False, True, True, True, False],
    ]
    pad = _index(core, IO, "net:10:stem")
    result = core.simulate_sequence_faults_x(
        str(FIXTURE),
        str(CELL_MAP),
        INPUTS,
        cycles,
        [True, True, True],
        ["pad"],
        [(pad, 1), (pad, 0)],
        unsupported_policy=IO,
    )
    assert result["golden"] == [[0], [1], [None]]
    assert result["first_definite"] == [0, 1]
    # Where the fault-free pad floats (X) nothing is compared.
    assert result["first_possible"] == [-1, -1]


@pytest.mark.unit
def test_the_chip_driving_the_pad_while_the_tester_does_too_is_a_conflict(
    require_cpp_core: None,
) -> None:
    import _faultflow_core as core  # type: ignore[import-not-found]

    cycles = [[True, False, True, False, True], [True, False, True, True, True]]
    result = core.simulate_sequence_faults_x(
        str(FIXTURE),
        str(CELL_MAP),
        INPUTS,
        cycles,
        [True, True],
        ["pad"],
        [],
        unsupported_policy=IO,
    )
    assert result["golden"] == [[None], [1]]  # fighting: X; agreeing: the value


@pytest.mark.unit
def test_a_tester_needs_the_x_engine(require_cpp_core: None) -> None:
    import _faultflow_core as core  # type: ignore[import-not-found]

    with pytest.raises(ValueError, match="X engine"):
        core.tester_inouts(str(FIXTURE), str(CELL_MAP), "fail+io", [])
