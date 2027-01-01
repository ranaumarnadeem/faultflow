"""The flags of the commands ff.py and the Tcl shell share, each defined once:
``--ring-width`` on the command line is ``-ring_width`` in the shell."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn


@dataclass(frozen=True)
class Flag:
    name: str
    help: str
    type: Callable[[str], Any] = str
    choices: tuple[str, ...] | None = None
    switch: bool = False
    many: bool = False
    required: bool = False
    # The config.ofs option (section.key) the flag sets.
    option: str = ""
    # The command line's short form.
    short: str = ""
    # An argument without a flag, which may be left out when `optional`.
    positional: bool = False
    optional: bool = False
    default: Any = None

    @property
    def dest(self) -> str:
        return self.name.replace("-", "_")


_ON_OFF = ("on", "off")


def true_or_false(text: str) -> bool:
    """``TRUE`` or ``FALSE``, in any case."""
    word = text.strip().lower()
    if word not in ("true", "false"):
        raise ValueError(f"TRUE or FALSE, not {text}")
    return word == "true"


_OVERWRITE = Flag(
    "overwrite",
    "TRUE: write over a file that is there (default: FALSE, an error)",
    true_or_false,
    default=False,
)
_APPEND = Flag(
    "append",
    "Add the patterns the file doesn't have, and leave the others as they are",
    switch=True,
)

# The flags that set a feature's options: scan-compress, scan-compact and wrap keep
# what they are given in the config.
OPTION_FLAGS: dict[str, tuple[Flag, ...]] = {
    "scan-compress": (
        Flag(
            "channels",
            "Channel input pins, 1 to 64",
            int,
            option="compression.channels",
        ),
        Flag(
            "ring-width",
            "The ring generator's stages: 8, 16, 32 or 64, at least the channels",
            int,
            option="compression.ring_width",
        ),
        Flag(
            "warmup",
            "Shifts a load takes beyond the longest chain's",
            int,
            option="compression.warmup",
        ),
        Flag(
            "channel-port", "The channel input bus", option="compression.channel_port"
        ),
        Flag(
            "bypass",
            "A pin that loads the chains from plain ports instead",
            choices=_ON_OFF,
            option="compression.bypass",
        ),
        Flag("bypass-port", "That pin's name", option="compression.bypass_port"),
    ),
    "scan-compact": (
        Flag("channels", "Compacted output pins", int, option="compaction.channels"),
        Flag(
            "channel-port", "The channel output bus", option="compaction.channel_port"
        ),
        Flag(
            "bypass",
            "Every chain's end on a plain output too",
            choices=_ON_OFF,
            option="compaction.bypass",
        ),
    ),
    "wrap": (
        Flag("clock", "The port the wrapper's flops run on", option="wrap.clock"),
        Flag(
            "exclude",
            "Ports or port[bit] globs to leave unwrapped, comma-separated",
            option="wrap.exclude",
        ),
        Flag("intest", "The INTEST mode pin", option="wrap.intest_pin"),
        Flag("extest", "The EXTEST mode pin", option="wrap.extest_pin"),
        Flag(
            "control",
            "What sets the mode: two pins, or an IEEE 1500 WSP",
            choices=("pins", "wsp"),
            option="wrap.control",
        ),
        Flag(
            "extest-instruction",
            "With a WSP: the instruction EXTEST runs in",
            choices=("WP_EXTEST", "WS_EXTEST"),
            option="wrap.extest_instruction",
        ),
    ),
}

_PROJECT = Flag(
    "project", "The project manifest (JSON)", Path, required=True, short="-p"
)
_TAP_FLAGS = (
    Flag("reset", "The chip reset input"),
    Flag(
        "reset-active", "The level it resets at (default: low)", choices=("low", "high")
    ),
    Flag("tck-max-mhz", "The fastest TCK the chip takes, for the BSDL", float),
    Flag("idcode", "The TAP's 32-bit IDCODE, bit 0 set, e.g. 0x1A5A5003"),
    Flag("bsdl-entity", "The BSDL's entity name"),
)

_PLACE_HELP = (
    "A cell (C12, or its netlist name), a pin (C12/Y), a net, a port bit, a fault site "
    "key, or a fault's number"
)
_CHIP = Flag(
    "chip", "On the composed chip, the decompressor and compactor included", switch=True
)
_JSON = Flag("json", "Print JSON", switch=True)
_LIMIT = Flag("limit", "Rows shown at most (default: 50)", int, default=50)
_THROUGH = Flag(
    "through-ffs",
    "Go on past flops and latches, by their data, enable, clear and preset",
    switch=True,
)
_EXPAND = Flag(
    "expand",
    "Look inside a test block, such as TAP or DEC, instead of stopping at it "
    "(repeatable)",
    many=True,
)
_FAN = (
    Flag("place", _PLACE_HELP, positional=True),
    Flag("depth", "How many cells away to go (default: 1)", int),
    Flag("all", "To the ends: ports, flops, constants, blackboxes", switch=True),
    _THROUGH,
    _EXPAND,
    _LIMIT,
    _CHIP,
    _JSON,
)
# The commands that look around a design (faultflow.netlist.show).
LOOK: dict[str, tuple[Flag, ...]] = {
    "show-cell": (
        Flag("cell", _PLACE_HELP + "; or TAP, DEC, ...", positional=True),
        _CHIP,
        _JSON,
    ),
    "show-chain": (
        Flag(
            "chain",
            "chain0, wchain0; none: every chain",
            positional=True,
            optional=True,
        ),
        _CHIP,
        _JSON,
    ),
    "get-fan-in": _FAN,
    "get-fan-out": _FAN,
    "trace-root": (_FAN[0], _THROUGH, _EXPAND, _LIMIT, _CHIP, _JSON),
    "trace-path": (
        Flag("start", _PLACE_HELP, positional=True),
        Flag("to", "Where to, named the same way", positional=True),
        Flag("max", "Paths shown at most, shortest first (default: 1)", int, default=1),
        _THROUGH,
        _CHIP,
        _JSON,
    ),
    "list-faults": (
        Flag(
            "status",
            "Only these",
            choices=("detected", "undetected", "redundant", "possible", "excluded"),
        ),
        Flag("type", "Only these", choices=("sa0", "sa1", "str", "stf")),
        Flag("at", "Only at cells, pins or nets that match (* and ? are wildcards)"),
        Flag(
            "campaign",
            "Which campaign's (default: the latest)",
            choices=("comb", "scan", "scan_transition", "scan_extest", "scan_bypass"),
        ),
        _LIMIT,
        _JSON,
    ),
    "show-fault": (Flag("fault", "The fault's number", int, positional=True), _JSON),
}

FLAGS: dict[str, tuple[Flag, ...]] = {
    **LOOK,
    "write-testbench": (
        Flag("patterns", "Patterns an exported run wrote", Path, required=True),
        Flag(
            "output",
            "The Verilog to write; its cycles and a script to run it go beside it",
            Path,
            required=True,
            short="-o",
        ),
        Flag("pattern", "Only this pattern, or these: 17 or 17,18"),
        Flag("no-overlap", "Each pattern alone", switch=True),
        Flag("no-chain-test", "Leave out the chain test", switch=True),
        _OVERWRITE,
        _APPEND,
    ),
    "shell-coverage": (
        Flag("patterns", "Patterns an exported run wrote", Path, required=True),
        Flag("output", "The JSON report to write", Path, short="-o"),
    ),
    "rule-check": (
        Flag("strict", "Treat warnings as blocking", switch=True),
        Flag("advisory", "Report, but never fail", switch=True),
    ),
    "cell-map": (
        Flag("liberty", "The Liberty file", Path, required=True),
        Flag("out", "The cell map JSON to write", Path, required=True, short="-o"),
        Flag("report", "Also write the cells it doesn't model, and why, as JSON", Path),
    ),
    "insert-tap": (
        Flag("top", "The chip's top module", required=True),
        Flag("source", "A Verilog file of the chip (repeatable)", Path, many=True),
        Flag("lib", "A file of macro models or stubs (repeatable)", Path, many=True),
        Flag("include-dir", "An include directory (repeatable)", Path, many=True),
        Flag("define", "A Verilog define (repeatable)", many=True),
        *_TAP_FLAGS,
        Flag(
            "control",
            "PORT=VALUE: an input that becomes an IJTAG register, and what the test "
            "setup writes to it (repeatable)",
            many=True,
        ),
        Flag(
            "export-control",
            "NAME=VALUE: a new one-bit IJTAG register for a wrapper FaultFlow "
            "generates, such as comp_bypass=0, the compression bypass (repeatable)",
            many=True,
        ),
        Flag(
            "boundary-scan",
            "Put an IEEE 1149.1 boundary-scan register on the pins",
            switch=True,
        ),
        Flag("boundary-clock", "A clock pin, observed only (repeatable)", many=True),
        Flag("boundary-exclude", "A pin without a cell (repeatable)", many=True),
        Flag("out", "Output directory (default: tap_<top>)", Path),
        Flag(
            "config",
            "The chip's .ofs: the result is synthesized, and an .ofs written for it",
            Path,
            short="-c",
        ),
    ),
    "project": (
        _PROJECT,
        Flag("clean", "run: clean each scope's workspace first", switch=True),
        Flag("max", "run: ATPG rounds per scope at most", int),
        Flag("target", "run: coverage percent per scope to stop at", float),
        Flag("export-patterns", "run: write the SoC's EXTEST patterns there", Path),
        Flag(
            "block",
            "retarget: the block whose INTEST patterns, or a broadcast group (bcast0)",
        ),
        Flag("patterns", "write_patterns: the SoC's patterns", Path),
        Flag("out", "retarget, write_patterns: the file to write", Path),
        Flag("no-overlap", "write_patterns: each pattern alone", switch=True),
        _OVERWRITE,
    ),
    "project-create": (
        _PROJECT,
        Flag("top", "The SoC's top module", required=True),
        Flag("rtl", "The glue's Verilog", Path, required=True),
        Flag("config", "The SoC's .ofs (default: config.ofs)", Path, short="-c"),
        Flag("name", "The project's name (default: the file's)"),
        Flag("hold", "PORT=0|1: an SoC input every test holds (repeatable)", many=True),
    ),
    "project-add-block": (
        _PROJECT,
        Flag("block", "The block's name", required=True),
        Flag("top", "Its top module (default: its name)"),
        Flag("instance", "Its instance in the glue", required=True),
        Flag(
            "config",
            "The .ofs it was scanned with (default: the project's); says where "
            "ff.py scan wrote its files",
            Path,
            short="-c",
        ),
    ),
    "project-channels": (
        _PROJECT,
        Flag("in", "Input pins every block's decompressor shares", int),
        Flag("out", "Output pins the selected block's compactor drives", int),
        Flag(
            "broadcast",
            "Also test copies of one block at once, side by side on the output pins",
            switch=True,
        ),
        Flag("remove", "Back to channel pins of each block's own", switch=True),
    ),
    "project-test-access": (
        _PROJECT,
        Flag(
            "control",
            "An SoC input that becomes an IJTAG register behind a TAP (repeatable)",
            many=True,
        ),
        *_TAP_FLAGS,
        Flag("remove", "Back to pins", switch=True),
    ),
}


_WAVE = (
    Flag(
        "fault",
        "A fault's number (list-faults): on the first pattern that shows it",
        int,
    ),
    Flag("node", "Or a pin or net (C12/Y), with a fault type or without"),
    Flag("sa0", "Stuck at 0 there", switch=True),
    Flag("sa1", "Stuck at 1 there", switch=True),
    Flag("str", "Slow to rise there", switch=True),
    Flag("stf", "Slow to fall there", switch=True),
    Flag("pattern", "This pattern, or several in a row: 17 or 17,18"),
    Flag(
        "new",
        "Make a new pattern for the fault, by ATPG: the campaign stays as it is",
        switch=True,
    ),
    Flag(
        "chain-test",
        "The chain test, 00110011 through every scan chain; with -pattern, before it",
        switch=True,
    ),
    Flag("patterns", "The exported pattern file (default: the campaign's last)", Path),
    Flag(
        "signals",
        "Also show the nets and cells that match (repeatable; * and ?)",
        many=True,
    ),
    Flag("all-nets", "Show every net", switch=True),
    Flag("depth", "Follow the fault this many cells (default: to the ends)", int),
    Flag(
        "phase",
        "Only this part of the pattern (repeatable)",
        choices=(
            "setup",
            "preamble",
            "chain_test",
            "load",
            "launch",
            "capture",
            "unload",
        ),
        many=True,
    ),
    Flag(
        "output", "The VCD to write (default: in the design's output)", Path, short="-o"
    ),
)
_FAULT = (*_WAVE[:6],)
# The waveform commands (faultflow.wave.command).
WAVES: dict[str, tuple[Flag, ...]] = {
    "write-vcd": _WAVE,
    "view-wave": (
        *_WAVE,
        Flag("viewer", "The program to open it with (default: gtkwave, or surfer)"),
    ),
}
WAVES["show-block"] = (
    *_FAULT,
    Flag("pattern", "In this pattern, or these: 17 or 17,18 (default: over all)"),
    Flag("patterns", "The exported pattern file (default: the campaign's last)", Path),
    Flag("limit", "Places shown at most (default: 12)", int, default=12),
    _JSON,
)
FLAGS.update(WAVES)
WAVES_HELP = {
    "write-vcd": "Write a waveform of a pattern: the good chip beside the faulty one",
    "view-wave": "Write it, and open it in GTKWave or Surfer",
    "show-block": "Show why patterns miss a fault: where its effect stops, and on what",
}

# The commands that add to a finished scan campaign (faultflow.patterns.command).
PATTERNS: dict[str, tuple[Flag, ...]] = {
    "new-pattern": (
        *_FAULT,
        Flag("patterns", "Or patterns from a file, as an export has them", Path),
        _JSON,
    ),
    "list-new-patterns": (_JSON,),
    "drop-new-pattern": (
        Flag("number", "The new pattern's number", int, positional=True, optional=True),
        Flag("all", "Every one that is waiting", switch=True),
        _JSON,
    ),
    "commit-patterns": (
        Flag(
            "keep-all",
            "Keep every old pattern, with its number, and add the new ones at the end",
            switch=True,
        ),
        Flag("dry-run", "Say what would change, and change nothing", switch=True),
        _JSON,
    ),
}
FLAGS.update(PATTERNS)
PATTERNS_HELP = {
    "new-pattern": "Make a pattern for a fault, to wait for commit-patterns",
    "list-new-patterns": "List the new patterns that are waiting",
    "drop-new-pattern": "Take a new pattern off the waiting list",
    "commit-patterns": "Put the waiting patterns into the scan campaign",
}

_APPLIED = (
    Flag("pattern", "Only these patterns were applied: 17 or 17,18 (default: all)"),
    Flag("patterns", "The exported pattern file (default: the campaign's last)", Path),
    Flag("max-fails", "The tester stops after this many failures", int),
)
# The commands about a chip that failed (faultflow.diagnosis.command).
DIAGNOSIS: dict[str, tuple[Flag, ...]] = {
    "diagnose": (
        Flag(
            "fail-log",
            "What failed: a CSV of pattern,where,seen, or write-testbench's output",
            Path,
            required=True,
        ),
        *_APPLIED,
        Flag("limit", "Explanations shown at most (default: 5)", int, default=5),
        _JSON,
    ),
    "write-fail-log": (
        *_FAULT,
        *_APPLIED,
        Flag(
            "output",
            "The CSV to write (default: fails.csv in the design's output)",
            Path,
            short="-o",
        ),
        _OVERWRITE,
    ),
}
FLAGS.update(DIAGNOSIS)
DIAGNOSIS_HELP = {
    "diagnose": "Find the faults that explain what a tester saw fail",
    "write-fail-log": "Write the fail log a chip with a fault would give",
}

LOOK_HELP = {
    "show-cell": "Show a cell: its type, pins and what they connect to",
    "show-chain": "Show a scan chain's flops in shift order, or list the chains",
    "get-fan-in": "Show what drives a cell, pin or net",
    "get-fan-out": "Show what a cell, pin or net drives",
    "trace-root": "Show where a signal starts: ports, flops, constants, blackboxes",
    "trace-path": "Show the cells between two places",
    "list-faults": "List a campaign's faults",
    "show-fault": "Show one fault: where it is, and what became of it",
}
_LOOK_EXAMPLES = {
    "show-cell": "C12",
    "show-chain": "chain0",
    "get-fan-in": "C12/A -depth 3",
    "get-fan-out": "FF7/Q -all",
    "trace-root": "FF7/D",
    "trace-path": "{data[3]} FF7 -max 3",
    "list-faults": "-status undetected -at C12*",
    "show-fault": "1234",
}


def farads(text: str) -> float:
    """``20f``, ``0.02p`` or a plain number of farads."""
    unit = {"f": 1e-15, "p": 1e-12, "n": 1e-9}.get(text[-1:].lower(), 1.0)
    value = float(text[:-1] if unit != 1.0 else text) * unit
    if value < 0:
        raise ValueError(text)
    return float(f"{value:.6g}")


def _globs(text: str) -> list[str]:
    return [part.strip() for part in text.split(",") if part.strip()]


CELL_DEFECTS: dict[str, tuple[Flag, ...]] = {
    "build-cell-defects": (
        Flag("pdk", "The PDK, as in [design] pdk (default: the design's)"),
        Flag("library", "Its library, as in [design] std_cell_library"),
        Flag("pdk-root", "Where the PDK is installed", Path),
        Flag("corner", "Transistor corner, e.g. tt or ss (default: the typical one)"),
        Flag("volts", "Supply voltage (default: the library's nominal one)", float),
        Flag("temp", "Celsius (default: the library's nominal one)", float),
        Flag("load", "Load on each output (default: 5f)", farads, default=5e-15),
        Flag("low-below", "Volts read as 0 (default: under 30% of the supply)", float),
        Flag("high-above", "Volts read as 1 (default: over 70% of the supply)", float),
        Flag("short-ohms", "A short's resistance (default: 1)", float, default=1.0),
        Flag("name", "The spec's name and folder (default: e.g. tt_1v80_25C)"),
        Flag("cells", "Only these cells: globs, comma-separated", _globs),
        Flag("smallest", "Only each function's smallest size", switch=True),
        Flag(
            "simulator",
            "What builds the tables (default: ngspice)",
            choices=("ngspice", "xyce"),
            default="ngspice",
        ),
        Flag(
            "check-with",
            "What builds them again to compare (default: the other one)",
            choices=("ngspice", "xyce", "none"),
        ),
        Flag("workers", "Simulator processes at once (default: 4)", int, default=4),
        Flag("out", "Folder of the library's specs (default: cell_defects/<library>)"),
        Flag("rebuild", "Build finished cells again too", switch=True),
        Flag("netlist", "By hand: the cells' transistor netlist (SPICE)", Path),
        Flag("models", "By hand: a transistor model file (repeatable)", many=True),
        Flag("model-corner", "By hand: the .lib section of the models to read"),
        Flag("cell-map", "By hand: the library's cell map", Path),
    ),
    "check-cell-defects": (
        Flag("folder", "A spec's folder of tables", Path, positional=True),
    ),
    "list-cell-defects": (
        Flag(
            "folder",
            "Where to look (default: cell_defects)",
            Path,
            positional=True,
            optional=True,
        ),
    ),
    "compare-cell-defects": (
        Flag("a", "A spec's folder of tables", Path, positional=True),
        Flag("b", "Another", Path, positional=True),
    ),
}
FLAGS.update(CELL_DEFECTS)
CELL_DEFECTS_HELP = {
    "build-cell-defects": "Build, or continue, a library's cell defect tables",
    "check-cell-defects": "Check a folder of cell defect tables is whole",
    "list-cell-defects": "List the cell defect tables there are",
    "compare-cell-defects": "Compare the rows of two folders of tables",
}
# Commands the Tcl shell calls something else.
_TCL_NAMES = {"list-cell-defects": "report_cell_defects"}


def tcl_name(command: str) -> str:
    return _TCL_NAMES.get(command, command.replace("-", "_"))


def look_example(command: str) -> str:
    """A Tcl command of :data:`LOOK`, as its help shows it."""
    return f"{command.replace('-', '_')} {_LOOK_EXAMPLES[command]}"


def add_flags(
    parser: argparse.ArgumentParser, command: str, *, tcl: bool = False
) -> None:
    """Give `parser` the flags of `command`, in ff.py's form or the Tcl shell's."""
    for flag in (*OPTION_FLAGS.get(command, ()), *FLAGS.get(command, ())):
        names = [f"-{flag.dest}"] if tcl else [f"--{flag.name}"]
        if flag.short and flag.short not in names:
            names.insert(0, flag.short)
        if flag.positional:
            parser.add_argument(
                flag.dest,
                metavar=flag.dest.upper(),
                help=flag.help,
                type=flag.type,
                nargs="?" if flag.optional else None,
            )
            continue
        kwargs: dict[str, Any] = {"dest": flag.dest, "help": flag.help}
        if flag.switch:
            kwargs["action"] = "store_true"
        else:
            kwargs.update(type=flag.type, choices=flag.choices, required=flag.required)
            kwargs["default"] = flag.default
            if flag.many:
                kwargs.update(action="append", default=[])
        parser.add_argument(*names, **kwargs)


def option_values(command: str, args: argparse.Namespace) -> dict[str, str]:
    """The config.ofs options the given flags of `command` set."""
    return {
        flag.option: str(value)
        for flag in OPTION_FLAGS[command]
        if (value := getattr(args, flag.dest)) is not None
    }


def pairs(values: list[str], flag: str) -> dict[str, str]:
    """PORT=VALUE arguments as a mapping."""
    out: dict[str, str] = {}
    for value in values:
        port, equals, text = value.partition("=")
        if not equals or not port or not text:
            raise ValueError(f"{flag} takes PORT=VALUE, got '{value}'")
        if port in out:
            raise ValueError(f"{flag} names {port} twice")
        out[port] = text
    return out


class _TclParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        from faultflow.shell.errors import ShellError

        raise ShellError(f"{self.prog}: {message}", "CONFIG", "INVALID_OPTION")


def _tcl_parser(command: str) -> argparse.ArgumentParser:
    parser = _TclParser(prog=tcl_name(command), add_help=False, allow_abbrev=False)
    add_flags(parser, command, tcl=True)
    return parser


def parse_tcl(command: str, args: list[str]) -> argparse.Namespace:
    """A Tcl command's arguments; ShellError for a wrong one."""
    return _tcl_parser(command).parse_args(args)


