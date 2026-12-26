"""Does the full scan protocol reproduce what a scan campaign credits?

The reduced ATPG view is a shortcut (CLAUDE.md #24): every fault a scan
campaign credits must be one its own exported patterns detect in the full
scan-protocol fault simulator on the scanned netlist -- on what each pattern
compares, as a tester does: the functional outputs and unload bits it gives a
value, no other output of the netlist. With scan compression,
also on the compressed chip itself, the decompressor loading the chains
(compressed_credit_not_reproduced).
"""

from __future__ import annotations

import itertools
import json
import sqlite3
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from faultflow.runner.runner import (
    _atpg_pi_names,
    _load_core,
    _positional_bus_bits,
)
from faultflow.scan.cell_map import resolve_scan_cell_map
from faultflow.scan.manifest import manifest_clock_off_states, manifest_clock_ports
from faultflow.scan.pattern_export import scan_pattern_from_dict
from faultflow.scan.setup import setup_request
from faultflow.scan.sharing import shared_scan_inputs
from faultflow.scan.site_resolution import build_site_key_index, fault_type_to_sa_code


@dataclass(frozen=True)
class _Grader:
    """The faults the latest scan campaign credits, its exported patterns, and
    `detect(i, inputs)`: the indices of the credited faults pattern i detects in
    the full protocol, `inputs` the values of inputs it leaves unset (0
    otherwise); `only`: of these faults, the others not simulated."""

    credited: list[tuple[str, str]]
    patterns: list[Any]
    detect: Callable[..., set[int]]


def credit_not_reproduced(
    cfg: Any,
    patterns_path: Path,
    *,
    loc: bool = False,
    preamble: int | None = None,
    campaign_type: str = "scan",
) -> list[tuple[str, str]]:
    """The (site key, fault type) of each fault the latest scan campaign
    (`campaign_type`: "scan_extest" for the real wrapper's EXTEST) credits that
    none of the exported patterns in `patterns_path` detects in the full protocol
    on the scanned netlist. `loc` replays launch-on-capture patterns (two capture
    pulses); a launch-on-shift pattern carries its launch shift. Each pattern is
    replayed after its own preamble, or `preamble` clock pulses when given."""
    grader = _grader(
        cfg, patterns_path, loc=loc, preamble=preamble, campaign_type=campaign_type
    )
    left = set(range(len(grader.credited)))
    for number in range(len(grader.patterns)):
        if left:
            left -= grader.detect(number, {}, only=left)
    return [grader.credited[i] for i in sorted(left)]


def environment_dependent(
    cfg: Any, patterns_path: Path, environment: Collection[str], *, loc: bool = False
) -> list[tuple[str, str]]:
    """For a wrapped block's INTEST, whose `environment` inputs (bit names) its
    patterns leave unknown: the credited faults no exported pattern detects for
    every value of the environment -- each pattern tried with all of them. Empty
    when no credit depends on what drives the block."""
    names = sorted(environment)
    assert len(names) <= 10, "every value of the environment is tried"
    grader = _grader(cfg, patterns_path, loc=loc, preamble=None)
    robust: set[int] = set()
    for number in range(len(grader.patterns)):
        always: set[int] | None = None
        for values in itertools.product((False, True), repeat=len(names)):
            found = grader.detect(number, dict(zip(names, values)))
            always = found if always is None else always & found
            if not always:
                break
        robust |= always or set()
    return [grader.credited[i] for i in range(len(grader.credited)) if i not in robust]


def core_dependent(
    cfg: Any, patterns_path: Path, *, loc: bool = False
) -> list[tuple[str, str]]:
    """For a wrapped block's EXTEST, whose patterns load the wrapper chains alone
    and leave the core's state unknown: the credited faults no exported pattern
    detects in every state of the core, on the whole block -- each pattern
    tried with every load of the core chains."""
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    longest = int(manifest["max_chain_length"])
    core_chains = {
        int(c["index"]): int(c["length"])
        for c in manifest["chains"]
        if c.get("kind", "core") == "core"
    }
    states = sum(core_chains.values())
    assert states <= 10, "every state of the core is tried"
    grader = _grader(
        cfg, patterns_path, loc=loc, preamble=None, campaign_type="scan_extest"
    )
    robust: set[int] = set()
    for number, pattern in enumerate(grader.patterns):
        shifts = pattern.shift_length or longest
        # The whole chip's shift: the wrapper chains' loads behind as many
        # zeros as it shifts more, so they end where their own shift puts them.
        loads = {
            chain: [False] * (longest - shifts) + list(bits)
            for chain, bits in pattern.load_seqs.items()
        }
        always: set[int] | None = None
        for state in itertools.product((False, True), repeat=states):
            bits = iter(state)
            for chain, length in core_chains.items():
                own = [next(bits) for _ in range(length)]
                loads[chain] = [False] * (longest - length) + own
            found = grader.detect(number, {}, loads=loads, shifts=longest)
            always = found if always is None else always & found
            if not always:
                break
        robust |= always or set()
    return [grader.credited[i] for i in range(len(grader.credited)) if i not in robust]


