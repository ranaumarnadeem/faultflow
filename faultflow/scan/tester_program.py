"""The cycles a tester applies to run exported scan patterns on the chip, cycle for
cycle as FaultFlow grades them (``scan_pattern_sim.cpp``): each pattern alone -- its
test setup program (``[scan] test_setup``), the preamble's pulses, the load, a
transition pattern's launch, the capture, then the unload -- or, overlapped, each
load also unloading the pattern before. A cycle gives every input but the scan
clocks its value, the outputs it compares at the strobe (the clocks low, before
their edge), and whether the clocks pulse at its end -- all of them, but in a setup
cycle only those it names. The real-cell replay drives the PDK's cell models with
these cycles, and the STIL writer writes them.

The chip is the netlist a tester connects to: the scanned one, or with scan
compression or compaction the one ``scan-compress`` or ``scan-compact`` composed
(with both, the compacted netlist holds the decompressor too). A compressed
pattern's channel words (``channel_seqs``) are driven on the compression channels,
one per shift of the load, and the decompressor's cells load the chains; the
channels are 0 in every other cycle. A compacted unload is compared on the
compactor's channels, each channel bit the XOR of the unload bits it reads. Each
scan clock idles at its off level ([clocks] off, recorded in the manifest: 0 unless
declared); a pulse takes it to the other level and back, within the cycle."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping, NamedTuple, Sequence

from faultflow.scan.errors import ScanError
from faultflow.scan.manifest import manifest_clock_net_ids, manifest_clock_off_states
from faultflow.scan.setup import SetupCycle, setup_from_list
from faultflow.scan.sharing import shared_scan_inputs

# The pattern blocks of a run for both fault models (faultflow.scan.combined), whose
# patterns name their models: the ones with a launch and a capture pulse, for either
# model, and those with a capture alone, for the stuck-at faults no launch leaves
# visible. A run for one model has patterns of one kind, in one block.
TWO_CLOCK = "two_clock"
ONE_CLOCK = "one_clock"
ONE_BLOCK = "_pattern_"

# A pattern's phases, in the order its cycles come.
PHASES = ("setup", "preamble", "load", "launch", "capture", "unload")

# The scanned design's instance in a composed netlist (insert_continuous_compression,
# insert_compaction): its cells are named "core_inst__<cell>" there.
CORE_INSTANCE = "core_inst"

# A manifest's key for a view of the chip a tester reaches through plain pins, not
# the decompressor's channels and the compactor's: {"scan_inputs": [...],
# "scan_outputs": [...]}, each chain's pin by chain index, "" for a chain without
# one (faultflow.wrap.serial). The compression bypass (faultflow.scan.bypass) adds
# what holds its pin, "held" or "shift_held", and "functional_inputs", the scan-in
# pins that are functional inputs too: Chip's fields.
PLAIN_ACCESS = "plain_access"
# A SoC manifest's view of one compressed block's INTEST: the block's record of
# faultflow.project.soc_flow's ``compressed_blocks`` (the pins its channels reach).
BLOCK_ACCESS = "block_access"


def port_bits(ports: Mapping[str, Any], direction: str) -> list[str]:
    """Each bit of the ports in `direction`, by the name a pattern gives it: the
    port's name, or "port[i]" for bit i of a bus."""
    found: list[str] = []
    for name, port in ports.items():
        if port.get("direction") != direction:
            continue
        width = len(port.get("bits", []))
        found += [name] if width == 1 else [f"{name}[{i}]" for i in range(width)]
    return found


def _bus(port: str, width: int) -> tuple[str, ...]:
    return (port,) if width == 1 else tuple(f"{port}[{k}]" for k in range(width))