def tcl_usage(command: str) -> str:
    """A Tcl command's usage line, for its help."""
    usage = _tcl_parser(command).format_usage()
    return " ".join(usage.removeprefix("usage:").split())


def flag_help(command: str) -> str:
    """What each flag of a Tcl command does, for its help."""
    flags = (*OPTION_FLAGS.get(command, ()), *FLAGS.get(command, ()))
    return " ".join(f"-{flag.dest}: {flag.help}." for flag in flags)


def tap_spec(args: argparse.Namespace) -> dict[str, Any]:
    """The `reset` and `jtag` entries _TAP_FLAGS describe."""
    if args.reset is None or args.tck_max_mhz is None:
        raise ValueError("a TAP needs the chip reset and the fastest TCK (tck-max-mhz)")
    jtag: dict[str, Any] = {"tck_max_mhz": args.tck_max_mhz}
    for key in ("idcode", "bsdl_entity"):
        if getattr(args, key) is not None:
            jtag[key] = getattr(args, key)
    reset = {"port": args.reset, "active": args.reset_active or "low"}
    return {"reset": reset, "jtag": jtag}


def describe_options(options: Mapping[str, str]) -> str:
    """Options as their lines in the file: "[scan] chains = 2, ..."."""
    sections: dict[str, list[str]] = {}
    for name, value in options.items():
        section, _, key = name.partition(".")
        sections.setdefault(section, []).append(f"{key} = {value}")
    return "; ".join(f"[{s}] " + ", ".join(keys) for s, keys in sections.items())