def _output_bits(module: dict[str, Any]) -> set[str]:
    """The module's functional output bits by name, as a tester program names them."""
    return {
        bit_name
        for name, port in module["ports"].items()
        if port["direction"] == "output" and not name.startswith("__")
        for bit_name in _positional_bus_bits(name, len(port["bits"]))
    }


def compared_outputs(pattern: Any, outputs: Collection[str]) -> list[str]:
    """The functional outputs `pattern` compares at its capture: those of `outputs`
    it gives a value. A launch pattern (transition faults) gives none of them one, a
    known gap: what shows at an output alone is credited and never compared. All of
    them for such a pattern, as the campaign grades it."""
    if pattern.launch:
        return sorted(outputs)
    return sorted(set(pattern.capture_pi_values) & set(outputs))


def _grader(
    cfg: Any,
    patterns_path: Path,
    *,
    loc: bool,
    preamble: int | None,
    campaign_type: str = "scan",
) -> _Grader:
    from faultflow.wrap.serial import for_patterns

    core = _load_core()
    assert core is not None
    top = cfg.top
    cell_map = str(resolve_scan_cell_map(cfg))
    raw_patterns = json.loads(patterns_path.read_text(encoding="utf-8"))
    # WS_EXTEST's patterns shift the chip's serial chain, WSI to WSO, and observe
    # it at WSO alone (faultflow.wrap.serial).
    manifest = for_patterns(
        json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8")),
        raw_patterns,
        json.loads(Path(cell_map).read_text(encoding="utf-8")),
    )
    serial = manifest.get("serial")
    unobserved = (
        {*serial["unobserved"], *manifest["scan_outputs"]}
        if isinstance(serial, dict)
        else set()
    )
    generic = Path(str(manifest["generic_json"]))
    view = json.loads(
        (cfg.intermediate_dir / "scan_atpg_view.json").read_text(encoding="utf-8")
    )
    outputs = _output_bits(view["modules"][top]) - unobserved
    unsupported = cfg.simulation.unsupported_cells
    blackboxes = list(cfg.blackbox_instances)
    conn = sqlite3.connect(cfg.db_path)
    (campaign,) = conn.execute(
        "SELECT MAX(id) FROM campaigns WHERE campaign_type = ?", (campaign_type,)
    ).fetchone()
    credited = conn.execute(
        "SELECT fault_site_key, fault_type FROM faults "
        "WHERE campaign_id = ? AND status = 'detected'",
        (campaign,),
    ).fetchall()
    conn.close()
    assert credited, "the campaign credits nothing"
    index = build_site_key_index(core, generic, cell_map, unsupported, blackboxes)
    specs = [(index[key], fault_type_to_sa_code(ft)) for key, ft in credited]
    clock_ports = manifest_clock_ports(manifest, generic)
    patterns = [scan_pattern_from_dict(raw) for raw in raw_patterns]

    def detect(
        number: int,
        given: Mapping[str, bool],
        *,
        loads: Mapping[int, list[bool]] | None = None,
        shifts: int | None = None,
        only: Collection[int] | None = None,
    ) -> set[int]:
        """Pattern `number`'s detections; `loads` and `shifts` instead of its own
        load and shift length. A chain it doesn't unload isn't compared."""
        pattern = patterns[number]
        chosen = range(len(specs)) if only is None else sorted(only)
        assert not set(given) & set(pattern.capture_pi_values), "the pattern sets it"
        length = shifts or pattern.shift_length or int(manifest["max_chain_length"])
        mask = {
            chain: (list(bits) + [False] * length)[:length]
            for chain, bits in (pattern.unload_mask or {}).items()
        }
        for chain in range(len(manifest["scan_outputs"])):
            if chain not in pattern.expected_unload:
                mask[chain] = [False] * length
            elif chain not in mask:
                own = len(pattern.expected_unload[chain])
                mask[chain] = [t < own for t in range(length)]
        result = core.simulate_scan_protocol_faults(
            str(generic),
            cell_map,
            clock_ports,
            scan_enable_port=str(manifest["scan_enable"]),
            scan_input_ports=[str(p) for p in manifest["scan_inputs"]],
            scan_output_ports=[str(p) for p in manifest["scan_outputs"]],
            functional_output_ports=compared_outputs(pattern, outputs),
            max_chain_length=length,
            load_seqs=dict(loads) if loads is not None else pattern.load_seqs,
            capture_pi_values={**pattern.capture_pi_values, **given},
            faults=[specs[i] for i in chosen],
            unsupported_policy=unsupported,
            loc_two_capture=loc,
            # A launch-on-shift pattern carries its launch shift.
            los_two_capture=pattern.launch == "los",
            los_launch_scan_in=pattern.launch_scan_in,
            blackbox_instances=blackboxes,
            unload_mask=mask,
            preamble_cycles=(pattern.preamble_cycles if preamble is None else preamble),
            shift_pi_values=pattern.shift_pi_values,
            setup_cycles=setup_request(pattern.setup),
            # The clocks idle at their off levels; the pattern's capture set's
            # alone pulse at its launch and capture.
            clock_off_states=[bool(v) for v in manifest_clock_off_states(manifest)],
            active_clock_ports=list(pattern.capture_clocks or []),
            functional_scan_inputs=shared_scan_inputs(manifest),
        )
        return {
            chosen[int(dict(lane)["fault_index"])]
            for batch in result["batches"]
            for lane in batch["lanes"]
            if dict(lane)["outcome"] == "pass"
        }

    return _Grader([(str(k), str(t)) for k, t in credited], patterns, detect)


