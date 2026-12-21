"""A test setup program (:mod:`faultflow.scan.setup`) that plays TCK periods through a
JTAG TAP: how the static controls behind a TAP get their values before a scan test.

The TAP's pins are inputs of the chip like any other (TCK isn't a scan clock): each
TCK period is two cycles, TCK low and TCK high, TMS and TDI the same in both. The
program starts with TRST and the chip reset asserted, so every flop they clear starts
from a known state whatever the chip powered up in; it releases both and walks the TAP
to Run-Test/Idle, where the periods of a retargeted IJTAG program (warptap) begin; and
it ends with TCK low and the TAP's inputs at 0, as the scan test holds them -- no edge
between the program and the test.

Where TCK is a scan clock (``pulse_tck``: IEEE 1500 wrappers behind a SoC's TAP, WRCK
their TCK) each period is one cycle that pulses it instead, TMS and TDI applied first.
The TAP's state moves on the rising edge only, so a falling-edge flop sees the same
state as with the two cycles.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from faultflow.scan.setup import SetupCycle


@dataclass(frozen=True)
class TapPins:
    tck: str = "tck"
    tms: str = "tms"
    tdi: str = "tdi"
    trst_n: str = "trst_n"


def tap_setup(
    periods: Sequence[tuple[int, int]],
    *,
    reset_port: str,
    reset_active_low: bool,
    pins: TapPins = TapPins(),
    pulse_tck: bool = False,
) -> tuple[SetupCycle, ...]:
    """The program for ``periods`` ((TMS, TDI) of each TCK period, from
    Run-Test/Idle): reset, release, one period to Run-Test/Idle, the periods, and a
    last cycle at rest."""
    idle = int(reset_active_low)  # the chip reset's inactive level

    def cycle(tck: int, tms: int = 0, tdi: int = 0, trst_n: int = 1) -> SetupCycle:
        active = 1 - idle
        level = idle if trst_n else active
        values = {
            pins.tck: tck,
            pins.tms: tms,
            pins.tdi: tdi,
            pins.trst_n: trst_n,
            reset_port: level,
        }
        if pulse_tck:  # a scan clock: 0 unless pulsed
            del values[pins.tck]
        return SetupCycle(tuple(sorted(values.items())))

    def period(tms: int, tdi: int) -> tuple[SetupCycle, ...]:
        if pulse_tck:
            return (SetupCycle(cycle(0, tms, tdi).inputs, (pins.tck,)),)
        return cycle(0, tms, tdi), cycle(1, tms, tdi)

    cycles = [cycle(0, tms=1, trst_n=0), cycle(0, tms=1, trst_n=0)]
    cycles += [cycle(0, tms=1)]
    cycles += period(0, 0)
    for tms, tdi in periods:
        cycles += period(tms, tdi)
    cycles.append(cycle(0))
    return tuple(cycles)
