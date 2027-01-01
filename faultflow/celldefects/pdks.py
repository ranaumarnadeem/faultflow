"""Where each PDK keeps its transistor netlists and models: one row per PDK family.

A library no row describes is built from ``--netlist``, ``--models`` and
``--model-corner``; a new PDK is a new row, never new code in the builder."""

from __future__ import annotations

import hashlib
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

from faultflow.celldefects.errors import CellDefectError
from faultflow.external_tools import need_tool, run_tool
from faultflow.pdk.resolve import cache_dir, ciel_family

NGSPICE, XYCE = "ngspice", "xyce"
SIMULATORS = (NGSPICE, XYCE)
# Two cells at once may both find a model file not made yet.
_making = threading.Lock()
_HSPICE = ("set ngbehavior=hsa", "set ng_nomodcheck")


@dataclass(frozen=True)
class Models:
    """What a deck needs before the first cell, for one simulator."""

    lines: tuple[str, ...]
    files: tuple[Path, ...]  # what the models are read from, for the table's key
    init: tuple[str, ...] = ()  # ngspice's .spiceinit
    rename: Callable[[str], str] = field(default=lambda model: model)


# (PDK variant's folder, corner, simulator, the cells' models, reduced) -> Models
MakeModels = Callable[[Path, str, str, Sequence[str], bool], Models]


@dataclass(frozen=True)
class Family:
    corner: str
    models: MakeModels
    # Set where the two simulators' own models differ, so that only a common reduced
    # model can be compared; the table itself is always built on the full one.
    reduced_check: bool = False


def _sky130(
    pdk: Path, corner: str, simulator: str, models: Sequence[str], reduced: bool
) -> Models:
    base = pdk / "libs.ref/sky130_fd_pr/spice"
    files = [
        base / f"{model}__{part}.spice"
        for model in models
        for part in (f"{corner}.pm3", "mismatch.corner")
    ]
    # Stress parameters some devices (pfet_01v8, the 5 V ones) read from here.
    files.insert(0, pdk / "libs.tech/ngspice/parameters/lod.spice")
    lines = [".param mc_mm_switch=0", ".param mc_pr_switch=0", ".option scale=1.0u"]
    lines += [f'.include "{path}"' for path in files]
    return Models(tuple(lines), tuple(files), _HSPICE)


def _gf180(
    pdk: Path, corner: str, simulator: str, models: Sequence[str], reduced: bool
) -> Models:
    base = pdk / "libs.tech" / simulator
    design, library = base / f"design.{simulator}", base / f"sm141064.{simulator}"
    lines = (f'.include "{design}"', f'.lib "{library}" {corner}')

    def rename(model: str) -> str:
        # The Xyce files have the 5 V devices under their 6 V name only.
        return re.sub("_05v0$", "_06v0", model) if simulator == XYCE else model

    return Models(lines, (design, library), _HSPICE, rename)


# Xyce's built-in PSP103 is older than IHP's and has none of these.
_NOT_IN_XYCE = "st2vfbo ctgo ctbo stcto thecso stthecso nsubedgelexp".split()


def _ihp(
    pdk: Path, corner: str, simulator: str, models: Sequence[str], reduced: bool
) -> Models:
    if simulator == XYCE and not reduced:
        raise CellDefectError(
            "IHP tables must be built with ngspice: Xyce's own PSP103 model leaves out "
            f"{len(_NOT_IN_XYCE)} of the PDK's parameters, which changes the tables"
        )
    source = pdk / "libs.tech" / simulator / "models"
    folder = _reduced_ihp(source, simulator) if reduced else source
    files = tuple(
        folder / name
        for name in (
            "cornerMOSlv.lib",
            "sg13g2_moslv_mod.lib",
            "sg13g2_moslv_parm.lib",
        )
    )
    init: tuple[str, ...] = _HSPICE
    if simulator == NGSPICE:
        init = (*_HSPICE, f"osdi {_psp103(pdk)}")
    return Models((f'.lib "{files[0]}" mos_{corner}',), files, init)


