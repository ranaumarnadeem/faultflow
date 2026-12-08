"""The coverage of a composed chip's shell: the decompressor's and the compactor's own
faults, which no campaign grades.

A scan campaign grades the core: its faults, in the scanned netlist, with the chains
loaded and unloaded as if the decompressor and compactor were not there (a fault of a
chain's scan input or of the scan path is excluded by design). The cells scan-compress
and scan-compact add -- the *shell* -- have faults of their own that nothing counted
until now, though a broken decompressor loads wrong values and a broken compactor reads
wrong ones. This grades them on the chip itself, by the tester program the exported
patterns make (:mod:`faultflow.scan.tester_program`) driven through FaultFlow's own
simulator (:mod:`faultflow.scan.chip_replay`): a shell fault is *active the whole
program* -- the load is what a decompressor fault corrupts -- and detected when a
compared output differs from the fault-free chip's, with every flop starting at 0 and
at 1: both.

A shell site is a fault site on a net a shell cell drives (or an input pin only shell
cells read, the channels'), or a branch into a shell cell -- never a site of the core.
The count is its own: it adds nothing to a campaign's denominator (Policy 3)."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from faultflow.control_trace import Netlist
from faultflow.scan.chip_replay import sim_rows
from faultflow.scan.errors import ScanError
from faultflow.scan.site_resolution import build_site_key_index, fault_type_to_sa_code
from faultflow.scan.tester_program import Chip, cycles

FAULT_TYPES = ("sa0", "sa1")


@dataclass(frozen=True)
class ShellCoverage:
    """The shell's stuck-at faults and the ones the patterns detect."""

    sites: int
    faults: int
    detected: int
    undetected: list[str] = field(default_factory=list)

    @property
    def percent(self) -> float | None:
        return 100.0 * self.detected / self.faults if self.faults else None

    def to_json(self) -> dict[str, Any]:
        return {
            "sites": self.sites,
            "faults": self.faults,
            "detected": self.detected,
            "coverage_percent": self.percent,
            "undetected": list(self.undetected),
        }


def shell_sites(
    core: Any, chip: Chip, cell_map: Path, unsupported: str = "fail"
) -> list[str]:
    """The fault site keys of the shell of the composed `chip`: those a core cell
    (named under the chip's ``instance_prefix``) is no part of."""
    if not chip.instance_prefix or chip.json_path is None:
        raise ScanError(
            "the chip has no shell: scan compression or compaction composed"
        )
    prefix = chip.instance_prefix
    netlist = Netlist(
        chip.module, json.loads(Path(cell_map).read_text(encoding="utf-8"))
    )
    readers: dict[int, list[str]] = {}
    for name, cell in netlist.cells.items():
        entry = netlist.entry(name)
        for pin, bits in cell.get("connections", {}).items():
            if netlist.direction(name, pin, entry) == "output":
                continue
            for bit in bits:
                if isinstance(bit, int):
                    readers.setdefault(bit, []).append(name)
    rows = core.list_site_keys(str(chip.json_path), str(cell_map), unsupported, [])
    found: list[str] = []
    for row in rows:
        key, net = str(row["site_key"]), int(row["yosys_net_id"])
        if str(row["kind"]) == "branch":
            if not str(row["consumer_instance"]).startswith(prefix):
                found.append(key)
            continue
        driver = netlist.drivers.get(net)
        if driver is not None:
            if not driver[0].startswith(prefix):
                found.append(key)
        elif readers.get(net) and not any(r.startswith(prefix) for r in readers[net]):
            found.append(key)  # a pin only shell cells read: the channels'
    return found


def grade_shell(
    core: Any,
    chip: Chip,
    patterns: Sequence[Mapping[str, Any]],
    cell_map: Path,
    *,
    unsupported: str = "fail",
) -> ShellCoverage:
    """The shell's stuck-at coverage by `patterns` on `chip` -- see the module
    docstring. Every fault is active from the first cycle; one detected under both
    power-up values of the flops counts."""
    assert chip.json_path is not None
    sites = shell_sites(core, chip, cell_map, unsupported)
    index = build_site_key_index(core, chip.json_path, str(cell_map), unsupported, [])
    faults = [(site, kind) for site in sites for kind in FAULT_TYPES]
    specs = [(index[site], fault_type_to_sa_code(kind)) for site, kind in faults]
    program = cycles(chip, list(patterns))
    rows, _, _, _ = sim_rows(chip, program)
    compared: list[frozenset[str]] = []
    for cycle in program:
        seen = frozenset(p for p, v in cycle.expect.items() if v is not None)
        compared += [seen] + ([frozenset()] if cycle.pulse else [])
    groups: dict[frozenset[str], list[int]] = {}
    for row, ports in enumerate(compared):
        if ports:
            groups.setdefault(ports, []).append(row)
    detected_in: list[set[int]] = []
    for initial in (False, True):
        found: set[int] = set()
        for ports, sampled in groups.items():
            remaining = [i for i in range(len(specs)) if i not in found]
            if not remaining:
                break
            result = core.simulate_sequence_faults(
                str(chip.json_path),
                str(cell_map),
                list(chip.inputs),
                rows,
                [r in sampled for r in range(len(rows))],
                sorted(ports),
                [specs[i] for i in remaining],
                unsupported,
                [],
                1,
                False,
                initial,
                fault_active=[True] * len(rows),
            )
            found |= {
                remaining[i]
                for i, first in enumerate(result["first_sample"])
                if first >= 0
            }
        detected_in.append(found)
    both = detected_in[0] & detected_in[1]
    return ShellCoverage(
        sites=len(sites),
        faults=len(faults),
        detected=len(both),
        undetected=[
            f"{faults[i][0]} {faults[i][1]}"
            for i in range(len(faults))
            if i not in both
        ],
    )