@dataclass(frozen=True)
class Chip:
    """The netlist a tester connects to and its pins' roles. Chains are numbered
    as the scan manifest numbers them."""

    top: str
    # Its top module (Yosys JSON).
    module: Mapping[str, Any] = field(repr=False)
    # The same as sky130 Verilog, when it was written.
    netlist: Path | None
    # The scanned design's cells' name prefix in it.
    instance_prefix: str
    clocks: tuple[str, ...]
    scan_enable: str
    # The pins loading each chain; none with compression.
    scan_ins: tuple[str, ...]
    # The pins unloading each chain; none with compaction.
    scan_outs: tuple[str, ...]
    # With compression, the channel bits its decompressor takes: channel k on the
    # k-th.
    channel_ins: tuple[str, ...]
    # With compaction, the channel bits, and the chains each reads (XORed).
    channel_bits: tuple[str, ...]
    fanout: tuple[tuple[int, ...], ...]
    chain_lengths: Mapping[int, int]
    max_chain_length: int
    # With compression, the shifts a load takes beyond the longest chain's (the
    # continuous decompressor's warm-up: the first scan-ins fall off the chains'
    # far ends); the unload takes the longest chain's alone.
    warmup: int = 0
    # Each scan clock's off level, by name: the level it idles at; a pulse takes
    # it to the other level and back.
    clock_off: Mapping[str, int] = field(default_factory=dict)
    # With compression, the decompressor's clock: it re-arms the ring's clear (the
    # scan enable's rise, seen through a flop of the previous scan enable) only on
    # a pulse of this clock with scan enable low. "" without a decompressor.
    reseed_clock: str = ""
    # The module's Yosys JSON file, which FaultFlow's own simulator replays the
    # tester program on (scan.chip_replay). None for a chip built by hand.
    json_path: Path | None = None
    # Scan-in pins that are functional inputs too (faultflow.scan.sharing): a
    # capture drives the pattern's value on them, not 0.
    functional_ins: tuple[str, ...] = ()
    # Inputs held at 0 while the chains shift, whatever the pattern gives them in
    # its capture: a decompressor's shared channel pins (but for the words of the
    # load) and a shared bypass pin.
    shift_low: tuple[str, ...] = ()
    # Inputs held at a level in every cycle, whatever the pattern gives them, and
    # only while the chains shift (in the capture the pattern's own value): the
    # compression bypass's pin, one of its own or a functional one.
    held: Mapping[str, int] = field(default_factory=dict)
    shift_held: Mapping[str, int] = field(default_factory=dict)

    @property
    def inputs(self) -> list[str]:
        return port_bits(self.module["ports"], "input")

    @property
    def outputs(self) -> list[str]:
        return port_bits(self.module["ports"], "output")


def _enabled(entry: Any) -> dict[str, Any] | None:
    return entry if isinstance(entry, dict) and entry.get("enabled") else None


class _Netlist(NamedTuple):
    """What a tester connects to: its module, the instance prefix the scanned design's
    cells have in it, its gate-level Verilog and its JSON."""

    top: str
    module: Mapping[str, Any]
    prefix: str
    verilog: Path | None
    json_path: Path


def _whole_chip(manifest: Mapping[str, Any], scanned: Mapping[str, Any]) -> _Netlist:
    """The netlist a tester connects to: the scanned design (`scanned`, its module) in
    the decompressor and compactor scan-compress and scan-compact composed around it,
    a SoC's in the channel network generated for its blocks -- every kind of pattern's
    -- or itself."""
    compression = _enabled(manifest.get("compression"))
    compaction = _enabled(manifest.get("compaction"))
    if compression and compaction and not compaction.get("with_decompressor"):
        raise ScanError(
            "scan-compact composed the chip before scan-compress inserted the "
            "decompressor: run scan-compact again"
        )
    composed, dft = compaction or compression, manifest.get("dft")
    around: Mapping[str, Any]
    if composed is not None and isinstance(dft, dict):
        # A SoC's network around its own composed chip: the design two levels in.
        verilog = dft.get("sky130_verilog")
        path = Path(str(dft["json"]))
        module = json.loads(path.read_text("utf-8"))["modules"][str(dft["top"])]
        return _Netlist(
            str(dft["top"]),
            module,
            f"{CORE_INSTANCE}__{CORE_INSTANCE}__",
            Path(str(verilog)) if verilog else None,
            path,
        )
    if composed is not None:
        around, top, path = (
            composed,
            composed["composed_top"],
            composed["composed_json"],
        )
    elif isinstance(dft, dict):
        around, top, path = dft, dft["top"], dft["json"]
    else:
        around, top, path = manifest, manifest["top"], manifest["generic_json"]
    verilog = around.get("sky130_verilog")
    gates = Path(str(verilog)) if verilog else None
    if around is manifest:
        return _Netlist(str(top), scanned, "", gates, Path(str(path)))
    module = json.loads(Path(str(path)).read_text("utf-8"))["modules"][str(top)]
    prefix = f"{CORE_INSTANCE}__"
    return _Netlist(str(top), module, prefix, gates, Path(str(path)))


