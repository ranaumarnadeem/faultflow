"""The X-isolation proof behind ``ff.py jtag``.

Grading a TCK program with the two-valued simulator is exact only when every value
that can reach TDO is known -- in the fault-free machine and in every faulty one. This
module establishes that structurally, or refuses. Pins are traced with
:mod:`faultflow.control_trace`: through buffers and inverters, and through an AND- or
OR-type gate an input holds at its controlling value.

- A *TAP flop* is clocked from ``tck`` (through buffers and inverters). Each must be
  forced by ``trst_n`` at 0 -- its clear or preset held active by ``trst_n`` at 0
  alone -- so the program's TRST lead-in sets it. With ``unforced_tap`` (IEEE 1500
  wrappers behind a SoC's TAP, their boundary cells clocked by WRCK, which is TCK) one
  that isn't is an X source instead: the grade then runs with unknowns allowed.
- Every other flop whose clock the holds keep still is *frozen*. One is a known
  constant when its clear or preset is held active by a held input, a constant, the
  chip reset (below), or the output of a flop already known -- the reset synchronizer
  in front of a collar, say -- while nothing can clear or preset it to another value.
  An unknown frozen flop's output is an X source; so is the output of a flop clocked
  from logic, and every blackbox output.
- The X closure -- forward through combinational logic and through any TAP flop an X
  can reach (on any pin) -- must not reach ``tdo``.

Stuck-at faults can't add connectivity, so the closure holds in every faulty machine.
What a fault *can* do is keep a flop out of reset: a stuck-at on a forcing path at
the level that releases it -- up a chain of known flops, too, since a flop that misses
its reset releases those it resets. :attr:`JtagSetup.reset_path_faults` lists those
(site key, fault type) pairs; the grader leaves them ungraded. The same stuck-at at
the forcing level holds the flop in reset, which is deterministic, and is graded.

Holds: every input except ``tck``/``tms``/``tdi``/``trst_n`` is held for the whole
program, at 0 unless a frozen flop's reset needs its input active (e.g. an active-high
reset held at 1); explicit holds override. Clocks held at 0 give no edges.

The chip reset (:class:`ChipReset`) is the exception: when the control TDRs also clear
on it (warptap's chip_reset), holding it active would keep them at 0, so the program
pulses it during its TRST lead-in and then holds it inactive. A frozen flop it resets
keeps its reset value afterwards, its clock held.

A version 2 program (a boundary-scan register) also drives chip inputs (``drive``) and
checks chip outputs (``observe``): the driven inputs are no holds, a flop one clocks or
resets is no frozen known flop, and the X closure must reach no observed output either
-- so the chip's outputs, which the register captures, must come from known state.

An inout pad of a version 2 program (``inouts``, the X engine only) is neither driven
nor held: the simulator gives it a tester driver -- a value and an enable input into
the pad's bus (``_faultflow_core.tester_inouts``; they follow the chip's inputs in
``input_order``) -- which the program enables where the register has released the
pad.

``clocks`` are the driven pins that are the chip's clocks (the register's clock cells).
The program moves one only while it asserts the chip reset (:mod:`faultflow.jtag.grade`
refuses a program that doesn't), so it is classified as a clock held at 0: an edge can
only reach a flop the reset holds at its known value, or one that is an X source
anyway. A clear or preset that reads such a clock holds nothing. The chip reset may be a
driven pin too (the register observes it); the program asserts it through every TRST.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from faultflow.control_trace import (
    Flop,
    Netlist,
    TraceError,
    port_bits,
    release_faults,
)


class JtagSetupError(RuntimeError):
    """The design can't be graded over JTAG as set up; the message says why."""


@dataclass(frozen=True)
class JtagPorts:
    tck: str = "tck"
    tms: str = "tms"
    tdi: str = "tdi"
    trst_n: str = "trst_n"
    tdo: str = "tdo"

    def driven(self) -> tuple[str, ...]:
        return (self.tck, self.tms, self.tdi, self.trst_n)


@dataclass(frozen=True)
class ChipReset:
    """The chip reset input the program pulses during its TRST lead-in, then holds
    inactive."""

    port: str
    active: int  # the level that resets


