"""A stuck-at put into the scanned netlist on the library's cells, for a simulator that
isn't ours."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from faultflow.yosys import run_yosys

# The generic scan flop's pins, as sky130's have them.
_PINS = {"SDI": "SCD", "SE": "SCE"}
_OUTPUTS = ("Q", "X", "Y", "HI", "LO", "COUT", "SUM")
Module = dict[str, Any]


def _same_net(net: int, scanned: Module, module: Module) -> int:
    """The scanned netlist's net in the other, whose nets have other numbers: by the
    pin or port that drives it."""
    for name, port in scanned["ports"].items():
        if port["direction"] == "input" and net in port["bits"]:
            return int(module["ports"][name]["bits"][port["bits"].index(net)])
    for name, cell in scanned["cells"].items():
        for pin, bits in cell["connections"].items():
            if pin in _OUTPUTS and net in bits:
                found = module["cells"][name]["connections"][pin]
                return int(found[bits.index(net)])
    raise AssertionError(f"nothing drives {net}")


def stuck_netlist(
    techmapped: Path, scanned: Path, top: str, key: str, value: int, output: Path
) -> None:
    """Write the netlist as Verilog with the fault site ``key`` (of ``scanned``, the
    netlist FaultFlow simulates) at ``value``: a branch's pin tied to it, or everything
    a stem drives."""
    design = json.loads(techmapped.read_text(encoding="utf-8"))
    module = design["modules"][top]
    _, number, site = key.split(":", 2)
    tied = str(value)
    if site.startswith("branch:"):
        instance, _, pin = site.removeprefix("branch:").rpartition(":")
        pins = module["cells"][instance]["connections"]
        name = pin if pin in pins else _PINS[pin]
        assert len(pins[name]) == 1
        pins[name] = [tied]
    else:
        # The core's ids for a constant 0 and 1.
        net: int | str = {"-1": "0", "-2": "1"}.get(number, "")
        if not net:
            generic = json.loads(scanned.read_text(encoding="utf-8"))["modules"][top]
            net = _same_net(int(number), generic, module)
        places = [
            (cell["connections"], pin)
            for cell in module["cells"].values()
            for pin in cell["connections"]
            if pin not in _OUTPUTS
        ]
        ports = module["ports"].values()
        places += [(p, "bits") for p in ports if p["direction"] == "output"]
        driven = [(held, name) for held, name in places if net in held[name]]
        assert driven, key
        for held, name in driven:
            held[name] = [tied if bit == net else bit for bit in held[name]]
    bad = output.with_suffix(".json")
    bad.write_text(json.dumps(design), encoding="utf-8")
    run_yosys(
        ["yosys", "-q", "-p", f"read_json {bad}; write_verilog -noattr {output}"]
    ).check_returncode()