def _block_chip(
    manifest: Mapping[str, Any],
    record: Mapping[str, Any],
    chip: _Netlist,
    clocks: tuple[str, ...],
    clock_off: Mapping[str, int],
) -> Chip:
    """The SoC as one of its compressed blocks' INTEST patterns reaches it
    (faultflow.project.soc_flow's ``compressed_blocks`` record): the SoC's pins that
    drive the block's channels and clock, the pins its compactor's channels or its
    chains' scan outputs come out on, the block's own warm-up and chains. The SoC's
    other pins idle at 0."""
    pins = [str(pin) for pin in record.get("channel_ins", [])]
    outs = [str(pin) for pin in record.get("channel_outs", [])]
    if "" in pins or "" in outs:
        raise ScanError(
            f"block {record.get('name')}'s channels reach no SoC pin: drive them "
            "from SoC inputs and bring its compactor's to SoC outputs"
        )
    scan_outs = () if outs else tuple(str(p) for p in record.get("scan_outs", []))
    ports = chip.module["ports"]
    shown = {*port_bits(ports, "input"), *port_bits(ports, "output")}
    hidden = [pin for pin in (*pins, *outs, *scan_outs) if pin and pin not in shown]
    if hidden:
        raise ScanError(
            f"block {record.get('name')} reaches the SoC's {hidden[0]}, no pin of "
            f"{chip.top}: the SoC's own scan compression takes its chains' ports; "
            "give the block's channels pins of their own"
        )
    lengths = {int(k): int(v) for k, v in record["chain_lengths"].items()}
    return Chip(
        top=chip.top,
        module=chip.module,
        netlist=chip.verilog,
        instance_prefix=chip.prefix,
        clocks=clocks,
        scan_enable=str(manifest["scan_enable"]),
        scan_ins=(),
        scan_outs=scan_outs,
        channel_ins=tuple(pins),
        channel_bits=tuple(outs),
        fanout=tuple(tuple(int(c) for c in row) for row in record.get("fanout", [])),
        chain_lengths=lengths,
        max_chain_length=int(record["max_chain_length"]),
        warmup=int(record.get("warmup", 0)),
        clock_off=dict(clock_off),
        reseed_clock=str(record.get("clock_pin", "")),
        json_path=chip.json_path,
    )


