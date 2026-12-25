"""The X scan protocol replay the X engine's scan tests check their credit with
(tests/python/x_scan_replay.py) compares every bit of a bus output, as the
two-valued replay (scan_credit.py) and the campaign do. It used to pass a bus
output by its bare name, which the core reads as bit 0, so a credit only a
higher bit shows looked unreproduced.

bq: q[0] <= a; r <= b; q[1] = r & a -- the AND's input from a, stuck at 0, is
seen at q[1] alone."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from x_scan_replay import Design, campaign, not_reproduced, protocol

BQ = Design(
    "bq",
    """
module bq(input clk, input a, input b, output [1:0] q);
  reg q0, r;
  always @(posedge clk) begin q0 <= a; r <= b; end
  assign q = {r & a, q0};
endmodule
""",
    ("a", "b"),
)


@pytest.mark.integration
def test_the_x_replay_compares_every_bit_of_a_bus_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from faultflow.runner.runner import _load_core

    if shutil.which("yosys") is None or _load_core() is None:
        pytest.skip("needs Yosys on PATH and the C++ core")
    monkeypatch.chdir(tmp_path)
    cfg, patterns = campaign(tmp_path, BQ, "stuck_at", "loc")
    assert protocol(cfg, "bq", intest=False).outputs == ["q[0]", "q[1]"]
    assert not_reproduced(cfg, "bq", patterns, "stuck_at", "loc", False) == []