# The instance of the core in the composed netlist: compose_soc
# names the core's cells `<instance>__<cell>`.
CORE_INSTANCE = "core_inst"


def _core_to_composed_nets(
    core_module: dict[str, Any],
    composed_module: dict[str, Any],
    prefix: str = f"{CORE_INSTANCE}__",
) -> dict[int, int]:
    """Core net id -> composed net id, through every cell pin and port bit the
    two share. `prefix`: the core cells' name prefix in the composed netlist (two
    levels deep in a SoC's network around its own composed chip)."""
    nets: dict[int, int] = {}

    def pair(core_bits: list[Any], composed_bits: list[Any]) -> None:
        for core_bit, composed_bit in zip(core_bits, composed_bits):
            if isinstance(core_bit, int) and isinstance(composed_bit, int):
                nets.setdefault(core_bit, composed_bit)

    for name, cell in core_module["cells"].items():
        composed = composed_module["cells"][f"{prefix}{name}"]
        for pin, bits in cell["connections"].items():
            pair(bits, composed["connections"][pin])
    for name, port in core_module["ports"].items():
        if name in composed_module["ports"]:
            pair(port["bits"], composed_module["ports"][name]["bits"])
    return nets


def _composed_site_key(
    key: str, nets: dict[int, int], cells: str = f"{CORE_INSTANCE}__"
) -> str:
    """A core fault site's key in the composed netlist, its cells named `cells` +
    the core's name. A constant (a negative net id) is the same net in both."""
    prefix, core_net, rest = key.split(":", 2)
    assert prefix == "net", key
    net = int(core_net) if int(core_net) < 0 else nets[int(core_net)]
    if rest == "stem":
        return f"net:{net}:stem"
    kind, consumer = rest.split(":", 1)
    assert kind == "branch", key
    cell, pin = consumer.rsplit(":", 1)
    return f"net:{net}:branch:{cells}{cell}:{pin}"