def chip_of(manifest: Mapping[str, Any]) -> Chip:
    """The chip a scan manifest describes, as a tester connects to it."""
    generic = json.loads(Path(str(manifest["generic_json"])).read_text("utf-8"))
    core = generic["modules"][str(manifest["top"])]
    off_by_net = dict(
        zip(
            manifest_clock_net_ids(dict(manifest)),
            manifest_clock_off_states(dict(manifest)),
        )
    )
    clock_bits = [
        (name if len(port["bits"]) == 1 else f"{name}[{index}]", bit)
        for name, port in core["ports"].items()
        if port["direction"] == "input"
        for index, bit in enumerate(port["bits"])
        if bit in off_by_net
    ]
    clocks = tuple(name for name, _ in clock_bits)
    clock_off = {name: int(off_by_net[bit]) for name, bit in clock_bits}
    whole = _whole_chip(manifest, core)
    block = manifest.get(BLOCK_ACCESS)
    if isinstance(block, dict):
        return _block_chip(manifest, block, whole, clocks, clock_off)
    compression = _enabled(manifest.get("compression"))
    compaction = _enabled(manifest.get("compaction"))
    top, module, prefix, verilog, json_path = whole
    scan_outputs = [str(p) for p in manifest["scan_outputs"]]
    plain = manifest.get(PLAIN_ACCESS)
    if (compression or compaction) and isinstance(plain, dict):
        # The tester reaches the chains by plain pins alone (EXTEST's wrapper chains,
        # WS_EXTEST's serial chain, or every chain with the compression bypass): the
        # composed chip's, its channels at 0, and the chains it has no pin for (""),
        # the core's in EXTEST, neither loaded nor compared.
        return Chip(
            top=top,
            module=module,
            netlist=verilog,
            instance_prefix=prefix,
            clocks=clocks,
            scan_enable=str(manifest["scan_enable"]),
            scan_ins=tuple(str(p) for p in plain["scan_inputs"]),
            scan_outs=tuple(str(p) for p in plain["scan_outputs"]),
            channel_ins=(),
            channel_bits=(),
            fanout=(),
            chain_lengths={
                int(c["index"]): int(c["length"]) for c in manifest["chains"]
            },
            max_chain_length=int(manifest["max_chain_length"]),
            clock_off=clock_off,
            json_path=json_path,
            functional_ins=tuple(str(p) for p in plain.get("functional_inputs", [])),
            held={str(k): int(v) for k, v in plain.get("held", {}).items()},
            shift_held={str(k): int(v) for k, v in plain.get("shift_held", {}).items()},
        )
    fanout: tuple[tuple[int, ...], ...] = ()
    channel_bits: tuple[str, ...] = ()
    if compaction:
        read = [str(p) for p in compaction["scan_out_ports"]]
        fanout = tuple(
            tuple(scan_outputs.index(read[int(c)]) for c in row)
            for row in compaction["fanout"]
        )
        channel_bits = _bus(str(compaction.get("channel_port", "tdo")), len(fanout))
        if compaction.get("pins"):  # shown on shared pins (faultflow.scan.sharing)
            channel_bits = tuple(str(p) for p in compaction["pins"][: len(fanout)])
    channel_ins: tuple[str, ...] = ()
    warmup = 0
    reseed_clock = ""
    functional_ins = shared_scan_inputs(manifest)
    shift_low: list[str] = []
    if compression:
        if compression.get("architecture") != "continuous":
            raise ScanError(
                "the manifest's compression entry is not a continuous-flow "
                "decompressor's: run scan-compress again"
            )
        port = str(compression.get("channel_port", "tdi"))
        channel_ins = _bus(port, int(compression["num_channels"]))
        pins = [str(p) for p in compression.get("channel_pins", [])]
        if pins:
            channel_ins = tuple(pins[: int(compression["num_channels"])])
            functional_ins = [*functional_ins, *pins]
            shift_low = list(channel_ins)
            if compression.get("shared_select"):
                shift_low.append(str(compression["bypass"]["select"]))
        warmup = int(compression["warmup"])
        reseed_clock = str(compression.get("clock_port", ""))
    shared = (manifest.get("dft") or {}).get("soc")
    held: dict[str, int] = {}
    if (compression or compaction) and isinstance(shared, dict):
        # The SoC's own channels on soc.dft's network: dft_ci's bits in, and its
        # compactor's on dft_co, the network's first entry, its select pins held at
        # its value in every cycle (none with the select behind the TAP).
        if compression:
            channel_ins = tuple(str(p) for p in shared["channel_ins"])
        if compaction:
            channel_bits = tuple(str(p) for p in shared["channel_outs"])
        select = shared["select"]
        held = {
            str(pin): (int(select["value"]) >> k) & 1
            for k, pin in enumerate(select.get("pins", []))
        }
    return Chip(
        top=top,
        module=module,
        netlist=verilog,
        instance_prefix=prefix,
        clocks=clocks,
        scan_enable=str(manifest["scan_enable"]),
        scan_ins=(
            () if compression else tuple(str(p) for p in manifest["scan_inputs"])
        ),
        scan_outs=() if compaction else tuple(scan_outputs),
        channel_ins=channel_ins,
        warmup=warmup,
        channel_bits=channel_bits,
        fanout=fanout,
        chain_lengths={int(c["index"]): int(c["length"]) for c in manifest["chains"]},
        max_chain_length=int(manifest["max_chain_length"]),
        clock_off=clock_off,
        reseed_clock=reseed_clock,
        json_path=json_path,
        functional_ins=tuple(functional_ins),
        shift_low=tuple(shift_low),
        held=held,
    )


@dataclass(frozen=True)
class Cycle:
    """One tester cycle of pattern `pattern`'s `phase`: every input but the scan
    clocks at its value in `inputs` and the clocks low; at the strobe, each output
    in `expect` compared with its value (None: not compared); then the clocks
    pulse when `pulse`."""

    pattern: int
    phase: str
    inputs: Mapping[str, int]
    expect: Mapping[str, int | None]
    pulse: bool = True
    # The pattern whose unload the cycle compares: the pattern itself in its
    # unload, the one before in a load that overlaps that one's unload. None: no
    # unload.
    unloading: int | None = None
    # When the cycle pulses only some of the scan clocks (a setup cycle may),
    # those, sorted; None: all of them.
    clocks: tuple[str, ...] | None = None


