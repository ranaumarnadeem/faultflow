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

    @property
    def dest(self) -> str:
        return self.name.replace("-", "_")


_ON_OFF = ("on", "off")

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

FLAGS: dict[str, tuple[Flag, ...]] = {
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


def add_flags(
    parser: argparse.ArgumentParser, command: str, *, tcl: bool = False
) -> None:
    """Give `parser` the flags of `command`, in ff.py's form or the Tcl shell's."""
    for flag in (*OPTION_FLAGS.get(command, ()), *FLAGS.get(command, ())):
        names = [f"-{flag.dest}"] if tcl else [f"--{flag.name}"]
        if flag.short and flag.short not in names:
            names.insert(0, flag.short)
        kwargs: dict[str, Any] = {"dest": flag.dest, "help": flag.help}
        if flag.switch:
            kwargs["action"] = "store_true"
        else:
            kwargs.update(type=flag.type, choices=flag.choices, required=flag.required)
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
    parser = _TclParser(
        prog=command.replace("-", "_"), add_help=False, allow_abbrev=False
    )
    add_flags(parser, command, tcl=True)
    return parser


def parse_tcl(command: str, args: list[str]) -> argparse.Namespace:
    """A Tcl command's arguments; ShellError for a wrong one."""
    return _tcl_parser(command).parse_args(args)


def tcl_usage(command: str) -> str:
    """A Tcl command's usage line, for its help."""
    usage = _tcl_parser(command).format_usage()
    return " ".join(usage.removeprefix("usage:").split())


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
