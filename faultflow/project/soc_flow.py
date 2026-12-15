"""A ``faultflow_project_v2`` SoC, built for its tests: its blocks composed through
their glue, its scan chains traced, its wrappers recorded, and its scan workspace
staged as ``ff.py scan`` would stage a block's.

Each block was wrapped and scanned on its own (``ff.py scan`` with ``[wrap]
enabled``), and its frozen scan JSON is spliced in unchanged
(faultflow.project.assemble): the SoC is never re-synthesized across a block's
boundary. :func:`build_soc` composes it, every cell tagged with its block, and
returns each block's net remap, which traces a fault of the SoC back to its blocks'
(faultflow.project.identity). The SoC's scan manifest is traced on its cells
(faultflow.project.chip) and carries one wrapper record for every block
(faultflow.project.soc_wrapper); its sky130 Verilog is the scan techmap of the
composed cells, as a block's is. Blocks an IEEE 1500 WSP controls share one on the
SoC, their WSI and WSO chained: their chains are traced through the WSP's
chain-head muxes, its serial nets at 0, and their WSPs' flops stay out of scan.
"""

from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from faultflow.config import FaultflowConfig
from faultflow.control_trace import Netlist, port_bits
from faultflow.db import campaign_type_of
from faultflow.mbist.jtag import TAP_PORTS
from faultflow.mbist.ofs import CHANNEL_PORTS
from faultflow.pdk.synth import SynthLibrary
from faultflow.project import tap_access
from faultflow.project.assemble import assemble_soc
from faultflow.project.chip import chip_manifest
from faultflow.project.channel_network import (
    CI_PORT,
    CO_PORT,
    SEL_PORT,
    BlockChannels,
    ChannelNetwork,
    bit_names,
    build_dft_chip,
    check_network,
    punch_ports,
    select_width,
)
from faultflow.project.composed_block import (
    NormalisedBlock,
    check_composed_block,
    is_composed,
    normalise_block,
)
from faultflow.project.manifest import BlockSpec, ProjectError, SocProject
from faultflow.project.soc_wrapper import soc_wrapper
from faultflow.retarget import retarget_patterns
from faultflow.scan.bypass import bypass_manifest
from faultflow.scan.cell_map import resolve_scan_cell_map
from faultflow.scan.checks import compressed_block_bridges, compressed_block_cells
from faultflow.scan.clocks import resolve_declared_clocks
from faultflow.scan.errors import ScanError
from faultflow.scan.nonscan import NONSCAN_REASON
from faultflow.scan.reports import hash_file
from faultflow.scan.techmap import scan_techmap_config, write_scan_techmap
from faultflow.scan.yosys import run_scan_techmap
from faultflow.wrap.record import mode_holds, serial_nets, wrapper_clock

# Where each block's INTEST patterns are exported, in its scope's output directory:
# what retargeting onto the SoC reads.
INTEST_PATTERNS = "intest_patterns.json"


@dataclass(frozen=True)
class SocBuild:
    """The composed SoC (generic JSON), its scope's config (workspace staged), and
    per block instance: its name, its own scan manifest, and its net remap."""

    composed: Path
    cfg: FaultflowConfig
    blocks: dict[str, tuple[str, dict[str, Any]]]
    remaps: dict[str, dict[int, int | str]]