def for_both_models(patterns: Sequence[Mapping[str, Any]]) -> bool:
    """Whether a run for both fault models exported them: each names its models."""
    return any(pattern.get("models") for pattern in patterns)


def pattern_blocks(
    chip: Chip, patterns: Sequence[Mapping[str, Any]], *, overlap: bool = False
) -> dict[str, list[Cycle]]:
    """The exported patterns' cycles (`cycles`) by pattern block, in the order a tester
    applies them: a run for both fault models' two-clock patterns, then its one-clock
    ones, each kind it has; else the one block of a run for one model. Each block is a
    program of its own, so it can be applied without the other, and a pattern keeps
    its number in `patterns`."""
    if not for_both_models(patterns):
        return {ONE_BLOCK: cycles(chip, patterns, overlap=overlap)}
    kinds: dict[str, list[int]] = {TWO_CLOCK: [], ONE_CLOCK: []}
    for number, pattern in enumerate(patterns):
        kinds[TWO_CLOCK if pattern.get("launch") else ONE_CLOCK].append(number)
    return {
        name: [
            replace(
                cycle,
                pattern=numbers[cycle.pattern],
                unloading=(
                    None if cycle.unloading is None else numbers[cycle.unloading]
                ),
            )
            for cycle in cycles(chip, [patterns[i] for i in numbers], overlap=overlap)
        ]
        for name, numbers in kinds.items()
        if numbers
    }


def cycles(
    chip: Chip, patterns: Sequence[Mapping[str, Any]], *, overlap: bool = False
) -> list[Cycle]:
    """Every exported pattern's cycles on `chip`, one pattern after another. An
    input a pattern doesn't set is 0; its shift values (shift_pi_values) hold
    everywhere but the launch on capture and the capture.

    Without `overlap` each pattern is applied alone, as FaultFlow grades it: its
    test setup program, preamble, load, launch, capture, then its unload. With it,
    each load also unloads the pattern before -- a tester's usual way, half the
    shifts. Nothing an unload compares depends on what shifts in or on the inputs
    the load holds. What the setup program loads holds through every pattern
    (scan.nonscan's proof), and every flop a preamble settles stays settled under
    the holds, so the setup program -- the patterns' one -- and then the longest
    preamble are given once, first, and each capture's pulse, scan enable off, arms
    the decompressor's reseed for the next load -- unless it pulses other clocks
    alone (a multi-clock capture set without the decompressor's): then that
    pattern's unload is given alone, with a preamble cycle after it, before the next
    load (the unload doesn't overlap that load). A last unload ends the patterns;
    every pattern must shift as long (shift_length)."""
    inputs = [name for name in chip.inputs if name not in chip.clocks]
    outputs = set(chip.outputs)
    own = [
        _pattern_cycles(chip, inputs, outputs, index, pattern)
        for index, pattern in enumerate(patterns)
    ]
    if not overlap:
        return [cycle for pattern_cycles in own for cycle in pattern_cycles]
    lengths = {_shift_length(chip, pattern, i) for i, pattern in enumerate(patterns)}
    if len(lengths) > 1:
        raise ScanError(
            "overlapped, each load unloads the pattern before: the patterns must "
            f"shift as long, not {sorted(lengths)} cycles"
        )
    program: list[Cycle] = []
    if own:
        setups = {
            setup_from_list(pattern.get("setup", []), f"pattern {index} setup")
            for index, pattern in enumerate(patterns)
        }
        if len(setups) > 1:
            raise ScanError(
                "overlapped, the patterns' test setup program is given once: they "
                f"must share one, not {len(setups)}"
            )
        program += [c for c in own[0] if c.phase == "setup"]
        preamble = max(sum(c.phase == "preamble" for c in o) for o in own)
        program += [_preamble_cycle(chip, own[0])] * preamble
    previous: list[Cycle] = []  # the unload of the pattern before
    armed = True  # the program's preamble armed the first load's reseed
    for pattern_cycles in own:
        loads = [cycle for cycle in pattern_cycles if cycle.phase == "load"]
        if previous and not armed:
            # The capture before left the decompressor's clock out: its unload goes
            # alone, and a preamble cycle arms this load's reseed.
            program += previous
            program.append(_preamble_cycle(chip, pattern_cycles))
            previous = []
        for t, load in enumerate(loads):
            if previous and t < len(previous):
                unload = previous[t]
                load = replace(
                    load, expect=dict(unload.expect), unloading=unload.pattern
                )
            program.append(load)
        captures = [c for c in pattern_cycles if c.phase in ("launch", "capture")]
        program += captures
        armed = _arms_reseed(chip, [c for c in captures if c.phase == "capture"])
        previous = [cycle for cycle in pattern_cycles if cycle.phase == "unload"]
    return program + previous


