"""The bindings refuse a fault they can't grade: a net the netlist hasn't, or a type
code that is neither stuck-at's. They used to read past the net arrays (a crash), or to
grade another fault."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import faultflow.runner.runner as runner_mod

ROOT = Path(__file__).resolve().parents[3]
C17 = ROOT / "tests/benchmarks/iscas85/synth_sky130/c17.json"
CELLS = ROOT / "cells/sky130/sky130_fd_sc_hd.json"


@pytest.fixture
def core() -> Any:
    found = runner_mod._load_core()
    if found is None:
        pytest.skip("C++ extension _faultflow_core is required")
    return found


def _grades(core: Any, policy: str) -> list[Any]:
    """Each preloaded grading binding, taking one (fault id, net, type code)."""
    order = runner_mod._atpg_pi_names(C17, "c17")
    zeros, ones = ({name: bit for name in order} for bit in (False, True))
    where = (str(C17), str(CELLS))
    return [
        lambda t: core.simulate_tentative_preloaded(*where, [t], ones, order, policy),
        lambda t: core.simulate_transition_tentative_preloaded(
            *where, [t], zeros, ones, order, policy
        ),
        lambda t: core.compaction_detections_preloaded(
            *where, ones, order, [t], policy
        ),
    ]


@pytest.mark.parametrize("policy", ["fail", "fail+x"])
def test_a_net_the_netlist_has_not_is_refused(core: Any, policy: str) -> None:
    for grade in _grades(core, policy):
        grade((1, 0, 0))
        with pytest.raises((IndexError, RuntimeError), match="not a net"):
            grade((1, 1_000_000, 0))
        with pytest.raises((RuntimeError, TypeError, ValueError)):
            grade((1, -1, 0))


@pytest.mark.parametrize("policy", ["fail", "fail+x"])
@pytest.mark.parametrize("code", [2, 255, 256, -1])
def test_a_type_code_other_than_0_or_1_is_refused(
    core: Any, policy: str, code: int
) -> None:
    for grade in _grades(core, policy):
        with pytest.raises((RuntimeError, TypeError, ValueError)):
            grade((1, 0, code))
