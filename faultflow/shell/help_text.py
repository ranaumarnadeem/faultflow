from __future__ import annotations

import fnmatch
import io
import shutil
import sys
from dataclasses import dataclass

from rich.console import Console
from rich.table import Table
from rich.text import Text

from faultflow.command_args import (
    LOOK_HELP,
    PATTERNS_HELP,
    CELL_DEFECTS_HELP,
    DIAGNOSIS_HELP,
    WAVES_HELP,
    flag_help,
    look_example,
    tcl_usage,
)

from faultflow.external_tools import TOOLS


@dataclass(frozen=True)
class CommandHelp:
    category: str
    usage: str
    summary: str
    details: str = ""
    requires: str = ""
    example: str = ""


COMMAND_HELP = {
    "read_netlist": CommandHelp(
        "Project",
        "read_netlist PATH -top MODULE",
        "Load Verilog or Yosys JSON",
        "Verilog is synthesized later with synth. Yosys JSON is already synthesized.",
        "No design may already be loaded.",
        "read_netlist examples/serial_adder.v -top serial_adder",
    ),
    "load_json": CommandHelp(
        "Project",
        "load_json PATH -top MODULE",
        "Load a synthesized Yosys JSON",
        "Loads an already-synthesized gate-level Yosys JSON directly, skipping "
        "synth (rejects Verilog -- use read_netlist for that). After synth the "
        "synthesized JSON is loaded automatically, so this is mainly for resuming "
        "from a previously synthesized netlist.",
        "No design may already be loaded.",
        "load_json output/serial_adder/intermediate/serial_adder.json "
        "-top serial_adder",
    ),
    "use_lib_cells": CommandHelp(
        "Project",
        "use_lib_cells PROFILE",
        "Select sky130, osu035 or <pdk>/<library>",
        "Select the runtime cell semantics and technology files: a shipped profile "
        "(sky130, osu035), or a standard-cell library of a PDK installed in the "
        "open_pdks layout, e.g. sky130A/sky130_fd_sc_hs (its cell map generated from "
        "its Liberty). +<library> adds a further library of the PDK whose cells the "
        "design instantiates: sky130A/sky130_fd_sc_hd+sky130_fd_sc_hvl.",
        "sky130, osu035, or <pdk>/<library>[+<library>...] (from [design] pdk_root, "
        "$PDK_ROOT or ~/.ciel).",
        "use_lib_cells sky130",
    ),
    "synth": CommandHelp(
        "Project",
        "synth",
        "Synthesize loaded Verilog",
        "Runs Yosys for Verilog. For Yosys JSON this validates and returns "
        "already_synthesized.",
        "A loaded design and selected PDK profile; Yosys for Verilog.",
        "synth",
    ),
    "add_clock": CommandHelp(
        "Project",
        "add_clock PORT [-off 0|1] [-mhz N]",
        "Declare a scan clock",
        "Registers PORT as a scan clock. -off sets its off level, where it idles "
        "between pulses (0, the default: idles low and pulses high; 1: idles high and "
        "pulses low). -mhz is its functional speed, between a transition pattern's "
        "launch and capture (100 by default). A design with more than one scan clock "
        "must declare each before add_scan, which records the off levels. A second "
        "add_clock for the same port replaces the prior entry.",
        "A design session (read_netlist not required).",
        "add_clock clk_a -mhz 200\nadd_clock clk_b -off 1",
    ),
    "report_clocks": CommandHelp(
        "Project",
        "report_clocks",
        "List declared clock domains",
        "Returns port names and off-states for all clocks declared via add_clock.",
        "",
        "report_clocks",
    ),
    "add_blackbox": CommandHelp(
        "Project",
        "add_blackbox INSTANCE",
        "Blackbox an instance by name",
        "Models INSTANCE as a test boundary: its input nets become observable "
        "(pseudo-PO) and its output nets become controllable (pseudo-PI), so the "
        "surrounding logic stays gradeable. The instance itself is not simulated. "
        "Repeated calls accumulate; a duplicate is ignored.",
        "A design session (read_netlist not required).",
        "add_blackbox u_sram\nadd_blackbox u_pll",
    ),
    "report_blackbox": CommandHelp(
        "Project",
        "report_blackbox",
        "List blackboxed instances",
        "Returns instance names declared via add_blackbox.",
        "",
        "report_blackbox",
    ),
    "check_cells": CommandHelp(
        "Project",
        "check_cells [-allow PATTERN]",
        "Audit netlist cell coverage vs the PDK cell map",
        "Compares every cell type in the synthesized netlist against the "
        "selected PDK JSON cell map (techmap) and reports the total cell count, "
        "the uncovered cell types (with counts) you must add to the techmap "
        "before they would be blackboxed or hard-fail, and any memory/macro-like "
        "types. Report-only: it never aborts the session. Repeat -allow to treat "
        "cell-type globs (e.g. '$scopeinfo') as intentional blackboxes.",
        "A synthesized design and a selected PDK profile.",
        "check_cells\ncheck_cells -allow $scopeinfo",
    ),
    "add_tp": CommandHelp(
        "Test Point",
        "add_tp [-m METRIC] [-t THRESHOLD] [-n MAX_POINTS]",
        "Insert test points via OpenTestability",
        "Calls OpenTestability's analyze_and_add_tp on the current netlist, "
        "runs ATPG on the resulting TPI netlist, and prints a Baseline|+TP|Δ "
        "comparison table. The TPI netlist becomes the new current version. "
        "Use reject_tp to revert. "
        "-m: testability metric (default: scoap). "
        "-t: target threshold (default: 50). -n: max TPs to insert (default: 10).",
        "A completed run_atpg; OpenTestability (set_option tools.opentest).",
        "add_tp\nadd_tp -m scoap -t 60 -n 5",
    ),
    "reject_tp": CommandHelp(
        "Test Point",
        "reject_tp",
        "Revert last test-point iteration",
        "Pops the current TP iteration from the version stack and restores the "
        "previous netlist as the active source. The TPI netlist files are preserved "
        "on disk but the active session returns to the prior iteration. "
        "Cannot revert past the original baseline.",
        "add_tp must have been run at least once.",
        "reject_tp",
    ),
    "wrap": CommandHelp(
        "Test Mode",
        "wrap [-clock PORT] [-exclude GLOBS] [-intest PIN] [-extest PIN] "
        "[-control pins|wsp] [-o PATH]",
        "Put an IEEE 1500 wrapper on the boundary ports",
        "Puts a boundary cell -- a mux, a gate and a flop, all sky130 cells -- on "
        "every data input and output bit of the current synthesized netlist, and "
        "adds the two mode pins (-intest, -extest; default wbr_intest and "
        "wbr_extest). Clocks and asynchronous clears and presets stay unwrapped, "
        "and so do the ports -exclude names (globs on a port or port[bit], comma "
        "or space separated). The flops run on -clock (default: the design's one "
        "clock). With -control wsp an IEEE 1500 wrapper serial port sets the mode "
        "instead of the mode pins: its ports (wrck, wrstn, selectwir, shiftwr, "
        "capturewr, updatewr, wsi, wso), instruction and bypass registers, and the "
        "flops run on wrck. The wrapped netlist is saved alongside the source and "
        "becomes the new active design; scan insertion state is cleared. add_scan "
        "then gives the wrapper's flops chains of their own (wbr_si/wbr_so).",
        "A synthesized Yosys JSON netlist; Yosys.",
        "wrap\n"
        "wrap -clock clk -exclude test_* -o /tmp/core_wrapped.json\n"
        "wrap -control wsp",
    ),
    "set_testmode": CommandHelp(
        "Test Mode",
        "set_testmode functional|intest|extest",
        "Select the IEEE 1500 wrapper test mode",
        "Sets the mode a scan test (run_atpg -scan) holds the wrapper's mode "
        "pins in. FUNCTIONAL leaves the wrapper transparent. INTEST tests the "
        "core: the input cells hold and drive it from their flops, the output "
        "cells capture it; what drives the block is unknown. EXTEST tests what "
        "is around the core: the output cells drive the ports from their flops, "
        "the input cells capture them, the core a blackbox; the wrapper chains "
        "alone shift. EXTEST is a campaign of its own; switching between "
        "FUNCTIONAL and INTEST needs a clean workspace (the test mode is part of "
        "the campaign fingerprint).",
        "A design session (read_netlist not required); INTEST and EXTEST need the "
        "wrapper (wrap, then add_scan).",
        "set_testmode intest",
    ),
    "report_testmode": CommandHelp(
        "Test Mode",
        "report_testmode",
        "Show the current wrapper test mode",
        "Returns the active test mode (functional, intest, or extest).",
        "",
        "report_testmode",
    ),
    "autombist_generate": CommandHelp(
        "Project",
        "autombist_generate -config PATH -out PATH [-autombist_cmd CMD] "
        "(-liberty PATH -cell_lib PATH | -pdk NAME "
        "-std_cell_library NAME [-extra_libraries LIB,...] [-pdk_root PATH]) "
        "[-test_access [-scan_tap]]",
        "Run autoMBIST's spec flow and synthesize the MBIST design it builds",
        "Runs `autombist generate <-config> --out <-out>` on the MBIST spec "
        "(mbist.yml, which picks each controller's test; or the command given by "
        "-autombist_cmd, e.g. 'python3 -m autombist.cli'), elaborates the MBIST "
        "top it writes, synthesizes each distinct instrument module standalone "
        "plus the glue (memories and instruments as blackboxes), splices the real "
        "block netlists back in, and loads the composed design into this session "
        "with each memory instance declared blackbox -- run_atpg works "
        "afterward with no further setup. Also writes a `.ofs` for later "
        "standalone use with `ff.py sim`. -test_access then runs `autombist "
        "add_jtag` on the jtag.yml generate wrote, which puts the controllers' "
        "control/status ports behind a JTAG TAP (and an IJTAG network), and "
        "synthesizes the chip it records (jtag/chip.json); its "
        "clocks (the MBIST clock and tck) are declared in the session, and "
        "the TAP and the IJTAG network are test instruments, so they are kept "
        "out of scan, held in reset (trst_n and tck at 0), leaving one clock "
        "and one chain (add_scan -chains 1); `ff.py jtag` grades their faults "
        "through TCK. -scan_tap makes them scan flops instead, on a clock of "
        "their own (add_scan -chains 2), graded by scan ATPG. The libraries are "
        "a Liberty and a cell map, or a PDK's standard-cell library (and extra "
        "libraries whose cells the design instantiates), as [design] names them.",
        "autoMBIST with its spec flow (generate mbist.yml, add_jtag) reachable via "
        "-autombist_cmd (or on PATH); Yosys; for -test_access, warptap importable by "
        "autoMBIST.",
        "autombist_generate -config mbist.yml -out build -liberty "
        "cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib -cell_lib "
        "cells/sky130/sky130_fd_sc_hd.json",
    ),
    "list_memories": CommandHelp(
        "Project",
        "list_memories -top NAME -spec PATH [-pattern GLOB ...]",
        "List a design's memory instances, to help write an MBIST insertion file",
        "Reads the design the MBIST insertion file names (-spec: its sources, "
        "macro stubs read as blackboxes, defines and include directories), "
        "elaborated with Yosys under -top, nothing optimized. Lists every "
        "instance of a blackbox module whose name matches the file's "
        "memory_patterns (or -pattern, repeatable), by its instance path "
        "(u_core.g[0].u_mem), and says whether the file configures it. Each pin "
        "shows its direction, width and connection: a constant, unconnected, "
        "a net (and any other pin on the same net), or an output nothing reads. "
        "For an unconfigured memory it prints an insertion-file entry to paste, "
        "with its constant inputs as tie, a pin sharing another's net as "
        "share_clock and unread outputs as unused_outputs -- take the pins your "
        "autoMBIST config gives a role out of those lists. Never writes a file.",
        "Yosys on PATH; PyYAML for a YAML insertion file.",
        "list_memories -top chip_top -spec mbist.yml -pattern sky130_sram_*",
    ),
    "mbist_insert": CommandHelp(
        "Project",
        "mbist_insert -top NAME -spec PATH [-out DIR] [-config OFS] [-scan_tap]",
        "Insert MBIST into a design's RTL, in place of the configured memories",
        "For every memory the insertion file (-spec) configures, runs `autombist "
        "generate` (once per config and algorithm) and puts the collar, inside a "
        "shell, in place of the memory instance, keeping the design's hierarchy. "
        "The shell synchronizes the collar's reset and control inputs to its "
        "clock and delays its done outputs two cycles, so fail is final when done "
        "rises. The memory's pins outside the collar's roles must be declared in "
        "the file -- tie (checked against the design's constant), share_clock "
        "(on the clock pin's net) or unused_outputs (read by nothing) -- and are "
        "driven inside the collar as the design drove them. A module on the path "
        "to a memory that is instantiated more than once gets its own copy, "
        "<module>__mbist_<path>; no new name may collide with a module of the "
        "design or a cell of the -config .ofs's liberty. The control and status "
        "ports reach the top as <memory>_<port> (test_mode, bist_start, "
        "bist_done, bist_fail); the chip reset (reset: port, active) reaches "
        "every shell. With jtag: {tck_max_mhz: N}, a TAP and an IJTAG network "
        "take the ports instead (a dedicated IJTAG_ACCESS instruction selects it), "
        "and the ICL, the TAP-only BSDL and the BIST program (PDL and TCK "
        "vectors) are written too. Writes <top>_mbist.v (written by Yosys), "
        "<top>_mbist.sdc, manifest.json and insertion.json in -out (default "
        "mbist_<top>), after checking the written design elaborates with no "
        "Yosys check problem the original didn't have. With -config, the design "
        "is also synthesized, its DFT frozen, and <top>_mbist.ofs written: the "
        ".ofs given, with the synthesized netlist, outputs under -out, the "
        "memories blackboxed, each shell's reset synchronizer non-scan and the "
        "chip reset held inactive in scan (an .ofs that holds it active, or "
        "names it a scan port or clock, is refused). The TAP and the network, "
        "test instruments, run non-scan too, trst_n and tck held at 0, for "
        "`ff.py jtag` to test; -scan_tap makes them scan flops instead.",
        "autoMBIST (the file's autombist_cmd), Yosys on PATH, PyYAML; warptap "
        "with jtag.",
        "mbist_insert -top chip_top -spec mbist.yml -out build/mbist",
    ),
    "add_scan": CommandHelp(
        "Scan",
        "add_scan -chains N [-max_length N] [-SI NAME] [-SO NAME] "
        "[-SE NAME] [-dry_run]",
        "Insert generic scan chains",
        "Inserts and stitches generic $scanff_faultflow cells. This command "
        "does not run scan checking or techmap.",
        "A synthesized design and selected PDK profile.",
        "add_scan -chains 4 -SI scan_in -SO scan_out -SE scan_en",
    ),
    "scan_compress": CommandHelp(
        "Scan",
        tcl_usage("scan-compress"),
        "Put a decompressor in front of the scan chains",
        "Scan test-pattern compression: a ring generator that takes -channels bits on "
        "every shift and a phase shifter, around the scanned design. What the flags "
        "don't say stays as set_option compression.<key> or the config left it. "
        "run_atpg -scan then generates only loads the decompressor makes.",
        "A checked scan insertion (check_scan); Yosys.",
        "scan_compress -channels 4",
    ),
    "scan_compact": CommandHelp(
        "Scan",
        tcl_usage("scan-compact"),
        "Put a compactor behind the scan chains",
        "Scan test-response compaction: an XOR tree from every chain's end to "
        "-channels outputs, around the design (and the decompressor scan_compress "
        "put on). What the flags don't say stays as set_option compaction.<key> or "
        "the config left it.",
        "A checked scan insertion (check_scan); Yosys.",
        "scan_compact -channels 4",
    ),
    "shell_coverage": CommandHelp(
        "Run",
        tcl_usage("shell-coverage"),
        "Grade the decompressor's and compactor's own faults",
        "Plays exported patterns on the composed chip and grades the stuck-at faults "
        "of the logic scan_compress and scan_compact added, which no campaign grades.",
        "Patterns run_atpg -scan -export-patterns wrote.",
        "shell_coverage -patterns p.json",
    ),
    **{
        name.replace("-", "_"): CommandHelp(
            "Look around",
            tcl_usage(name),
            what,
            "Cells go by a short name (C12 a gate, FF7 a flop) or the netlist's own; "
            "write a bus bit in braces, {data[3]}. ff.py "
            f"{name} takes the same, with --.",
            "A synthesized design" + ("; a campaign." if "fault" in name else "."),
            look_example(name),
        )
        for name, what in LOOK_HELP.items()
    },
    **{
        name.replace("-", "_"): CommandHelp(
            "Look around",
            tcl_usage(name),
            what,
            "Exported scan patterns, or a combinational campaign's vectors. Shows the "
            "pins, the scan chains, and the fault from its site to where the tester "
            "sees it, in the good chip, the faulty one, and the difference.",
            "A campaign; for scan, one run with -export-patterns.",
            f"{name.replace('-', '_')} -fault 1234",
        )
        for name, what in WAVES_HELP.items()
        if name != "show-block"
    },
    "show_block": CommandHelp(
        "Look around",
        tcl_usage("show-block"),
        WAVES_HELP["show-block"],
        "In one pattern: whether it activates the fault, and each place its effect "
        "stops, with the gate input that blocks it. Over all of them, without "
        "-pattern: how many activate it, how far it gets, and what stops it most.",
        "A campaign; for scan, one run with -export-patterns.",
        "show_block -fault 1234 -pattern 17",
    ),
    **{
        name.replace("-", "_"): CommandHelp(
            "Run",
            tcl_usage(name),
            what,
            "new_pattern makes patterns for faults you name, and they wait. "
            "commit_patterns runs fault simulation again on them and the campaign's "
            "own, drops the patterns no longer needed (-keep_all keeps them), and "
            "updates the campaign, its exported patterns and its report. Write the "
            "STIL and the testbench again after it.",
            "A scan campaign run with -export-patterns.",
            {
                "new-pattern": "new_pattern -fault 1234",
                "list-new-patterns": "list_new_patterns",
                "drop-new-pattern": "drop_new_pattern 2",
                "commit-patterns": "commit_patterns -dry_run",
            }[name],
        )
        for name, what in PATTERNS_HELP.items()
    },
    **{
        name.replace("-", "_"): CommandHelp(
            "Look around",
            tcl_usage(name),
            what,
            "Plays every fault of the logic on the patterns that failed, and ranks "
            "those that fail the same bits. The log is a CSV with a line for each "
            "wrong bit (pattern,where,seen), or what write_testbench's testbench "
            "printed. write_fail_log makes one of a fault, to try it out.",
            "A scan campaign run with -export-patterns.",
            {
                "diagnose": "diagnose -fail_log fails.csv",
                "write-fail-log": "write_fail_log -fault 1234 -o fails.csv",
            }[name],
        )
        for name, what in DIAGNOSIS_HELP.items()
    },
    "rule_check": CommandHelp(
        "Run",
        tcl_usage("rule-check"),
        "Run the DFT structural rules on the netlist",
        "Reports each violation, and fails on an error (with -strict, on a warning "
        "too; with -advisory, never).",
        "A synthesized design.",
        "rule_check -strict",
    ),
    "cell_map": CommandHelp(
        "Project",
        tcl_usage("cell-map"),
        "Write a library's cell map from its Liberty",
        "Matches each cell's function to a gate type and reads flops from their ff and "
        "test_cell groups; -report lists the cells it can't model, and why.",
        "",
        "cell_map -liberty mylib.lib -out mylib.json",
    ),
    "insert_tap": CommandHelp(
        "Project",
        tcl_usage("insert-tap"),
        "Put a JTAG TAP into a chip's RTL",
        "With static controls behind it (-control PORT=VALUE: the port becomes an "
        "IJTAG register, and the test setup program writes VALUE; -export_control "
        "comp_bypass=0: a new register that is the compression bypass), an IEEE 1149.1 "
        "boundary-scan register (-boundary_scan), or both. It is mbist_insert without "
        "an insertion file: the file the flags stand for is written as "
        "<top>_tap.json in -out, to edit and run again with mbist_insert. With "
        "-config, the result is synthesized and an .ofs written for it.",
        "Yosys and warptap.",
        "insert_tap -top chip -source chip.v -reset rst_n -tck_max_mhz 20 "
        "-control test_mode=1 -boundary_scan -boundary_clock clk",
    ),
    "project": CommandHelp(
        "Hierarchy",
        tcl_usage("project").replace(
            "project ", "project ?run|retarget|write_patterns? ", 1
        ),
        "Test an SoC made of scanned blocks",
        "run (the default): each block's INTEST, the SoC's EXTEST and one chip "
        "coverage number; retarget: a block's INTEST patterns as the SoC takes them; "
        "write_patterns: the SoC's patterns as STIL.",
        "A project manifest (project_create, project_add_block).",
        "project -project soc.json -clean",
    ),
    "project_create": CommandHelp(
        "Hierarchy",
        tcl_usage("project-create"),
        "Start a project: the SoC's glue",
        "Writes the project manifest, without blocks yet.",
        "",
        "project_create -project soc.json -top soc_top -rtl glue.v",
    ),
    "project_add_block": CommandHelp(
        "Hierarchy",
        tcl_usage("project-add-block"),
        "Add a scanned block to a project",
        "The block as its own flow left it: wrapped, scanned and checked, with its own "
        "compression if it has any. A block of the same name is replaced.",
        "The block's ff.py scan and scan-check.",
        "project_add_block -project soc.json -block alu -instance u_alu",
    ),
    "project_channels": CommandHelp(
        "Hierarchy",
        tcl_usage("project-channels"),
        "Share SoC pins between compressed blocks",
        "The network from the SoC's pins to the blocks' channels is generated: -in "
        "pins reach every decompressor, and a select bus picks the block whose "
        "compactor drives the -out pins. -broadcast also tests copies of one block "
        "at once, each copy's compacted channels on -out pins of its own. -remove "
        "goes back to pins of each block's own.",
        "Blocks with scan compression and compaction.",
        "project_channels -project soc.json -in 4 -out 4",
    ),
    "project_test_access": CommandHelp(
        "Hierarchy",
        tcl_usage("project-test-access"),
        "Put an SoC's static test inputs behind a TAP",
        "Each -control input becomes an IJTAG register of a TAP put into the SoC, "
        "loaded by a setup program before each test mode's patterns. -remove goes "
        "back to pins.",
        "warptap.",
        "project_test_access -project soc.json -control wbr_intest "
        "-control wbr_extest -reset rst_n -tck_max_mhz 20",
    ),
    "run_jtag": CommandHelp(
        "Run",
        "run_jtag [-program PATH] [-verify] [-force] [-threads N] [-export PATH]",
        "Grade faults with a JTAG network-integrity program",
        "Plays a TCK program through the TAP of the scanned netlist and grades the "
        "scan campaign's stuck-at faults at TDO, after proving TDO X-free and "
        "checking the netlist's own TDO against the program. The program is "
        "-program PATH (warptap-tck-program JSON), [jtag] program, or built from "
        "the [autombist] manifest with warptap. With [simulation] engine = x, the "
        "BIST run mbist-insert wrote is graded too. The credit is reported beside "
        "the scan coverage (jtag and combined). -verify also replays each program on "
        "the techmapped netlist in Icarus Verilog; -force grades again when an "
        "identical grade is recorded; -export writes the program played.",
        "A completed scan ATPG run (run_atpg -scan); Icarus Verilog for -verify.",
        "run_jtag -verify",
    ),
    "run_wsp": CommandHelp(
        "Run",
        "run_wsp [-program PATH] [-force] [-threads N] [-export PATH]",
        "Grade the faults the scan test left to an IEEE 1500 WSP",
        "Plays the WSP's integrity program on the scanned netlist -- the WIR "
        "shifted, every instruction code loaded and its data register shifted "
        "and captured -- and grades the faults the scan test left to the WSP "
        "(excluded_wsp) at wso, the wrapped outputs and the wrapper scan-outs, "
        "after checking the program against the WSP's model and the netlist's "
        "own outputs against the program. The program is warptap's, built from "
        "the wrapper's ICL (written beside the report), or the "
        "warptap-wsp-program file given with -program ([wsp] program); -export "
        "writes the program played. The credit is reported beside the scan "
        "coverage (wsp). -force grades again when an identical grade is "
        "recorded.",
        "A completed scan test of a block wrapped with -control wsp "
        "(run_atpg -scan).",
        "run_wsp",
    ),
    "check_scan": CommandHelp(
        "Scan",
        "check_scan [-structural]",
        "Validate current scan insertion",
        "Runs structural and normal-mode checks and records the result. It also "
        "fails on a scan flop whose async clear or preset isn't held inactive "
        "during shift ([scan] shift_controls). -structural runs the structural "
        "checks only.",
        "A current generic scan insertion.",
        "check_scan",
    ),
    "run_atpg": CommandHelp(
        "Run",
        "run_atpg [-sa] [-scan [-bypass]] [-tf broadside|los] [-serial_ref] "
        "[-max ROUNDS] [-target PERCENT] [-export-patterns PATH]",
        "Run native SAT ATPG",
        "Runs combinational ATPG for the config's fault model (stuck-at unless "
        "fault_model.model says otherwise); -sa forces stuck-at. Use -scan for "
        "scan-protocol "
        "ATPG (needs a fresh scan check). -bypass runs it through the compression "
        "bypass, the chains on their plain pins, as a campaign of its own. "
        "-tf broadside|los switches to transition-fault ATPG (los is scan-only). "
        "-scan -sa -tf broadside makes one pattern set for both fault models. "
        "-serial_ref runs isolated serial-reference diagnostics without updating "
        "production coverage. "
        "-export-patterns PATH writes scan pattern JSON, consumed by "
        "write_patterns.",
        "A synthesized design; scan ATPG additionally requires a fresh scan check. "
        "Yosys if the design is still Verilog; Icarus Verilog with simulation.verify.",
        "run_atpg -sa -scan -max 20 -target 95",
    ),
    "status": CommandHelp(
        "Run",
        "status [-scan [-bypass]]",
        "Show campaign status",
        "Returns coverage, classification, terminal reason, and timing fields. "
        "-bypass: the scan campaign run through the compression bypass.",
        "A loaded project.",
        "status -scan",
    ),
    "report": CommandHelp(
        "Run",
        "report",
        "Regenerate unified report",
        "Writes report.rpt with scan headline and optional combinational comparison.",
        "A loaded project.",
        "report",
    ),
    "write_netlist": CommandHelp(
        "Output",
        "write_netlist [-scan] [-techmap|-notech] [-o PATH] [-verify]",
        "Publish a functional or scanned netlist",
        "-scan writes generic scan Verilog. -techmap binds supported physical "
        "scan cells. -verify (requires -scan -techmap) fault-free-simulates the "
        "written techmapped netlist against the generic scan design over the scan "
        "vectors and fails if their outputs differ -- catching a broken or drifted "
        "physical-cell binding at write time.",
        "A synthesized design; scanned writes require add_scan; Yosys; -verify also "
        "requires the C++ core.",
        "write_netlist -scan -techmap -verify",
    ),
    "write_patterns": CommandHelp(
        "Output",
        "write_patterns -patterns <file.json> -o <file.stil> [-no_overlap] [-split] "
        "[-no_chain_test] [-overwrite TRUE|FALSE] [-append]",
        "Write exported scan patterns as STIL",
        "The patterns run_atpg -export-patterns wrote, as the cycles a tester "
        "applies to the chip -- the scanned netlist, or the one scan compression "
        "or compaction composed -- in STIL (IEEE 1450), loads and unloads calls of "
        "one load_unload procedure. Each load also unloads the pattern before; "
        "-no_overlap applies each pattern alone, as FaultFlow grades it. Patterns of "
        "a run for both fault models are two pattern blocks, two_clock and one_clock; "
        "-split writes a file for each. First comes a chain test, 00110011 through "
        "every scan chain; -no_chain_test leaves it out. A file that is there is an "
        "error, unless -overwrite TRUE writes it again or -append adds the patterns it "
        "doesn't have. No WGL.",
        "add_scan, and patterns exported from this scan campaign.",
        "write_patterns -patterns patterns.json -o chip.stil",
    ),
    "write_testbench": CommandHelp(
        "Output",
        tcl_usage("write-testbench"),
        "Write exported scan patterns as a Verilog testbench",
        "The cycles write_patterns writes as STIL, chain test included, as a testbench "
        "that drives the chip's pins and prints every wrong bit, then PASS or FAIL. "
        "Beside it go its data and a script that runs it in Icarus Verilog on the "
        "library's cell models; +dump there writes a waveform.",
        "add_scan, and patterns exported from this scan campaign.",
        "write_testbench -patterns p.json -o tb.v",
    ),
    "write_cnf": CommandHelp(
        "Output",
        "write_cnf -site <site key or net> -type sa0|sa1 -o <file.cnf>",
        "Write one fault's ATPG CNF (DIMACS) and its variable map",
        "The CNF native ATPG solves for one fault of the combinational campaign "
        "(stuck-at, or broadside transition: sa0/sa1 are slow-to-rise/fall), as "
        "DIMACS, and <file.cnf>.json: the variables of the inputs (and the launch "
        "frame's), of the fault net's faulty copy and of the observable "
        "differences, and the verdict on the file. -site is the fault's site key, "
        "or its net name when only one site has it.",
        "A combinational campaign run_atpg graded.",
        "write_cnf -site y1 -type sa0 -o y1_sa0.cnf",
    ),
    "WORKERS": CommandHelp(
        "Options",
        "WORKERS ?N?",
        "Get or set the number of parallel SAT-ATPG worker processes",
        "With N: set atpg.workers to N (positive integer) and update the "
        "$WORKERS Tcl global. Without N: print the current value. The default "
        "is 1 (serial). Set to the number of available CPU cores for maximum "
        "throughput; each worker runs one C++ solver call, so wall-clock time "
        "scales roughly as 1/N. Falls back to serial with a warning on "
        "platforms that do not support fork (non-WSL Windows).",
        "",
        "WORKERS 10",
    ),
    "build_cell_defects": CommandHelp(
        "Defect tables",
        tcl_usage("build-cell-defects"),
        CELL_DEFECTS_HELP["build-cell-defects"],
        "Breaks each combinational cell on purpose in SPICE -- shorts, transistors "
        "always on or off, cut inputs -- and writes which input patterns show each "
        "defect: JSON, a file per cell. Done once per library and spec (corner, "
        "voltage, temperature, load), then only read. Without -pdk and -library it is "
        "the library in use. A build that was stopped goes on where it was; finished "
        "cells are kept unless the PDK, the spec or the method changed, or -rebuild. "
        "Each spec has a folder of its own, -name or e.g. tt_1v80_25C. The whole "
        "library takes hours: -cells picks some, -smallest one size of each. "
        + flag_help("build-cell-defects"),
        "A PDK; ngspice, and Xyce to check it (-check_with none leaves that out); "
        "OpenVAF for IHP's cells.",
        "build_cell_defects -pdk sky130A -library sky130_fd_sc_hd -cells nand2_1\n"
        "build_cell_defects -corner ss -volts 1.60 -temp 100 -smallest",
    ),
    "check_cell_defects": CommandHelp(
        "Defect tables",
        tcl_usage("check-cell-defects"),
        CELL_DEFECTS_HELP["check-cell-defects"],
        "Every file against the schema and its checksum, and that each cell of the "
        "library is built or listed as skipped with a reason. An error if not.",
        "",
        "check_cell_defects cell_defects/sky130_fd_sc_hd/tt_1v80_25C",
    ),
    "report_cell_defects": CommandHelp(
        "Defect tables",
        tcl_usage("list-cell-defects"),
        CELL_DEFECTS_HELP["list-cell-defects"],
        "Each spec's conditions, cells, simulator and date, and how many defects show "
        "at an output, only in the supply current, or not at all.",
        "",
        "report_cell_defects",
    ),
    "compare_cell_defects": CommandHelp(
        "Defect tables",
        tcl_usage("compare-cell-defects"),
        CELL_DEFECTS_HELP["compare-cell-defects"],
        "How many rows are in one only, cell by cell with the defects they are of: two "
        "specs, or a spec and its check-<simulator> folder.",
        "",
        "compare_cell_defects cell_defects/sky130_fd_sc_hd/tt_1v80_25C "
        "cell_defects/sky130_fd_sc_hd/ss_1v60_100C",
    ),
    "check_tools": CommandHelp(
        "Options",
        "check_tools",
        "List the outside programs, where each is, and what needs it",
        "Yosys, Icarus Verilog, OpenTestability and the others: the path FaultFlow "
        "runs and what named it (a variable, tools.<name> or PATH), its version, and "
        "for a missing one what needs it and how to install it.",
        "",
        "set_option tools.ngspice /opt/ngspice/bin/ngspice\ncheck_tools",
    ),
    "set_option": CommandHelp(
        "Options",
        "set_option KEY VALUE",
        "Set a persistent flow option",
        "Keys: atpg.compaction, atpg.cone_restrict, atpg.easy_fault_reserve,"
        " atpg.fault_drop_sat, atpg.incremental_sat, atpg.max_rounds,"
        " atpg.order_by_cone_size, atpg.pack_orders, atpg.preflight,"
        " atpg.preflight_tech, atpg.random_stop_coverage, atpg.random_vectors,"
        " atpg.sat_ceiling_seconds, atpg.sat_conflict_limit,"
        " atpg.sat_conflict_schedule,"
        " atpg.sat_timeout_seconds, atpg.sat_timeout_schedule, atpg.workers,"
        " fault_model.collapsing, fault_model.include_reset_faults,"
        " fault_model.include_clock_faults, report.output, report.threshold,"
        " simulation.sim_threads, simulation.unsupported_cells,"
        " simulation.verify, simulation.verify_use_power_pins."
        " atpg.sat_conflict_schedule (default 10000,100000,1000000) is a"
        " comma list of conflict caps that escalates a fault's SAT budget only"
        " when it aborts, so a run gives the same patterns under any load;"
        " atpg.sat_ceiling_seconds (default 300) is the wall-clock backstop"
        " per solve. atpg.sat_timeout_schedule (a comma list like 2,10,60)"
        " or atpg.sat_conflict_limit selects the old wall-clock schedule"
        " instead (load-dependent); either beside a conflict schedule is"
        " refused."
        " atpg.workers sets parallel workers (1=serial); prefer WORKERS."
        " atpg.easy_fault_reserve (default 2): when workers >= 4, reserve"
        " this many slots per wave for easy (small-cone) faults while the"
        " rest tackle hard faults simultaneously. Set to 0 to disable."
        " atpg.preflight (true/false) enables OT reconvergence pre-ordering"
        " (default true); atpg.preflight_tech overrides"
        " the auto-detected PDK tech tag (sky130/osu035) passed to it."
        " atpg.random_vectors (default 64) is the random-fill budget per round;"
        " atpg.random_stop_coverage (default 85.0) stops random-fill grading"
        " early once coverage crosses this percent and switches to SAT."
        " atpg.compaction (none/reverse/dynamic, default reverse) selects the"
        " post-ATPG test-set compaction strategy; atpg.pack_orders (default 1)"
        " is the number of packing orders tried under compaction=dynamic."
        " atpg.order_by_cone_size / atpg.cone_restrict / atpg.fault_drop_sat"
        " (true/false, all default true) are ATPG solve-shape toggles: ascending"
        " cone-size fault ordering, restricting each fault's CNF to its"
        " structural cone, and dropping incidental fallout detections when an"
        " accepted SAT vector is fault-simulated against the remaining faults."
        " fault_model.include_reset_faults (true/false, default false) grades"
        " async reset/set-tree faults via implication instead of excluding them;"
        " it is fingerprinted, so toggling it forces a fresh campaign."
        " report.output overrides where the coverage report is written"
        " (default coverage.rpt)."
        " simulation.verify (true/false, default false) enables the external"
        " iverilog verification gate; simulation.verify_use_power_pins drives"
        " VPWR/VGND and -DUSE_POWER_PINS for behavioral models that need it."
        " Every key of [scan], [compression], [compaction], [wrap], [jtag], [wsp]"
        " [testpoint] and [tools] is settable too, e.g. scan.hold or jtag.idcode,"
        " checked as in a config file (docs: Configuration)."
        " Where a tool is: "
        + ", ".join(f"tools.{name}" for name in TOOLS)
        + ". FaultFlow runs the one its environment variable names (FAULTFLOW_YOSYS),"
        " else the one set here or under [tools] in the config, else the one on PATH;"
        " a named one that isn't there is an error (check_tools lists them)."
        " NOT settable here, on purpose: fault_model.model/launch are chosen"
        " via `run_atpg -tf broadside|los` instead of set_option, so there is"
        " one mechanism for switching to transition-fault ATPG, not two."
        " atpg.tool is validated on load but nothing in the runner currently"
        " branches on its value (native SAT always runs) -- exposing it here"
        " would imply a control that does not exist yet."
        " atpg.mode and simulation.verify_tool each currently accept exactly"
        " one value (comb; iverilog -- Verilator is explicitly not supported),"
        " so there is no real choice to make."
        " atpg.output is a rarely-produced internal fallback path, not a"
        " normal ATPG deliverable.",
        "",
        "set_option atpg.sat_ceiling_seconds 600\n"
        "set_option atpg.compaction dynamic\n"
        "set_option simulation.verify true",
    ),
    "unset_option": CommandHelp(
        "Options",
        "unset_option KEY",
        "Remove a persistent option override",
    ),
    "show_config": CommandHelp(
        "Options",
        "show_config",
        "Show current option overrides",
    ),
    "save_session": CommandHelp(
        "Session",
        "save_session",
        "Validate and checkpoint the session",
    ),
    "load_session": CommandHelp(
        "Session",
        "load_session TOP",
        "Load saved project definition",
        "Restores project identity and options without trusting derived run state.",
    ),
    "resume": CommandHelp(
        "Session",
        "resume TOP",
        "Resume validated project state",
        "Reloads available synthesis, scan, check, and campaign state.",
    ),
    "clean": CommandHelp(
        "Session",
        "clean",
        "Remove campaign database state",
        "Preserves manifests, session, logs, netlists, and other project artifacts.",
    ),
    "reset": CommandHelp(
        "Session",
        "reset",
        "Clear the in-memory project",
    ),
    "help": CommandHelp(
        "Shell",
        "help [COMMAND]",
        "Show command help",
    ),
    "quit": CommandHelp(
        "Shell",
        "quit",
        "Exit the interactive shell",
    ),
    "exit": CommandHelp(
        "Shell",
        "exit",
        "Exit the interactive shell",
    ),
}