def compared_shifts(program: Sequence[Cycle]) -> list[int | None]:
    """Each cycle's shift number in the unload, or the chain test, whose bits it
    compares: the first is 0. None for the other cycles."""
    found: list[int | None] = []
    before: tuple[str, int] | None = None
    for cycle in program:
        run = None
        if cycle.unloading is not None:
            run = ("unload", cycle.unloading)
        elif cycle.phase == "chain_test":
            run = (cycle.phase, cycle.pattern)
        last = found[-1] if found and run == before else None
        found.append(None if run is None else 0 if last is None else last + 1)
        before = run
    return found


def _arms_reseed(chip: Chip, captures: list[Cycle]) -> bool:
    """Whether the captures arm the decompressor's reseed: each pulses its clock (or
    every clock), scan enable low. Always true without a decompressor."""
    return not chip.reseed_clock or all(
        c.clocks is None or chip.reseed_clock in c.clocks for c in captures
    )


def _preamble_cycle(chip: Chip, first: list[Cycle]) -> Cycle:
    """A preamble cycle of the first pattern: its shift values, scan enable off."""
    for cycle in first:
        if cycle.phase == "preamble":
            return cycle
    load = next(cycle for cycle in first if cycle.phase == "load")
    values = dict(load.inputs)
    values[chip.scan_enable] = 0
    values.update(dict.fromkeys(filter(None, chip.scan_ins), 0))
    values.update(dict.fromkeys(chip.shift_low, 0))
    values.update(chip.shift_held)
    return Cycle(load.pattern, "preamble", values, {})


def _pattern_cycles(
    chip: Chip,
    inputs: list[str],
    outputs: set[str],
    index: int,
    pattern: Mapping[str, Any],
) -> list[Cycle]:
    capture = dict.fromkeys(inputs, 0)
    given = pattern["capture_pi_values"]
    capture.update({n: int(v) for n, v in given.items() if n in capture})
    shift = dict(capture)
    shift.update(
        {n: int(v) for n, v in pattern.get("shift_pi_values", {}).items() if n in shift}
    )
    scan_ins = [pin for pin in chip.scan_ins if pin]
    shift.update(dict.fromkeys(scan_ins, 0))
    shift.update(dict.fromkeys(chip.shift_low, 0))
    shift.update(chip.shift_held)
    capture.update(
        dict.fromkeys((p for p in scan_ins if p not in chip.functional_ins), 0)
    )
    for values in (capture, shift):
        values[chip.scan_enable] = 0
        values.update(chip.held)
    own: list[Cycle] = _setup_cycles(
        chip,
        inputs,
        index,
        setup_from_list(pattern.get("setup", []), f"pattern {index} setup"),
    )
    for _ in range(int(pattern.get("preamble_cycles", 0))):
        own.append(Cycle(index, "preamble", dict(shift), {}))
    shifts = _shift_length(chip, pattern, index)
    words = _channel_words(chip, pattern, index)
    for t in range(chip.warmup + shifts):
        values = _shifting(chip, shift, pattern["load_seqs"], t - chip.warmup)
        values.update(
            {pin: seq[t] if t < len(seq) else 0 for pin, seq in words.items()}
        )
        own.append(Cycle(index, "load", values, {}))
    # Its launch and capture pulse its capture set's clocks alone; the load and
    # unload shift every chain.
    pulsed = _capture_clocks(chip, pattern, index)
    launch = str(pattern.get("launch", ""))
    if launch == "loc":
        own.append(Cycle(index, "launch", dict(capture), {}, clocks=pulsed))
    elif launch == "los":
        heads = {c: [b] for c, b in pattern.get("launch_scan_in", {}).items()}
        launched = _shifting(chip, shift, heads, 0)
        own.append(Cycle(index, "launch", launched, {}, clocks=pulsed))
    elif launch:
        raise ScanError(f"pattern {index}: unknown launch {launch!r}")
    strobed = {n: int(v) for n, v in given.items() if n in outputs}
    own.append(Cycle(index, "capture", dict(capture), dict(strobed), clocks=pulsed))
    # Known only with the decompressor's clock, which an older manifest leaves out.
    reseeds = bool(chip.reseed_clock) and _arms_reseed(chip, own[-1:])
    for t in range(shifts):
        shifting = _shifting(chip, shift, {}, t)
        unload = _unloaded(chip, pattern, t, reseeds)
        own.append(Cycle(index, "unload", shifting, unload, unloading=index))
    return own


