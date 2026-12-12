"""A latch the scan view holds closed while the chip opens it, on the X engine.

lc: q1 <= a; q3 <= b; latch l open while clk is 1, l = q1 & q3; q2 <= l.

The view holds the clock at its off level, so the latch is closed there and powers
up unknown. On the chip every clock pulse opens it: each shift of the load, and the
launch. A fault on its data -- the AND -- acts there too, so the faulty chip's latch
may hold another value than the good one's at the capture, and a capture can show it.
The view's SAT gives both machines' latches one held value, so such a fault is UNSAT
there; the hold twin, which frees the clock and observes what the clock cells read,
settles it (hold_unresolved), and none is left redundant. Every fault left redundant
is checked against every load and input value on the scan protocol oracle
(redundant_detected), which runs a stuck-at off the scan path in the load as the
chip does."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from x_scan_replay import Design, campaign, redundant_detected

LC = Design(
    "lc",
    """
module lc(input clk, input a, input b, output y);
  reg q1, q2, q3, l;
  always @(posedge clk) begin q1 <= a; q3 <= b; end
  always @* if (clk) l = q1 & q3;
  always @(posedge clk) q2 <= l;
  assign y = q2;
endmodule
""",
    ("a", "b"),
)


@pytest.fixture
def flow_tools() -> None:
    from faultflow.runner.runner import _load_core

    if shutil.which("yosys") is None or _load_core() is None:
        pytest.skip("needs Yosys on PATH and the C++ core")


@pytest.mark.integration
@pytest.mark.parametrize(
    ("model", "launch"), [("stuck_at", "loc"), ("transition", "loc")]
)
def test_no_fault_a_load_or_launch_shows_through_the_latch_is_redundant(
    tmp_path: Path,
    flow_tools: None,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    launch: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg, _ = campaign(tmp_path, LC, model, launch)
    assert redundant_detected(cfg, LC, model, launch) == []
