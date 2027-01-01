from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

from faultflow.external_tools import (
    check_tools,
    configured,
    need_tool,
    set_tool_paths,
)
from faultflow.command_args import (
    LOOK,
    LOOK_HELP,
    PATTERNS,
    PATTERNS_HELP,
    CELL_DEFECTS,
    CELL_DEFECTS_HELP,
    DIAGNOSIS,
    WAVES,
    DIAGNOSIS_HELP,
    WAVES_HELP,
    add_flags,
    describe_options,
    option_values,
    pairs,
    true_or_false,
)
from faultflow.config import (
    ConfigError,
    FaultflowConfig,
    add_blackbox_to_config,
    add_clock_to_config,
    load_config,
    option_key,
    parse_bool_value,
    set_config_options,
)
from faultflow.runner import Runner
from faultflow.runner.runner import _load_core
from faultflow.service import FlowService


def run_shell(**options: Any) -> int:
    """The Tcl shell, loaded only for its own command: it needs Tk."""
    from faultflow.shell.repl import run_shell as run

    return run(**options)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python3 ff.py")
    sub = parser.add_subparsers(dest="command", required=True)

    shell = sub.add_parser("shell", help="Start the Faultflow Tcl shell")
    shell.add_argument("-f", "--file", type=Path, help="Execute a Tcl script")
    shell.add_argument("-c", "--config", type=Path, help="Preload a project config")
    shell.add_argument("--out", type=Path, default=Path("output"), help="Output root")
    shell.add_argument("--verbose", action="store_true")

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--top", required=True, help="Top module name")
        p.add_argument("-c", "--config", default="config.ofs", help="Config file")
        p.add_argument(
            "--set",
            dest="options",
            action="append",
            default=[],
            metavar="SECTION.KEY=VALUE",
            help="Override a config option for this run, e.g. atpg.workers=4 "
            "(repeatable)",
        )

    init = sub.add_parser("init", help="Initialize output directory and DB")
    add_common(init)

    sim = sub.add_parser("sim", help="Run combinational stuck-at simulation")
    add_common(sim)
    sim.add_argument(
        "--purge",
        action="store_true",
        help="Remove transient junk inside output/<top>/.faultflow/ before sim",
    )
    sim.add_argument(
        "--clean",
        action="store_true",
        help=(
            "Remove output/<top>/.faultflow/ internal workspace before sim; "
            "deliverables at output/<top>/ are kept"
        ),
    )
    sim.add_argument(
        "-v",
        "--verify",
        help="Override [simulation] verify for this sim run",
    )
    sim.add_argument(
        "--ext",
        type=Path,
        help=(
            "External .test vectors (stuck-at only, designs without "
            "flip-flops); requires a same-stem .bench sidecar"
        ),
    )
    sim.add_argument(
        "--max",
        type=int,
        metavar="ROUNDS",
        help="Maximum progressive ATPG rounds (default: [atpg] max_rounds or 20)",
    )
    sim.add_argument(
        "--scan",
        action="store_true",
        help="Run full-scan stuck-at ATPG on reduced pseudo-PI/PO view",
    )
    bypass_help = (
        "Through the compression bypass ([compression] / [compaction] bypass): the "
        "chains loaded and unloaded by their plain pins, as without compression; a "
        "campaign of its own, beside the compressed one"
    )
    sim.add_argument(
        "--bypass", action="store_true", help=f"{bypass_help} (requires --scan)"
    )
    sim.add_argument(
        "--serial-ref",
        action="store_true",
        help=(
            "Run isolated serial reference diagnostics for an existing campaign; "
            "does not update production coverage"
        ),
    )
    sim.add_argument(
        "-t",
        dest="target_coverage",
        type=float,
        metavar="PCT",
        help="Target coverage percent to stop ATPG (default: [report] threshold)",
    )
    sim.add_argument(
        "--model",
        choices=["stuck-at", "transition", "stuck-at,transition"],
        help="Override [fault_model] model for this sim run; with both, one scan "
        "run tests stuck-at and transition faults (requires --scan)",
    )
    sim.add_argument(
        "--engine",
        choices=["two_valued", "x"],
        help="Override [simulation] engine for this sim run: x also carries unknown "
        "values, and models latches, loops and tristate buses",
    )
    sim.add_argument(
        "--launch",
        choices=["loc", "los"],
        help="Override [fault_model] launch for this sim run: a scan transition "
        "test's launch, on capture or on shift",
    )
    sim.add_argument(
        "--export-patterns",
        dest="export_patterns",
        type=Path,
        metavar="PATH",
        help=(
            "Export scan ATPG patterns as JSON to PATH (requires --scan): with "
            "[atpg] compaction, the ones it kept; input for `write-patterns`"
        ),
    )

    def add_wrapper_mode_opts(p: argparse.ArgumentParser) -> None:
        add_common(p)
        p.add_argument(
            "--purge",
            action="store_true",
            help="Remove transient junk inside output/<top>/.faultflow/ before run",
        )
        p.add_argument(
            "--clean",
            action="store_true",
            help=(
                "Remove output/<top>/.faultflow/ internal workspace before run; "
                "deliverables at output/<top>/ are kept. Needed when switching "
                "between functional and intest (test mode is part of the campaign "
                "fingerprint; extest is a campaign of its own)"
            ),
        )
        p.add_argument(
            "--max",
            type=int,
            metavar="ROUNDS",
            help="Maximum progressive ATPG rounds (default: [atpg] max_rounds or 20)",
        )
        p.add_argument(
            "-t",
            dest="target_coverage",
            type=float,
            metavar="PCT",
            help="Target coverage percent to stop ATPG (default: [report] threshold)",
        )
        p.add_argument(
            "--export-patterns",
            dest="export_patterns",
            type=Path,
            metavar="PATH",
            help=(
                "Export the scan patterns as JSON to PATH (with [atpg] "
                "compaction, the ones it kept); input for `write-patterns`"
            ),
        )

    intest = sub.add_parser(
        "intest",
        help=(
            "IEEE 1500 INTEST: scan-integrated wrapper coverage of the core "
            "(== sim --scan with test mode forced to intest)"
        ),
    )
    add_wrapper_mode_opts(intest)
    intest.add_argument("--bypass", action="store_true", help=bypass_help)

    extest = sub.add_parser(
        "extest",
        help=(
            "IEEE 1500 EXTEST: the wrapper's boundary cells at the block's ports, "
            "the core a blackbox (a scan test of the block's graybox, the wrapper "
            "chains alone)"
        ),
    )
    add_wrapper_mode_opts(extest)

    project = sub.add_parser(
        "project",
        help=(
            "Hierarchical project (faultflow_project_v2): compose the SoC from its "
            "wrapped blocks, run each block's INTEST and the SoC's EXTEST, and "
            "aggregate one chip coverage number; retarget a block's INTEST "
            "patterns onto the SoC; write the SoC's patterns as STIL"
        ),
    )
    project.add_argument(
        "action",
        nargs="?",
        choices=("run", "retarget", "write-patterns"),
        default="run",
        help="run (the default): the project's tests; retarget: a block's INTEST "
        "patterns onto the SoC, from the run; write-patterns: the SoC's patterns "
        "as STIL",
    )
    project.add_argument(
        "-p", "--project", type=Path, required=True, help="Project manifest JSON"
    )
    project.add_argument(
        "--bypass",
        action="store_true",
        help="run: the SoC's EXTEST through the bypass of its own scan compression "
        "([compression] bypass in the base config), a campaign of its own",
    )
    project.add_argument("--block", help="retarget: the block whose patterns")
    project.add_argument(
        "--patterns",
        type=Path,
        metavar="PATH",
        help="write-patterns: the SoC's patterns (--export-patterns or retarget)",
    )
    project.add_argument(
        "--out",
        type=Path,
        metavar="PATH",
        help="retarget: the SoC patterns' JSON; write-patterns: the STIL file",
    )
    project.add_argument(
        "--no-overlap",
        action="store_true",
        help="write-patterns: each pattern alone, its unload not overlapping the "
        "next load",
    )
    project.add_argument(
        "--overwrite",
        type=true_or_false,
        default=False,
        metavar="TRUE|FALSE",
        help="write-patterns: TRUE writes over a file that is there (default: FALSE)",
    )
    project.add_argument(
        "--export-patterns",
        dest="export_patterns",
        type=Path,
        metavar="PATH",
        help="Export the SoC's EXTEST scan patterns as JSON (for project "
        "write-patterns)",
    )
    project.add_argument("--clean", action="store_true", help="Clean scope workspaces")
    project.add_argument(
        "--max",
        type=int,
        metavar="ROUNDS",
        help="Max progressive ATPG rounds per scope",
    )
    project.add_argument(
        "-t",
        dest="target_coverage",
        type=float,
        metavar="PCT",
        help="Target coverage percent per scope",
    )

    autombist_p = sub.add_parser(
        "autombist-generate",
        help="Run autoMBIST's spec flow and synthesize the MBIST design it builds "
        "(.ofs), or a chip autoMBIST's add_jtag recorded",
    )
    autombist_source = autombist_p.add_mutually_exclusive_group(required=True)
    autombist_source.add_argument(
        "--config",
        type=Path,
        help="The autoMBIST spec (mbist.yml): run autombist generate on it (and "
        "add_jtag with --test-access), then synthesize the result",
    )
    autombist_source.add_argument(
        "--chip",
        type=Path,
        help="The chip.json autombist add_jtag wrote (out/jtag/chip.json): "
        "synthesize that chip from its netlist, build.json and the controllers' "
        "manifests; autoMBIST isn't run",
    )
    autombist_p.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Output directory (passed to autombist --out)",
    )
    autombist_p.add_argument(
        "--autombist-cmd",
        dest="autombist_cmd",
        default="autombist",
        help="Command prefix to invoke autoMBIST, e.g. 'python3 -m autombist.cli'",
    )
    autombist_p.add_argument(
        "--algo",
        default=None,
        help="Removed: autoMBIST's spec flow takes each controller's test from "
        "mbist.yml; refused",
    )
    autombist_p.add_argument(
        "--liberty",
        type=Path,
        default=None,
        help="Liberty file for synthesis + the written .ofs (or --pdk and "
        "--std-cell-library)",
    )
    autombist_p.add_argument(
        "--cell-lib",
        dest="cell_lib",
        type=Path,
        default=None,
        help="Cell-map JSON for the written .ofs",
    )
    autombist_p.add_argument(
        "--pdk", default="", help="The PDK the design is on, e.g. sky130A"
    )
    autombist_p.add_argument(
        "--std-cell-library",
        dest="std_cell_library",
        default="",
        help="The PDK's standard-cell library synthesis maps onto, e.g. "
        "sky130_fd_sc_hd ([design] std_cell_library)",
    )
    autombist_p.add_argument(
        "--extra-libraries",
        dest="extra_libraries",
        default="",
        help="Comma-separated further libraries of the PDK whose cells the design "
        "instantiates ([design] extra_libraries)",
    )
    autombist_p.add_argument(
        "--pdk-root",
        dest="pdk_root",
        type=Path,
        default=None,
        help="Where the PDK is installed ([design] pdk_root)",
    )
    autombist_p.add_argument(
        "--test-access",
        dest="test_access",
        action="store_true",
        help="Insert the JTAG TAP (and IJTAG network) jtag.yml asks for with "
        "autombist add_jtag (it needs warptap) and synthesize the chip it records "
        "(OUT/jtag/chip.json)",
    )
    autombist_p.add_argument(
        "--scan-tap",
        dest="scan_tap",
        action="store_true",
        help="With --test-access: make the TAP and its IJTAG network scan flops on "
        "tck, graded by scan ATPG ([scan] scan_test_access). They are test "
        "instruments, tested through TCK by ff.py jtag: by default they are "
        "kept out of scan, held in reset ([scan] nonscan_cells, [scan] hold)",
    )
    autombist_p.add_argument(
        "--tap-nonscan",
        dest="tap_nonscan",
        action="store_true",
        help="Deprecated, a no-op: the TAP and the network are non-scan by default",
    )

    cell_map = sub.add_parser(
        "cell-map",
        help="Write a library's cell map from its Liberty (any PDK): each cell's "
        "function matched to a gate type, flops read from their ff/test_cell groups, "
        "every other cell listed",
    )
    cell_map.add_argument("--liberty", type=Path, required=True, help="Liberty file")
    cell_map.add_argument(
        "-o", "--out", type=Path, required=True, help="The cell map JSON to write"
    )
    cell_map.add_argument(
        "--report",
        type=Path,
        help="Also write the cells the map does not model, and why, as JSON",
    )

    list_mem = sub.add_parser(
        "list-memories",
        help="List a design's memory instances and how each pin is connected, "
        "to help write an MBIST insertion file",
    )
    list_mem.add_argument("--top", required=True, help="Top module of the design")
    list_mem.add_argument(
        "--spec",
        type=Path,
        required=True,
        help="MBIST insertion file (YAML or JSON): the design's sources, and the "
        "memories already configured",
    )
    list_mem.add_argument(
        "--pattern",
        action="append",
        default=None,
        help="Memory macro module name glob, e.g. 'sky130_sram_*' (repeatable); "
        "replaces the file's memory_patterns",
    )

    insert = sub.add_parser(
        "mbist-insert",
        help="Insert MBIST into a design's RTL: an autoMBIST collar, in a shell, "
        "in place of every memory an insertion file configures",
    )
    insert.add_argument("--top", required=True, help="Top module of the design")
    insert.add_argument(
        "--spec", type=Path, required=True, help="MBIST insertion file (YAML or JSON)"
    )
    insert.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output directory (default: mbist_<top> in the current directory)",
    )
    insert.add_argument(
        "-c",
        "--config",
        type=Path,
        default=None,
        help="The design's .ofs: no inserted module may be named after one of its "
        "liberty's cells; the inserted design is synthesized with its liberty, and "
        "<top>_mbist.ofs written for it",
    )
    insert.add_argument(
        "--scan-tap",
        action="store_true",
        help="With jtag and -c: make the TAP and the IJTAG network scan flops in "
        "the written .ofs, graded by scan ATPG ([scan] scan_test_access). They "
        "are test instruments, tested through TCK by ff.py jtag: by default they "
        "run non-scan (trst_n and tck held at 0)",
    )
    insert.add_argument(
        "--tap-nonscan",
        action="store_true",
        help="Deprecated, a no-op: the TAP and the network are non-scan by default",
    )

    status = sub.add_parser("status", help="Print current coverage status")
    add_common(status)
    status.add_argument(
        "--scan",
        action="store_true",
        help=(
            "Read status from the scan campaign in "
            "output/<top>/.faultflow/faultflow.sqlite"
        ),
    )
    status.add_argument(
        "--bypass",
        action="store_true",
        help="With --scan: the campaign run through the compression bypass",
    )

    scan = sub.add_parser("scan", help="Insert generic scan chains")
    add_common(scan)
    scan.add_argument("--scan-chains", type=int, help="Requested scan chain count")
    scan.add_argument(
        "--max-chain-length",
        type=int,
        help="Maximum FFs per scan chain; may increase chain count",
    )
    scan.add_argument("-SI", "--scan-in", help="Scan input port base name")
    scan.add_argument("-SO", "--scan-out", help="Scan output port base name")
    scan.add_argument("-SE", "--scan-enable", help="Scan enable port name")
    techmap_group = scan.add_mutually_exclusive_group()
    techmap_group.add_argument(
        "--techmap",
        dest="techmap",
        action="store_true",
        default=None,
        help="Run Sky130 techmap after stitching",
    )
    techmap_group.add_argument(
        "--no-techmap",
        dest="techmap",
        action="store_false",
        help="Write scan JSON and techmap file without running Yosys techmap",
    )
    scan.add_argument(
        "--skip-techmap",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    scan.add_argument("--dry-run", action="store_true", help="Print scan plan only")

    scan_status = sub.add_parser("scan-status", help="Print scan insertion status")
    add_common(scan_status)

    scan_check = sub.add_parser("scan-check", help="Validate inserted scan chains")
    add_common(scan_check)
    scan_check.add_argument("--vectors", type=Path, help="Explicit .test vector file")
    scan_check.add_argument(
        "--require-techmap",
        action="store_true",
        help="Require generated Sky130 Verilog artifact",
    )

    scan_techmap = sub.add_parser(
        "scan-techmap", help="Regenerate Sky130 techmap output from scanned JSON"
    )
    add_common(scan_techmap)

    jtag = sub.add_parser(
        "jtag",
        help=(
            "Grade the scan campaign's faults with a JTAG network-integrity "
            "program played through the TAP"
        ),
    )
    add_common(jtag)
    jtag.add_argument(
        "--program",
        type=Path,
        help=(
            "warptap-tck-program JSON to play (default: [jtag] program, else "
            "built from the [autombist] manifest with warptap)"
        ),
    )
    jtag.add_argument(
        "--verify",
        action="store_true",
        help=(
            "Also replay the program on the techmapped netlist in Icarus Verilog "
            "(four-state) and require the golden TDO"
        ),
    )
    jtag.add_argument(
        "--force",
        action="store_true",
        help="Grade again even if an identical grade is recorded",
    )
    jtag.add_argument(
        "--threads", type=int, help="Grading threads (default: [simulation])"
    )
    jtag.add_argument("--export", type=Path, help="Write the TCK program played")

    wsp = sub.add_parser(
        "wsp",
        help=(
            "Grade the faults the scan test leaves to an IEEE 1500 WSP "
            "([wrap] control = wsp) with its integrity program, compared at WSO"
        ),
    )
    add_common(wsp)
    wsp.add_argument(
        "--force",
        action="store_true",
        help="Grade again even if an identical grade is recorded",
    )
    wsp.add_argument(
        "--threads", type=int, help="Grading threads (default: [simulation])"
    )
    wsp.add_argument(
        "--program",
        type=Path,
        help=(
            "warptap-wsp-program JSON to play (default: [wsp] program, else built "
            "with warptap from the wrapper's ICL)"
        ),
    )
    wsp.add_argument("--export", type=Path, help="Write the WSP program played")

    wrap = sub.add_parser(
        "wrap",
        help="Put an IEEE 1500 wrapper on the design's ports; the flags given are "
        "kept in [wrap]",
    )
    add_common(wrap)
    wrap.add_argument(
        "--dry-run",
        action="store_true",
        help="Only print which port bits get a boundary cell, and why",
    )
    add_flags(wrap, "wrap")

    scan_compress = sub.add_parser(
        "scan-compress",
        help="Insert scan test-pattern compression (ring generator + phase shifter); "
        "the flags given are kept in [compression]",
    )
    add_common(scan_compress)
    add_flags(scan_compress, "scan-compress")

    scan_compact = sub.add_parser(
        "scan-compact",
        help="Insert scan test-response compaction (static XOR-tree space "
        "compactor); the flags given are kept in [compaction]",
    )
    add_common(scan_compact)
    add_flags(scan_compact, "scan-compact")

    shell_coverage = sub.add_parser(
        "shell-coverage",
        help="Grade the decompressor's and compactor's own faults by exported scan "
        "patterns, on the composed chip",
    )
    add_common(shell_coverage)
    shell_coverage.add_argument(
        "--patterns",
        type=Path,
        required=True,
        help="Patterns sim --scan --export-patterns wrote",
    )
    shell_coverage.add_argument(
        "-o",
        "--output",
        type=Path,
        help="The JSON report to write (default shell_coverage.json in the output "
        "directory)",
    )

    write_patterns = sub.add_parser(
        "write-patterns",
        help="Write exported scan patterns as STIL (IEEE 1450)",
    )
    add_common(write_patterns)
    write_patterns.add_argument(
        "--patterns",
        type=Path,
        required=True,
        help="Patterns sim --scan --export-patterns wrote",
    )
    write_patterns.add_argument(
        "-o", "--output", type=Path, required=True, help="The STIL file to write"
    )
    write_patterns.add_argument(
        "--no-overlap",
        action="store_true",
        help="Apply each pattern alone, its unload not overlapping the next load",
    )
    write_patterns.add_argument(
        "--split",
        action="store_true",
        help="Patterns of a run for both fault models: a file for the two-clock ones "
        "(<output>_two_clock) and one for the one-clock ones (<output>_one_clock), not "
        "one file with a pattern block each",
    )
    write_patterns.add_argument(
        "--no-chain-test",
        action="store_true",
        help="Leave out the chain test, 00110011 through every scan chain, that "
        "otherwise comes first",
    )
    write_patterns.add_argument(
        "--overwrite",
        type=true_or_false,
        default=False,
        metavar="TRUE|FALSE",
        help="TRUE: write over a file that is there (default: FALSE, an error)",
    )
    write_patterns.add_argument(
        "--append",
        action="store_true",
        help="Add the patterns the STIL doesn't have, as a block of their own, and "
        "leave the others as they are",
    )

    write_cnf = sub.add_parser(
        "write-cnf",
        help="Write one fault's ATPG CNF (DIMACS) and its variable map",
    )
    add_common(write_cnf)
    write_cnf.add_argument(
        "--site",
        required=True,
        help="The fault's site key, or its net name when only one site has it",
    )
    write_cnf.add_argument(
        "--type",
        dest="fault_type",
        choices=("sa0", "sa1"),
        required=True,
        help="sa0 / sa1 (slow-to-rise / slow-to-fall in a transition campaign)",
    )
    write_cnf.add_argument(
        "-o",
        "--output",
        type=Path,
        required=True,
        help="The DIMACS file to write; the map goes to <output>.json",
    )

    rule_check = sub.add_parser(
        "rule_check",
        help="Run DFT structural rules (DRC) on the synthesized netlist",
    )
    add_common(rule_check)
    rule_check.add_argument(
        "--strict",
        action="store_true",
        help="Treat warnings as blocking (non-zero exit)",
    )
    rule_check.add_argument(
        "--advisory",
        action="store_true",
        help="Report violations but always exit 0 (no gate)",
    )

    add_clock = sub.add_parser(
        "add-clock",
        help=(
            "Declare a clock domain in a config.ofs [clocks] section "
            "(equivalent to the Tcl shell's add_clock, for one-shot CLI use)"
        ),
    )
    add_clock.add_argument("port", help="Clock port name")
    add_clock.add_argument(
        "-c", "--config", default="config.ofs", help="Config file to edit"
    )
    add_clock.add_argument(
        "--off",
        dest="off_state",
        type=int,
        choices=[0, 1],
        default=0,
        help="Clock's inactive level (0=active-high/posedge default, 1=negedge)",
    )
    add_clock.add_argument(
        "--mhz",
        type=float,
        help="Its functional speed, between a transition pattern's launch and capture "
        "([clocks] functional_mhz; default 100)",
    )

    add_blackbox = sub.add_parser(
        "add-blackbox",
        help="Declare an instance a blackbox in a config.ofs [blackbox] section",
    )
    add_blackbox.add_argument("instance", help="Instance name")
    add_blackbox.add_argument(
        "-c", "--config", default="config.ofs", help="Config file to edit"
    )

    set_option = sub.add_parser(
        "set-option", help="Set an option of a config.ofs, e.g. scan.chains 8"
    )
    set_option.add_argument("key", help="SECTION.KEY")
    set_option.add_argument("value")
    unset_option = sub.add_parser(
        "unset-option", help="Take an option out of a config.ofs, back to its default"
    )
    unset_option.add_argument("key", help="SECTION.KEY")
    for editor in (set_option, unset_option):
        editor.add_argument(
            "-c", "--config", default="config.ofs", help="Config file to edit"
        )

    tools = sub.add_parser(
        "check-tools",
        help="List the outside programs FaultFlow runs: where each is, its version, "
        "and what needs it",
    )
    tools.add_argument(
        "-c", "--config", type=Path, help="Config whose [tools] to use, if any"
    )

    synth = sub.add_parser(
        "synth",
        help="Synthesize the design onto its library (other commands do it "
        "when they need to)",
    )
    add_common(synth)

    check_cells = sub.add_parser(
        "check-cells", help="List the netlist's cells the cell map doesn't have"
    )
    add_common(check_cells)
    check_cells.add_argument(
        "--allow",
        action="append",
        default=[],
        metavar="GLOB",
        help="Cell types that may be missing (repeatable)",
    )

    report = sub.add_parser("report", help="Write the coverage report again")
    add_common(report)

    write_netlist = sub.add_parser(
        "write-netlist", help="Write the design, or its scanned netlist, as Verilog"
    )
    add_common(write_netlist)
    write_netlist.add_argument("--scan", action="store_true", help="The scanned one")
    write_netlist.add_argument(
        "--techmap",
        action="store_true",
        help="With --scan: on the library's scan cells",
    )
    write_netlist.add_argument(
        "--verify",
        action="store_true",
        help="With --scan --techmap: check the written netlist against the campaign's "
        "in Icarus Verilog",
    )
    write_netlist.add_argument("-o", "--output", type=Path, help="The file to write")

    add_tp = sub.add_parser(
        "add-tp",
        help="Insert OpenTestability's test points, run ATPG on the result and "
        "compare with the design's sim campaign",
    )
    add_common(add_tp)
    add_tp.add_argument("--metric", help="The testability measure ([testpoint] metric)")
    add_tp.add_argument("--threshold", type=int, help="[testpoint] threshold")
    add_tp.add_argument("--max-points", type=int, help="[testpoint] max_points")
    for name, what in {
        **LOOK_HELP,
        **WAVES_HELP,
        **PATTERNS_HELP,
        **DIAGNOSIS_HELP,
        "write-testbench": "Write exported scan patterns as a Verilog testbench",
    }.items():
        looking = sub.add_parser(name, help=what)
        add_common(looking)
        add_flags(looking, name)

    for name, what in CELL_DEFECTS_HELP.items():
        defects = sub.add_parser(name, help=what)
        add_flags(defects, name)
        if name == "build-cell-defects":
            defects.add_argument(
                "-c",
                "--config",
                type=Path,
                help="Config whose [design] names the library, and [tools] the "
                "simulators",
            )

    reject_tp = sub.add_parser("reject-tp", help="Drop the last add-tp")
    add_common(reject_tp)

    for name, what in (
        (
            "insert-tap",
            "Put a JTAG TAP into a chip's RTL, with static controls behind it (IJTAG), "
            "a boundary-scan register, or both; mbist-insert without an insertion file",
        ),
        ("project-create", "Start a hierarchical project: the SoC's glue"),
        ("project-add-block", "Add a scanned block to a project"),
        (
            "project-channels",
            "Share SoC pins between a project's compressed blocks (soc.dft)",
        ),
        (
            "project-test-access",
            "Put a project's static test inputs behind a JTAG TAP (soc.test_access)",
        ),
    ):
        add_flags(sub.add_parser(name, help=what), name)

    run = sub.add_parser(
        "run",
        help=(
            "Oracle mode: translate an OT-format config, run ATPG, "
            "write oracle_response.json"
        ),
    )
    run.add_argument(
        "-c",
        "--config",
        type=Path,
        required=True,
        help="Path to an OpenTestability-format faultflow.ofs",
    )

    return parser


_SIMULATING = frozenset(
    "shell sim intest extest project jtag wsp shell-coverage run".split()
)


def warn_unoptimised_core(command: str) -> None:
    """Say so when a command that simulates runs a core built without optimisation.

    A core built before the ``optimized`` flag existed gets a warning too, not an error.
    """
    if command not in _SIMULATING:
        return
    core = _load_core()
    if core is None:
        return
    rebuild = "cmake -S . -B build -DCMAKE_BUILD_TYPE=Release && cmake --build build"
    optimized = getattr(core, "optimized", None)
    if optimized is None:
        print(
            "warning: the C++ core predates this FaultFlow (it doesn't say how it "
            f"was built); rebuild it with {rebuild}",
            file=sys.stderr,
        )
    elif not optimized:
        print(
            "warning: the C++ core was built without optimisation, so runs take "
            f"about five times longer; rebuild it with {rebuild}",
            file=sys.stderr,
        )


_CORE_SOURCES = Path(__file__).resolve().parents[1] / "src" / "core"
_CORE_SOURCE_SUFFIXES = frozenset({".cpp", ".hpp", ".h"})


def _newest_core_source(sources: Path) -> tuple[float, Path] | None:
    newest: tuple[float, Path] | None = None
    for path in sources.rglob("*"):
        if path.suffix not in _CORE_SOURCE_SUFFIXES and path.name != "CMakeLists.txt":
            continue
        mtime = path.stat().st_mtime
        if newest is None or mtime > newest[0]:
            newest = (mtime, path)
    return newest


def refuse_stale_core() -> bool:
    """Say so, and return True, when the C++ core is older than its sources.

    A core compiled before its sources last changed runs old code under new Python (a
    stale core once rejected a new cell map deep in scan-check). Only a source checkout
    is checked: an installed FaultFlow has no ``src/core`` beside it.
    FAULTFLOW_ALLOW_STALE_CORE=1 turns the refusal into a warning.
    """
    if not _CORE_SOURCES.is_dir():
        return False
    core = _load_core()
    core_file = getattr(core, "__file__", None)
    if not core_file:
        return False
    newest = _newest_core_source(_CORE_SOURCES)
    core_mtime = Path(core_file).stat().st_mtime
    # One second of slack: file systems round mtimes (WSL's /mnt/c among them).
    if newest is None or newest[0] <= core_mtime + 1.0:
        return False
    detail = (
        f"the C++ core ({core_file}) is older than its source "
        f"{newest[1].relative_to(_CORE_SOURCES.parent.parent)}; rebuild it with "
        "cmake --build build"
    )
    if os.environ.get("FAULTFLOW_ALLOW_STALE_CORE") == "1":
        print(f"warning: {detail}", file=sys.stderr)
        return False
    print(
        f"error: {detail} (or set FAULTFLOW_ALLOW_STALE_CORE=1 to run it anyway)",
        file=sys.stderr,
    )
    return True


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if refuse_stale_core():
        return 2
    warn_unoptimised_core(args.command)
    try:
        if args.command == "shell":
            return run_shell(
                script=args.file,
                config=args.config,
                output_root=args.out,
                verbose=args.verbose,
            )
        if args.command == "run":
            return _handle_run(args, parser)
        if args.command == "project" and args.action != "run":
            return _handle_project_action(args, parser)
        if args.command == "project":
            if any(
                value is not None for value in (args.block, args.patterns, args.out)
            ):
                parser.error(
                    "--block, --patterns and --out are project retarget's and "
                    "write-patterns'"
                )
            if args.max is not None and args.max < 1:
                parser.error("--max must be >= 1")
            if args.target_coverage is not None and not (
                0.0 < args.target_coverage <= 100.0
            ):
                parser.error("-t must be in (0, 100]")
            print(
                FlowService(runner_factory=Runner)
                .run_project(
                    args.project,
                    max_rounds=args.max,
                    target_coverage=args.target_coverage,
                    clean=args.clean,
                    export_patterns=args.export_patterns,
                    bypass=args.bypass,
                )
                .message
            )
            return 0
        if args.command == "autombist-generate":
            return _handle_autombist_generate(args)
        if args.command == "cell-map":
            from faultflow.pdk.command import cell_map_command

            print(cell_map_command(args.liberty, args.out, report=args.report))
            return 0
        if args.command == "list-memories":
            from faultflow.mbist.memories import list_memories

            print(list_memories(args.spec, args.top, args.pattern), end="")
            return 0
        if args.command == "mbist-insert":
            from faultflow.mbist.insert import insert_command

            print(
                insert_command(
                    args.spec,
                    args.top,
                    args.out,
                    args.config,
                    scan_tap=_scan_tap(args),
                )
            )
            return 0
        if args.command == "add-clock":
            add_clock_to_config(
                Path(args.config), args.port, off_state=args.off_state, mhz=args.mhz
            )
            speed = "" if args.mhz is None else f", {args.mhz:g} MHz"
            print(
                f"declared clock '{args.port}' (off={args.off_state}{speed}) in "
                f"{args.config}"
            )
            return 0
        if args.command == "add-blackbox":
            add_blackbox_to_config(Path(args.config), args.instance)
            print(f"declared blackbox '{args.instance}' in {args.config}")
            return 0
        if args.command in ("set-option", "unset-option"):
            value = args.value if args.command == "set-option" else None
            set_config_options(Path(args.config), {args.key: value})
            section, key = option_key(args.key)
            said = "default" if value is None else value
            print(f"[{section}] {key} = {said} in {args.config}")
            return 0
        if args.command == "insert-tap":
            from faultflow.mbist.tap import insert_tap

            print(insert_tap(args))
            return 0
        if args.command.startswith("project-"):
            from faultflow.project.edit import edit_project

            print(edit_project(args.command, args))
            return 0
        if args.command == "check-tools":
            if args.config is not None:
                # No design is loaded: any top will do to read the file's [tools].
                set_tool_paths(configured(load_config(args.config, "-")))
            text, good = check_tools()
            print(text)
            return 0 if good else 1
        if args.command in CELL_DEFECTS:
            from faultflow.celldefects.command import Defaults, run

            defaults = Defaults()
            if getattr(args, "config", None) is not None:
                about = load_config(args.config, "-")
                set_tool_paths(configured(about))
                defaults = Defaults(about.pdk, about.std_cell_library, about.pdk_root)
            print(run(args.command, args, defaults))
            return 0
        overrides = _overrides(args.options)
        cfg = load_config(Path(args.config), args.top, overrides)
        set_tool_paths(configured(cfg))
        service = FlowService(runner_factory=Runner)
        if args.command == "init":
            print(service.initialize(cfg).message)
        elif args.command == "sim":
            given = {
                "fault_model.launch": args.launch,
                "simulation.engine": args.engine,
            }
            if any(given.values()):
                chosen = {key: value for key, value in given.items() if value}
                cfg = load_config(Path(args.config), args.top, {**overrides, **chosen})
            if getattr(args, "model", None) is not None:
                import dataclasses

                model = args.model.replace("-", "_")
                if model == "transition" and cfg.fault_model.collapsing:
                    parser.error(
                        "--model transition cannot be combined with "
                        "[fault_model] collapsing = true"
                    )
                cfg = dataclasses.replace(
                    cfg,
                    fault_model=dataclasses.replace(cfg.fault_model, model=model),
                )
            verify = (
                parse_bool_value(args.verify, "verify")
                if args.verify is not None
                else None
            )
            if args.serial_ref:
                if args.ext is not None:
                    parser.error("--serial-ref cannot be combined with --ext")
                print(service.serial_reference(cfg, scan=args.scan).message)
                return 0
            if args.max is not None and args.max < 1:
                parser.error("--max must be >= 1")
            if args.target_coverage is not None and not (
                0.0 < args.target_coverage <= 100.0
            ):
                parser.error("-t must be in (0, 100]")
            sim_kwargs = {
                "purge": args.purge,
                "clean": args.clean,
                "verify": verify,
                "max_rounds": args.max,
                "target_coverage": args.target_coverage,
                "scan": args.scan,
            }
            if args.bypass:
                import dataclasses

                if not args.scan:
                    parser.error("--bypass requires --scan")
                cfg = dataclasses.replace(cfg, scan_bypass=True)
            if args.export_patterns is not None:
                sim_kwargs["export_patterns"] = args.export_patterns
            if args.ext is None:
                print(service.run_atpg(cfg, **sim_kwargs).message)
            else:
                print(service.run_atpg(cfg, **sim_kwargs, ext=args.ext).message)
        elif args.command in ("intest", "extest"):
            import dataclasses

            if args.max is not None and args.max < 1:
                parser.error("--max must be >= 1")
            if args.target_coverage is not None and not (
                0.0 < args.target_coverage <= 100.0
            ):
                parser.error("-t must be in (0, 100]")
            mode_cfg = dataclasses.replace(
                cfg,
                test_mode=args.command,
                scan_bypass=bool(getattr(args, "bypass", False)),
            )
            mode_kwargs: dict[str, object] = {
                "purge": args.purge,
                "clean": args.clean,
                "max_rounds": args.max,
                "target_coverage": args.target_coverage,
                "scan": True,
            }
            if args.export_patterns is not None:
                mode_kwargs["export_patterns"] = args.export_patterns
            print(service.run_atpg(mode_cfg, **mode_kwargs).message)
        elif args.command == "status":
            if args.bypass:
                import dataclasses

                if not args.scan:
                    parser.error("--bypass requires --scan")
                cfg = dataclasses.replace(cfg, scan_bypass=True)
            print(service.status(cfg, scan=args.scan).message)
        elif args.command == "scan":
            run_techmap = args.techmap
            if args.skip_techmap:
                run_techmap = False
            print(
                service.insert_scan(
                    cfg,
                    run_techmap=run_techmap,
                    scan_chains=args.scan_chains,
                    max_chain_length=args.max_chain_length,
                    scan_in=args.scan_in,
                    scan_out=args.scan_out,
                    scan_enable=args.scan_enable,
                    dry_run=args.dry_run,
                ).message
            )
        elif args.command == "scan-status":
            print(service.scan_status(cfg).message)
        elif args.command == "scan-check":
            print(
                service.check_scan(
                    cfg,
                    vectors_path=args.vectors,
                    require_techmap=args.require_techmap,
                ).message
            )
        elif args.command == "scan-techmap":
            print(service.regenerate_scan_techmap(cfg).message)
        elif args.command == "jtag":
            from faultflow.jtag.command import run_jtag

            outcome = run_jtag(
                cfg,
                program_path=args.program,
                force=args.force,
                sim_threads=args.threads,
                export=args.export,
                verify=args.verify,
            )
            print(outcome.message(cfg.top))
        elif args.command == "wsp":
            from faultflow.wrap.wsp_grade import run_wsp

            graded = run_wsp(
                cfg,
                force=args.force,
                sim_threads=args.threads,
                program=args.program,
                export=args.export,
            )
            print(graded.message(cfg.top))
        elif args.command in _FEATURES:
            section, insert = _FEATURES[args.command]
            options = option_values(args.command, args)
            if options:
                options = {f"{section}.enabled": "true", **options}
                cfg = load_config(Path(args.config), args.top, {**overrides, **options})
            if args.command == "wrap":
                print(service.wrap(cfg, dry_run=args.dry_run).message)
            else:
                print(getattr(service, insert)(cfg).message)
            # Kept once it worked: the next commands read the same design.
            if options and not getattr(args, "dry_run", False):
                set_config_options(Path(args.config), options)
                print(f"{args.config}: {describe_options(options)}")
        elif args.command == "synth":
            print(service.synthesize(cfg).message)
        elif args.command == "report":
            print(service.write_report(cfg).message)
        elif args.command == "write-netlist":
            print(
                service.write_netlist(
                    cfg,
                    scan=args.scan,
                    techmap=args.techmap,
                    verify=args.verify,
                    output=args.output,
                ).message
            )
        elif args.command == "check-cells":
            return _handle_check_cells(args, cfg)
        elif args.command == "add-tp":
            # Before the netlist is synthesized; without a campaign, that is the error.
            if cfg.db_path.exists():
                need_tool("opentest", "add-tp")
            comparison, netlist = service.add_test_points(
                cfg,
                Runner(cfg).find_netlist(),
                metric=args.metric,
                threshold=args.threshold,
                max_points=args.max_points,
            )
            print(json.dumps(comparison, indent=2))
            print(
                f"netlist with the test points: {netlist}\n"
                f"use it: ff.py set-option design.netlist {netlist} -c {args.config}"
            )
        elif args.command == "reject-tp":
            message, netlist = service.reject_test_points(cfg.output_dir)
            print(f"{message}: {netlist}")
        elif args.command == "write-testbench":
            print(service.write_testbench(cfg, args).message)
        elif args.command in PATTERNS:
            print(service.patterns(cfg, args.command, args).message)
        elif args.command in DIAGNOSIS:
            print(service.diagnosis(cfg, args.command, args).message)
        elif args.command in WAVES:
            print(service.wave(cfg, args.command, args).message)
        elif args.command in LOOK:
            print(service.look(cfg, args.command, args).message)
        elif args.command == "shell-coverage":
            print(service.shell_coverage(cfg, args.patterns, args.output).message)
        elif args.command == "write-patterns":
            written = service.write_patterns(
                cfg,
                args.patterns,
                args.output,
                overlap=not args.no_overlap,
                split=args.split,
                chain_test=not args.no_chain_test,
                overwrite=args.overwrite,
                append=args.append,
            )
            print(written.message)
        elif args.command == "write-cnf":
            print(
                service.write_cnf(cfg, args.site, args.fault_type, args.output).message
            )
        elif args.command == "rule_check":
            result = service.rule_check(cfg, strict=args.strict)
            print(result.message)
            if result.passed or args.advisory:
                return 0
            return 1
        else:
            parser.error(f"unknown command {args.command}")
    except (RuntimeError, sqlite3.Error) as exc:
        # Every faultflow domain error subclasses RuntimeError by convention
        # (ConfigError, RunnerError, SchemaError, CoverageError, ScanError,
        # ShellError, and pybind11-mapped C++ engine errors), and sqlite3
        # errors ("database is locked", legacy schema) are equally
        # user-actionable -- map them all to a clean exit-2 message. Genuine
        # programming bugs (TypeError, KeyError, ...) still traceback.
        parser.exit(2, f"error: {exc}\n")
    return 0


# Commands whose flags set a feature's options: its section, and what inserts it.
_FEATURES = {
    "wrap": ("wrap", "wrap"),
    "scan-compress": ("compression", "scan_compress"),
    "scan-compact": ("compaction", "scan_compact"),
}


def _overrides(values: list[str]) -> dict[str, str]:
    """--set's SECTION.KEY=VALUE arguments."""
    try:
        return pairs(values, "--set")
    except ValueError:
        raise ConfigError(
            "--set takes SECTION.KEY=VALUE, each option once: " + ", ".join(values)
        ) from None


def _handle_check_cells(args: argparse.Namespace, cfg: FaultflowConfig) -> int:
    from faultflow.reporter.cell_audit import cell_report

    netlist = Runner(cfg).find_netlist()
    found = cell_report(netlist, cfg.cell_lib, cfg.top, args.allow)
    print(f"{netlist}: {found['total_cells']} cells, {found['unique_types']} types")
    for title, kind in (
        ("not in the cell map", "uncovered"),
        ("not in the cell map, allowed", "allowed_uncovered"),
        ("memory-like", "memory_like"),
    ):
        for entry in found[kind]:
            print(f"  {title}: {entry['type']} x{entry['count']}")
    if found["ok"]:
        print("every cell is in the cell map")
    return 0 if found["ok"] else 1


def _handle_project_action(args: Any, parser: argparse.ArgumentParser) -> int:
    """ff.py project retarget / write-patterns: from the project's run."""
    if args.bypass:
        parser.error(
            "--bypass is project run's: its patterns say themselves that they go "
            "through the bypass"
        )
    service = FlowService(runner_factory=Runner)
    if args.action == "retarget":
        if args.block is None or args.out is None:
            parser.error("project retarget needs --block and --out")
        result = service.retarget_project(args.project, args.block, args.out)
    else:
        if args.patterns is None or args.out is None:
            parser.error("project write-patterns needs --patterns and --out")
        result = service.write_project_patterns(
            args.project,
            args.patterns,
            args.out,
            overlap=not args.no_overlap,
            overwrite=args.overwrite,
        )
    print(result.message)
    return 0


def _scan_tap(args: object) -> bool:
    """--scan-tap, with the deprecated --tap-nonscan (a no-op: the TAP and the
    IJTAG network, test instruments, are non-scan by default) checked against it."""
    scan_tap = bool(getattr(args, "scan_tap", False))
    if getattr(args, "tap_nonscan", False):
        if scan_tap:
            raise ConfigError(
                "--tap-nonscan and --scan-tap contradict: the TAP and the IJTAG "
                "network are non-scan by default; --scan-tap makes them scan flops"
            )
        print(
            "warning: --tap-nonscan is deprecated and does nothing: the TAP and "
            "the IJTAG network are non-scan by default (--scan-tap makes them "
            "scan flops)",
            file=sys.stderr,
        )
    return scan_tap


def _handle_autombist_generate(args: object) -> int:
    import shlex

    import faultflow.integrations.autombist as autombist
    from faultflow.integrations.autombist import generate_libraries

    if getattr(args, "algo", None) is not None:
        raise ConfigError(
            "--algo is gone: autoMBIST's spec flow takes each controller's test "
            "from mbist.yml (controllers.<name>.test)"
        )
    chip = getattr(args, "chip", None)
    test_access = bool(getattr(args, "test_access", False))
    scan_tap = _scan_tap(args)
    if chip is not None:
        if test_access:
            raise ConfigError(
                "--test-access is for --config: a chip from --chip is built "
                "already, its TAP inserted by add_jtag"
            )
    else:
        config = Path(getattr(args, "config"))
        if not config.exists():
            raise ConfigError(f"autoMBIST config not found: {config}")
        if scan_tap and not test_access:
            raise ConfigError("--scan-tap needs --test-access")
    cmd = tuple(shlex.split(str(getattr(args, "autombist_cmd"))))
    libraries = generate_libraries(
        liberty=getattr(args, "liberty"),
        cell_lib=getattr(args, "cell_lib"),
        pdk=str(getattr(args, "pdk")),
        std_cell_library=str(getattr(args, "std_cell_library")),
        extra_libraries=[
            n.strip()
            for n in str(getattr(args, "extra_libraries")).split(",")
            if n.strip()
        ],
        pdk_root=getattr(args, "pdk_root"),
    )
    if chip is not None:
        from faultflow.integrations.autombist_chip import load_autombist_chip

        result = autombist.synthesize_from_manifest(
            load_autombist_chip(Path(chip)),
            out=Path(getattr(args, "out")),
            liberty=libraries.synth,
            cell_lib=libraries.cell_lib,
            scan_tap=scan_tap,
            design=libraries.design,
        )
    else:
        result = autombist.run_autombist_generate(
            config,
            Path(getattr(args, "out")),
            autombist_cmd=cmd,
            liberty=libraries.synth,
            cell_lib=libraries.cell_lib,
            design=libraries.design,
            test_access=test_access,
            scan_tap=scan_tap,
        )
    counts = ", ".join(f"{k}={v}" for k, v in sorted(result.instance_counts.items()))
    print(
        f"wrote {result.ofs_path}  (top={result.top_module}, "
        f"blocks={result.block_count}, {counts})"
    )
    if result.scan_chains is not None:
        print(
            f"clocks: {', '.join(result.clock_ports)}  "
            f"(scan chains: {result.scan_chains}, one per clock domain)"
        )
    if result.nonscan_cells:
        print(
            f"non-scan: {len(result.nonscan_cells)} TAP/IJTAG instances, held by "
            + ", ".join(f"{port}:{v}" for port, v in result.scan_holds)
            + "; ff.py jtag grades them after sim --scan"
        )
    if result.scan_test_access:
        print(
            "warning: --scan-tap: the TAP and the IJTAG network are scan flops, "
            "graded by scan ATPG; they are test instruments, tested through TCK "
            "by ff.py jtag ([scan] scan_test_access records the choice)",
            file=sys.stderr,
        )
    print(
        f"run: python3 ff.py sim --scan --top {result.top_module} -c {result.ofs_path}"
    )
    return 0


def _handle_run(args: object, parser: argparse.ArgumentParser) -> int:
    from faultflow.service.oracle import run_oracle

    ofs_path = Path(getattr(args, "config"))
    if not ofs_path.exists():
        parser.exit(2, f"error: config not found: {ofs_path}\n")
    try:
        return run_oracle(ofs_path)
    except Exception as exc:
        parser.exit(1, f"error: oracle run failed: {exc}\n")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