def check_chip_setup(chip: Chip, setup: Sequence[SetupCycle], where: str) -> None:
    """Refuse a test setup program the chip a tester connects to can't take: it sets
    only that chip's input bits (not a scan clock), pulses scan clocks only, and,
    with a decompressor, never pulses with the scan enable at 1.

    The program is the core's: its cycles name the core's inputs, and the grade of the
    core runs them with every other input at 0. On the composed chip the core's
    scan-in ports are the decompressor's outputs, not pins, and a pulse with the scan
    enable up would shift the chains with the ring's bits, not the 0s the grade
    shifts. A program that doesn't shift leaves the decompressor out of it: the
    channels and the scan enable stay at 0, and it reseeds from the first load's
    rise of the scan enable."""
    names = {name for name in chip.inputs if name not in chip.clocks}
    for number, cycle in enumerate(setup):
        for name, _ in cycle.inputs:
            if name not in names:
                raise ScanError(
                    f"{where} sets {name}, which is not an input of the chip or is "
                    "a scan clock"
                )
        unknown = sorted(set(cycle.pulse) - set(chip.clocks))
        if unknown:
            raise ScanError(f"{where} pulses {unknown}, not scan clocks")
        # With a bypass pin that is a functional input, the program may leave the
        # decompressor on: refused alike.
        ring = chip.channel_ins or chip.shift_held
        if ring and cycle.pulse and cycle.value(chip.scan_enable):
            raise ScanError(
                f"{where}, cycle {number}, pulses with {chip.scan_enable} at 1: "
                "that shifts the scan chains, which the chip's decompressor would "
                "load with its ring's bits and the grade of the core with 0s -- "
                "set the scan enable only in cycles that pulse no clock"
            )


def _setup_cycles(
    chip: Chip, inputs: list[str], index: int, setup: Sequence[SetupCycle]
) -> list[Cycle]:
    """Pattern `index`'s test setup program: in each cycle every input at the
    value the program gives it, 0 if none -- the scan enable and, with scan
    compression, every channel among them -- and the clocks it pulses."""
    check_chip_setup(chip, setup, f"pattern {index}'s test setup")
    found: list[Cycle] = []
    for cycle in setup:
        values = dict.fromkeys(inputs, 0)
        for name, value in cycle.inputs:
            values[name] = int(value)
        values.update(chip.held)
        pulsed = tuple(sorted(cycle.pulse))
        found.append(
            Cycle(
                index,
                "setup",
                values,
                {},
                pulse=bool(pulsed),
                clocks=pulsed if pulsed and set(pulsed) != set(chip.clocks) else None,
            )
        )
    return found


def _capture_clocks(
    chip: Chip, pattern: Mapping[str, Any], index: int
) -> tuple[str, ...] | None:
    """The scan clocks pattern `index`'s launch and capture pulse, sorted (its
    capture set, ScanPattern.capture_clocks); None: all of them."""
    raw = pattern.get("capture_clocks")
    if raw is None:
        return None
    clocks = tuple(sorted(str(clock) for clock in raw))
    stray = [clock for clock in clocks if clock not in chip.clocks]
    if stray or not clocks:
        raise ScanError(
            f"pattern {index}: capture clocks {', '.join(clocks) or 'none'} aren't "
            f"scan clocks ({', '.join(chip.clocks)})"
        )
    return None if set(clocks) == set(chip.clocks) else clocks