def compressed_credit_not_reproduced(
    cfg: Any,
    patterns_path: Path,
    words_of: Callable[[int, dict[str, Any]], dict[int, list[bool]]] | None = None,
    campaign_type: str = "scan",
) -> dict[str, list[Any]]:
    """Every fault the latest (stuck-at) scan campaign credits must be detected
    by its exported patterns on the COMPRESSED chip itself: the composed
    netlist scan-compress wrote, the decompressor's synthesized gates
    included. Each pattern's channel words (its channel_seqs: one bit per
    channel per shift of the load, the warm-up's included, 0 in every other
    cycle) are driven on the channel bus -- or, with
    `words_of(index, exported pattern dict)`, a tester's own solve (e.g.
    warptap's) of the words -- and
    the chip's own protocol is run cycle by cycle (simulate_sequence_faults) as
    the core grade runs it -- preamble, load, capture, unload, the faults kept
    out of the preamble and the load -- and compared where the core grade
    compares: the unmasked functional outputs at capture and each chain's
    unmasked unload bits.

    Returns {"not_reproduced": [(site key, fault type), ...], "golden": [...]};
    the second lists (pattern index, observation) where the chip's fault-free
    response contradicts the pattern's expected one -- at a functional output,
    or an unload bit the chain itself holds (the bits a shorter chain shifts
    in during the unload are the decompressor's on the chip, 0s in the core
    grade, and not part of the expected response)."""
    core = _load_core()
    assert core is not None
    top = cfg.top
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    compression = manifest["compression"]
    composed = Path(str(compression["composed_json"]))
    composed_top = str(compression["composed_top"])
    channel = str(compression.get("channel_port", "tdi"))
    width = int(compression["num_channels"])
    warmup = int(compression["warmup"])
    # Scan on functional pins: the channels are the chip's own pins, and with them
    # a shared bypass pin is 0 whenever the chains shift.
    channel_pins = [str(p) for p in compression.get("channel_pins", [])]
    names = (
        channel_pins[:width]
        if channel_pins
        else [f"{channel}[{k}]" for k in range(width)]
    )
    shift_low = dict.fromkeys(names, False) if channel_pins else {}
    if compression.get("shared_select"):
        shift_low[str(compression["bypass"]["select"])] = False
    generic = Path(str(manifest["generic_json"]))
    core_module = json.loads(generic.read_text(encoding="utf-8"))["modules"][
        str(manifest["top"])
    ]
    composed_module = json.loads(composed.read_text(encoding="utf-8"))["modules"][
        composed_top
    ]
    view = json.loads(
        (cfg.intermediate_dir / "scan_atpg_view.json").read_text(encoding="utf-8")
    )
    outputs = _output_bits(view["modules"][top])
    cell_map = str(resolve_scan_cell_map(cfg))
    unsupported = cfg.simulation.unsupported_cells
    blackboxes = [f"{CORE_INSTANCE}__{name}" for name in cfg.blackbox_instances]
    conn = sqlite3.connect(cfg.db_path)
    (campaign,) = conn.execute(
        "SELECT MAX(id) FROM campaigns WHERE campaign_type = ?", (campaign_type,)
    ).fetchone()
    credited = conn.execute(
        "SELECT fault_site_key, fault_type FROM faults "
        "WHERE campaign_id = ? AND status = 'detected'",
        (campaign,),
    ).fetchall()
    conn.close()
    assert credited, "the campaign credits nothing"
    nets = _core_to_composed_nets(core_module, composed_module)
    index = build_site_key_index(core, composed, cell_map, unsupported, blackboxes)
    specs = [
        (index[_composed_site_key(key, nets)], fault_type_to_sa_code(ft))
        for key, ft in credited
    ]
    clock_ports = manifest_clock_ports(manifest, generic)
    scan_enable = str(manifest["scan_enable"])
    scan_outputs = [str(port) for port in manifest["scan_outputs"]]
    max_chain_length = int(manifest["max_chain_length"])
    lengths = {int(c["index"]): int(c["length"]) for c in manifest["chains"]}
    input_order = _atpg_pi_names(composed, composed_top)
    inputs = set(input_order)

    detected: set[int] = set()
    golden_mismatches: list[Any] = []
    for number, raw in enumerate(json.loads(patterns_path.read_text(encoding="utf-8"))):
        pattern = scan_pattern_from_dict(raw)
        if words_of is not None:
            words = words_of(number, raw)
        else:
            assert pattern.channel_seqs is not None, f"pattern {number} has no words"
            words = pattern.channel_seqs
        base = {k: v for k, v in pattern.capture_pi_values.items() if k in inputs}
        cycles: list[list[bool]] = []
        active: list[bool] = []

        def pulse(
            values: dict[str, bool],
            fault_active: bool,
            clocks: Collection[str] | None = None,
        ) -> int:
            """One clock period of `clocks` (all of them by default), its low
            half (where outputs are sampled) first; returns that cycle's index."""
            for level in (False, True):
                cycle = {
                    **values,
                    **{
                        clock: level and (clocks is None or clock in clocks)
                        for clock in clock_ports
                    },
                }
                cycles.append([bool(cycle.get(name, False)) for name in input_order])
                active.append(fault_active)
            return len(cycles) - 2

        shift = {
            **base,
            **{k: v for k, v in pattern.shift_pi_values.items() if k in inputs},
            **shift_low,
        }
        # The test setup program first: each cycle's named inputs (any other at 0),
        # then the clocks it pulses alone.
        for step in pattern.setup:
            given = {name: bool(value) for name, value in step.inputs}
            for level in (False, True, False) if step.pulse else (False,):
                on = set(step.pulse) if level else set()
                row = {**given, **{clock: clock in on for clock in clock_ports}}
                cycles.append([bool(row.get(name, False)) for name in input_order])
                active.append(False)
        for _ in range(pattern.preamble_cycles):
            pulse({**shift, scan_enable: False}, False)
        for t in range(warmup + max_chain_length):
            word = {
                name: t < len(words[k]) and bool(words[k][t])
                for k, name in enumerate(names)
            }
            pulse({**shift, scan_enable: True, **word}, False)
        # The capture pulses its pattern's capture set alone (all clocks without one).
        capture = pulse({**base, scan_enable: False}, True, pattern.capture_clocks)
        unloads = [
            pulse({**shift, scan_enable: True}, True) for _ in range(max_chain_length)
        ]

        # One observation per set of compared samples: the functional outputs
        # at capture, then the scan outputs of the chains sharing an unload
        # mask at the unload cycles it compares.
        mask: dict[int, list[bool]] = pattern.unload_mask or {}
        by_mask: dict[tuple[bool, ...], list[int]] = {}
        for chain in range(len(scan_outputs)):
            bits = tuple(mask.get(chain, [True] * max_chain_length))
            by_mask.setdefault(bits, []).append(chain)
        observations: list[tuple[list[int], list[str], list[int]]] = [
            ([], compared_outputs(pattern, outputs), [capture])
        ]
        for bits, chain_ids in by_mask.items():
            compared = [unloads[t] for t in range(max_chain_length) if bits[t]]
            ports = [scan_outputs[chain] for chain in chain_ids]
            observations.append((chain_ids, ports, compared))
        for chain_ids, observe, sampled in observations:
            if not observe or not sampled:
                continue
            # Fault dropping: only what no earlier observation detected.
            remaining = [i for i in range(len(specs)) if i not in detected]
            result = core.simulate_sequence_faults(
                str(composed),
                cell_map,
                input_order,
                cycles,
                [i in sampled for i in range(len(cycles))],
                observe,
                [specs[i] for i in remaining],
                unsupported,
                blackboxes,
                0,
                fault_active=active,
            )
            detected.update(
                remaining[i]
                for i, first in enumerate(result["first_sample"])
                if first >= 0
            )
            if not chain_ids:
                for port, value in zip(observe, result["golden"][0]):
                    expected = pattern.capture_pi_values.get(port)
                    if expected is not None and bool(expected) != bool(value):
                        golden_mismatches.append((number, port))
                continue
            compared_cycles = [
                t for t in range(max_chain_length) if unloads[t] in sampled
            ]
            for t, row in zip(compared_cycles, result["golden"]):
                for chain, value in zip(chain_ids, row):
                    if t < lengths[chain] and bool(value) != bool(
                        pattern.expected_unload[chain][t]
                    ):
                        golden_mismatches.append((number, f"chain {chain} bit {t}"))
    return {
        "not_reproduced": [
            tuple(credited[i]) for i in range(len(credited)) if i not in detected
        ],
        "golden": golden_mismatches,
    }


