"""The channel network of a SoC of compressed blocks, generated from a pin budget.

Each compressed block has a channel bus into its decompressor and, with a compactor, a
channel bus out of it. A SoC doesn't give every block pins of its own: ``soc.dft``
(``channels_in``, ``channels_out``) is the budget, and the SoC is wrapped in
``<soc>_dft`` -- the chip a tester connects to -- whose network
- fans ``dft_ci`` out to every block's channel inputs (a block of fewer channels reads
  its low bits), and
- puts the compacted channels of the block ``dft_sel`` names on ``dft_co`` (its low
  bits, the rest 0; a value no block has gives 0), or, for a value past the blocks',
  those of each copy in a broadcast group side by side (faultflow.project.broadcast).

The glue leaves the blocks' channel ports unconnected; FaultFlow punches them to ports
of the SoC (``<instance>__<port>``, :func:`punch_ports`) and wraps it
(:func:`build_dft_chip`). :func:`check_network` re-derives the network from the
synthesized cells: for every value of ``dft_sel`` -- and every value of the inputs the
network reads, or a seeded sample of them when there are many -- each ``dft_co`` bit
must be what the blocks' outputs give it, and each channel input of a block must be the
``dft_ci`` bit it should be.

With ``dft_sel`` among ``soc.test_access``'s controls the select is no pin: a register
of the SoC's TAP, which the SoC shows as an output of that name and the network reads
inside the chip (``select_behind_tap``).
"""

from __future__ import annotations

import itertools
import json
import random
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from faultflow.control_trace import Netlist, one_net
from faultflow.pdk.synth import LibraryArg
from faultflow.project.assemble import assemble_soc
from faultflow.project.broadcast import BroadcastGroup
from faultflow.project.manifest import ProjectError

CI_PORT = "dft_ci"
CO_PORT = "dft_co"
SEL_PORT = "dft_sel"
CORE_INSTANCE = "core_inst"
# Past this many free inputs the check samples, with this many assignments per select.
_EXHAUSTIVE_BITS = 14
_SAMPLES = 300


def select_width(blocks: int) -> int:
    """The select bus's bits for that many blocks."""
    return max(1, (blocks - 1).bit_length())


def bit_names(port: str, width: int) -> list[str]:
    """A bus's bits by the name a pattern gives each: the port, or ``port[i]``."""
    return [port] if width == 1 else [f"{port}[{k}]" for k in range(width)]


@dataclass(frozen=True)
class BlockChannels:
    """One compressed block's channel ports on the SoC: ``ci_port`` and ``co_port`` are
    the SoC module's ports the block's decompressor and compactor channels are
    punched to (``co_port`` None without a compactor)."""

    instance: str
    ci_port: str
    ci_width: int
    co_port: str | None
    co_width: int


@dataclass(frozen=True)
class ChannelNetwork:
    """The budget and the blocks it serves, in select order: block ``k`` is selected
    by ``dft_sel`` = k -- pins of the chip, or (``select_behind_tap``) the SoC's output
    of that name, a register of its TAP. Broadcast group ``g`` (``groups``) is
    selected by the value after the blocks' and the groups' before it: its copies'
    compacted channels side by side on ``dft_co``, the first copy's lowest."""

    channels_in: int
    channels_out: int
    blocks: tuple[BlockChannels, ...]
    select_behind_tap: bool = False
    groups: tuple[BroadcastGroup, ...] = ()

    def __post_init__(self) -> None:
        for block in self.blocks:
            if block.ci_width > self.channels_in:
                raise ProjectError(
                    f"block {block.instance} has {block.ci_width} input channels, "
                    f"soc.dft.channels_in is {self.channels_in}"
                )
            if block.co_width > self.channels_out:
                raise ProjectError(
                    f"block {block.instance} has {block.co_width} output channels, "
                    f"soc.dft.channels_out is {self.channels_out}"
                )
        by = {block.instance: block for block in self.blocks}
        for group in self.groups:
            for member in group.members:
                found = by.get(member)
                if found is None or found.co_port is None:
                    raise ProjectError(
                        f"broadcast group {group.name}: {member} is no block with a "
                        "compactor"
                    )
                if found.co_width != group.co_width:
                    raise ProjectError(
                        f"broadcast group {group.name}: {member} has "
                        f"{found.co_width} output channels, not {group.co_width}"
                    )
            if len(group.members) * group.co_width > self.channels_out:
                raise ProjectError(
                    f"broadcast group {group.name}: {len(group.members)} copies of "
                    f"{group.co_width} output channels, soc.dft.channels_out is "
                    f"{self.channels_out}"
                )

    @property
    def select_width(self) -> int:
        return select_width(len(self.blocks) + len(self.groups))

    def select_value(self, instance: str) -> int:
        for index, block in enumerate(self.blocks):
            if block.instance == instance:
                return index
        raise ProjectError(f"the network has no block {instance}")

    def group_value(self, name: str) -> int:
        for index, group in enumerate(self.groups):
            if group.name == name:
                return len(self.blocks) + index
        raise ProjectError(f"the network has no broadcast group {name}")

    def routes(self, value: int) -> list[tuple[int, int]]:
        """What ``dft_sel`` = `value` puts on ``dft_co``: (block index, the bit its
        compacted channels start at), for each block it shows."""
        if value < len(self.blocks):
            return [(value, 0)] if self.blocks[value].co_port else []
        index = value - len(self.blocks)
        if index >= len(self.groups):
            return []
        group = self.groups[index]
        order = {block.instance: k for k, block in enumerate(self.blocks)}
        return [(order[m], j * group.co_width) for j, m in enumerate(group.members)]

    def select_pins(self) -> list[str]:
        """The chip's select pins; none with the select behind the TAP."""
        if self.select_behind_tap:
            return []
        return bit_names(SEL_PORT, self.select_width)