@dataclass(frozen=True)
class JtagSetup:
    ports: JtagPorts
    input_order: tuple[str, ...]  # every input port bit, "name" or "name[i]"
    holds: dict[str, int]  # every input bit except tck/tms/tdi/trst_n (and the pulse)
    tap_flops: tuple[str, ...]
    frozen_known: tuple[str, ...]
    x_sources: tuple[int, ...]
    reset_path_faults: frozenset[tuple[str, str]]  # (fault site key, "sa0"/"sa1")
    pulse: ChipReset | None = None
    # A version 2 program's pins: its pin name -> the netlist's port bit name.
    drive: tuple[tuple[str, str], ...] = ()
    observe: tuple[tuple[str, str], ...] = ()
    # The driven clocks, which the program moves only under the chip reset.
    still_clocks: tuple[str, ...] = ()
    # The program's inout pads: (pin name, the pad's port bit, the tester's value input,
    # its enable input). The tester inputs are in ``input_order`` after the chip's own.
    inouts: tuple[tuple[str, str, str, str], ...] = ()


def _known_value(
    net: Netlist,
    flop: Flop,
    pulsed: Mapping[str, int],
    released: Mapping[str, int],
    known: Mapping[int, int],
) -> tuple[int, set[tuple[str, str]]] | None:
    """A frozen flop's value once reset, with the faults that would release it -- or
    None if it isn't known: no control holds it, both do, or the other control could
    clear or preset it after the chip reset's pulse."""
    holding = []
    for control in flop.controls:
        found = net.forced(flop.instance, control.pin, pulsed, known)
        if found is not None and found.value == control.active:
            holding.append((control, found))
    if len(holding) != 1:
        return None
    control, found = holding[0]
    for other in flop.controls:
        if other is control:
            continue
        for values in (pulsed, released):
            held = net.forced(flop.instance, other.pin, values, known)
            if held is None or held.value == other.active:
                return None
    return control.value, release_faults(found)


