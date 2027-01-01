# The Tcl shell

faultflow's primary interface is an interactive, **Tcl-based command shell** that
holds a live project session. Load a netlist, synthesize, insert scan, run ATPG,
insert test points, and publish netlists step by step — or drive the whole flow
from a script. A batch CLI covering the same core operations also exists, for
scripted, one-shot runs where a live session isn't needed; see
[Running without the shell](running_without_shell.md).

## Starting the shell

```bash
python3 ff.py shell                 # interactive REPL
python3 ff.py shell -c config.ofs   # preload a project config
python3 ff.py shell -f flow.tcl     # run a script, then exit
```

| Flag | Default | Meaning |
|---|---|---|
| `-f`, `--file PATH` | — | Execute a Tcl script non-interactively, then exit |
| `-c`, `--config PATH` | — | Preload a project config (requires `[design] top`); auto-runs `read_netlist` and `use_lib_cells` |
| `--out PATH` | `output` | Output root directory |
| `--verbose` | off | DEBUG logging with timestamps; expands result rendering to show Details/Artifacts/Metrics/Warnings |

## The REPL

- The prompt starts bare (`faultflow> `) and grows to show the loaded design and
  PDK profile as session state accumulates: `faultflow[c17]> ` once a design is
  loaded, `faultflow[c17:sky130]> ` once a PDK is also selected.
- Multi-line input is supported (continuation lines show `... `); exit with `quit`,
  `exit`, or EOF (Ctrl-D).
- Tab-completes command names; arrow-key history persists to `~/.faultflow_history`
  (1000 lines).
- The shell is a **full Tcl interpreter** — `set`, `proc`, `foreach`, `if`, `catch`,
  `dict get`, `source`, `puts`, and namespaces all work. Every faultflow command
  returns a **Tcl dict** (`status` / `command` / `message` / `artifacts` /
  `metrics` / `warnings`), so scripts can do `[dict get $result message]`.
  `set_option`'s worker count is also mirrored to the Tcl global `$WORKERS`.
- Any line that isn't a known faultflow command is passed through to the
  underlying OS shell — so `ls`, `cat`, or `yosys` work directly at the prompt.
- Errors render with actionable `Next:` hints keyed off the specific error.

## Session lifecycle

```mermaid
flowchart LR
    A["read_netlist / load_json"] --> B[use_lib_cells]
    B --> C[synth]
    C --> D{scan design?}
    D -- yes --> E[add_scan] --> F[check_scan] --> G[run_atpg]
    D -- no --> G
    G --> H["status / report"]
    H --> I[write_netlist]
```

## Command reference

Commands use Tcl single-dash flags (`-chains 4`) and are grouped by category, as
shown by `help`. Run `help <command>` for the live version of this reference, or
`help <glob>` (e.g. `help re*`) to list matching commands.

### Project