def _reduced_ihp(source: Path, simulator: str) -> Path:
    """IHP's models without what Xyce's PSP103 lacks, on Xyce's built-in device."""
    texts = {
        path.name: path.read_text(encoding="utf-8", errors="replace")
        for path in sorted(source.glob("*.lib"))
    }
    parm, mod = "sg13g2_moslv_parm.lib", "sg13g2_moslv_mod.lib"
    if parm not in texts or mod not in texts:
        raise CellDefectError(f"no IHP transistor models in {source}")
    names = "|".join(_NOT_IN_XYCE)
    texts[parm] = re.sub(rf"(?i)\b(?:{names})\s*=\s*\S+", "", texts[parm])
    if simulator == XYCE:
        texts[mod] = texts[mod].replace("YPSP103_VA M1", "M1")
        for sign, kind in (("+", "nmos"), ("-", "pmos")):
            texts[parm] = re.sub(
                rf"psp103_va\s+type\s*=\s*\{sign}1", f"{kind} level=103", texts[parm]
            )
    digest = hashlib.sha256("".join(texts.values()).encode()).hexdigest()[:16]
    folder = cache_dir() / f"ihp-reduced-{simulator}-{digest}"
    with _making:
        if not folder.is_dir():
            making = folder.with_name(f"{folder.name}.{os.getpid()}.making")
            making.mkdir(parents=True, exist_ok=True)
            for name, text in texts.items():
                (making / name).write_text(text, encoding="utf-8")
            making.rename(folder)
    return folder


def _psp103(pdk: Path) -> Path:
    """IHP's PSP103 compiled for ngspice, once per version of its source."""
    source = pdk / "libs.tech/verilog-a/psp103/psp103.va"
    parts = sorted(source.parent.glob("*.include")) + [source]
    if not source.exists():
        raise CellDefectError(f"the PDK has no {source}")
    digest = hashlib.sha256(b"".join(p.read_bytes() for p in parts)).hexdigest()[:16]
    compiled = cache_dir() / f"psp103-{digest}.osdi"
    with _making:
        if compiled.exists():
            return compiled
        tool = need_tool("openvaf", "building IHP's tables")
        compiled.parent.mkdir(parents=True, exist_ok=True)
        making = compiled.with_suffix(f".{os.getpid()}.making")
        done = run_tool([tool, str(source), "-o", str(making)], merge_stderr=True)
        if done.returncode != 0 or not making.exists():
            raise CellDefectError(f"OpenVAF failed on {source}: {done.stdout[-500:]}")
        making.rename(compiled)
    return compiled


FAMILIES = {
    "sky130": Family("tt", _sky130),
    "gf180mcu": Family("typical", _gf180),
    "ihp-sg13": Family("tt", _ihp, reduced_check=True),
}


def family(pdk: str) -> Family:
    name = ciel_family(pdk)
    if name not in FAMILIES:
        raise CellDefectError(
            f"FaultFlow doesn't know where {pdk} keeps its transistor models: give "
            "--netlist, --models and --model-corner"
        )
    return FAMILIES[name]


def models_by_hand(files: Sequence[Path], corner: str | None) -> MakeModels:
    """``--models`` and ``--model-corner``: each file included, or read at the corner's
    ``.lib`` section when one is named."""

    def make(
        pdk: Path, _corner: str, simulator: str, models: Sequence[str], reduced: bool
    ) -> Models:
        lines = [
            (
                f'.lib "{path.resolve()}" {corner}'
                if corner
                else f'.include "{path.resolve()}"'
            )
            for path in files
        ]
        return Models(tuple(lines), tuple(files), _HSPICE)

    return make


def conditions(liberty: Path) -> tuple[float, float]:
    """The volts and temperature a Liberty's corner is named for: ``tt_025C_1v80``,
    ``typ_1p20V_25C``, ``ff_n40C_5v50``."""
    volts = re.search(r"(?<!\d)(\d+)[vp](\d+)", liberty.stem.rsplit("__", 1)[-1])
    celsius = re.search(r"(n|m)?(\d+)C(?![a-z])", liberty.stem)
    if volts is None or celsius is None:
        raise CellDefectError(
            f"{liberty.name} doesn't name its voltage and temperature: give --volts "
            "and --temp"
        )
    sign = -1 if celsius[1] else 1
    return float(f"{volts[1]}.{volts[2]}"), float(sign * int(celsius[2]))