CATEGORY_ORDER = (
    "Project",
    "Test Mode",
    "Test Point",
    "Scan",
    "Run",
    "Look around",
    "Output",
    "Defect tables",
    "Options",
    "Session",
    "Shell",
)


def _is_tty() -> bool:
    return hasattr(sys.stdout, "isatty") and sys.stdout.isatty()


def _make_console() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    tty = _is_tty()
    try:
        width = shutil.get_terminal_size().columns if tty else 9999
    except Exception:
        width = 88
    return Console(file=buf, highlight=False, force_terminal=tty, width=width), buf


def _usage_text(usage: str) -> Text:
    """Bold command name, dim flags/args."""
    parts = usage.split(" ", 1)
    t = Text(parts[0], style="bold")
    if len(parts) > 1:
        t.append(" " + parts[1], style="dim")
    return t


def render_help_overview() -> str:
    console, buf = _make_console()

    console.print(Text("faultflow", style="bold"))
    console.print()

    for category in CATEGORY_ORDER:
        entries = [item for item in COMMAND_HELP.values() if item.category == category]
        if not entries:
            continue

        console.print(Text("  " + category, style="bold cyan"))

        tbl = Table(box=None, show_header=False, padding=(0, 2, 0, 4), show_edge=False)
        tbl.add_column(no_wrap=True)
        tbl.add_column()
        for item in entries:
            tbl.add_row(_usage_text(item.usage), Text(item.summary, style="dim"))
        console.print(tbl)
        console.print()

    # The exact literal substring must survive for the test assertion.
    footer = Text('  Use "', style="dim")
    footer.append("help <command>", style="bold")
    footer.append('" for details.', style="dim")
    console.print(footer)
    return buf.getvalue()