def soc_credit_not_reproduced(
    block_cfg: Any,
    soc_cfg: Any,
    patterns_path: Path,
    soc_sites: Mapping[str, Collection[str]],
    environment: Collection[str],
) -> list[tuple[str, str]]:
    """For a block's INTEST patterns retargeted onto its SoC (`patterns_path`,
    faultflow.retarget): the (block site key, fault type) of each fault the
    block's INTEST campaign credits that they don't detect on the composed SoC,
    in the full protocol, with the SoC inputs they leave unset (`environment`) all
    at 0 and all at 1 -- at any of its SoC sites (`soc_sites`: block site key ->
    the SoC's site keys that stand for it). A credit with no SoC site is listed."""
    core = _load_core()
    assert core is not None
    manifest = json.loads(soc_cfg.scan_manifest_path.read_text(encoding="utf-8"))
    generic = Path(str(manifest["generic_json"]))
    cell_map = str(resolve_scan_cell_map(soc_cfg))
    unsupported = soc_cfg.simulation.unsupported_cells
    conn = sqlite3.connect(block_cfg.db_path)
    (campaign,) = conn.execute(
        "SELECT MAX(id) FROM campaigns WHERE campaign_type = 'scan'"
    ).fetchone()
    credited = [
        (str(key), str(fault_type))
        for key, fault_type in conn.execute(
            "SELECT fault_site_key, fault_type FROM faults "
            "WHERE campaign_id = ? AND status = 'detected'",
            (campaign,),
        ).fetchall()
    ]
    conn.close()
    assert credited, "the block's campaign credits nothing"
    index = build_site_key_index(core, generic, cell_map, unsupported, [])
    specs: list[tuple[Any, Any]] = []
    owners: list[int] = []
    for number, (key, fault_type) in enumerate(credited):
        for site in sorted(soc_sites.get(key, ())):
            specs.append((index[site], fault_type_to_sa_code(fault_type)))
            owners.append(number)
    clock_ports = manifest_clock_ports(manifest, generic)
    patterns = [
        scan_pattern_from_dict(raw)
        for raw in json.loads(patterns_path.read_text(encoding="utf-8"))
    ]
    reproduced: list[set[int]] = []
    for level in (False, True):
        given = dict.fromkeys(environment, level)
        found: set[int] = set()
        for pattern in patterns:
            assert not set(given) & set(pattern.capture_pi_values), "it's set"
            result = core.simulate_scan_protocol_faults(
                str(generic),
                cell_map,
                clock_ports,
                scan_enable_port=str(manifest["scan_enable"]),
                scan_input_ports=[str(p) for p in manifest["scan_inputs"]],
                scan_output_ports=[str(p) for p in manifest["scan_outputs"]],
                functional_output_ports=[],
                max_chain_length=int(manifest["max_chain_length"]),
                load_seqs=pattern.load_seqs,
                capture_pi_values={**pattern.capture_pi_values, **given},
                faults=specs,
                unsupported_policy=unsupported,
                loc_two_capture=pattern.launch == "loc",
                los_two_capture=pattern.launch == "los",
                los_launch_scan_in=pattern.launch_scan_in,
                unload_mask=pattern.unload_mask or {},
                preamble_cycles=pattern.preamble_cycles,
                shift_pi_values=pattern.shift_pi_values,
                setup_cycles=setup_request(pattern.setup),
                clock_off_states=[bool(v) for v in manifest_clock_off_states(manifest)],
                active_clock_ports=list(pattern.capture_clocks or []),
                functional_scan_inputs=shared_scan_inputs(manifest),
            )
            found |= {
                owners[int(dict(lane)["fault_index"])]
                for batch in result["batches"]
                for lane in batch["lanes"]
                if dict(lane)["outcome"] == "pass"
            }
        reproduced.append(found)
    both = reproduced[0] & reproduced[1]
    return [credited[i] for i in range(len(credited)) if i not in both]