def _decl(name: str, direction: str, width: int) -> str:
    if width <= 1:
        return f"  {direction} {name};"
    return f"  {direction} [{width - 1}:0] {name};"


def network_wrapper_verilog(
    soc_json: Mapping[str, Any],
    soc_top: str,
    network: ChannelNetwork,
    wrapper_top: str,
    instance: str = CORE_INSTANCE,
) -> str:
    """The wrapper RTL around the SoC `soc_top` (whose module has the blocks' channel
    ports punched): its other ports pass through, and the network sits between
    ``dft_ci``/``dft_co``/``dft_sel`` and the channel ports."""
    ports = soc_json["modules"][soc_top]["ports"]
    punched = {b.ci_port for b in network.blocks}
    punched |= {b.co_port for b in network.blocks if b.co_port}
    missing = sorted(punched - set(ports))
    if missing:
        raise ProjectError(f"the SoC has no channel port {missing}")
    inner = {SEL_PORT} if network.select_behind_tap else set()
    if inner - set(ports):
        raise ProjectError(f"the SoC shows no {SEL_PORT}, its TAP's register")
    passthrough = [name for name in ports if name not in punched | inner]
    for name in (CI_PORT, CO_PORT, SEL_PORT):
        if name in passthrough:
            raise ProjectError(f"the SoC has a port named {name}: the network's")
    decls = [
        _decl(name, ports[name].get("direction", "input"), len(ports[name]["bits"]))
        for name in passthrough
    ]
    decls += [
        _decl(CI_PORT, "input", network.channels_in),
        _decl(CO_PORT, "output", network.channels_out),
        _decl(SEL_PORT, "wire" if inner else "input", network.select_width),
    ]
    pins = [CI_PORT, CO_PORT, *([] if inner else [SEL_PORT])]
    lines = [
        f"module {wrapper_top}(" + ", ".join([*passthrough, *pins]) + ");",
        *decls,
        f"  reg [{network.channels_out - 1}:0] co_r;",
        f"  assign {CO_PORT} = co_r;",
    ]
    conns = [f"    .{name}({name})" for name in [*passthrough, *sorted(inner)]]
    cases: list[str] = []
    for k, block in enumerate(network.blocks):
        lines.append(f"  wire [{block.ci_width - 1}:0] ci_{k};")
        lines.append(f"  assign ci_{k} = {CI_PORT}[{block.ci_width - 1}:0];")
        conns.append(f"    .{block.ci_port}(ci_{k})")
        if block.co_port:
            lines.append(f"  wire [{block.co_width - 1}:0] co_{k};")
            conns.append(f"    .{block.co_port}(co_{k})")
            pad = network.channels_out - block.co_width
            value = f"{{{{{pad}{{1'b0}}}}, co_{k}}}" if pad else f"co_{k}"
            cases.append(f"      {network.select_width}'d{k}: co_r = {value};")
    for g, group in enumerate(network.groups):
        code = len(network.blocks) + g
        cases.append(f"      {network.select_width}'d{code}: begin")
        for k, start in network.routes(code):
            top = start + group.co_width - 1
            cases.append(f"        co_r[{top}:{start}] = co_{k};")
        cases.append("      end")
    lines += [
        "  always @* begin",
        f"    co_r = {network.channels_out}'d0;",
        f"    case ({SEL_PORT})",
        *cases,
        "      default: co_r = " + f"{network.channels_out}'d0;",
        "    endcase",
        "  end",
        "",
        f"  {soc_top} {instance} (",
        ",\n".join(conns),
        "  );",
        "endmodule",
        "",
    ]
    return "\n".join(lines)