| Command | Summary |
|---|---|
| `read_netlist PATH -top MODULE` | Load Verilog or Yosys JSON (Verilog is synthesized later by `synth`). No design may already be loaded. |
| `load_json PATH -top MODULE` | Load an already-synthesized Yosys JSON directly, skipping `synth` (rejects Verilog). Mainly for resuming from a previously synthesized netlist. |
| `use_lib_cells PROFILE` | Select the PDK profile: `sky130`, `osu035`, or `<pdk>/<library>` of an installed PDK, with `+<library>` for each further library the design instantiates cells of (`sky130A/sky130_fd_sc_hd+sky130_fd_sc_hvl`) |
| `synth` | Synthesize loaded Verilog with Yosys. On already-synthesized JSON, validates and returns `already_synthesized`. |
| `add_clock PORT [-off 0\|1] [-mhz N]` | Declare a scan clock; `-mhz` is its functional speed, for a transition pattern's launch and capture; `-off` sets its off level, where it idles between pulses (`0`, the default: idles low and pulses high; `1`: idles high and pulses low). A design with more than one scan clock must declare each before `add_scan`, which records the off levels. Re-declaring a port replaces its entry. |
| `report_clocks` | List declared scan clocks (port + off level) |
| `add_blackbox INSTANCE` | Model an instance as a test boundary: its inputs become observable (pseudo-PO), its outputs controllable (pseudo-PI). The instance itself is not simulated. Repeat calls accumulate; a duplicate is ignored. |
| `report_blackbox` | List blackboxed instances |
| `list_memories -top NAME -spec PATH [-pattern GLOB ...]` | List the memory macro instances an MBIST insertion file names, with their pins and an entry to paste ([MBIST insertion](mbist.md)) |
| `mbist_insert -top NAME -spec PATH [-out DIR] [-config OFS] [-scan_tap]` | Insert MBIST into the design's RTL in place of the configured memories; with `-config`, synthesize it and write its `.ofs` ([MBIST insertion](mbist.md)) |
| `check_cells [-allow PATTERN]...` | Audit every netlist cell type against the selected PDK cell map; report total/uncovered/memory-like types. Report-only — never aborts the session. `-allow` (repeatable) treats a cell-type glob as an intentional blackbox. |
| `check_tools` | List the outside programs FaultFlow runs: where each is, its version, and what needs it. `set_option tools.<name> PATH` names one ([`[tools]`](configuration.md#tools)); a script can catch a missing one by its error code, `FAULTFLOW TOOL MISSING <name>` |

| `build_cell_defects ?-pdk NAME -library NAME? ...` | Build, or continue, a library's [cell defect tables](cell_defects.md) at one spec |
| `check_cell_defects FOLDER` | Check a folder of tables is whole |
| `report_cell_defects ?FOLDER?` | List the tables there are |
| `compare_cell_defects A B` | Compare two folders of tables, row by row |
| `cell_map -liberty PATH -out PATH [-report PATH]` | Write a library's cell map from its Liberty |
| `insert_tap -top NAME -source PATH ... -reset PORT -tck_max_mhz N [-control PORT=VALUE ...] [-boundary_scan] ...` | Put a JTAG TAP into a chip's RTL, with static controls behind it, a boundary-scan register, or both ([`insert-tap`](running_without_shell.md#insert-tap)) |

### Hierarchy

| Command | Summary |
|---|---|
| `project_create -project PATH -top NAME -rtl PATH [-config OFS] [-hold PORT=0\|1 ...]` | Start an SoC project: its glue |
| `project_add_block -project PATH -block NAME -instance INST [-top MODULE] [-config OFS]` | Add a scanned block |
| `project_channels -project PATH -in N -out M` | Share SoC pins between the compressed blocks' channels (`-remove`: pins of each block's own) |
| `project_test_access -project PATH -control PORT ... -reset PORT -tck_max_mhz N` | Put the SoC's static test inputs behind a TAP (`-remove`: pins) |
| `project ?run\|retarget\|write_patterns? -project PATH ...` | Test the SoC, retarget a block's patterns, or write the SoC's as STIL ([`project`](running_without_shell.md#project)) |

See [Placing test logic in the hierarchy](hierarchy.md).

### Test mode

| Command | Summary |
|---|---|
| `wrap [-clock PORT] [-exclude GLOBS] [-intest PIN] [-extest PIN] [-o PATH]` | Put the IEEE 1500 wrapper on the boundary ports, as `ff.py wrap` does: a boundary cell of three sky130 cells on every data input and output bit, and the two mode pins (default `wbr_intest`, `wbr_extest`). Clocks, asynchronous clears and presets, and the bits `-exclude` names stay unwrapped. The flops run on `-clock` (default: the design's one clock). The wrapped netlist becomes the active design; scan insertion state is cleared. |
| `set_testmode functional\|intest\|extest` | Select the mode a scan test (`run_atpg -scan`) holds the wrapper's mode pins in. `intest` tests the core, its surroundings unknown; `extest` tests the boundary cells and the ports around the core, the core a blackbox and the wrapper chains alone shifting. EXTEST is a campaign of its own; switching between `functional` and `intest` needs a clean workspace. INTEST and EXTEST need the wrapper (`wrap`, then `add_scan`). |
| `report_testmode` | Show the current wrapper test mode |

### Test point

| Command | Summary |
|---|---|
| `add_tp [-m METRIC] [-t THRESHOLD] [-n MAX_POINTS]` | Insert test points via OpenTestability, re-run ATPG on the resulting netlist, and print a Baseline / +TP / Δ comparison table. The TPI netlist becomes the active version. Defaults: metric `scoap`, threshold `50`, max points `10`. Requires a completed `sim`/ATPG campaign and OpenTestability (`set_option tools.opentest PATH` if it isn't on `PATH`). |
| `reject_tp` | Revert the last test-point iteration (restore the previous netlist). Cannot go past the original baseline. |

See [Test-point insertion](testpoints.md) for the full workflow.

### Scan

| Command | Summary |
|---|---|
| `add_scan -chains N [-max_length N] [-SI NAME] [-SO NAME] [-SE NAME] [-dry_run]` | Insert and stitch generic `$scanff_faultflow` chains. `-chains` is required. Does not run checking or techmap. `-dry_run` previews the plan without inserting. |
| `check_scan [-structural]` | Structural + normal-mode equivalence checks on the current scan insertion, including that every scan flop's async clear and preset is held inactive during shift (`[scan] shift_controls`). `-structural` runs the structural checks only. |

| `scan_compress [-channels N] [-ring_width N] [-warmup N] [-channel_port NAME] [-bypass on\|off] [-bypass_port NAME]` | Put a decompressor in front of the scan chains. Needs `check_scan`. The flags are kept as `compression.*` options |
| `scan_compact [-channels N] [-channel_port NAME] [-bypass on\|off]` | Put a compactor behind the scan chains (`compaction.*`) |

### Run

| Command | Summary |
|---|---|
| `run_atpg [-sa] [-scan [-bypass]] [-tf broadside\|los] [-serial_ref] [-max ROUNDS] [-target PERCENT] [-export-patterns PATH]` | Run native SAT ATPG. Combinational stuck-at by default; `-sa` is an accepted no-op (stuck-at is already the default). `-scan` runs scan-protocol ATPG (needs a fresh `add_scan` + `check_scan`), with `-bypass` through the [compression bypass](configuration.md#bypass), a campaign of its own. `-tf broadside` or `-tf los` switches to transition-fault ATPG (`los` is scan-only). With `-scan`, `-sa -tf broadside` makes [one pattern set for both fault models](configuration.md#one-pattern-set-for-both-fault-models). `-serial_ref` runs isolated serial-reference diagnostics without updating production coverage. `-export-patterns PATH` writes scan pattern JSON (input to `write_patterns`): with `[atpg] compaction`, the patterns it kept. |
| `run_jtag [-program PATH] [-verify] [-force] [-threads N] [-export PATH]` | Grade the scan campaign's faults with a JTAG network-integrity program played through the TAP (needs `run_atpg -scan` first); the batch CLI's `jtag`. The credit is reported beside the scan coverage. |
| `run_wsp [-program PATH] [-force] [-threads N] [-export PATH]` | Grade the faults the scan test left to an IEEE 1500 WSP (`wrap -control wsp`) with its integrity program -- warptap's, built from the wrapper's ICL, or the `warptap-wsp-program` file `-program` names; `-export` writes the program played (needs `run_atpg -scan` first); the batch CLI's `wsp`. The credit is reported beside the scan coverage. |
| `status [-scan [-bypass]]` | Show coverage, classification, terminal reason, and timing. `-scan` reads the scan campaign, `-scan -bypass` the one run through the compression bypass. |
| `report` | Regenerate the unified report (`report.rpt`) |
| `rule_check [-strict] [-advisory]` | Run the DFT structural rules; a blocking violation is an error |
| `shell_coverage -patterns PATH [-o PATH]` | Grade the decompressor's and compactor's own faults by exported patterns |
| `new_pattern -fault ID`, `list_new_patterns`, `drop_new_pattern N` | Make patterns for faults you name, or take them from a file (`-patterns`): they [wait](running_without_shell.md#new-pattern-and-commit-patterns) |
| `commit_patterns [-dry_run] [-keep_all]` | Put them into the scan campaign: fault simulation again, and the patterns no longer needed dropped |

### Look around

See what is in the netlist, without opening it. A cell goes by a short name, `C12` for a gate or
`FF7` for a flip-flop (see [`cell_names`](outputs.md#faultflowsqlite)), or by the netlist's own,
and so does a pin: `C12/Y`. A net, a port bit, a fault's number and a fault site key do as well.
Write a bus bit in braces, `{data[3]}`, since Tcl runs what brackets hold.

| Command | What it does |
|---|---|
| `show_cell PLACE` | A cell's type, block, scan chain, and each pin's role, net and other end. `show_cell TAP` sums up a test block |
| `show_chain [CHAIN]` | A scan chain's flops in shift order (`chain0`, or `wchain0` for a wrapper chain); without a name, the chains |
| `get_fan_in PLACE [-depth N] [-all]` | What drives it, `N` cells back (1 by default), or back to the ends |
| `get_fan_out PLACE [-depth N] [-all]` | What it drives |
| `trace_root PLACE` | Only where it starts: ports, flops, constants, blackboxes |
| `trace_path FROM TO [-max N]` | The cells between two places, shortest path first |
| `list_faults [-status S] [-type T] [-at GLOB]` | The latest campaign's faults (`-campaign` picks another), 50 unless `-limit` says more |
| `show_fault ID` | One fault: its place, status, exclusion, and the vector that first found it |
| `write_vcd -fault ID [-o PATH]` | Write a [waveform](running_without_shell.md#write-vcd-and-view-wave) of the first exported pattern that shows the fault: the good chip beside the faulty one. Or `-node C12/Y -sa0`, or a pattern alone, `-pattern 17`. `-new` makes a pattern for the fault |
| `view_wave -fault ID` | Write it, and open it in GTKWave or Surfer |
| `show_block -fault ID [-pattern N]` | [Why patterns miss a fault](running_without_shell.md#show-block): where its effect stops in one, or what stops it most over all |
| `diagnose -fail_log PATH` | [Which fault explains](running_without_shell.md#diagnose-and-write-fail-log) what a tester, or `write_testbench`'s testbench, saw fail |
| `write_fail_log -fault ID [-o PATH]` | The fail log a chip with that fault would give |

A trace stops at a flop, a latch, a port, a constant and a blackbox. `-through_ffs` goes on past
flops and latches by their data, enable, clear and preset pins, never by the clock or the scan
path. A test block FaultFlow added (`TAP`, `DEC`, ...) is one box in a trace; `-expand TAP` looks
inside. `-chip` works on the composed chip, its decompressor and compactor included, and `-json`
gives the result as JSON.

### Output

| Command | Summary |
|---|---|
| `write_netlist [-scan] [-techmap\|-notech] [-o PATH] [-verify]` | Publish a functional or scanned netlist. `-scan` writes generic scan Verilog; `-techmap` binds physical scan cells. `-verify` (requires `-scan -techmap`) fault-free-simulates the written techmapped netlist against the generic scan design over the scan vectors and fails if their outputs diverge — catching a broken or drifted physical-cell binding at write time. |
| `write_patterns -patterns PATH -o PATH [-no_overlap] [-split] [-no_chain_test] [-overwrite TRUE\|FALSE] [-append]` | Write the scan patterns `run_atpg -export-patterns` wrote as STIL (IEEE 1450): the cycles a tester applies to the chip, the scanned netlist or the one scan compression or compaction composed, each load also unloading the pattern before (`-no_overlap`: each pattern alone). `-split`: a file per kind of pattern, of a run for both fault models. See [`write-patterns`](running_without_shell.md#write-patterns). No WGL. |
| `write_testbench -patterns PATH -o tb.v [-pattern N] [-no_overlap] [-no_chain_test] [-overwrite TRUE\|FALSE] [-append]` | Write the same cycles as a [Verilog testbench](running_without_shell.md#write-testbench), with a script that runs it in Icarus Verilog |
| `write_cnf -site NAME -type sa0\|sa1 -o PATH` | Write the CNF native ATPG solves for one fault of the combinational campaign as DIMACS, and its variable map as `PATH.json`. See [`write-cnf`](running_without_shell.md#write-cnf). |

### Options

| Command | Summary |
|---|---|
| `WORKERS ?N?` | Get (no argument) or set the parallel SAT-ATPG worker count. Default `1` (serial); each worker runs one C++ solver call, so wall-clock scales roughly `1/N`. Falls back to serial with a warning on platforms without `fork` (native Windows). |
| `set_option KEY VALUE` | Set a persistent flow option — see the full key table below |
| `unset_option KEY` | Remove an option override |
| `show_config` | Show project state and current option overrides |

**`set_option` keys** (validated; an unrecognized key is rejected):

| Key | Meaning |
|---|---|
| `atpg.max_rounds` | Maximum progressive ATPG rounds (positive integer) |
| `atpg.sat_conflict_schedule` | Comma list of escalating per-fault CaDiCaL conflict caps (default `10000,100000,1000000`): a run gives the same patterns under any load. Empty selects the wall-clock schedule |
| `atpg.sat_ceiling_seconds` | With `sat_conflict_schedule`, the wall-clock backstop per solve in seconds (positive integer, default 300) |
| `atpg.sat_timeout_schedule` | The wall-clock schedule (load-dependent): comma list of escalating per-fault timeouts, e.g. `2,10,60`. Setting it, or `atpg.sat_conflict_limit`, selects the wall clock; beside a non-empty `atpg.sat_conflict_schedule` it is refused |
| `atpg.sat_conflict_limit` | With the wall-clock schedule, the CaDiCaL conflict limit of every tier (positive integer) |
| `atpg.sat_timeout_seconds` | Fixed per-fault SAT timeout in seconds when `sat_timeout_schedule` is empty, and `write_cnf`'s solve timeout (positive integer) |
| `atpg.random_vectors` | Random-fill vector budget per round (non-negative integer; `0` = no random phase) |
| `atpg.random_stop_coverage` | Stop random fill and switch to SAT once coverage reaches this percent (`0`–`100`; `0` = always grade the full random budget) |
| `atpg.workers` | Parallel SAT worker processes (positive integer); prefer the `WORKERS` command |
| `atpg.easy_fault_reserve` | Easy/hard worker split, only applied when `workers >= 4` (non-negative integer) |
| `atpg.incremental_sat` | Enable incremental-SAT (IFC) solving (bool) |
| `atpg.preflight` | Enable OpenTestability structural reconvergence pre-ordering (bool) |
| `fault_model.collapsing` | Enable/disable fault collapsing for this session (bool) |
| `fault_model.include_clock_faults` | Count clock-net faults in the denominator (bool) |
| `fault_model.include_reset_faults` | Grade async reset/set-tree faults via implication instead of excluding them (bool); fingerprinted, so toggling it forces a fresh campaign |
| `report.threshold` | Target coverage percent |
| `simulation.sim_threads` | Fault-grading worker threads (non-negative integer; `0` = auto) |
| `simulation.unsupported_cells` | `fail` or `blackbox` |
| `scan.*`, `compression.*`, `compaction.*`, `wrap.*`, `jtag.*`, `wsp.*`, `testpoint.*` | Every key of those sections of [Configuration](configuration.md), checked as in an `.ofs` |

### Session

| Command | Summary |
|---|---|
| `save_session` | Validate and checkpoint the session to `output/<top>/.faultflow/session.json` |
| `load_session TOP` | Restore project identity and options only — not derived run state |
| `resume TOP` | Reload full validated state (synth / scan / check / campaign) |
| `clean` | Remove campaign database state; keeps manifests, session, logs, and netlists |
| `reset` | Clear the in-memory project |

### Shell

| Command | Summary |
|---|---|
| `help [COMMAND\|GLOB]` | Overview (no argument), single-command detail, or glob-matched list |
| `quit` / `exit` | Exit the shell |

## A scripted flow

Because `shell -f` executes a script non-interactively, a complete campaign can be
captured as a Tcl file. For example, `flow.tcl`:

```tcl
# flow.tcl — synthesize, scan-insert, and run scan ATPG for serial_adder
read_netlist examples/serial_adder.v -top serial_adder
use_lib_cells sky130
synth

add_scan -chains 4 -SI scan_in -SO scan_out -SE scan_en
check_scan

run_atpg -sa -scan -max 20 -target 95
status -scan
report

write_netlist -scan -techmap -o output/serial_adder/serial_adder_scan.v
```

Run it with:

```bash
python3 ff.py shell -f flow.tcl
```

## The `flowscripts/` directory

The repository ships runnable `.tcl` recipes under `flowscripts/`, each driven by a
`proc` that takes `key value` arguments — edit the `CONFIGURATION` block at the
bottom of the file, or `source` it and call the `proc` directly:

| Script | Flow |
|---|---|
| `flat_atpg.tcl` | Flat-netlist stuck-at ATPG — no scan or wrapper. Leaf blocks, or characterizing a design before adding scan. |
| `scan.tcl` | Scan insertion (with `wrap 1`, the IEEE 1500 wrapper first) and its checks. |
| `core_atpg.tcl` | One block wrapped, scanned and INTEST-graded in a single flow. |
| `intest.tcl` | IEEE 1500 INTEST of a wrapped, scanned block, from its saved session. |
| `extest.tcl` | IEEE 1500 EXTEST of a wrapped, scanned block, from its saved session. |

The SoC around several wrapped blocks is `ff.py project` (see
[Running without the shell](running_without_shell.md#project)); it has no shell
equivalent.

See [Flow recipes](examples.md) for a walkthrough of the two most common flows.

## The Yosys synthesis script

faultflow's other "scripting" surface is the **locked Yosys synthesis script**,
`YOSYS_TEMPLATE` in `faultflow/runner/runner.py`. It is rendered per run into
`output/<top>/.faultflow/generated_scripts/yosys_synth.tcl` and executed with
`yosys -s` (a Yosys script, not Tcl, so it is shown unhighlighted):

```text
read_liberty -lib -setattr faultflow_liberty_cell <each library's Liberty>
read_verilog -sv <verilog>
hierarchy -check -top <top>
proc
flatten
opt_expr
opt_clean
synth -top <top>
dfflibmap -liberty <liberty> -dont_use <cell> ...
abc -liberty <liberty> -dont_use <cell> ...
delete t:$scopeinfo
delete =A:faultflow_liberty_cell
clean
write_json <top>.json
write_verilog <top>_gate.v
```

The Liberty files are read as cells first, so the design may instantiate library cells
(of `[design] extra_libraries` too) and a gate-level netlist synthesizes as it is; the
cell modules are deleted again before the netlists are written. The design's own
logic and flops map onto `[design] liberty` alone, never onto a cell its map doesn't
model (`-dont_use`).

One synthesis run emits both `write_json` (consumed by the C++ core) and
`write_verilog` (used by the optional iverilog verification gate). The script is
intentionally fixed so the same netlist is used everywhere, with no drift between
the graded netlist and the verified one.