def soc_compressed_credit_not_reproduced(
    block_cfg: Any,
    soc_cfg: Any,
    patterns_path: Path,
    soc_sites: Mapping[str, Collection[str]] | None,
    environment: Collection[str],
    campaign_type: str = "scan",
    observe: Collection[str] | None = None,
) -> list[tuple[str, str]]:
    """For a compressed block's INTEST patterns retargeted onto its SoC
    (`patterns_path`, access ``block:<instance>``): the (block site key, fault type)
    of each fault the block's INTEST campaign credits that the tester program they
    make doesn't detect on the SoC chip itself -- its decompressors, compactors and
    glue as built -- with the SoC inputs they leave unset (`environment`) all at 0
    and all at 1, at any of its SoC sites (`soc_sites`: block site key -> the SoC's
    site keys that stand for it). The fault is active from the launch on (the
    setup, preamble and load are fault-free, as the block's grade runs them), and
    each cycle compares what the pattern compares there. A credit with no SoC site is
    listed. `soc_sites` None: the block is the SoC, its own sites. `observe`: only
    those outputs compared (a broadcast group's copy's own pins), not every one."""
    from faultflow.scan.chip_replay import sim_rows
    from faultflow.scan.tester_program import chip_of, cycles
    from faultflow.wrap.serial import for_patterns

    core = _load_core()
    assert core is not None
    manifest = json.loads(soc_cfg.scan_manifest_path.read_text(encoding="utf-8"))
    cell_map = str(resolve_scan_cell_map(soc_cfg))
    raw = json.loads(patterns_path.read_text(encoding="utf-8"))
    chip = chip_of(
        for_patterns(
            manifest, raw, json.loads(Path(cell_map).read_text(encoding="utf-8"))
        )
    )
    assert chip.json_path is not None
    unsupported = soc_cfg.simulation.unsupported_cells
    conn = sqlite3.connect(block_cfg.db_path)
    (campaign,) = conn.execute(
        "SELECT MAX(id) FROM campaigns WHERE campaign_type = ?", (campaign_type,)
    ).fetchone()
    credited = [
        (str(key), str(fault_type))
        for key, fault_type in conn.execute(
            "SELECT fault_site_key, fault_type FROM faults "
            "WHERE campaign_id = ? AND status = 'detected'",
            (campaign,),
        ).fetchall()
    ]
    conn.close()
    assert credited, "the block's campaign credits nothing"
    index = build_site_key_index(core, chip.json_path, cell_map, unsupported, [])
    # A chip that wraps the SoC (its generated network): the SoC's sites there.
    renumber: dict[int, int] | None = None
    if chip.instance_prefix:
        soc_module = json.loads(Path(str(manifest["generic_json"])).read_text("utf-8"))[
            "modules"
        ][str(manifest["top"])]
        renumber = _core_to_composed_nets(
            soc_module, dict(chip.module), chip.instance_prefix
        )
    specs: list[tuple[Any, Any]] = []
    owners: list[int] = []
    for number, (key, fault_type) in enumerate(credited):
        for site in sorted((key,) if soc_sites is None else soc_sites.get(key, ())):
            chip_site = (
                _composed_site_key(site, renumber, chip.instance_prefix)
                if renumber
                else site
            )
            specs.append((index[chip_site], fault_type_to_sa_code(fault_type)))
            owners.append(number)
    program = cycles(chip, raw)
    rows, _, _, _ = sim_rows(chip, program)
    order = chip.inputs
    active: list[bool] = []
    compared: list[frozenset[str]] = []
    for cycle in program:
        live = cycle.phase in ("launch", "capture", "unload")
        seen = frozenset(
            p
            for p, v in cycle.expect.items()
            if v is not None and (observe is None or p in observe)
        )
        active += [live] * (2 if cycle.pulse else 1)
        compared += [seen] + ([frozenset()] if cycle.pulse else [])
    groups: dict[frozenset[str], list[int]] = {}
    for row, ports in enumerate(compared):
        if ports:
            groups.setdefault(ports, []).append(row)
    reproduced: list[set[int]] = []
    for level in (False, True):
        env = {order.index(name) for name in environment if name in order}
        leveled = [[level if k in env else v for k, v in enumerate(r)] for r in rows]
        found: set[int] = set()
        for ports, sampled in groups.items():
            remaining = [i for i in range(len(specs)) if owners[i] not in found]
            if not remaining:
                break
            result = core.simulate_sequence_faults(
                str(chip.json_path),
                cell_map,
                list(order),
                leveled,
                [r in sampled for r in range(len(leveled))],
                sorted(ports),
                [specs[i] for i in remaining],
                unsupported,
                [],
                1,
                False,
                False,
                fault_active=active,
            )
            found |= {
                owners[remaining[i]]
                for i, first in enumerate(result["first_sample"])
                if first >= 0
            }
        reproduced.append(found)
    both = reproduced[0] & reproduced[1]
    return [credited[i] for i in range(len(credited)) if i not in both]


def chip_credit_not_reproduced(
    cfg: Any,
    patterns_path: Path,
    campaign_type: str = "scan",
    environment: Collection[str] = (),
) -> list[tuple[str, str]]:
    """The (site key, fault type) of each stuck-at fault the latest `campaign_type`
    campaign credits that the tester program its patterns make doesn't detect on the
    composed chip itself, decompressor and compactor as built, with `environment` at
    0 and at 1 (soc_compressed_credit_not_reproduced, the chip its own SoC)."""
    return soc_compressed_credit_not_reproduced(
        cfg, cfg, patterns_path, None, environment, campaign_type
    )