def punch_ports(
    soc_json: dict[str, Any],
    soc_top: str,
    channels: Mapping[str, tuple[str, list[int | str]]],
) -> None:
    """Add to the SoC module `soc_top` a port for each channel bus left unconnected:
    ``channels`` maps a port name to (its direction, its nets). A bit the glue
    connected to something else, or a net a SoC port already is, is refused."""
    module = soc_json["modules"][soc_top]
    taken = {
        bit
        for port in module["ports"].values()
        for bit in port["bits"]
        if isinstance(bit, int)
    }
    for name, (direction, bits) in channels.items():
        if name in module["ports"]:
            raise ProjectError(f"the SoC already has a port {name}")
        for bit in bits:
            # An input the glue drives is a SoC pin or logic of its own; an output
            # may share its net with another pin (a one-chain compactor channel is
            # the chain's end, which a plain port shows too).
            if not isinstance(bit, int) or (direction == "input" and bit in taken):
                raise ProjectError(
                    f"port {name}: a channel pin is the generated network's: leave "
                    f"the block's channel ports unconnected in the glue (bit {bit!r} "
                    "is a SoC pin or tied)"
                )
        module["ports"][name] = {"direction": direction, "bits": list(bits)}


def build_dft_chip(
    soc_json_path: Path,
    soc_top: str,
    network: ChannelNetwork,
    liberty: LibraryArg,
    output_json: Path,
    workdir: Path,
    wrapper_top: str | None = None,
) -> tuple[Path, dict[int, int | str]]:
    """The SoC (`soc_json_path`, its channel ports punched) wrapped in its network:
    ``<soc>_dft`` (`wrapper_top`) at `output_json`, the SoC's cells there
    ``core_inst__<cell>``. Returns the path and the SoC's net remap into the
    wrapper's. `soc_top` may be the SoC's own composed chip around it."""
    soc_json = json.loads(soc_json_path.read_text(encoding="utf-8"))
    wrapper_top = wrapper_top or f"{soc_top}_dft"
    workdir.mkdir(parents=True, exist_ok=True)
    rtl = workdir / f"{wrapper_top}.v"
    rtl.write_text(
        network_wrapper_verilog(soc_json, soc_top, network, wrapper_top),
        encoding="utf-8",
    )
    remaps: dict[str, dict[int, int | str]] = {}
    assemble_soc(
        soc_rtl=rtl,
        soc_top=wrapper_top,
        liberty=liberty,
        blocks={CORE_INSTANCE: soc_json_path},
        block_module={CORE_INSTANCE: soc_top},
        output_json=output_json,
        workdir=workdir,
        remaps=remaps,
    )
    return output_json, remaps[CORE_INSTANCE]


def _eval(
    netlist: Netlist,
    core: Any,
    net: Any,
    free: Mapping[int, bool],
    cache: dict[int, bool],
    prefix: str,
) -> bool:
    """The value of `net` given the free nets' (ports and the SoC core's outputs),
    through the network's own gates."""
    if isinstance(net, str):
        if net in ("0", "1"):
            return net == "1"
        raise ProjectError(f"the network reads an {net!r} net")
    if net in free:
        return free[net]
    if net in cache:
        return cache[net]
    driver = netlist.drivers.get(net)
    if driver is None:
        raise ProjectError(f"net {net} in the network has no driver")
    instance, _ = driver
    entry = netlist.entry(instance)
    if entry is None or entry.get("node_type") not in ("GATE", "CONST"):
        raise ProjectError(f"{instance} can't be in the network")
    conns = netlist.cells[instance].get("connections", {})
    if entry.get("node_type") == "CONST" or entry.get("gate_type") in (
        "CONST0",
        "CONST1",
    ):
        value = entry.get("gate_type") == "CONST1"
    else:
        bits = [
            _eval(netlist, core, one_net(conns.get(str(pin))), free, cache, prefix)
            for pin in entry.get("inputs", [])
        ]
        value = bool(core.eval_gate(str(entry["gate_type"]), bits))
    cache[net] = value
    return value