def _load(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ProjectError(f"{path} isn't a JSON object")
    return data


def project_output(project: SocProject) -> Path:
    """Where ``ff.py project`` puts `project`'s scopes and its report."""
    return (project.root / "output" / project.name).resolve()


def _static_holds(project: SocProject, base: FaultflowConfig) -> dict[str, int]:
    """The inputs soc.hold and the base config's ``[scan] hold`` hold in every test
    of the SoC."""
    hold = dict(base.scan.hold)
    for port, value in project.soc.hold:
        if hold.setdefault(port, value) != value:
            raise ProjectError(
                f"soc.hold holds {port} at {value}, the base config's [scan] hold "
                f"at {hold[port]}"
            )
    return hold


# The SoC's own channel ports beside a TAP, whose pins have their default names
# (mbist-insert names a chip's the same: faultflow.mbist.ofs).
_TAP_CHANNELS = dict(CHANNEL_PORTS)


def _clear_of_the_tap(cfg: FaultflowConfig) -> FaultflowConfig:
    """`cfg`, the channel ports of the SoC's own compression and compaction named
    apart from the TAP's pins: ``tdi`` and ``tdo``, their default names, are the
    TAP's. ProjectError for another of its pins."""
    sections: dict[str, Any] = {}
    for section, default in (("compression", "tdi"), ("compaction", "tdo")):
        spec = getattr(cfg, section)
        if not spec.enabled or spec.channel_port not in TAP_PORTS:
            continue
        if spec.channel_port != default:
            raise ProjectError(
                f"[{section}] channel_port is {spec.channel_port}, a pin of the TAP "
                "soc.test_access adds"
            )
        sections[section] = dataclasses.replace(
            spec, channel_port=_TAP_CHANNELS[section]
        )
    return dataclasses.replace(cfg, **sections) if sections else cfg


def _exported_controls(
    project: SocProject, cfg: FaultflowConfig, compressed: int
) -> dict[str, int]:
    """The controls of soc.test_access that a wrapper FaultFlow generates around the
    SoC reads, no inputs of its glue, and their bits: the bypass of the SoC's own scan
    compression, and the select of the channel network of its `compressed` blocks."""
    access = project.soc.test_access
    found: dict[str, int] = {}
    if cfg.compression.enabled and cfg.compression.bypass:
        found[cfg.compression.bypass_port] = 1
    if project.soc.dft is not None:
        found[SEL_PORT] = select_width(compressed)
    controls = access.controls if access is not None else ()
    return {control: found[control] for control in controls if control in found}


def soc_scope(project: SocProject, base: FaultflowConfig, out: Path) -> FaultflowConfig:
    """The SoC's scope under `out`: its tests hold the inputs ``soc.hold`` names,
    beside the base config's ``[scan] hold``. With ``soc.test_access`` the inputs
    behind the TAP are no longer the chip's, so no hold names them; the TAP's own
    holds are added, its cells run non-scan (faultflow.project.tap_access), the SoC's
    own channels keep clear of its pins, and [jtag]'s port names are its own."""
    hold = _static_holds(project, base)
    nonscan = base.scan.nonscan_cells
    access = project.soc.test_access
    if access is not None:
        for port in access.controls:
            hold.pop(port, None)
        for port, value in tap_access.scan_holds(access):
            if hold.setdefault(port, value) != value:
                raise ProjectError(
                    f"{port} is held at {hold[port]}; the TAP of soc.test_access "
                    f"needs it at {value}"
                )
        nonscan = (*nonscan, tap_access.NONSCAN_GLOB)
    cfg = dataclasses.replace(
        base,
        top=project.soc.top,
        output_root=out / "soc",
        test_mode="functional",
        scan=dataclasses.replace(
            base.scan, hold=tuple(hold.items()), nonscan_cells=nonscan
        ),
    )
    if access is not None:
        cfg = _clear_of_the_tap(cfg)
        jtag = dataclasses.replace(
            cfg.jtag, tck="tck", tms="tms", tdi="tdi", trst_n="trst_n", tdo="tdo"
        )
        cfg = dataclasses.replace(cfg, jtag=jtag)
    return dataclasses.replace(cfg, netlist=cfg.scan_json_path)


def block_scope(base: FaultflowConfig, out: Path, block: BlockSpec) -> FaultflowConfig:
    """`block`'s INTEST scope under `out`. A block scanned with compression or
    compaction runs its INTEST with them, as its own flow does: the decompressor and
    compactor its scan manifest records, not the base config's."""
    cfg = dataclasses.replace(
        base, top=block.top, output_root=out / block.name, test_mode="intest"
    )
    manifest = _load(block.scan_manifest)
    compression = manifest.get("compression")
    compaction = manifest.get("compaction")
    on = isinstance(compression, dict) and bool(compression.get("enabled"))
    chips = isinstance(compaction, dict) and bool(compaction.get("enabled"))
    if on and isinstance(compression, dict):
        cfg = dataclasses.replace(
            cfg,
            compression=dataclasses.replace(
                cfg.compression,
                enabled=True,
                channels=int(compression["num_channels"]),
                ring_width=int(compression["ring_width"]),
                warmup=int(compression["warmup"]),
                clock=str(compression["clock_port"]),
                scan_enable=str(compression["scan_enable_port"]),
                channel_port=str(compression.get("channel_port", "tdi")),
            ),
        )
    if chips and isinstance(compaction, dict):
        cfg = dataclasses.replace(
            cfg,
            compaction=dataclasses.replace(
                cfg.compaction,
                enabled=True,
                channels=int(compaction["num_outputs"]),
                channel_port=str(compaction.get("channel_port", "tdo")),
            ),
        )
    # The base config's [compression] and [compaction] are the SoC's (its own
    # decompressor over its wrapper chains): a block scanned without them runs without.
    if not on and cfg.compression.enabled:
        cfg = dataclasses.replace(
            cfg, compression=dataclasses.replace(cfg.compression, enabled=False)
        )
    if not chips and cfg.compaction.enabled:
        cfg = dataclasses.replace(
            cfg, compaction=dataclasses.replace(cfg.compaction, enabled=False)
        )
    return dataclasses.replace(cfg, netlist=cfg.scan_json_path)


def _soc_test_mode(
    netlist: Netlist,
    module: dict[str, Any],
    blocks: dict[str, tuple[str, dict[str, Any]]],
    remaps: dict[str, dict[int, int | str]],
    block_jsons: dict[str, Path],
) -> str | None:
    """The SoC input driving the test-mode inputs of the blocks that have one
    (their scan manifests' ``test_mode_port``), through buffers; None when no
    block has one. ProjectError when a block's isn't driven so, or two SoC
    inputs drive them."""
    inputs = {net: name for name, net in port_bits(module, "input")}
    found: dict[str, str] = {}  # SoC input -> the first block it drives
    for instance, (name, manifest) in blocks.items():
        port = manifest.get("test_mode_port")
        if not port:
            continue
        block = _load(block_jsons[instance])["modules"][str(manifest["top"])]
        bits = block.get("ports", {}).get(str(port), {}).get("bits") or [None]
        net = remaps.get(instance, {}).get(bits[0], bits[0])
        through = netlist.through(net, {}, {})
        if through.inverted or through.source not in inputs:
            raise ProjectError(
                f"block {name}'s test-mode input {port} isn't driven from a SoC "
                "input through buffers: drive it from one, which the SoC's scan "
                "test holds at 1 (its falling-edge flops capture on the rising "
                "edge there)"
            )
        found.setdefault(inputs[through.source], name)
    if len(found) > 1:
        raise ProjectError(
            "the blocks' test-mode inputs come from SoC inputs "
            f"{', '.join(sorted(found))}: drive them from one"
        )
    return next(iter(found), None)


def _pins(
    ports: Mapping[str, Any],
    names: Iterable[str],
    remap: Mapping[int, int | str],
    soc_pins: Mapping[int, str],
    trace: Netlist,
    *,
    drives: bool,
) -> list[str]:
    """The SoC pin of each bit of the block ports `names` (a bus's bits in order, one
    port after another), through buffers: an input pin driving it (`drives`), or an
    output pin it drives; "" for a bit no pin is. Pins by their bit names."""
    found: list[str] = []
    for name in names:
        for bit in ports[name]["bits"]:
            net = remap.get(bit) if isinstance(bit, int) else None
            pin = ""
            if isinstance(net, int):
                if drives:
                    through = trace.through(net, {}, {})
                    if not through.inverted and through.source in soc_pins:
                        pin = soc_pins[int(through.source)]
                else:
                    for out_net, out_name in soc_pins.items():
                        reached = trace.through(out_net, {}, {})
                        if not reached.inverted and reached.source == net:
                            pin = out_name
                            break
            found.append(pin)
    return found


def _compressed_records(
    blocks: dict[str, tuple[str, dict[str, Any]]],
    normalised: dict[str, NormalisedBlock],
    remaps: dict[str, dict[int, int | str]],
    module: dict[str, Any],
    trace: Netlist,
) -> list[dict[str, Any]]:
    """The SoC manifest's record of each compressed block: its instance and name, the
    scan cells of its own chains (the SoC's names), and its EXTEST bridges -- each
    plain head port's net -> its wrapper chain head's, as the SoC numbers them -- and
    how a tester reaches it, whichever block INTEST pattern it applies: the SoC pin
    of each channel bit in and out, of the clock, and, without a compactor, of each
    chain's scan output ("" for none)."""
    records: list[dict[str, Any]] = []
    in_pins = {net: name for name, net in port_bits(module, "input")}
    out_pins = {net: name for name, net in port_bits(module, "output")}
    for instance, (name, manifest) in blocks.items():
        if instance not in normalised:
            continue
        remap = remaps[instance]
        ports = normalised[instance].data["modules"][str(manifest["top"])]["ports"]
        bridges = {
            int(remap[plain]): int(remap[head])
            for plain, head in normalised[instance].bridges.items()
            if isinstance(remap.get(plain), int) and isinstance(remap.get(head), int)
        }
        compression = manifest.get("compression")
        compaction = manifest.get("compaction")
        chains = sorted(manifest["chains"], key=lambda c: int(c["index"]))
        record: dict[str, Any] = {
            "instance": instance,
            "name": name,
            "core_cells": [
                f"{instance}__{cell}"
                for chain in chains
                if chain.get("kind") == "core"
                for cell in chain["cells"]
            ],
            "bridges": {str(plain): head for plain, head in bridges.items()},
            "chain_lengths": {str(c["index"]): int(c["length"]) for c in chains},
            "max_chain_length": int(manifest["max_chain_length"]),
        }
        if isinstance(compression, dict) and compression.get("enabled"):
            channel = str(compression.get("channel_port", "tdi"))
            clock = str(compression["clock_port"])
            record.update(
                {
                    "warmup": int(compression["warmup"]),
                    "channel_ins": _pins(
                        ports, [channel], remap, in_pins, trace, drives=True
                    ),
                    "clock_pin": _pins(
                        ports, [clock], remap, in_pins, trace, drives=True
                    )[0],
                }
            )
        if isinstance(compaction, dict) and compaction.get("enabled"):
            channel = str(compaction.get("channel_port", "tdo"))
            record["channel_outs"] = _pins(
                ports, [channel], remap, out_pins, trace, drives=False
            )
            record["fanout"] = [[int(c) for c in row] for row in compaction["fanout"]]
        else:
            record["scan_outs"] = [
                _pins(
                    ports, [str(c["scan_out"])], remap, out_pins, trace, drives=False
                )[0]
                for c in chains
            ]
        records.append(record)
    return records


def _own_pins(
    records: Sequence[dict[str, Any]], module: dict[str, Any], chain_ends: list[str]
) -> None:
    """In the compressed blocks' `records`, in place: where a block's channel comes out
    on a SoC pin one of the SoC's chains ends on too (`chain_ends`; one net, a
    compactor of as many channels as chains), the block's own pin instead, if it has
    one. The SoC's own compactor takes its chains' pins."""
    nets = dict(port_bits(module, "output"))
    own = {net: pin for pin, net in reversed(nets.items()) if pin not in chain_ends}
    for record in records:
        for key in ("channel_outs", "scan_outs"):
            if key in record:
                record[key] = [own.get(nets.get(p, -1), p) for p in record[key]]


def _build_dft(
    project: SocProject,
    base: FaultflowConfig,
    cfg: FaultflowConfig,
    composed: Path,
    manifest: dict[str, Any],
    blocks: dict[str, tuple[str, dict[str, Any]]],
    normalised: dict[str, NormalisedBlock],
    remaps: dict[str, dict[int, int | str]],
    techmap: Path,
) -> dict[str, Any]:
    """The chip a tester connects to when the project has ``soc.dft``: the SoC wrapped
    in the network FaultFlow generates from the pin budget
    (faultflow.project.channel_network). The glue left every compressed block's channel
    ports unconnected; they are punched to ports of a copy of the SoC (the graded SoC
    is untouched), which ``<soc>_dft`` wraps. Each compressed block's record in the
    SoC manifest then names the ``dft_ci``/``dft_co`` pins and the ``dft_sel`` value
    that reach it. Returns the manifest's ``dft`` entry."""
    spec = project.soc.dft
    assert spec is not None
    records = manifest.get("compressed_blocks", [])
    if not records:
        raise ProjectError("soc.dft needs blocks with scan compression")
    work = cfg.workspace_dir / "dft"
    work.mkdir(parents=True, exist_ok=True)
    soc_json = _load(composed)
    channels: list[BlockChannels] = []
    punched: dict[str, tuple[str, list[int | str]]] = {}
    channel_nets: dict[str, list[int]] = {}
    for record in records:
        instance = str(record["instance"])
        block_manifest = blocks[instance][1]
        remap = remaps[instance]
        block_ports = normalised[instance].data["modules"][str(block_manifest["top"])][
            "ports"
        ]
        compression = block_manifest["compression"]
        compaction = block_manifest.get("compaction")
        pairs: list[tuple[str, str, str]] = [
            ("in", str(compression.get("channel_port", "tdi")), "input")
        ]
        if isinstance(compaction, dict) and compaction.get("enabled"):
            pairs.append(("out", str(compaction.get("channel_port", "tdo")), "output"))
        ports: dict[str, tuple[str, int]] = {}
        for kind, name, direction in pairs:
            bits = [remap[b] for b in block_ports[name]["bits"]]
            port = f"{instance}__{name}"
            punched[port] = (direction, bits)
            channel_nets[port] = [int(b) for b in bits if isinstance(b, int)]
            ports[kind] = (port, len(bits))
        channels.append(
            BlockChannels(
                instance,
                ports["in"][0],
                ports["in"][1],
                ports["out"][0] if "out" in ports else None,
                ports["out"][1] if "out" in ports else 0,
            )
        )
    access = manifest["wrapper"].get("access") or {}
    behind_tap = SEL_PORT in access.get("exports", ())
    if behind_tap:
        channel_nets[SEL_PORT] = [int(b) for b in access["controls"][SEL_PORT]["nets"]]
    network = ChannelNetwork(
        spec.channels_in, spec.channels_out, tuple(channels), behind_tap
    )
    soc_with_ports = work / f"{project.soc.top}_ports.json"
    punch_ports(soc_json, project.soc.top, punched)
    soc_with_ports.write_text(json.dumps(soc_json, indent=2), encoding="utf-8")
    dft_json = work / f"{project.soc.top}_dft.json"
    _, remap_to_dft = build_dft_chip(
        soc_with_ports,
        project.soc.top,
        network,
        SynthLibrary.from_config(base),
        dft_json,
        work / "assemble",
    )
    dft_top = f"{project.soc.top}_dft"
    dft_module = _load(dft_json)["modules"][dft_top]
    errors = check_network(
        dft_module,
        _load(resolve_scan_cell_map(cfg)),
        network,
        remap_to_dft,
        channel_nets,
    )
    if errors:
        raise ProjectError(
            "the generated channel network is wrong: " + "; ".join(errors)
        )
    verilog = run_scan_techmap(
        generic_json=dft_json,
        techmap_verilog=techmap,
        output_verilog=work / f"{dft_top}.v",
        top=dft_top,
        log_path=cfg.logs_dir / "yosys_dft.log",
        script_path=cfg.generated_scripts_dir / "yosys_dft.ys",
    )
    # How a tester reaches each block through the network.
    for record, block in zip(records, channels):
        record["channel_ins"] = bit_names(CI_PORT, spec.channels_in)[: block.ci_width]
        if block.co_port:
            record["channel_outs"] = bit_names(CO_PORT, spec.channels_out)[
                : block.co_width
            ]
        value = network.select_value(block.instance)
        record["select"] = {
            "pins": network.select_pins(),
            **({"control": SEL_PORT} if behind_tap else {}),
            "value": value,
        }
        record["chip"] = "dft"
    return {
        "top": dft_top,
        "json": str(dft_json),
        "sky130_verilog": str(verilog),
        "channels_in": spec.channels_in,
        "channels_out": spec.channels_out,
        "select_pins": network.select_pins(),
        **({"select_control": SEL_PORT} if behind_tap else {}),
        "blocks": [b.instance for b in channels],
    }


def _add_test_access(
    project: SocProject,
    base: FaultflowConfig,
    cfg: FaultflowConfig,
    data: dict[str, Any],
    module: dict[str, Any],
    manifest: dict[str, Any],
) -> None:
    """Put soc.test_access's TAP into the composed SoC (`module`, in place) and
    record in the SoC's wrapper how each mode is set: the controls' values leave
    the mode holds for the setup program that loads them."""
    access = project.soc.test_access
    assert access is not None
    wrapper = manifest["wrapper"]
    compressed = [str(r["instance"]) for r in manifest.get("compressed_blocks", [])]
    exports = _exported_controls(project, cfg, len(compressed))
    values = tap_access.control_values(
        access, wrapper["holds"], _static_holds(project, base), exports
    )
    work = cfg.workspace_dir / "test_access"
    tap, jtag = tap_access.build_tap(
        access, project.soc.top, SynthLibrary.from_config(base), work, exports
    )
    nets = tap_access.splice_tap(module, tap, access, exports)
    netlist = Netlist(module, _load(resolve_scan_cell_map(cfg)))
    for name, cell in module["cells"].items():
        if name.startswith(f"{tap_access.PREFIX}__"):
            entry = netlist.entry(name)
            directions = cell.setdefault("port_directions", {})
            for pin in cell.get("connections", {}):
                directions.setdefault(pin, netlist.direction(name, pin, entry))
    # The TAP's flops stay out of scan, as ff.py scan records a block's non-scan
    # flops; the setup program fills the TDRs (faultflow.scan.nonscan).
    manifest["ineligible_ffs"] = list(manifest.get("ineligible_ffs", [])) + [
        {
            "instance": name,
            "cell_type": str(cell["type"]),
            "reason": NONSCAN_REASON,
        }
        for name, cell in module["cells"].items()
        if name.startswith(f"{tap_access.PREFIX}__")
        and (netlist.entry(name) or {}).get("node_type") == "FF"
    ]
    wrapper["holds"] = {
        mode: {p: v for p, v in held.items() if p not in access.controls}
        for mode, held in wrapper["holds"].items()
    }
    wrapper["access"] = tap_access.access_record(
        access,
        jtag,
        values,
        nets,
        project.soc.top,
        work,
        exports,
        # As the network numbers them (_build_dft).
        {instance: number for number, instance in enumerate(compressed)},
        cfg.jtag,
    )


def build_soc(project: SocProject, base: FaultflowConfig, out: Path) -> SocBuild:
    """Compose `project`'s SoC under `out`, and stage its scope's scan workspace:
    the scan manifest (chains, wrappers) and the sky130 Verilog."""
    if base.liberty is None:
        raise ProjectError("the SoC glue needs [design] liberty to synthesize")
    scan = base.scan
    if scan.share_scan_in or scan.share_scan_out or scan.share_scan_enable:
        raise ProjectError(
            "[scan] pin sharing (share_scan_in, share_scan_out, share_scan_enable) "
            "isn't supported in a SoC project"
        )
    cfg = soc_scope(project, base, out)
    cfg.ensure_workspace()
    access = project.soc.test_access
    blocks: dict[str, tuple[str, dict[str, Any]]] = {}
    paths: dict[str, Path] = {}
    modules: dict[str, str] = {}
    names: dict[str, str] = {}
    normalised: dict[str, NormalisedBlock] = {}
    for block in project.blocks:
        manifest = _load(block.scan_manifest)
        if not isinstance(manifest.get("wrapper"), dict):
            raise ProjectError(
                f"block {block.name}'s scan manifest records no wrapper: scan it "
                "with [wrap] enabled"
            )
        blocks[block.soc_instance] = (block.name, manifest)
        paths[block.soc_instance] = block.generic_json
        if is_composed(manifest):
            # The glue instantiates the block as scan-compress and scan-compact left
            # it; its composed chip is spliced in the core's own coordinates.
            check_composed_block(block.name, manifest)
            try:
                normalised[block.soc_instance] = normalise_block(manifest, block.top)
            except KeyError as exc:
                raise ProjectError(
                    f"block {block.name}'s composed chip: no {exc}"
                ) from exc
            composed_path = cfg.workspace_dir / "composed_blocks" / f"{block.name}.json"
            composed_path.parent.mkdir(parents=True, exist_ok=True)
            composed_path.write_text(
                json.dumps(normalised[block.soc_instance].data, indent=2),
                encoding="utf-8",
            )
            paths[block.soc_instance] = composed_path
        modules[block.soc_instance] = block.top
        names[block.soc_instance] = block.name
    remaps: dict[str, dict[int, int | str]] = {}
    composed = cfg.scan_json_path
    assemble_soc(
        soc_rtl=project.soc.rtl,
        soc_top=project.soc.top,
        liberty=SynthLibrary.from_config(base),
        blocks=paths,
        block_module=modules,
        output_json=composed,
        workdir=cfg.workspace_dir / "assemble",
        block_names=names,
        tag_blocks=True,
        remaps=remaps,
    )
    data = _load(composed)
    module = data["modules"][project.soc.top]
    cell_map = _load(resolve_scan_cell_map(cfg))
    if access is not None:
        if any(str(m["wrapper"].get("control")) == "wsp" for _, m in blocks.values()):
            raise ProjectError(
                "soc.test_access with wrappers an IEEE 1500 WSP controls isn't "
                "supported yet: their modes are set through WSI"
            )
        exports = _exported_controls(project, cfg, len(normalised))
        tap_access.check_soc(access, module, exports)
    # Every pin's direction on the cell, as the cell map gives the glue's: what
    # drives what, wherever the composed netlist is read.
    trace = Netlist(module, cell_map)
    for name, cell in module["cells"].items():
        entry = trace.entry(name)
        directions = cell.setdefault("port_directions", {})
        for pin in cell.get("connections", {}):
            directions.setdefault(pin, trace.direction(name, pin, entry))
    composed.write_text(json.dumps(data, indent=2), encoding="utf-8")
    original = {
        f"{instance}__{record['instance']}": str(record["original_type"])
        for instance, (_, manifest) in blocks.items()
        for record in manifest["cells"]
    }
    # The blocks' WSP serial nets, 0 while the chains shift in a scan test: the
    # chains pass the WSPs' chain-head muxes.
    known = {
        int(remaps[instance].get(net, net)): value
        for instance, (_, block_manifest) in blocks.items()
        for net, value in serial_nets(block_manifest["wrapper"]).items()
    }
    # The blocks' test-mode inputs (scan.stitch._TestModeClocks): one SoC input
    # drives them, held at 1 in the SoC's scan test, where the flops they turn
    # capture on the rising edge -- the scan cells' clocks are traced so.
    test_mode = _soc_test_mode(trace, module, blocks, remaps, paths)
    if access is not None and test_mode in access.controls:
        raise ProjectError(
            f"soc.test_access: {test_mode} drives the blocks' test-mode inputs; it "
            "stays a pin for now"
        )
    # The chains are traced with every static value, those behind the TAP too.
    holds = {**_static_holds(project, base), **dict(cfg.scan.hold)}
    if test_mode is not None and holds.setdefault(test_mode, 1) != 1:
        raise ProjectError(
            f"[scan] hold holds {test_mode} at 0: it drives the blocks' test-mode "
            "inputs, which the SoC's scan test holds at 1"
        )
    # A compressed block's own chains are behind its decompressor, and its wrapper
    # chains load through plain head ports the EXTEST pin opens (composed_block).
    compressed = _compressed_records(blocks, normalised, remaps, module, trace)
    manifest = chip_manifest(
        module,
        project.soc.top,
        cell_map,
        composed,
        original_types=original,
        known=known,
        holds=holds,
        bridges=compressed_block_bridges({"compressed_blocks": compressed}),
        exempt=compressed_block_cells({"compressed_blocks": compressed}),
    )
    if compressed:
        _own_pins(compressed, module, [str(p) for p in manifest["scan_outputs"]])
        manifest["compressed_blocks"] = compressed
    if test_mode is not None:
        manifest["test_mode_port"] = test_mode
    manifest["ineligible_ffs"] = [
        {**item, "instance": f"{instance}__{item['instance']}"}
        for instance, (_, block_manifest) in blocks.items()
        for item in block_manifest.get("ineligible_ffs", [])
        if isinstance(item, dict) and item.get("reason") == "wsp"
    ]
    manifest["wrapper"] = soc_wrapper(
        module,
        cell_map,
        {instance: (name, m["wrapper"]) for instance, (name, m) in blocks.items()},
        remaps,
        manifest["chains"],
    )
    # [clocks] checked against the SoC's scan clocks (its shared WRCK FaultFlow's
    # own), and their off levels recorded as ff.py scan records them (runner.scan).
    wrck = wrapper_clock(manifest)
    try:
        off_states = resolve_declared_clocks(
            [str(port) for port in manifest["clock_ports"]],
            [name for name, _ in port_bits(module, "input")],
            cfg.clocks,
            cfg.clock_groups,
            implicit=[wrck] if wrck else (),
        )
    except ScanError as exc:
        raise ProjectError(f"SoC {project.soc.top}: {exc}") from exc
    if cfg.clocks:
        manifest["clock_off_states"] = list(off_states)
    if access is not None:
        _add_test_access(project, base, cfg, data, module, manifest)
        composed.write_text(json.dumps(data, indent=2), encoding="utf-8")
    techmap = write_scan_techmap(
        cfg.generated_scripts_dir / "faultflow_scanff_map.v",
        scan_techmap_config(resolve_scan_cell_map(cfg)),
    )
    verilog = run_scan_techmap(
        generic_json=composed,
        techmap_verilog=techmap,
        output_verilog=cfg.scan_verilog_path,
        top=project.soc.top,
        log_path=cfg.logs_dir / "yosys_scan.log",
        script_path=cfg.generated_scripts_dir / "yosys_scan.ys",
    )
    if project.soc.dft is not None:
        manifest["dft"] = _build_dft(
            project, base, cfg, composed, manifest, blocks, normalised, remaps, techmap
        )
    manifest.update(
        {
            "techmap_verilog": str(techmap),
            "sky130_verilog": str(verilog),
            "generic_json_hash": hash_file(composed),
        }
    )
    cfg.scan_manifest_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.scan_manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return SocBuild(composed, cfg, blocks, remaps)


@dataclass(frozen=True)
class SocScopes:
    """A finished project's scopes: each block's INTEST (by instance) and the SoC's
    EXTEST, and the SoC as built."""

    blocks: dict[str, FaultflowConfig]
    soc: FaultflowConfig
    build: SocBuild


def _stage_block(cfg: FaultflowConfig, generic_json: Path, manifest_path: Path) -> None:
    """Install a block's scanned netlist and scan manifest in its scope's workspace,
    as ``ff.py scan`` and ``scan-check`` left them: the block must have passed its
    scan-check."""
    cfg.ensure_workspace()
    manifest = _load(manifest_path)
    check = manifest.get("latest_check")
    if not isinstance(check, dict) or check.get("status") != "PASS":
        raise ProjectError(f"{manifest_path}: run scan-check on the block first")
    staged = cfg.scan_json_path
    staged.write_bytes(generic_json.read_bytes())
    digest = hash_file(staged)
    manifest.update(
        {
            "top": cfg.top,
            "generic_json": str(staged),
            "generic_json_hash": digest,
            "latest_check": {**check, "generic_json_hash": digest},
        }
    )
    cfg.scan_manifest_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.scan_manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def run_soc_project(
    project: SocProject,
    base: FaultflowConfig,
    *,
    run_atpg: Callable[..., Any],
    check_scan: Callable[[FaultflowConfig], Any],
    out: Path,
    max_rounds: int | None = None,
    target_coverage: float | None = None,
    clean: bool = False,
    soc_patterns: Path | None = None,
    bypass: bool = False,
    compress: Callable[[FaultflowConfig], Any] | None = None,
    compact: Callable[[FaultflowConfig], Any] | None = None,
) -> SocScopes:
    """Build the SoC, scan-check it, then run each block's INTEST, each in its own
    workspace under `out`, its patterns exported there (INTEST_PATTERNS) for
    :func:`retarget_block`, and the SoC's EXTEST, its patterns exported to
    `soc_patterns` when given. `run_atpg` and `check_scan` are the FlowService's, and
    `compress` and `compact` -- its scan-compress and scan-compact -- serve the SoC's
    own decompressor and compactor, which the base config's ``[compression]`` and
    ``[compaction]`` give the SoC's wrapper chains (the blocks' are their manifests').
    `bypass` runs the EXTEST through their bypass, a campaign of its own."""
    for key, program in (
        ("[scan] test_setup", base.scan.test_setup),
        ("[compression] bypass_setup", base.compression.bypass_setup),
    ):
        if program is not None:
            raise ProjectError(
                f"{key} applies to one chip's scan test; a project's blocks and SoC "
                "each take their own, which a project doesn't set up yet"
            )
    build = build_soc(project, base, out)
    check_scan(build.cfg)
    if build.cfg.compression.enabled or build.cfg.compaction.enabled:
        if project.soc.dft is not None:
            raise ProjectError(
                "the SoC's own scan compression and soc.dft's generated network "
                "don't go together yet: both want the SoC's channel pins"
            )
        if build.cfg.compression.enabled and compress is not None:
            compress(build.cfg)
        if build.cfg.compaction.enabled and compact is not None:
            compact(build.cfg)
    if bypass:
        # Before the blocks' INTEST runs: the SoC must have one.
        try:
            bypass_manifest(_load(build.cfg.scan_manifest_path))
        except ScanError as exc:
            raise ProjectError(f"SoC {project.soc.top}: {exc}") from exc
    options: dict[str, Any] = {
        "scan": True,
        "clean": clean,
        "max_rounds": max_rounds,
        "target_coverage": target_coverage,
    }
    blocks: dict[str, FaultflowConfig] = {}
    for block in project.blocks:
        cfg = block_scope(base, out, block)
        _stage_block(cfg, block.generic_json, block.scan_manifest)
        run_atpg(cfg, **options, export_patterns=cfg.output_dir / INTEST_PATTERNS)
        blocks[block.soc_instance] = cfg
    soc = dataclasses.replace(build.cfg, test_mode="extest", scan_bypass=bypass)
    if soc_patterns is not None:
        options["export_patterns"] = soc_patterns
    run_atpg(soc, **options)
    return SocScopes(blocks, soc, build)


def _core() -> Any:
    from faultflow.runner.runner import _load_core

    core = _load_core()
    if core is None:
        raise ProjectError("the C++ extension _faultflow_core is required")
    return core


def block_sites(scopes: SocScopes) -> dict[str, Any]:
    """Per block instance, its fault sites as faultflow.project.identity traces
    them into the SoC (BlockSites): its scanned netlist's, its input nets, and its
    net remap."""
    from faultflow.project.identity import BlockSites

    core = _core()
    cell_map = str(resolve_scan_cell_map(scopes.soc))
    unsupported = scopes.soc.simulation.unsupported_cells
    sites: dict[str, Any] = {}
    for instance, cfg in scopes.blocks.items():
        module = _load(cfg.scan_json_path)["modules"][cfg.top]
        rows = tuple(
            dict(row)
            for row in core.list_site_keys(
                str(cfg.scan_json_path), cell_map, unsupported, []
            )
        )
        inputs = frozenset(
            bit
            for port in module["ports"].values()
            if port["direction"] == "input"
            for bit in port["bits"]
            if isinstance(bit, int)
        )
        name, manifest = scopes.build.blocks[instance]
        # A compressed block's chains' scan inputs are its decompressor's outputs.
        compression = manifest.get("compression")
        driven = (
            {str(p) for p in compression.get("scan_in_ports", [])}
            if isinstance(compression, dict) and compression.get("enabled")
            else set()
        )
        shell = frozenset(
            int(bit)
            for port, entry in module["ports"].items()
            if port in driven
            for bit in entry["bits"]
            if isinstance(bit, int)
        )
        remap = scopes.build.remaps[instance]
        scanned = _net_ids(module)
        shell_nets = (
            frozenset(net for net in remap if net not in scanned)
            if driven or isinstance(manifest.get("compaction"), dict)
            else frozenset()
        )
        sites[instance] = BlockSites(name, rows, inputs, remap, shell, shell_nets)
    return sites


def _net_ids(module: dict[str, Any]) -> set[int]:
    """Every net number a module's ports, netnames and cells use."""
    lists = [port.get("bits") for port in module.get("ports", {}).values()]
    lists += [net.get("bits") for net in module.get("netnames", {}).values()]
    lists += [
        bits
        for cell in module.get("cells", {}).values()
        for bits in cell.get("connections", {}).values()
    ]
    return {
        b
        for bits in lists
        if isinstance(bits, list)
        for b in bits
        if isinstance(b, int)
    }


def soc_chip_coverage(project: SocProject, scopes: SocScopes) -> Any:
    """The chip number over the project's scopes (faultflow.project.soc_aggregate),
    each SoC fault site traced to the block faults it stands for
    (faultflow.project.identity)."""
    from faultflow.project.identity import (
        is_shell_scope,
        merged_inputs,
        shell_scope,
        soc_identities,
        stem_key,
    )
    from faultflow.project.soc_aggregate import Scope, aggregate_soc

    core = _core()
    soc = scopes.soc
    cell_map = str(resolve_scan_cell_map(soc))
    unsupported = soc.simulation.unsupported_cells
    graybox = soc.intermediate_dir / f"{project.soc.top}_extest.json"
    graybox_module = _load(graybox)["modules"][project.soc.top]
    stubs = sorted(
        name
        for name, cell in graybox_module["cells"].items()
        if cell.get("type") == "$faultflow_core"
    )
    soc_rows = list(core.list_site_keys(str(graybox), cell_map, unsupported, stubs))
    sites = block_sites(scopes)
    tied: list[tuple[str, str]] = []
    scope_list: list[Scope] = []
    for instance, cfg in scopes.blocks.items():
        site = sites[instance]
        constants = {b for b, net in site.remap.items() if not isinstance(net, int)}
        tied += [
            (site.name, str(row["site_key"]))
            for row in site.rows
            if int(row["yosys_net_id"]) in constants
        ]
        tied += [(site.name, stem_key(b)) for b in constants]

        def own(key: str, name: str = site.name) -> list[tuple[str, str]]:
            return [(name, key)]

        scope_list.append(Scope(site.name, cfg.db_path, "scan", own))
    # A compressed block's shell cells are in the graybox's glue: their faults are
    # the shell's -- accounted for, not the chip's logic (the shell's own accounting
    # is stage S). So are the constants' stems: the view ties the cores' outputs, the
    # shell's among them, to 0.
    shell_blocks = [site.name for site in sites.values() if site.shell_nets]
    const_scope = shell_scope(shell_blocks[0]) if shell_blocks else ""
    identities = soc_identities(soc_rows, sites, stubs=stubs, const_scope=const_scope)
    shell_identities = {
        identity
        for found in identities.values()
        for identity in found
        if is_shell_scope(identity[0])
    }
    scope_list.append(
        Scope(
            "soc",
            soc.db_path,
            campaign_type_of(True, "extest", soc.scan_bypass),
            lambda key: identities.get(key, [("soc", key)]),
        )
    )
    # A block input port's stem the SoC splits into branches, and a block bit the
    # glue ties to a constant: no fault of the chip.
    accounted = [*tied, *merged_inputs(sites, identities, soc_rows), *shell_identities]
    return aggregate_soc(project.name, scope_list, tied=accounted)


def retarget_block(
    project: SocProject, base: FaultflowConfig, out: Path, name: str, dest: Path
) -> int:
    """Block `name`'s INTEST patterns, which the project's run under `out`
    exported, as the SoC takes them (faultflow.retarget), written to `dest`: how
    many."""
    block = next((b for b in project.blocks if b.name == name), None)
    if block is None:
        names = ", ".join(b.name for b in project.blocks)
        raise ProjectError(f"project {project.name} has no block {name!r} ({names})")
    cfg = block_scope(base, out, block)
    soc = soc_scope(project, base, out)
    patterns = cfg.output_dir / INTEST_PATTERNS
    for path in (patterns, soc.scan_manifest_path):
        if not path.exists():
            raise ProjectError(f"run the project first: no {path}")
    soc_manifest = _load(soc.scan_manifest_path)
    holds = dict(soc.scan.hold)
    for port, value in mode_holds(soc_manifest, "intest").items():
        if holds.setdefault(port, value) != value:
            raise ProjectError(
                f"[scan] hold holds {port} at {holds[port]}, INTEST at {value}"
            )
    retargeted = retarget_patterns(
        json.loads(patterns.read_text(encoding="utf-8")),
        instance=block.soc_instance,
        block_manifest=_load(cfg.scan_manifest_path),
        block_module=_load(cfg.scan_json_path)["modules"][block.top],
        soc_manifest=soc_manifest,
        soc_module=_load(soc.scan_json_path)["modules"][project.soc.top],
        cell_map=_load(resolve_scan_cell_map(soc)),
        holds=holds,
    )
    if any(
        record.get("instance") == block.soc_instance
        for record in soc_manifest.get("compressed_blocks", [])
    ):
        _replay_gate(soc, soc_manifest, retargeted, name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(retargeted, indent=2) + "\n", encoding="utf-8")
    return len(retargeted)


def _replay_gate(
    soc: FaultflowConfig,
    soc_manifest: dict[str, Any],
    patterns: list[dict[str, Any]],
    name: str,
) -> None:
    """A compressed block's retargeted patterns must replay on the SoC chip itself --
    its decompressor, compactor and glue as built, FaultFlow's simulator driving the
    SoC's pins with the tester program the patterns make (faultflow.scan.
    chip_replay) -- alone and each load unloading the one before, every compared
    output what the pattern says. Nothing else checks the channel words and the
    compacted unload on the SoC: the blocks' own grades are in core coordinates."""
    from faultflow.scan.chip_replay import replay_patterns

    for overlap in (False, True):
        problems = replay_patterns(
            _core(),
            soc_manifest,
            patterns,
            resolve_scan_cell_map(soc),
            unsupported=soc.simulation.unsupported_cells,
            overlap=overlap,
        )
        if problems:
            raise ProjectError(
                f"block {name}'s retargeted patterns don't replay on the SoC "
                f"({'overlapped' if overlap else 'each alone'}): {problems[0]}"
                + (f" (and {len(problems) - 1} more)" if len(problems) > 1 else "")
            )
