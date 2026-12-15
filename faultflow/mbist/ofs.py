"""The .ofs mbist-insert writes for the chip it synthesized: the user's .ofs, with the
inserted design's netlist, an output root of its own, its blackboxes, clocks and
scan settings, and the manifest.

Scan has to hold the chip reset inactive: each shell's reset synchronizer settles
with it inactive (faultflow.scan.nonscan), and the collar resets from it. So the
.ofs holds it, the synchronizers run non-scan, and a user .ofs that contradicts
that -- holds the reset active, or names it a scan port or a clock -- is refused
before anything is inserted. The TAP and the IJTAG network, test instruments,
run non-scan too, trst_n and tck held at 0, for ff.py jtag to test -- unless
--scan-tap makes them scan flops.
"""

from __future__ import annotations

import configparser
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from faultflow.config import CompressionConfig
from faultflow.integrations.autombist import literal_glob
from faultflow.mbist.netlist import InsertError
from faultflow.mbist.spec import ResetSpec

# The reset synchronizer's instance in every shell (faultflow/mbist/shell.py).
RESET_SYNC = "u_rst_sync"
TAP_HOLDS = (("trst_n", 0), ("tck", 0))
# With controls the TAP is programmed (a test setup program loads the TDRs), so TRST
# is held inactive in the test: the TDRs keep what the program wrote.
TAP_PROGRAMMED_HOLDS = (("trst_n", 1), ("tck", 0))
# The scan compression / compaction channels of a chip with a TAP: the defaults,
# tdi and tdo, are TAP pins.
CHANNEL_PORTS = (("compression", "comp_si"), ("compaction", "comp_so"))
_PATH_KEYS = (
    ("design", "cell_lib"),
    ("design", "liberty"),
    ("design", "verilog_models"),
)