def check_network(
    module: Mapping[str, Any],
    cell_map: Mapping[str, Any],
    network: ChannelNetwork,
    remap: Mapping[int, int | str],
    channel_nets: Mapping[str, list[int]],
    *,
    prefix: str = f"{CORE_INSTANCE}__",
) -> list[str]:
    """What is wrong with the synthesized network in `module` (``<soc>_dft``), as
    errors; none when it is what :func:`network_wrapper_verilog` says. `remap` and
    `channel_nets`: the SoC's net remap into the wrapper's, and each punched port's
    nets in the SoC (:func:`punch_ports`) -- and, with the select behind the TAP, its
    register's (``dft_sel``), which the network must read."""
    from faultflow.runner.runner import _load_core

    core = _load_core()
    if core is None:
        return ["the network check needs the C++ core (eval_gate)"]
    ports = module["ports"]
    behind = network.select_behind_tap
    for name in (CI_PORT, CO_PORT, *([] if behind else [SEL_PORT])):
        if name not in ports:
            return [f"the chip has no port {name}"]
    if behind and SEL_PORT in ports:
        return [f"the chip shows {SEL_PORT}, which its TAP sets, as a port"]
    ci = [int(b) for b in ports[CI_PORT]["bits"]]
    # An output bit no block ever shows is tied: a constant, "0", not net 0.
    co = [b if isinstance(b, str) else int(b) for b in ports[CO_PORT]["bits"]]
    if behind:
        register = [remap.get(n) for n in channel_nets[SEL_PORT]]
        sel = [bit for bit in register if isinstance(bit, int)]
        if len(sel) != network.select_width:
            return [f"the TAP's {SEL_PORT} isn't {network.select_width} bit(s) wide"]
    else:
        sel = [int(b) for b in ports[SEL_PORT]["bits"]]
    errors: list[str] = []
    for block in network.blocks:
        seen = [remap.get(n) for n in channel_nets[block.ci_port]]
        if seen != ci[: block.ci_width]:
            errors.append(
                f"block {block.instance}'s channel inputs aren't the first "
                f"{block.ci_width} bits of {CI_PORT}"
            )
    netlist = Netlist(module, cell_map)
    outs: dict[int, list[int]] = {}
    free_nets: set[int] = set(ci) | set(sel)
    for k, block in enumerate(network.blocks):
        if block.co_port:
            images = [remap.get(n) for n in channel_nets[block.co_port]]
            if not all(isinstance(b, int) for b in images):
                errors.append(f"block {block.instance}'s channel outputs are tied")
                continue
            outs[k] = [int(b) for b in images if isinstance(b, int)]
            free_nets |= set(outs[k])
    if errors:
        return errors
    names = sorted(free_nets)
    rng = random.Random(0)
    for value in range(1 << len(sel)):
        assignments: Iterable[tuple[bool, ...]]
        if len(names) <= _EXHAUSTIVE_BITS:
            assignments = itertools.product((False, True), repeat=len(names))
        else:
            assignments = (
                tuple(rng.random() < 0.5 for _ in names) for _ in range(_SAMPLES)
            )
        for values in assignments:
            free: dict[int, bool] = dict(zip(names, values))
            for k, net in enumerate(sel):
                free[net] = bool((value >> k) & 1)
            cache: dict[int, bool] = {}
            shown: dict[int, int] = {}  # dft_co bit -> the block output net on it
            for k, start in network.routes(value):
                for j, out in enumerate(outs.get(k, [])):
                    shown[start + j] = out
            for j, bit in enumerate(co):
                got = _eval(netlist, core, bit, free, cache, prefix)
                want = free[shown[j]] if j in shown else False
                if got != want:
                    errors.append(
                        f"{CO_PORT}[{j}] with {SEL_PORT} = {value} is {int(got)}, "
                        f"not {int(want)}"
                    )
                    return errors
    return errors