def analyze(
    core: Any,
    netlist_path: str | Path,
    cell_map_path: str | Path,
    top: str,
    *,
    ports: JtagPorts,
    holds: Mapping[str, int],
    unsupported: str,
    blackbox_instances: Sequence[str] = (),
    chip_reset: ChipReset | None = None,
    drive: Sequence[tuple[str, str]] = (),
    observe: Sequence[tuple[str, str]] = (),
    clocks: Sequence[str] = (),
    allow_unknown: bool = False,
    inouts: Sequence[tuple[str, str]] = (),
    unforced_tap: bool = False,
) -> JtagSetup:
    """Classify every flop, settle the holds, and prove TDO (and every observed
    output) X-free -- or raise :class:`JtagSetupError` naming what breaks it.
    ``drive``/``observe``: the program's pins, (pin name, port bit); ``clocks``: the
    driven bits that are clocks (see the module docstring). ``allow_unknown`` (the X
    engine): an unknown may reach an output; everything else is proved as before.
    ``inouts``: the program's inout pads, (pin name, port bit): the X engine drives
    each through a tester driver of its own (a value and an enable input), which the
    chip's tri-state driver shares the pad with."""
    data = json.loads(Path(netlist_path).read_text(encoding="utf-8"))
    module = data["modules"][top]
    cell_map = json.loads(Path(cell_map_path).read_text(encoding="utf-8"))
    net = Netlist(module, cell_map)
    pad_inputs = _tester_inputs(
        core,
        netlist_path,
        cell_map_path,
        unsupported,
        blackbox_instances,
        inouts,
        dict(port_bits(module, "inout")),
        allow_unknown,
        top,
    )

    inputs = port_bits(module, "input")
    input_names = [name for name, _ in inputs]
    outputs = dict(port_bits(module, "output"))
    missing = [p for p in ports.driven() if p not in input_names]
    if missing:
        raise JtagSetupError(f"{top} has no single-bit input port {missing[0]!r}")
    if ports.tdo not in outputs:
        raise JtagSetupError(f"{top} has no single-bit output port {ports.tdo!r}")
    unknown = sorted(set(holds) - set(input_names))
    if unknown:
        raise JtagSetupError(f"holds name inputs {top} doesn't have: {unknown}")
    pins = [bit for _, bit in drive]
    absent = sorted(set(pins) - set(input_names))
    if absent:
        raise JtagSetupError(f"the TCK program drives {absent[0]}, no input of {top}")
    absent = sorted({bit for _, bit in observe} - set(outputs))
    if absent:
        raise JtagSetupError(f"the TCK program checks {absent[0]}, no output of {top}")
    both = sorted(set(pins) & set(ports.driven()))
    if both:
        raise JtagSetupError(f"the TCK program drives the TAP port {both[0]} as a pin")
    driven = {*ports.driven(), *pins}
    driven_held = sorted(set(holds) & driven)
    if driven_held:
        raise JtagSetupError(
            f"the TCK program drives {driven_held}; they can't be held"
        )
    pulsed_port = None if chip_reset is None else chip_reset.port
    if chip_reset is not None:
        if chip_reset.port not in input_names:
            raise JtagSetupError(
                f"{top} has no single-bit input port {chip_reset.port!r} (the chip "
                "reset the control TDRs clear on)"
            )
        if chip_reset.port in ports.driven():
            raise JtagSetupError(
                f"the chip reset {chip_reset.port} is a TAP port the program drives"
            )
        if chip_reset.port in holds:
            raise JtagSetupError(
                f"the TCK program pulses the chip reset {chip_reset.port} and then "
                "holds it inactive; it can't be held"
            )

    if clocks and chip_reset is None:
        raise JtagSetupError(
            f"the TCK program drives the clock {clocks[0]}: it needs a chip reset to "
            "hold the chip while the clock moves"
        )
    if absent := sorted(set(clocks) - set(pins)):
        raise JtagSetupError(f"the clock {absent[0]} is no pin the program drives")
    # What moves while flops can be clocked: a driven clock doesn't.
    moving = driven - set(clocks)

    try:
        flops = net.flops()
    except TraceError as exc:
        raise JtagSetupError(str(exc)) from exc
    tap: list[Flop] = []
    others: list[Flop] = []
    for flop in flops:
        if flop.clock.port == ports.tck:
            tap.append(flop)
        elif flop.clock.port is not None and flop.clock.port in moving:
            raise JtagSetupError(
                f"flop {flop.instance}'s clock is neither {ports.tck} nor a held input "
                "(traced through buffers and inverters)"
            )
        else:
            others.append(flop)

    # Default holds: 0, or the level that forces a frozen flop's reset.
    settled: dict[str, int] = {
        name: 0 for name in input_names if name not in moving and name != pulsed_port
    }
    for flop in others:
        if flop.clock.const is None and flop.clock.port not in settled:
            continue
        for control in flop.controls:
            port = control.trace.port
            if port is not None and port in settled and port not in clocks:
                settled[port] = control.active ^ int(control.trace.inverted)
                break
    settled.update({name: int(value) & 1 for name, value in holds.items()})

    # A clock the holds keep still gives no edges; any other is logic's, and its flop
    # an X source.
    frozen = [
        f for f in others if net.forced(f.instance, f.clock_pin, settled) is not None
    ]
    unclocked = [f for f in others if f not in frozen]

    # trst_n alone: a TAP flop a held input keeps in reset never runs.
    reset_faults: set[tuple[str, str]] = set()
    in_trst = {ports.trst_n: 0}
    unforced: list[Flop] = []
    for flop in tap:
        forcing = [
            found
            for control in flop.controls
            if (found := net.forced(flop.instance, control.pin, in_trst)) is not None
            and found.value == control.active
        ]
        if not forcing and unforced_tap:
            unforced.append(flop)
            continue
        if not forcing:
            raise JtagSetupError(
                f"TAP flop {flop.instance} isn't forced by {ports.trst_n}=0 (through "
                "buffers, inverters and gates it holds): its state after the TRST "
                "lead-in is unknown"
            )
        for found in forcing:
            reset_faults |= release_faults(found)

    # Known frozen flops, by induction: reset by the holds, the chip reset or a flop
    # already known. A driven clock moves under the chip reset, so a control reading
    # it holds nothing.
    pulsed = {name: v for name, v in settled.items() if name not in clocks}
    released = dict(pulsed)
    if chip_reset is not None:
        pulsed[chip_reset.port] = chip_reset.active
        released[chip_reset.port] = 1 - chip_reset.active
    known_q: dict[int, int] = {}
    pending = list(frozen)
    while True:
        progress = False
        for flop in list(pending):
            held = _known_value(net, flop, pulsed, released, known_q)
            if held is None:
                continue
            known_q[flop.q], faults = held
            reset_faults |= faults
            pending.remove(flop)
            progress = True
        if not progress:
            break

    x_sources = {flop.q for flop in pending} | {flop.q for flop in unclocked}
    x_sources |= {flop.q for flop in unforced}
    memories: dict[str, set[int]] = {}  # blackbox instance -> its output nets
    for instance in sorted(set(blackbox_instances) & set(net.cells)):
        for pin, bits in net.cells[instance].get("connections", {}).items():
            if net.direction(instance, pin, net.entry(instance)) == "output":
                outs = (b for b in bits if isinstance(b, int))
                memories.setdefault(instance, set()).update(outs)
    for nets in memories.values():
        x_sources |= nets

    watched = {outputs[ports.tdo]: ports.tdo}
    for _, bit in observe:
        watched.setdefault(outputs[bit], bit)
    reached_from = partial(
        _x_reached,
        core,
        str(netlist_path),
        str(cell_map_path),
        unsupported,
        list(blackbox_instances),
        tap_qs={flop.q for flop in tap},
        watched=watched,
    )
    # With unknowns allowed the grade itself keeps them: it compares and credits
    # nothing where the fault-free machine is unknown.
    if not allow_unknown and (reached := reached_from(x_sources)):
        raise _unknown_reaches(reached, watched, x_sources, memories, reached_from)
    return JtagSetup(
        ports=ports,
        input_order=tuple(input_names)
        + tuple(name for _, _, value, enable in pad_inputs for name in (value, enable)),
        inouts=tuple(pad_inputs),
        holds={n: v for n, v in settled.items() if n not in clocks},
        tap_flops=tuple(f.instance for f in tap),
        frozen_known=tuple(f.instance for f in frozen if f.q in known_q),
        x_sources=tuple(sorted(x_sources)),
        reset_path_faults=frozenset(reset_faults),
        pulse=chip_reset,
        drive=tuple(drive),
        observe=tuple(observe),
        still_clocks=tuple(clocks),
    )


