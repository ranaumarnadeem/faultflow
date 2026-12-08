"""The declared clocks ([clocks] ports / off, add_clock) against the scan clocks.

The scan clocks are found from the netlist: each scan flop's clock pin traced to
an input port (faultflow.scan.clock_gates.clock_path). Declaring them is optional
for a design with one; a design with more must declare every one, so the domains a
test pulses are the ones its author named. Each declared clock's off level -- the
level it idles at between pulses -- is the level every scan test holds it at."""

from __future__ import annotations

from collections.abc import Collection, Sequence

from faultflow.config import ClockSpec
from faultflow.scan.errors import ScanError


def resolve_declared_clocks(
    scan_clock_ports: Sequence[str],
    input_ports: Collection[str],
    declared: Sequence[ClockSpec],
    groups: Sequence[Sequence[str]],
    implicit: Collection[str] = (),
) -> tuple[int, ...]:
    """Each scan clock's off level, in `scan_clock_ports`' order: its declared
    level, else 0. Raises ScanError when a design with more than one scan clock
    doesn't declare each, when a declared clock isn't an input of the design, or
    when a [clocks] group names something that isn't a scan clock. A declared
    input that clocks no scan flop (a JTAG TAP left out of scan) is allowed: it
    isn't pulsed. `implicit`: clocks FaultFlow brought itself (its IEEE 1500
    wrapper's WRCK, faultflow.wrap.record.wrapper_clock): declared already, at
    0 unless declared otherwise, and not counted -- a wrapped one-clock core
    declares nothing."""
    inputs = set(input_ports)
    declared_off: dict[str, int] = {}
    unknown: list[str] = []
    # A bus declared by name declares each of its bits; a bit's own declaration
    # wins (bits after buses).
    for clock in sorted(declared, key=lambda clock: clock.port in inputs):
        bits = [name for name in input_ports if name.startswith(f"{clock.port}[")]
        if clock.port in inputs:
            bits = [clock.port]
        elif not bits:
            unknown.append(clock.port)
        declared_off.update(dict.fromkeys(bits, clock.off_state))
    if unknown:
        raise ScanError(
            f"[clocks] ports: {', '.join(unknown)} is not an input of the design"
        )
    own = [port for port in scan_clock_ports if port not in set(implicit)]
    if len(own) > 1:
        missing = [port for port in own if port not in declared_off]
        if missing:
            raise ScanError(
                f"the design has {len(scan_clock_ports)} scan clocks "
                f"({', '.join(scan_clock_ports)}): declare each in [clocks] ports "
                f"(add_clock); not declared: {', '.join(missing)}"
            )
    scan = set(scan_clock_ports)
    for group in groups:
        stray = [name for name in group if name not in scan]
        if stray:
            raise ScanError(
                f"[clocks] groups: {stray[0]} is not a scan clock "
                f"({', '.join(scan_clock_ports) or 'none'})"
            )
    return tuple(int(declared_off.get(port, 0)) for port in scan_clock_ports)