def _shift_length(chip: Chip, pattern: Mapping[str, Any], index: int) -> int:
    """How many shifts pattern `index`'s load and unload take: its shift_length,
    when it loads only some chains, else the chip's longest chain."""
    raw = pattern.get("shift_length")
    if raw is None:
        return chip.max_chain_length
    shifts = int(raw)
    if chip.channel_ins:
        raise ScanError(
            f"pattern {index} shifts only some chains (shift_length), which a "
            "compressed chip's decompressor can't"
        )
    if not 0 < shifts <= chip.max_chain_length:
        raise ScanError(
            f"pattern {index}: shift_length {shifts} isn't between 1 and the "
            f"chip's longest chain, {chip.max_chain_length}"
        )
    return shifts


def _channel_words(
    chip: Chip, pattern: Mapping[str, Any], index: int
) -> dict[str, list[int]]:
    """With compression, what the pattern drives on each channel bit in each shift
    of its load."""
    if not chip.channel_ins:
        return {}
    seqs = pattern.get("channel_seqs")
    if seqs is None:
        raise ScanError(
            f"pattern {index} has no channel_seqs: a compressed pattern is exported "
            "with the words a tester drives on the decompressor's channels (export "
            "the patterns again)"
        )
    words: dict[str, list[int]] = {}
    for k, pin in enumerate(chip.channel_ins):
        seq = seqs.get(str(k))
        if seq is None:
            raise ScanError(f"pattern {index}'s channel_seqs has no channel {k}")
        words[pin] = [int(bit) for bit in seq]
    return words


def pattern_numbers(text: str, count: int) -> list[int]:
    """Patterns by number, ``17`` or ``17,18``, of a file of `count`."""
    try:
        numbers = [int(part) for part in text.split(",")]
    except ValueError:
        raise ScanError(f"-pattern takes numbers, 17 or 17,18, not {text}") from None
    for number in numbers:
        if not 0 <= number < count:
            raise ScanError(f"no pattern {number}: they are 0 to {count - 1}")
    if len(set(numbers)) != len(numbers):
        raise ScanError("-pattern names one twice")
    return numbers


def _shifting(
    chip: Chip, values: Mapping[str, int], bits: Mapping[str, Any], t: int
) -> dict[str, int]:
    """`values` with scan enable on and each scan in at its chain's bit t in
    `bits` (by chain, as exported: 0 past its end)."""
    shifted = dict(values)
    shifted[chip.scan_enable] = 1
    for chain, pin in enumerate(chip.scan_ins):
        if not pin:
            continue  # a chain the tester has no pin for
        chain_bits = bits.get(str(chain), [])
        shifted[pin] = int(chain_bits[t]) if t < len(chain_bits) else 0
    return shifted


def shifted_in_known(t: int, length: int, reseeds: bool) -> bool:
    """Whether a tester knows what a chain of this length behind a decompressor shows
    at the unload's cycle t. Past its own flops that is what the unload shifts in: a 0
    first, the decompressor's ring cleared on that shift when the pattern's capture
    armed it (``reseeds``, _arms_reseed), then bits an overlapped load's own words
    make, which no tester compares."""
    return t < length or (t == length and reseeds)


def _unloaded(
    chip: Chip, pattern: Mapping[str, Any], t: int, reseeds: bool
) -> dict[str, int | None]:
    """The unload's expected values at cycle t: each scan out's, or each
    compaction channel's, the XOR of the bits it reads. `reseeds`: the captures
    before it clear the decompressor's ring on its first shift."""
    masks = pattern.get("unload_mask") or {}

    def known(chain: int) -> int | None:
        mask = masks.get(str(chain))
        if mask is not None and t < len(mask) and not mask[t]:
            return None  # a flop that captured an unknown value
        length = chip.chain_lengths.get(chain)
        if chip.channel_ins and (length is None or t >= length):
            return 0 if length == t and reseeds else None
        bits = pattern["expected_unload"].get(str(chain), [])
        return int(bits[t]) if t < len(bits) else None

    if not chip.channel_bits:
        return {pin: known(chain) for chain, pin in enumerate(chip.scan_outs) if pin}
    expect: dict[str, int | None] = {}
    for pin, row in zip(chip.channel_bits, chip.fanout):
        read = [known(chain) for chain in row]
        bit = 0
        for value in read:
            bit ^= value or 0
        expect[pin] = None if None in read else bit
    return expect