def _tester_inouts_error(label: str, top: str) -> JtagSetupError:
    return JtagSetupError(
        f"the TCK program drives pad {label}, which has no tri-state driver in {top} "
        "for a tester to share it with"
    )


def _tester_inputs(
    core: Any,
    netlist_path: str | Path,
    cell_map_path: str | Path,
    unsupported: str,
    blackbox_instances: Sequence[str],
    inouts: Sequence[tuple[str, str]],
    pads: Mapping[str, int],
    allow_unknown: bool,
    top: str,
) -> list[tuple[str, str, str, str]]:
    """The program's inout pads with their tester inputs, (pin name, port bit, value
    input, enable input) -- or raise :class:`JtagSetupError`."""
    if not inouts:
        return []
    if not allow_unknown:
        raise JtagSetupError(
            f"the TCK program drives the inout pad {inouts[0][1]}: an inout is graded "
            "on the X engine ([simulation] engine = x)"
        )
    absent = sorted({label for _, label in inouts} - set(pads))
    if absent:
        raise JtagSetupError(f"the TCK program names {absent[0]}, no inout of {top}")
    found = {
        label: (value, enable)
        for label, value, enable in core.tester_inouts(
            str(netlist_path),
            str(cell_map_path),
            f"{unsupported}+io+x",
            list(blackbox_instances),
        )
    }
    result = []
    for pin, label in inouts:
        if label not in found:
            raise _tester_inouts_error(label, top)
        value, enable = found[label]
        result.append((pin, label, value, enable))
    return result


def _x_reached(
    core: Any,
    netlist_path: str,
    cell_map_path: str,
    unsupported: str,
    blackbox_instances: list[str],
    sources: set[int],
    *,
    tap_qs: set[int],
    watched: Mapping[int, str],
) -> set[int]:
    """The watched outputs (``watched``: net -> name) an unknown on ``sources`` can
    reach, grown through combinational logic and through TAP flops until it stops."""
    x_nets = set(sources)
    x_flops: set[int] = set()
    reached: set[int] = set()
    while x_nets:
        reach = core.combinational_reach(
            netlist_path, cell_map_path, sorted(x_nets), unsupported, blackbox_instances
        )
        reached |= set(reach["observable"]) & set(watched)
        fresh = {q for q, _pin in reach["flop_inputs"] if q in tap_qs} - x_flops
        if not fresh:
            break
        x_flops |= fresh
        x_nets = x_nets | fresh
    return reached


def _unknown_reaches(
    reached: set[int],
    watched: Mapping[int, str],
    sources: set[int],
    memories: Mapping[str, set[int]],
    reached_from: Callable[[set[int]], set[int]],
) -> JtagSetupError:
    """The refusal: the outputs an unknown reaches, TDO first, and the memories
    (blackboxes) whose own outputs reach one of them."""
    pins = [name for net, name in watched.items() if net in reached]
    listed = ", ".join(pins[:8]) + (" ..." if len(pins) > 8 else "")
    culprits = [name for name, nets in memories.items() if reached_from(nets)]
    origin = f", from {', '.join(culprits)}" if culprits else ""
    return JtagSetupError(
        f"an unknown value can reach {listed}{origin}: X sources "
        f"{sorted(sources)[:8]} (blackbox outputs, flops clocked from logic and "
        "frozen flops nothing keeps in reset) reach them through logic or TAP flops"
    )