def render_command_matches(pattern: str) -> str | None:
    """Render a flat table of commands whose names match a glob pattern.

    Returns None when nothing matches so the caller can raise. Used by
    ``help <glob>`` (e.g. ``help re*`` lists every command starting with re).
    """
    names = sorted(fnmatch.filter(COMMAND_HELP.keys(), pattern))
    if not names:
        return None
    console, buf = _make_console()

    console.print(Text(f'commands matching "{pattern}"', style="bold"))
    console.print()

    tbl = Table(box=None, show_header=False, padding=(0, 2, 0, 4), show_edge=False)
    tbl.add_column(no_wrap=True)
    tbl.add_column()
    for name in names:
        item = COMMAND_HELP[name]
        tbl.add_row(_usage_text(item.usage), Text(item.summary, style="dim"))
    console.print(tbl)
    return buf.getvalue()


def render_command_help(command: str) -> str:
    item = COMMAND_HELP[command]
    console, buf = _make_console()

    # Header — must start with bare command name (test: text.startswith("add_scan"))
    header = Text(command, style="bold bright_white")
    header.append("  ")
    header.append(item.summary, style="dim")
    console.print(header)
    console.print()

    # Usage: prefix dim, args bold — use Text to avoid markup parsing of [] in usage
    usage_line = Text()
    usage_line.append("Usage: ", style="dim")
    usage_line.append(item.usage, style="bold")
    console.print(usage_line)

    if item.details:
        console.print()
        console.print(Text("  " + item.details))

    if item.requires:
        console.print()
        console.print(Text("Requires:", style="dim"))
        console.print(Text("  " + item.requires))

    if item.example:
        console.print()
        console.print(Text("Example:", style="dim"))
        for line in item.example.split("\n"):
            t = Text("  ")
            t.append(line, style="bold green")
            console.print(t)

    return buf.getvalue()