def read_base(ofs: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    if not parser.read(ofs, encoding="utf-8"):
        raise InsertError(f"cannot read {ofs}")
    return parser


def _holds(parser: configparser.ConfigParser) -> dict[str, int]:
    holds: dict[str, int] = {}
    for item in parser.get("scan", "hold", fallback="").split(","):
        port, sep, value = item.strip().rpartition(":")
        if sep and value.strip() in ("0", "1"):
            holds[port.strip()] = int(value)
    return holds


def _names(text: str) -> list[str]:
    return [name.strip() for name in text.split(",") if name.strip()]


def scan_holds(
    reset: ResetSpec, *, tap_nonscan: bool, programmed: bool = False
) -> tuple[tuple[str, int], ...]:
    """The inputs the inserted chip's scan test holds: the chip reset inactive, and
    with the TAP non-scan, trst_n and tck at 0 -- or, with `programmed` (a setup
    program loads the control TDRs), trst_n at 1 and tck at 0."""
    holds = ((reset.port, int(reset.active_low)),)
    if not tap_nonscan:
        return holds
    return holds + (TAP_PROGRAMMED_HOLDS if programmed else TAP_HOLDS)


def check_base(
    parser: configparser.ConfigParser,
    reset: ResetSpec,
    *,
    tap_nonscan: bool,
    tap_ports: Sequence[str] = (),
    programmed: bool = False,
) -> None:
    """Refuse a user .ofs that contradicts the scan holds the inserted chip needs,
    or that names scan compression or compaction channels like a TAP port."""
    for section, _ in CHANNEL_PORTS:
        name = parser.get(section, "channel_port", fallback="").strip()
        if name and name in tap_ports:
            raise InsertError(
                f"the .ofs names the [{section}] channels {name}, a pin of the TAP "
                "mbist-insert adds"
            )
    base = _holds(parser)
    for port, value in scan_holds(
        reset, tap_nonscan=tap_nonscan, programmed=programmed
    ):
        if base.get(port, value) != value:
            why = (
                "the shells' reset synchronizers settle, and the collars leave "
                "reset, with the chip reset inactive"
                if port == reset.port
                else (
                    "the control TDRs keep what the setup program wrote only with "
                    "TRST inactive and TCK at 0"
                    if programmed
                    else "the TAP and the IJTAG network run non-scan held in reset"
                )
            )
            raise InsertError(
                f"the .ofs holds {port} at {base[port]} in scan; it must be {value}: "
                + why
            )
    scan_ports = {
        parser.get("scan", "scan_enable", fallback="scan_en").strip(),
        parser.get("scan", "scan_in", fallback="scan_in").strip(),
        parser.get("scan", "scan_out", fallback="scan_out").strip(),
    }
    if reset.port in scan_ports:
        raise InsertError(
            f"the .ofs names the chip reset {reset.port} as a scan port; scan holds "
            "it inactive"
        )
    if reset.port in _names(parser.get("clocks", "ports", fallback="")):
        raise InsertError(
            f"the .ofs names the chip reset {reset.port} as a clock; scan holds it "
            "inactive"
        )


def nonscan_globs(
    shells: Iterable[str], jtag_globs: Sequence[str] = ()
) -> tuple[str, ...]:
    """Each shell's reset synchronizer (settled in scan), and the network's
    instances when the TAP runs non-scan."""
    own = [f"{literal_glob(path)}__{RESET_SYNC}__*" for path in shells]
    return tuple(sorted(own)) + tuple(jtag_globs)


def compression_bypass_port(base: configparser.ConfigParser) -> str:
    """The name [compression] bypass_port gives the bypass, or its default."""
    given = base.get("compression", "bypass_port", fallback="").strip()
    return given or CompressionConfig.bypass_port


def write_inserted_ofs(
    path: Path,
    base: configparser.ConfigParser,
    *,
    netlist: Path,
    output_root: Path,
    blackboxes: Sequence[str],
    renamed: Sequence[str],
    clock_ports: Sequence[str],
    chains: int,
    nonscan_cells: Sequence[str],
    holds: Sequence[tuple[str, int]],
    manifest: Path,
    tap: bool = False,
    scan_test_access: bool = False,
    test_setup: Path | None = None,
    mode_setups: Mapping[str, Path] | None = None,
) -> Path:
    """The user's .ofs (`base`) for the synthesized, inserted chip. Paths are
    absolute (an .ofs's resolve against the current directory). Its blackboxes are
    the chip's -- the user's own that `renamed` doesn't name (memories now inside
    a shell) and the composed netlist's memories; [clocks] are the scan clocks,
    each with the user's off state; [scan] keeps the user's settings, with at least
    one chain per clock domain and the non-scan cells and holds added; with
    `scan_test_access` it records that the TAP's flops are scan flops on purpose.
    With a `tap`, the scan compression and compaction channels get names of their
    own unless the user's .ofs names them. An exported control with the name of the
    compression bypass ([compression] bypass_port) is that bypass: `mode_setups` has
    the program that opens it."""
    out = configparser.ConfigParser(interpolation=None)
    out.read_dict({name: dict(base[name]) for name in base.sections()})

    def put(section: str, key: str, value: str) -> None:
        if not out.has_section(section):
            out.add_section(section)
        out.set(section, key, value)

    for section, key in _PATH_KEYS:
        value = base.get(section, key, fallback="").strip()
        if value:
            put(section, key, str(Path(value).resolve()))
    put("design", "netlist", str(netlist.resolve()))
    put("design", "output_root", str(output_root.resolve()))

    gone = set(renamed)
    kept = [
        i
        for i in _names(base.get("blackbox", "instances", fallback=""))
        if i not in gone
    ]
    instances = list(dict.fromkeys([*kept, *blackboxes]))
    put("blackbox", "instances", ", ".join(instances))
    if base.has_option("blackbox", "output_value"):
        values = [
            item
            for item in _names(base.get("blackbox", "output_value"))
            if ":" not in item or item.rpartition(":")[0].strip() in instances
        ]
        if values:
            put("blackbox", "output_value", ", ".join(values))
        else:
            out.remove_option("blackbox", "output_value")

    off = {
        port.strip(): value.strip()
        for port, _, value in (
            item.rpartition(":")
            for item in _names(base.get("clocks", "off", fallback=""))
        )
    }
    if clock_ports:
        put("clocks", "ports", ", ".join(clock_ports))
        offs = [f"{p}:{off[p]}" for p in clock_ports if p in off]
        if offs:
            put("clocks", "off", ", ".join(offs))
        elif out.has_option("clocks", "off"):
            out.remove_option("clocks", "off")

    chains = max(chains, base.getint("scan", "chains", fallback=0))
    put("scan", "chains", str(chains))
    cells = _names(base.get("scan", "nonscan_cells", fallback="")) + list(nonscan_cells)
    put("scan", "nonscan_cells", ", ".join(dict.fromkeys(cells)))
    merged = {**_holds(base), **dict(holds)}
    put("scan", "hold", ", ".join(f"{port}:{value}" for port, value in merged.items()))
    if scan_test_access:
        put("scan", "scan_test_access", "true")
    if test_setup is not None:
        if base.get("scan", "test_setup", fallback="").strip():
            raise InsertError(
                "the .ofs sets [scan] test_setup, and the controls' program is "
                "the chip's test setup"
            )
        put("scan", "test_setup", str(test_setup.resolve()))
    put("autombist", "manifest", str(manifest.resolve()))
    bypass_port = compression_bypass_port(base)
    opens = (mode_setups or {}).get(bypass_port)
    if opens is not None:
        put("compression", "bypass", "true")
        put("compression", "bypass_port", bypass_port)
        put("compression", "bypass_setup", str(opens.resolve()))
    if tap:
        for section, name in CHANNEL_PORTS:
            if not base.has_option(section, "channel_port"):
                put(section, "channel_port", name)

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        out.write(handle)
    return path
