# Configuration reference

faultflow is configured with an **INI-style** file conventionally named
`config.ofs` and passed with `-c`. It is parsed with Python's `configparser`. The
top module always comes from `--top` on the command line, not from the file.

Booleans accept `true/false`, `1/0`, `yes/no`, or `on/off`.

The canonical, fully-commented template is
[`config.ofs.example`](https://github.com/ranaumarnadeem/faultflow/blob/main/config.ofs.example).
Copy it and edit:

```bash
cp config.ofs.example config.ofs
```

```{note}
The OpenTestability **oracle** mode (`faultflow run -c ot.ofs`) reads a small,
differently-shaped handoff file, not this schema — see "OpenTestability — test-
point insertion" under [External tools](../external_tools.md).
```

## A complete example

```ini
[design]
netlist   = tests/benchmarks/iscas85/c17.v
top       = c17
cell_lib  = cells/sky130/sky130_fd_sc_hd.json
liberty   = cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib
yosys_ver = 0.61+129

[fault_model]
model                = stuck_at
launch               = loc
collapsing           = false
include_clock_faults = false
include_reset_faults = false

[simulation]
unsupported_cells = fail
verify            = false
verify_tool       = iverilog
verilog_models    = cells/sky130/sky130_fd_sc_hd.v

[atpg]
tool                  = native
mode                  = comb
output                = patterns.test
random_vectors        = 64
sat_conflict_schedule = 10000,100000,1000000
max_rounds            = 20
compaction            = reverse

[report]
output    = coverage.rpt
threshold = 95.0

[scan]
chains      = 1
scan_in     = scan_in
scan_out    = scan_out
scan_enable = scan_en
run_techmap = true
```

## `[design]`

| Key | Default | Meaning |
|---|---|---|
| `netlist` | `design.json` | Input Yosys JSON or Verilog netlist |
| `pdk`, `std_cell_library` | — | The PDK and its standard-cell library the design is on, e.g. `sky130A` and `sky130_fd_sc_hs` (any Sky130 library: `sky130_fd_sc_hd`, `_hdll`, `_hs`, `_ms`, `_ls`, `_lp`, `_hvl`), `gf180mcuD` and `gf180mcu_fd_sc_mcu7t5v0` (or `_mcu9t5v0`), or `ihp-sg13g2` and `sg13g2_stdcell`. The Liberty, the Verilog models and the cell map then come from the PDK (see below) unless `liberty`, `verilog_models` or `cell_lib` name them |
| `pdk_root` | `$PDK_ROOT`, else `~/.ciel` | Where the PDK is installed, in the open_pdks layout (`<root>/<pdk>/libs.ref/<library>/...`), as ciel installs it |
| `corner` | the nominal one | The Liberty corner synthesis maps to (`tt_025C_1v80`, ...); the cell functions don't depend on it |
| `extra_libraries` | — | Comma-separated further libraries of the same PDK whose cells the design instantiates, e.g. `sky130_fd_sc_hvl` beside `sky130_fd_sc_hd` (see below). Each is read at its own nominal corner |
| `dont_use` | — | Comma-separated cells (globs) synthesis must not use, beside those the library's cell map doesn't model |
| `cell_lib` | `cells/sky130/sky130_fd_sc_hd.json` | JSON cell map consumed by the C++ core |
| `liberty` | Sky130 HD `.lib` | Liberty file — used by **Yosys only** |
| `verilog_models` | — | Behavioral cell models for the iverilog gate (falls back to `[simulation] verilog_models`) |
| `yosys_ver` | `""` | Yosys version string, recorded in the fingerprint |
| `output_root` | `output` | Where the campaign's outputs go: `<output_root>/<top>`. The `.ofs` `mbist-insert -c` writes sets its own, so the inserted chip (same top) doesn't share the original's |

```{note}
The cell map and Liberty must be a matched pair for the same PDK. The two shipped pairs
are: **Sky130 HD** — `cell_lib = cells/sky130/sky130_fd_sc_hd.json`,
`liberty = cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib`; and **OSU035** —
`cell_lib = cells/osu/osu035.json`, `liberty = cells/osu/osu035_stdcells.lib`.
```

With `pdk` and `std_cell_library` the pair is made for you. FaultFlow reads the
library's Liberty at the corner, generates its cell map from it (as `ff.py cell-map`
does; cached in `$XDG_CACHE_HOME/faultflow/pdk`, by the Liberty's hash) and joins its
`primitives.v` and cell models into one file for iverilog. Synthesis (`dfflibmap`,
`abc`) is told not to use any cell the map doesn't model -- latches, tristates,
functions the engine has no gate type for -- so a synthesized
netlist only holds cells FaultFlow simulates. The cells FaultFlow adds itself (scan
flops, the IEEE 1500 wrapper and its WSP, the gates stitching folds an enable into)
are the library's too. Install a PDK with ciel, e.g.

```bash
ciel fetch --pdk-family sky130 -l all <open_pdks version>    # or gf180mcu, ihp-sg13
```

then `ciel enable` it, or point `pdk_root` at its version directory.

A netlist may instantiate library cells by hand, and a gate-level Verilog netlist
synthesizes as it is: synthesis reads every library's Liberty as cells before the
design. `extra_libraries` adds the cells of more libraries of the PDK, as a Caravel user
project instantiates hvl level shifters, isolation cells and 3.3 V flops beside its hd
logic:

```ini
[design]
pdk = sky130A
std_cell_library = sky130_fd_sc_hd
extra_libraries = sky130_fd_sc_hvl
```

Synthesis still maps the design's own logic and flops onto `std_cell_library` alone;
the extra libraries' cells are those the design names. One cell map and one models
file cover all the libraries (a cell two of them both name is refused). Scan
insertion scans each flop with a scan flop of its own library (hvl's `sdfxtp`,
`sdfrtp`, `sdfstp`, its own gates for an enable), on chains of that library alone, so
`[scan] chains` must be at least the number of clock domains times the libraries
with flops in each. A flop whose library has no scan flop of its shape stays out of
scan (`no_library_scan_cell`). The cells FaultFlow adds itself (the wrapper, the
decompressor, the compactor) are `std_cell_library`'s.

Every synthesis FaultFlow runs reads the libraries this way: the design's, the SoC
glue's (`ff.py project`), mbist-insert's (with `-c`, from that `.ofs`'s `[design]`
libraries) and the decompressor's and compactor's, each mapping only onto
`std_cell_library` and never onto a cell its map doesn't model.

## `[fault_model]`

| Key | Allowed values | Default | Meaning |
|---|---|---|---|
| `model` (alias `type`) | `stuck_at`, `transition`, `stuck_at,transition` | `stuck_at` | Fault model. `model` is preferred; `type` is a back-compat alias. Both, in either order, make one pattern set for the two (see [One pattern set for both fault models](#one-pattern-set-for-both-fault-models)) |
| `launch` | `loc`, `los` | `loc` | Transition launch style for **scan** transition ATPG. `los` (launch-on-shift) is supported for the scan flow only; combinational broadside transition rejects `los`. LOS rests on assumptions faultflow doesn't check (see [How far to trust launch-on-shift](../getting_started/concepts.md#how-far-to-trust-launch-on-shift)); use `loc` for the number you sign off on |
| `collapsing` | bool | `true` (see note) | Enable equivalence-only fault collapsing — never dominance, so coverage is provably unchanged (see [Collapsing rules](../collapsing_rules.md)). `transition` + `collapsing=true` is an error; in a run for both models it applies to the stuck-at faults alone |
| `include_clock_faults` | bool | `false` | Count clock-net faults in the denominator |
| `include_reset_faults` | bool | `false` | Grade async reset/set-tree faults via implication instead of excluding them. In a scan test a pattern may then set a reset input active, in the capture only: the input stays inactive while the chains shift (`shift_pi_values` in exported patterns). Fingerprinted — toggling it forces a fresh campaign |
| `possible_credit` | 0 to 100 | `50` | With `[simulation] engine = x`: the coverage credit, in percent of a detection, of a fault only possibly detected (see below). Changes the percentages only, never a fault's status, so it is not fingerprinted |

```{important}
`collapsing` defaults to **true** (on) when the key is omitted entirely.
`config.ofs.example` and every shipped example config set it to `false`
explicitly, so out-of-the-box runs have collapsing **off** — but deleting that
line rather than setting it turns collapsing back on.
```

### One pattern set for both fault models

```ini
[fault_model]
model  = stuck_at,transition
launch = loc
```

`sim --scan` then makes one scan test for both, with fewer patterns than a stuck-at and
a transition run need between them, and loses no fault either would detect:

1. transition ATPG, as a transition run's;
2. its patterns are graded for the stuck-at faults;
3. stuck-at ATPG on what is left. Each test it finds is first tried with a launch clock
   added, so that it can serve both models, and kept with its single capture when the
   extra clock hides the fault;
4. the patterns of both are compacted together: one goes only if neither model needs it.
   With `[atpg] compaction = dynamic`, patterns with a launch merge with each other, and
   the ones without with each other; then the patterns the others make spare are
   dropped.

So the set has two kinds of pattern. A `two_clock` pattern is load, launch, capture,
unload, and tests both models. A `one_clock` pattern is load, capture, unload, and is
there only for stuck-at faults no `two_clock` pattern shows. Stuck-at coverage needs both
kinds; transition coverage needs the `two_clock` ones alone.

Each model keeps a campaign and a report of its own, and a summary covers the two
([Outputs](outputs.md#coverage_summaryrpt)). `--export-patterns` writes one file, each
pattern with the `models` it is for, and
[`write-patterns`](running_without_shell.md#write-patterns) one STIL file with a pattern
block per kind, or with `--split` a file per kind.

It covers plain scan runs, launch on capture, on the two-valued engine. A run with launch
on shift, scan compression or response compaction, the compression bypass, INTEST or
EXTEST, blackboxes, non-scan cells, held inputs or `engine = x` is refused, and so is a
second run without `--clean`: these runs don't resume.

## `[simulation]`

| Key | Allowed values | Default | Meaning |
|---|---|---|---|
| `unsupported_cells` | `fail`, `blackbox` | `fail` | Policy when a cell is not in the cell map (see below) |
| `engine` | `two_valued`, `x` | `two_valued` | The simulation engine. `x` carries an unknown value as well as 0 and 1 (see below). Fingerprinted: a campaign never resumes across engines |
| `verify` | bool | `false` | Run the optional iverilog verification gate |
| `verify_tool` | `iverilog` | `iverilog` | Verification backend |
| `verify_use_power_pins` | bool | `false` | Drive `VPWR=1`/`VGND=0` and pass `-DUSE_POWER_PINS` in the generated testbench, for behavioral models that need it |
| `sim_threads` | int | `0` | Threads for parallel fault grading, the dominant ATPG cost. `0` = auto (`cpu_count - 2`, min 1, and at most the environment variable `FAULTFLOW_MAX_THREADS` when it is set, for a shared machine), `1` = serial, `N` = `N` threads. Coverage is bit-identical for any value — only wall-clock changes |
| `verilog_models` | — | Sky130 models | Behavioral cell models for verification |

```{admonition} Unsupported-cell policy
:class: important
With `fail` (the default), faultflow aborts immediately if the netlist contains any
cell not in the cell map — coverage is never reported on an unknown netlist. With
`blackbox`, a cell missing from the cell map (or mapped `unsupported`, like a latch)
has unknown outputs in every flow: its output nets get no fault sites and are
excluded from the denominator (`excluded_blackbox`), nothing their value reaches,
through gates or flops, is credited, and a fault only such a cell blocks (testable
were its outputs controllable and its inputs observable) is `blackbox_unresolved`,
never redundant. A scan run masks it like a `[blackbox]` instance whose
`output_value` is `x`, and refuses one whose output reaches a scan flop's clock,
scan-in, scan-enable or async set/reset. The report lists the cells
(`policy.unknown_cells`). There is no silent-skip option.
```

```{admonition} The X engine (engine = x)
:class: note
The default engine is two-valued: an `x` or `z` bit of the netlist reads as 0.
`engine = x` runs the X engine instead, which also carries an unknown value: an
`x` or `z` bit is unknown, and every cell computes exactly what its inputs
determine (a cell's output is known when every value of its unknown inputs
gives the same one). A fault is **detected** where the test shows a 0 against a
1 at an output. It is **possibly detected** (status `possible`) where the good
output is known but the faulty one is unknown, and no test shows it
definitely. Such a fault counts `[fault_model] possible_credit` percent of a
detection in both coverage percentages, 50% by default (the usual vendor
convention); the denominator is unchanged. Where the good output is unknown,
nothing is credited.

The X engine also models level-sensitive latches: transparent while enabled,
holding otherwise, powered up unknown (a combinational run grades each vector
from power-up, so a closed latch reads unknown). Its synthesis puts a design's
latches on the library's latch cells; a two-valued run treats a latch as a cell
it does not model (`unsupported_cells`).

It simulates combinational loops too: each loop is settled from its nets' last
values by two-phase ternary simulation, so a loop of gates that holds a value
(a cross-coupled NAND latch) keeps it, and one that does not settle (a ring
oscillator) reads unknown. A two-valued run refuses a netlist with a loop and
names its cells. SAT encodes a loop as it is and never proves a fault redundant
through one.

And it resolves tristate buses: one enabled driver gives the bus its value, two
that disagree or none give unknown. Its synthesis keeps a design's `1'bz`
drivers as the library's tristate buffers (a two-valued run's synthesis reads
`1'bz` as a don't-care, as it always did, and refuses a tristate cell; a bus
whose drivers it joins stops at a net with two drivers, which points to the X
engine).

SAT test generation follows the same rules: it looks for a test that detects a
fault definitely, and with none, for one that may (`POSSIBLE`); it proves a
fault redundant only when no value of the unknowns lets any test show it.
`engine = x` grades stuck-at and transition faults in combinational runs
(`ff.py sim`; `--ext` stuck-at) and in scan runs (`--scan`, `intest`, `extest`,
launch on capture or on shift, with compression and compaction). The iverilog
gate (`verify`) stays two-valued and refuses it.

A transition fault counts only when its launch is known: the good machine holds
the fault site at the old value in the launch frame and at the new value in the
capture frame. Where an unknown leaves either open -- a flop capturing an unknown
value at a launch-on-capture launch edge, say -- the edge may never happen and the
fault gets no credit, possible or definite. Given a known launch, the capture is
graded as a stuck-at is: definite, or possible where the faulty value is unknown.

In a scan run the X engine simulates what the two-valued flow masks by cone: a
blackbox output of unknown value (`[blackbox] output_value = x`, the default) and a
frozen non-scan flop are unknown, and the scan protocol powers every flop and
clock-gate latch up unknown. An observation point is then unknown in a pattern only
where an unknown value actually reaches it -- a held input, or a value the pattern
sets, may block it -- and the exported pattern leaves exactly those bits
don't-care. Through a compactor, a compacted bit is unknown when any chain bit it
folds in is. What stays as in a two-valued run: the check that no unknown value
reaches the scan path, the stuck-ats that would let one past the held inputs
(`blackbox_unresolved`), and the classification of a fault the view can't test
(`hold_unresolved`, `blackbox_unresolved`, redundant). A fault a test shows only for
some value of an unknown no scan test sets -- a latch's or loop's state, a floating
bus, an x bit -- is undetected, with the reason `unknown_unresolved` in the report;
it is not redundant, and not `blackbox_unresolved` unless a blackbox blocks it.
A latch or a loop the chains don't reach keeps what the load leaves in it: its
inputs change as the chains shift, so at the capture it may hold a known value.
The ATPG view powers it
up unknown at the capture, which can only hide a detection; a transition pattern's
expected unload is the capture after its launch (a latch the capture closes keeps
its launch value), and a transition fault the view only possibly detects is
credited only where the full scan protocol shows it (a delay fault leaves the load
alone, so the latch or loop holds the same value in the good and the faulty chip).
A delay fault acts from the launch edge: a loop or latch the launched flops would
change sees the slow net's old value until the capture. A stuck-at acts in the load
too, as on the chip, where it can change what a latch or loop holds -- an enable
stuck closed leaves it unknown, or the value it leaves shows the fault -- so a
stuck-at the view only possibly detects is decided by the full scan protocol
running the fault from power-up. A stuck-at on the scan path (what a scan flop's
clock, scan-in, scan enable, clear or preset reads, or what a non-scan flop reads)
keeps the fault-free load the ATPG view assumes. `ff.py jtag` and
`ff.py wsp`, which always run on the X engine, then read the netlist's `x`/`z`
bits as unknown too, as the scan campaign whose faults they grade did. The SoC chip number
(`ff.py project`), the wrapper's coverage by part, the autoMBIST categories and the
JTAG and WSP combined numbers count definite detections only.
```

## `[atpg]`

| Key | Allowed values | Default | Meaning |
|---|---|---|---|
| `tool` | `native`, `sat_atpg`, `quaigh` | `native` | ATPG backend. `native` is the built-in SAT ATPG |
| `mode` | `comb` | `comb` | Only combinational mode is supported |
| `output` | path | `patterns.test` | Fallback pattern file name (under `output/<top>/`). Not produced by a normal `sim`/`run_atpg` run — see [Outputs & reports](outputs.md) |
| `random_vectors` | int | `64` | Random vectors applied before targeted ATPG |
| `random_stop_coverage` | float | `85.0` | Stop grading further random vectors and switch to SAT once coverage reaches this percent — or once the full `random_vectors` budget is graded, whichever comes first. `0.0` disables the early switch |
| `max_rounds` | int | `20` | Maximum progressive ATPG rounds |
| `sat_conflict_schedule` | comma list | `10000,100000,1000000` | SAT abort limits: escalating per-fault CaDiCaL conflict caps, smallest first — a fault only escalates to the next cap when it aborts at the current one. Where a solve stops doesn't depend on machine load, so a run gives the same patterns every time. Empty selects the wall-clock schedule below |
| `sat_ceiling_seconds` | int | `300` | With `sat_conflict_schedule`, the wall-clock backstop per solve, only against a pathological solve. A solve it stops depends on load again, and the run warns that it may not reproduce |
| `sat_timeout_schedule` | comma list | `2,10,60` | The wall-clock schedule (load-dependent, so a run may not reproduce): escalating per-fault SAT timeout, smallest tier first. Setting it, or `sat_conflict_limit`, selects the wall clock; setting either beside `sat_conflict_schedule` is an error. Empty uses the fixed `sat_timeout_seconds` for every fault |
| `sat_conflict_limit` | int | `100000` | With the wall-clock schedule, the CaDiCaL conflict limit of every tier |
| `sat_timeout_seconds` | int | `10` | Per-fault SAT timeout when `sat_timeout_schedule` is empty, and the timeout of `write-cnf`'s one solve |
| `compaction` | `none`, `reverse`, `dynamic` | `reverse` | Test-set compaction after ATPG. `reverse` is reverse-order, fault-sim-verified static compaction (coverage-preserving); `dynamic` is sim-verified cube-packing: patterns whose needed inputs agree become one, then the patterns the others make spare are dropped. On a scan run it merges stuck-at and launch-on-capture transition patterns loaded without a decompressor; launch-on-shift and compressed runs are cut in reverse order, with a warning. A scan run's exported patterns (`--export-patterns`) are the ones compaction kept |
| `fault_drop_sat` | bool | `true` | Fault-simulate an accepted SAT vector against *all* remaining faults, not just the target fault, so incidental "fallout" detections are dropped too |
| `cone_restrict` | bool | `true` | Restrict each fault's CNF to its structural cone of influence |
| `incremental_sat` | bool | `false` | Use incremental-SAT (IFC) solving, one observable cone at a time |
| `pack_orders` | int | `1` | Number of packing orders tried during dynamic compaction |
| `order_by_cone_size` | bool | `true` | Order faults by ascending structural cone size so the fastest SAT calls run first, incidentally detecting more faults early. Coverage-identical; stuck-at only |
| `workers` | int | `1` | Parallel SAT worker processes (`1` = serial). Requires a fork-capable OS (Linux/WSL); silently falls back to serial on Windows/spawn platforms. Also settable interactively in the shell with `WORKERS N` |
| `preflight` | bool | `true` | Run OpenTestability structural reconvergence analysis before ATPG (reconvergent-site faults sorted last and skip the smallest SAT tier). Ordering only: a fault is classified redundant only when SAT proves it UNSAT. Requires OpenTestability ([`[tools]`](#tools)); without it the step is skipped with a warning |
| `preflight_tech` | str | `""` (auto-detect) | PDK tech tag passed to `opentest`'s preflight pass. Empty auto-detects from the `cell_lib` path (`sky130` unless the path contains `osu035`/`osu`) |
| `easy_fault_reserve` | int | `2` | Easy/hard worker split, applied only when `workers >= 4`: each wave reserves this many slots for easy (small-cone, non-reconvergent) faults while the rest run hard faults, so fast and slow faults progress concurrently. `0` disables the split |

## `[report]`

| Key | Default | Meaning |
|---|---|---|
| `output` | `coverage.rpt` | Human-readable report file name |
| `threshold` | `95.0` | Target coverage percent at which ATPG stops |
| `wave_viewer` | (none) | What `view-wave` opens a waveform with; without one, `gtkwave`, then `surfer`, whichever is on `PATH` |

## `[scan]`

| Key | Default | Meaning |
|---|---|---|
| `chains` | `1` | Number of scan chains. A chain never spans two clock domains, so a multi-clock design needs one per domain at least; flip-flops split as evenly as the count allows, and where that would straddle a domain boundary, each domain gets whole chains in proportion to its flip-flop count |
| `max_chain_length` | (none) | Maximum flip-flops per chain; empty means unbounded. With `chains = 1`, the chain count becomes what keeps every chain within it, counted per clock domain |
| `wrapper_chains` | (none) | Chains for the flops of an IEEE 1500 wrapper (`[wrap] enabled`). They get chains of their own after the core's, balanced, in the wrapper's ring order (input bits, then output bits, as the netlist lists the ports), with scan ports `wbr_si`/`wbr_so` (`wbr_si_0`, `wbr_so_0`, ... with several) and the one scan enable. Empty means as many as keep each no longer than the longest core chain; for a block without flops of its own, `max_chain_length`, else one chain |
| `scan_in` | `scan_in` | Scan input port base name |
| `scan_out` | `scan_out` | Scan output port base name |
| `scan_enable` | `scan_en` | Scan enable port name |
| `test_mode_port` | `scan_test_mode` | Test-mode input a falling-edge flop (a negedge cell, or one behind an inverted clock) is scanned on: its rising-edge scan cell reads its clock through an XOR with it, so it captures on the falling edge in function (0) and on the rising edge in every scan test, which holds it at 1. Added only where such a flop is scanned; an input of the design by that name is used as is. With `share_scan_enable` it also gates the scan enable (see below) |
| `share_scan_in` | (none) | Input pin bits the chains load through, chain 0 first (`ctl[0], ctl[1]`): [scan on functional pins](#scan-on-functional-pins) |
| `share_scan_out` | (none) | Output pin bits the chains unload through, chain 0 first |
| `share_scan_enable` | (none) | The input pin bit that is the scan enable, gated with `test_mode_port` |
| `run_techmap` | `true` | Run the Sky130 scan-cell techmap after stitching |
| `golden_engine` | `bit_parallel` | The engine the golden gate replays each scan ATPG candidate on: the full scan protocol on the scanned netlist, fault-free, whose outputs and unloads must match what the reduced ATPG view expects. `bit_parallel` or `scalar` (the scalar reference simulator, about 3x slower). Both give the same replay, so coverage and patterns don't change |
| `nonscan_cells` | (none) | Instance-name globs, e.g. `u_tap__*, u_sib_*`: flip-flops left out of scan on purpose, like a JTAG TAP and its IJTAG network that `ff.py jtag` tests through TCK. Each must hold still for the whole scan test: either a `hold` input keeps its clear or preset active, and the scan view ties its output at the value that forces, or the `test_setup` program loads it and it holds that value through the test (its clock held, its enable held off, or its D tracing back to that value, its own output through a mux a held input selects, say: a *programmed* flop, tied at that value), or its clock is held and nothing free can reset it, and its output is unknown, masked like an unknown blackbox output, or it *settles*: a scan clock clocks it, the holds keep its clear and preset inactive, and its D traces to holds, constants and other settled flops (a reset synchronizer with `rst_n` held inactive). A settled flop is tied at the value it settles to, every pattern starts with the pulses that settle it (`preamble_cycles`), and its own faults are `excluded_reset`. One that changes but that nothing sees -- its output reaches no output port and no cell but gates and other such flops, through gates the holds and the programmed and settled flops don't block -- is *isolated*: unknown, like a held clock's (an IEEE 1500 WSP's bypass register in WS_EXTEST, behind the WSO mux its instruction deselects). Anything else is an error. The other non-scan flops' faults, and those only they see, are `excluded_jtag`; a glob selects settled flops or others, not both |
| `hold` | (none) | `input:0\|1` list, e.g. `trst_n:0, tck:0`: inputs held at that value in every scan pattern, e.g. to keep a non-scan TAP in reset. Not a scan port or scan clock, and not a value that clears or presets scan flops. A fault only the held values block is `hold_unresolved`. A held input also keeps a clock path open: a test-mode clock mux whose select it holds, an AND of the clock and an enable it holds at 1 (see [Cell libraries](../architecture/cell_libraries.md), "Clock paths"); change one and run `ff.py scan` again, or `scan-check` refuses |
| `test_setup` | (none) | A test setup program (JSON, see below): the cycles a tester applies before every scan pattern to put the chip in its test mode, a test-mode register loaded through ports of its own, say. Each cycle sets every input (0 if it doesn't name it) and may pulse scan clocks; FaultFlow grades every pattern after it, fault-free, and the non-scan flops it leaves at a value they hold are *programmed* (`nonscan_cells`). A stuck-at that would change what it loads into one is `excluded_jtag`, like those that would let one go during the test. With scan compression or compaction the program is the same: it names the composed chip's pins and, with a decompressor, never pulses a clock with the scan enable at 1 |
| `scan_test_access` | `false` | The test instruments' flops (a JTAG TAP, the IJTAG network: a flop clocked from `[jtag] tck`, an instance of a JTAG category of the `[autombist]` manifest, a `warptap_*` cell) are scan flops on purpose. They are tested through TCK by `ff.py jtag`, so without this key `ff.py scan` and `scan-check` refuse one on a scan chain: keep them out with `nonscan_cells` and `hold`. Set by `--scan-tap` / `-scan_tap`; `ff.py scan` then records them in the scan manifest (`test_access_scanned`) |
| `shift_controls` | `fail` | What `scan-check` does with a scan flop whose asynchronous clear or preset isn't held inactive while the chains shift: fail (`fail`), or pass with a warning (`warn`), for resets you have checked yourself. On a real chip a scan flop's clear and preset act during shift too, but FaultFlow's simulation turns them off, so that flop's patterns wouldn't unload what FaultFlow expects. Held inactive means traced through buffers, inverters, gates a held input sets, muxes a held select steers and any other cell whose held inputs fix its output, to constants, held inputs and settled, forced or programmed `nonscan_cells` flops. The held inputs are scan enable (at 1), `hold`, and any input that reaches a scan flop's clear or preset through buffers and inverters alone, which the scan test holds inactive by itself (`rst_n`, or `rst` through an inverter). A scanned reset synchronizer, or a reset from an input the patterns set, isn't held: list the synchronizer's flops in `nonscan_cells`, hold the input, or gate the reset in the RTL with scan enable or a held test-mode input |

### Scan on functional pins

By default `ff.py scan` adds scan-in, scan-out and scan-enable ports. `share_scan_in`,
`share_scan_out` and `share_scan_enable` put them on pins the chip already has:

```ini
[scan]
chains = 2
share_scan_in = ctl[0], ctl[1]
share_scan_out = q[0], q[1]
share_scan_enable = ctl[2]
test_mode_port = test_mode      # optional: the test mode the scan enable needs
```

- A chain loads through its input pin, which keeps feeding its logic too.
- It unloads through its output pin: a 2:1 mux shows the chain's end while the scan
  enable is on, and the logic's value otherwise. With a boundary-scan register
  ([MBIST insertion](mbist.md#boundary-scan)) the mux is on the core side of the pin's
  mode mux, so a board test still drives the pin.
- The core's scan enable is the `share_scan_enable` pin AND the test mode, so in
  function (test mode 0) the chains never shift. `test_mode_port` names an input, which
  every scan test holds at 1, or a net a [test setup
  program](#the-test-setup-program-scan-test_setup) sets -- a control behind the TAP
  from `mbist-insert`. Without it a `scan_test_mode` input is added.

Name at least one pin per chain; a clock, or a clear or preset of scan flops, can't be
shared. In a capture a shared input carries the pattern's value like any other input, and
the scan-enable pin is 0, so a fault only a 1 on it would test is `hold_unresolved`. A
shared pin's own net, and the wires from it into the scan path, are tested by the chain
test like a scan port's; the logic on the pin is graded by scan ATPG.

Pin sharing doesn't combine with an IEEE 1500 wrapper or a SoC project. Transition
faults with a shared scan input or scan enable need `launch = loc`: a launch shift would
drive those pins otherwise than the capture does.

#### With compression and compaction

With [`[compression]` or `[compaction]`](#compression-and-compaction) enabled, the shared
pins carry the composed chip's channels, so set those sections before `ff.py scan`:

```ini
[scan]
chains = 16
share_scan_in = d[0], d[1]          # compression channels 0 and 1
share_scan_out = q[0]               # compaction channel 0
share_scan_enable = ctl[0]

[compression]
enabled = true
channels = 2

[compaction]
enabled = true
channels = 1
```

- Compression: channel *k* comes in on the *k*-th `share_scan_in` pin. No channel port is
  added, and the pin keeps feeding its logic. In a capture it carries the pattern's value;
  while the chains shift it is a channel.
- Compaction: channel *k* comes out on the *k*-th `share_scan_out` pin, through the same
  mux. `ff.py scan` adds one internal input per pin for it (`scan_shared_so_<k>`), which
  `ff.py scan-compact` turns into a wire.
- [Bypass](#bypass): chain *i* loads from the *i*-th `share_scan_in` pin and ends on the
  *i*-th `share_scan_out` pin, so name one pin per chain on each side. `bypass_port` may
  name an input pin bit of the chip, which a tester holds at 0 while the chains shift
  compressed. `[compaction] bypass` without `[compression] bypass` is refused: nothing
  would choose between a pin's channel and its chain's end.

A `ff.py scan` made without these sections loads the chains through the pins themselves,
which `scan-compress` and `scan-compact` refuse: run `ff.py scan` again. The chain ends
and heads are ports of the scanned netlist until both are composed.

## `[testpoint]`

Used by the `add_tp` command in the [Tcl shell](tcl_shell.md) to drive
OpenTestability.

| Key | Default | Meaning |
|---|---|---|
| `opentest` | `opentest` | Path to the `opentest` binary; `[tools] opentest` sets the same and wins |
| `metric` | `scoap` | Testability metric |
| `threshold` | `50` | Target threshold passed to OpenTestability |
| `max_points` | `10` | Maximum test points to insert |

## `[tools]`

Where the outside programs are, when the one to run isn't the one on `PATH`. Every key is a
path (or another name on `PATH`) and may be left out: `yosys`, `iverilog`, `vvp`,
`opentest`, `autombist`, `nl2bench`, `quaigh`, `ngspice`, `xyce`, `openvaf`.

```ini
[tools]
yosys = /opt/oss-cad-suite/bin/yosys
```

FaultFlow runs, in this order:

1. the program the tool's environment variable names: `FAULTFLOW_YOSYS`,
   `FAULTFLOW_IVERILOG`, `FAULTFLOW_NGSPICE` and so on;
2. the one named here, by `set_option tools.yosys PATH` in the shell, or by
   `--set tools.yosys=PATH` for one run;
3. the one on `PATH`.

A named program that isn't there is an error: FaultFlow never runs another copy instead.
Commands that read no config (`mbist-insert`, `insert-tap`, `autombist-generate`,
`list-memories`) take the variable or `PATH`. An SoC project's tools are its base
config's. The paths aren't part of a campaign's fingerprint.

`check_tools` in the shell, or `ff.py check-tools -c config.ofs`, lists each tool, where it
was found, its version, and what needs it.

## `[clocks]`

Declare the design's scan clocks (also settable interactively with `add_clock`, or
one-shot from the CLI with `add-clock`). A design whose flip-flops run on more than one
scan clock must declare every one of them, or `ff.py scan` refuses it, naming the
clocks it found; a single-clock design needs no declaration (its clock then idles low).
WRCK, the clock port FaultFlow's IEEE 1500 wrapper adds with its WSP (`[wrap] control =
wsp`), is declared already, at 0, and doesn't count: a wrapped single-clock core still
declares nothing. A bus port declared by
name (`clk`) declares each of its bits (`clk[0]`, `clk[1]`); a bit's own entry wins.
`ff.py scan` records each clock's off level in the scan manifest, and `scan-check` and
`sim --scan` refuse a `[clocks]` that has changed since: re-run `ff.py scan`.

| Key | Format | Meaning |
|---|---|---|
| `ports` | comma list, e.g. `clk_a, clk_b` | The scan clock ports. Each must be an input of the design; an input with no scan flip-flops on it (a TCK) may be declared too |
| `off` | comma list of `port:0\|1` | Each clock's off level, the level it idles at between pulses: `0` (the default) idles low and pulses high, `1` idles high and pulses low. Every pattern, the exported STIL (waveform `1`/`N`) and the tester program apply it. A rising-edge flip-flop on a clock that idles high captures at the end of its pulse, after those on clocks that idle low |
| `groups` | `;`-separated groups, e.g. `clk wrck; clk_b clk_c` | Scan clocks a tester pulses together, at speed: one domain, captured in one pulse, and to a transition test, so a path from one to another is tested rather than `excluded_cross_domain`. A group says the chip's clocks really are synchronous; its clocks must have the same off level, and the same `functional_mhz`. Each must be a scan clock |
| `test_mhz` | MHz, `10` by default | How fast a tester clocks everything but a transition pattern's launch and capture: the shifts, the setup, a stuck-at pattern's capture |
| `functional_mhz` | MHz, `100` by default, or by clock: `clk_a:200, clk_b:50` | How far apart a transition pattern's launch and capture edges are: one period of this. A plain number beside named clocks is for the others. When a pattern captures several domains, each clock keeps its own distance |

The two speeds set the times in the STIL (`write-patterns`) and in waveforms (`write-vcd`). They
change no pattern and no coverage, so a new speed needs only those files written again.

Each pattern's launch and capture pulse one *capture set*: a clock domain (a group's
clocks together), plus every other domain no data path joins to it (no path, no race).
Two domains a path joins never capture in one pulse: their asynchronous clocks would race,
the flop at the path's end taking its source's old value or its new one by the clocks'
skew. FaultFlow plans the sets from the scan ATPG view, SAT picks the set that tests each
fault, and a flop whose clock doesn't pulse holds what the load left in it. The exported
patterns name each one's set (`capture_clocks`), which the STIL and the tester program
pulse alone; the load and unload shift every chain. A design with one set (one clock, or
domains no path joins) is tested as before.

### The test setup program (`[scan] test_setup`)

```json
{"format": "faultflow_test_setup_v1",
 "cycles": [{"inputs": {"cfg_rst_n": 0}},
            {"inputs": {"cfg_rst_n": 1, "cfg_en": 1, "cfg_in": 1},
             "pulse": ["clk"]}]}
```

Each cycle sets every input of the scanned chip to the value it gives it (an input is
named as a pattern names it: the port, or `port[i]` for a bus bit), 0 if it doesn't
name it -- `[scan] hold` doesn't apply in it. The scan clocks stay at their off levels
(`[clocks] off`, low by default) but those in `pulse`, which go to the other level at
the cycle's end and back again with the same inputs, so a flop clocked on the pulse's
trailing edge takes the cycle's inputs, as on a tester. A clock that isn't a scan
clock (a TCK) is an input like any other, set as a level. The file is checked when the
config loads.

FaultFlow runs it before every pattern it grades, with no fault active and nothing
compared, and finds what it leaves in each `nonscan_cells` flop from any power-up state
(three-valued: a flop it doesn't set is unknown). A flop it leaves at a value that then
holds through the test is tied there in the scan view. Every exported pattern carries
the program (`setup`); `write-patterns` writes it as the `test_setup` macro, given
before each pattern, or once, first, when the loads overlap the unloads.

With scan compression or compaction the program is the core's, given on the composed
chip a tester connects to: its inputs are that chip's pins (the core's scan-in ports
are the decompressor's outputs, not pins, and naming one is refused), every channel and
the scan enable are at 0 in it, and the decompressor takes no part until the first load
(it reseeds from the scan enable's rise). A cycle that pulses a clock with the scan
enable at 1 is refused with a decompressor: it would shift the chains with the ring's
bits, where the grade of the core shifts 0s. Keep the scan enable at 0 in a cycle
that pulses.

## `[blackbox]`

| Key | Format | Meaning |
|---|---|---|
| `instances` | comma list, e.g. `u_sram, u_pll` | Instances modeled as test boundaries (pseudo-PI/PO). Scan runs model them opaque instead: a scan test can neither set, know nor observe them, so their inputs are unobserved and their outputs hold `output_value` |
| `output_value` | `x` or `0`, plus per-instance `inst:x` / `inst:0` overrides, e.g. `x, u_rom:0` | Scan runs only: what an instance's outputs hold during the scan test. `x` (the default) is unknown, like an SRAM's output, which holds whatever it last read: every scan flop capture and primary output it reaches combinationally (for launch-on-capture, also through a flop that captured it at launch) gets no detection credit and is don't-care in exported patterns. Faults seen only there count as `blackbox_unresolved`. With `[simulation] engine = x` nothing is masked by cone: the X engine carries the value as unknown, so a point it reaches is unknown (no credit, don't-care) only in the patterns that let it through. `0` asserts the design holds the output at 0 in test mode. An unknown output that reaches a scan flop's clock, scan-in, scan-enable or async set/reset is an error |

## `[testmode]`

| Key | Allowed values | Default | Meaning |
|---|---|---|---|
| `mode` | `functional`, `intest`, `extest` | `functional` | IEEE 1500 wrapper test mode of a scan test (`sim --scan`); `intest` and `extest` need the wrapper (`[wrap] enabled`) |

## `[wrap]`

The IEEE 1500 wrapper `ff.py wrap` puts on the design's ports (see
[Running without the shell](running_without_shell.md)).

| Key | Allowed values | Default | Meaning |
|---|---|---|---|
| `enabled` | `true`, `false` | `false` | `ff.py scan` wraps the design first, then scans it: the wrapper's flops go on wrapper chains (`[scan] wrapper_chains`) and the scan manifest records the wrapper. A scan test holds the mode pins as its mode says: both at 0 for `sim --scan` (functional), INTEST at 1 and EXTEST at 0 for `intest`, the reverse for `extest`; a `[scan] hold` on a mode pin that disagrees is an error |
| `clock` | a port name | the design's one clock | The port the wrapper's flops run on. A design with several clocks must name one; a block without flops gets it as a new input |
| `intest_pin` | a port name | `wbr_intest` | The INTEST mode pin the wrapper adds |
| `extest_pin` | a port name | `wbr_extest` | The EXTEST mode pin the wrapper adds |
| `exclude` | comma list of globs on `port` or `port[bit]` | empty | Port bits left unwrapped; `*` and `?` are wildcards, brackets match themselves (`b[1]`, `b[*]`) |
| `control` | `pins`, `wsp` | `pins` | How the mode is set: the two mode pins, or an IEEE 1500 wrapper serial port's instruction (below) |
| `extest_instruction` | `WP_EXTEST`, `WS_EXTEST` | `WP_EXTEST` | With a WSP: the instruction EXTEST runs in -- the wrapper chains shifted on their own ports, or the boundary register shifted through the WSP alone (below). Set it in a project's config for its SoC's EXTEST |
| `wir_reset` | boolean | `false` | With a WSP: WRSTN clears the WIR's shift stage too, not only the instruction in force. A block whose WSP goes behind a SoC's TAP (`soc.test_access`) needs it |

`wbr_model` went with the abstract `$wbc_*` wrapper; a config that sets it is
refused.

### The wrapper serial port (`control = wsp`)

In place of the mode pins, the wrapper gets an IEEE 1500 wrapper serial port --
`wrck`, `wrstn`, `selectwir`, `shiftwr`, `capturewr`, `updatewr` and `wsi` in, `wso`
out -- and, as sky130 cells:

- the instruction register (WIR): a 3-bit shift stage on `wrck` (`wsi` into bit 0,
  shifting while `selectwir` and `shiftwr` are 1), and an update stage, the
  instruction in force, which takes it on the falling edge of `wrck` while
  `selectwir` and `updatewr` are 1, and which `wrstn` at 0 clears to WS_BYPASS at once;
- the bypass register (WBY): one bit from `wsi` to `wso`, shifting while `shiftwr` is
  1 and capturing 0 while `capturewr` is 1, the WIR deselected; `wrstn` clears it;
- the decode of the instruction onto the boundary cells' controls.

| Instruction | Code | The wrapper |
|---|---|---|
| WS_BYPASS | 000 (after `wrstn`) | functional; `wso` is WBY |
| WS_EXTEST | 001 | EXTEST, the boundary register shifted from `wsi` to `wso` |
| WP_INTEST | 010 | INTEST, the wrapper chains shifted on their own ports with the scan enable |
| WP_EXTEST | 011 | EXTEST, likewise |
| WS_INTEST | 100 | INTEST, the boundary register shifted from `wsi` to `wso` |
| any other | | as WS_BYPASS |

In a serial instruction (WS_*) the wrapper chains join into one boundary register,
`wsi` into the first chain's head and the last chain's tail out to `wso`, shifting
while `shiftwr` is 1 with the WIR deselected; every boundary cell holds its value but
while `capturewr` is 1 with the WIR deselected, when the cells the mode observes
capture -- so they keep their values while the WIR shifts and updates. The boundary
cells' flops run on `wrck`, so `[wrap] clock` stays empty. The instruction and bypass
registers' flops stay out of the scan chains (reason `wsp`).

`ff.py wrap`, `ff.py scan` and `scan-check` take such a wrapper; scan-check follows
the chains as a parallel instruction (or WS_BYPASS) leaves them.

#### Scan tests through the WIR

A scan test of such a wrapper puts its instruction in the WIR first: every pattern
starts with a test setup program -- WS_BYPASS for `sim --scan`, WP_INTEST for
`intest`, WP_EXTEST for `extest` -- that clears the WSP (`wrstn` at 0), shifts the
instruction in (bit 2 first, a `wrck` pulse each) and updates it (one more pulse).
The test then holds `wrstn` at 1 and `selectwir`, `shiftwr`, `capturewr`,
`updatewr` and `wsi` at 0, so the WIR and WBY keep their values while `wrck` pulses
with the scan clock; a `[scan] hold` that disagrees is an error, and so is a
`[scan] test_setup` of its own. The exported patterns carry the program (`setup`),
the tester program applies it, and the STIL writes it as the `test_setup` macro.
The boundary cells run on `wrck`, the core on its own clock: for transition faults
on the paths between them, group the two (`[clocks] groups = clk wrck`).

Such a test can't test the WSP itself, its instruction programmed and held: it
leaves the WSP's faults -- its ports', its registers', its decode's and its serial
path's -- to the WSP's own test (`excluded_wsp`). Where the decode's nets enter the
boundary cells, the faults are the cells', owned by the mode that activates them,
as the mode pins' are.

#### EXTEST through the WSP (`extest_instruction = WS_EXTEST`)

IEEE 1500's mandatory EXTEST, WS_EXTEST, reaches the boundary register through the
WSP alone: the program loads WS_EXTEST, and every pattern shifts one chain from `wsi`
to `wso` -- the wrapper chains in their order, each chain's head taking the tail of
the one before -- with `shiftwr` its scan enable and `wrck` its clock. `capturewr` is
0 while the chain shifts and 1 for the capture, when the cells the mode observes
capture; the test holds `wrstn` at 1, `selectwir` and `updatewr` at 0, the scan
enable at 0 (the core chains don't shift, and the core isn't clocked) and each
wrapper chain's own scan input at 0, and reads the register at `wso` alone. The
chain isn't taken from the records: it is traced on the cells from `wso` back to
`wsi`, each WIR at WS_EXTEST, and a path the cells don't have is an error, as is a
wrapper flop off it, a core flop on it, or a scan enable or clock that isn't
`shiftwr`'s or `wrck`'s.

The patterns carry `access: WS_EXTEST`; `write-patterns` and its STIL apply them to
that chain. They test the same faults WP_EXTEST's do, with the same denominator:
only the access differs, and each access's own ports -- `shiftwr` and `wsi` here, the
scan enable and the wrapper chains' scan inputs there -- are its scan path
(`excluded_scan`), the other's held. Launching on shift, a chain's head launches the
tail of the chain before, where WP_EXTEST shifts in a bit of its own, so transition
coverage can differ. In a project, the SoC's EXTEST shifts every block's boundary
register along the WSP chain, the first block's first; the SoC's WSI-WSO path must
not invert `shiftwr` or `wsi`.

In a project (`ff.py project`), blocks wrapped so share one WSP on the SoC: the glue
brings each of `wrck`, `wrstn`, `selectwir`, `shiftwr`, `capturewr` and `updatewr`
to every block from one SoC input, through buffers and inverters (`wrck` through
buffers alone), and chains their `wsi` and `wso` through buffers, from a SoC input
through every block to a SoC output. The SoC's program loads the mode's instruction
into every block's WIR along that chain, and a block's retargeted INTEST patterns
start with it. A project's blocks are wrapped all one way. With `soc.test_access` the
chain goes behind the SoC's TAP instead and its pins leave the chip (see Running
without the shell).

## `[autombist]`

Written by `ff.py autombist-generate` (see [External tools](../external_tools.md)).

| Key | Format | Meaning |
|---|---|---|
| `manifest` | path | The autoMBIST instance manifest the netlist was built from, the `chip.json` of a chip (`--test-access`, `--chip`), or faultflow's `build_record.json` of an MBIST top it elaborated without a TAP. The coverage report then breaks detected faults, the denominator, `blackbox_unresolved` and `hold_unresolved` down by the manifest's instance categories. Report-only: not part of the campaign fingerprint |

## `[compression]` and `[compaction]`

Scan test-pattern compression (`ff.py scan-compress`: a continuous-flow decompressor, a
ring generator that takes the channel bits on every shift and a phase shifter, in front of
the scan inputs) and response compaction
(`ff.py scan-compact`: an XOR-tree space compactor behind the scan outputs). Each
wraps the scanned design, which becomes the instance `core_inst`, in
`<top>_compressed.json` or `<top>_compacted.json`, and in `<top>_compressed.v` or
`<top>_compacted.v`, the same as sky130 Verilog (the design's scan cells mapped as
`ff.py scan` maps them; not with `[scan] run_techmap = false`). With both, the
compacted netlist holds the decompressor too: it is the whole chip, the design still
`core_inst`. `scan-compact` builds it around the decompressor `scan-compress`
inserted, and `scan-compress` run afterwards builds it again around its new one.

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Insert it |
| `channels` | `8` | External channels. Compression: 1 to 64, and no more than `ring_width` |
| `ring_width` | the smallest of 8, 16, 32, 64 at least twice `channels` (else 64) | `[compression]` only: the ring generator's stages, one of 8, 16, 32 or 64 at least as wide as `channels` |
| `warmup` | enough for a channel bit to reach every ring stage: `ceil(ring_width / channels)`, at least 1 | `[compression]` only: the shifts a load takes beyond the longest chain's. The first only fill the ring; their scan-in bits fall off the chains' far ends |
| `scan_enable`, `clock` | the design's | `[compression]` only: the scan enable and clock the decompressor uses |
| `channel_port` | `tdi` / `tdo` | The name of the channel bus. It can't be a port the design already has, and `ff.py jtag` refuses a TAP pin's name. The `.ofs` `mbist-insert -c` writes for a chip with a TAP sets `comp_si` and `comp_so` unless yours sets them |
| `bypass` | `false` | A bypass for plain scan patterns, see below. `[compression]`: the decompressor's pin and every chain's plain head; `[compaction]`: every chain's plain tail |
| `bypass_port` | `comp_bypass` | `[compression]` only: the name of the bypass pin, a new input of the chip -- or, with [scan on functional pins](#scan-on-functional-pins), an input pin bit the chip has |
| `bypass_setup` | (none) | `[compression]` only, with the [bypass behind the TAP](mbist.md#the-compression-bypass-behind-the-tap): the test setup program that opens it, which a `--bypass` run applies instead of `[scan] test_setup` |

The decompressor takes a word of `channels` bits on every shift of a load, so a load
is `channels` x (`warmup` + the longest chain's length) free bits and a compressed design
can apply only the loads that space spans. The ring is cleared when scan enable rises
(after a clock with it low: every pattern's `preamble_cycles` gives one), so each
pattern's load is the same function of its words wherever the previous one left the chip.
`sim --scan` generates only loads of that space: SAT solves with each scan cell tied to
the ring stages it reads (launching on shift, each chain's launch-shift bit too), random
fill draws random channel words, and every pattern is graded and exported as the words'
whole scan-in stream (`load_care` names every position; `channel_seqs` holds the words). A
fault some test detects but no load the decompressor makes is `compression_unresolved`:
undetected, in the denominator, never redundant. More channels, a longer chain or a longer
`warmup` widen what it can load; how the cells are split into chains changes the chain
length, and so the space. A `scan-compress` from before (a one-shot decompressor, which
took one seed per pattern) is refused: run it again. A campaign graded before this can't
be resumed: re-run with `--clean`.

### Bypass

With `[compression] bypass = true`, the composed chip gains an input `comp_bypass` (name
it with `bypass_port`) and, for each chain, a plain input `<scan_in>_byp` and a mux at the
chain's head: while `comp_bypass` is 1 the chain loads from its plain port, not from the
phase shifter. With `[compaction] bypass = true` (or the compression's bypass, which
implies it for a chip with a compactor), each chain's end is also a plain output
`<scan_out>_byp` beside the compactor's channels. With both pins in play, the chip is the
plain scanned design: a tester can shift the core's own, uncompressed patterns through
these ports, as a flow without compression would. A wrapper chain of a pin-wrapped block
has one plain port, the `_ext` one, for EXTEST and the bypass alike (it loads from it
while either pin is 1). `scan-compress` and `scan-compact` check the synthesized cells
for every value of both pins, and the manifest records the heads, the pin and the tails
(`compression.bypass`, `compaction.bypass_tails`). A compressed or compacted pattern holds
the pin and every plain port at 0. With [scan on functional pins](#scan-on-functional-pins)
the plain heads and tails are shared pins instead of new ports.

`ff.py sim --scan --bypass` (the shell's `run_atpg -scan -bypass`) runs the scan test
through these ports: the same patterns and the same verdict for every fault as on the chip
without compression, so it also tests what no channel word can load and what the compactor
hides. It is a campaign of its own beside the compressed one (`status --scan --bypass`),
though each run writes the coverage report anew, with `scan_access: bypass` for this one.
Its exported patterns carry `access: bypass`; `write-patterns` and `shell-coverage` take
them, and the tester program holds the bypass pin at 1 -- a functional input named by
`bypass_port` only while the chains shift, with the pattern's own value in the capture.
A STIL file holds one kind of pattern: write the compressed and the bypass ones
separately. `ff.py intest --bypass` does the same for a wrapped block. A block's EXTEST
needs no bypass; a SoC's, loaded by the SoC's own decompressor, has one:
[`ff.py project --bypass`](running_without_shell.md#project).

### EXTEST of a compressed or compacted block

EXTEST loads the IEEE 1500 wrapper chains alone and reads each one's own end, which the
decompressor's ring and the compactor's XOR tree with the core's chains would leave
unknown. A block wrapped with mode pins gets plain ports for it: `scan-compress` adds an
input `<scan_in>_ext` for each wrapper chain, a mux at the chain's head taking it while
the wrapper's EXTEST pin is 1 (the ring drives the chain otherwise, in INTEST and in the
functional scan test), and `scan-compact` adds an output `<scan_out>_ext` showing each
wrapper chain's end beside the compactor's channels. `ff.py extest` grades the wrapper
chains exactly as without compression, so every fault gets the same verdict; its
patterns carry `access: extest_plain`, no channel words, and the tester loads and reads
the wrapper chains through those pins with every channel at 0 (`write-patterns` writes
that as STIL too). `scan-compress` records the heads under `extest` in the manifest's
`compression` entry and `scan-compact` the tails as `extest_tails`; their structural
checks cover both values of the EXTEST pin and each tail. A block a WSP controls
(`control = wsp`) has no such ports: its EXTEST is WS_EXTEST, whose serial path
(`wsi` to `wso`) never touches the decompressor or the compactor, and `ff.py extest`
refuses the other instruction on a compressed block.

## `[jtag]`

Used by `ff.py jtag` / `run_jtag` (see [Running without the shell](running_without_shell.md)).
Every key is optional; the defaults fit a TAP warptap inserted. Report-only: not part of the
campaign fingerprint (a JTAG grade keys itself to its program, netlist and holds).

| Key | Format | Default | Meaning |
|---|---|---|---|
| `tck`, `tms`, `tdi`, `trst_n`, `tdo` | port names | the same | The TAP's ports |
| `hold` | `input:0\|1` list, e.g. `rst_n:0, test_mode:0` | — | What to hold other inputs at, over the defaults (0, or the level that keeps a flop's reset active) |
| `program` | path | — | A `warptap-tck-program` JSON file to play; without it, one is built from the `[autombist] manifest` with warptap |
| `mbist_program` | path | — | The BIST run to grade with it, a `faultflow-clocked-tck-program` JSON file; without it, the one the manifest names (`mbist-insert` writes it). Needs `[simulation] engine = x`. See [Grading the BIST run](mbist.md#grading-the-bist-run) |
| `ir_width` | integer ≥ 2 | `4` | The TAP's instruction-register width, for a built program |
| `idcode` | 32-bit integer (bit 0 set), or `none` | `0x1A5A5003` | The TAP's IDCODE value, for a built program; `none` for a TAP without one. A manifest that records the TAP's IDCODE wins; set here against it, it's refused |
| `margin` | integer ≥ 1 | `8` | Sentinel bits fed past each register's length in a built program |
| `exhaustive_opcodes` | boolean | `true` | Test every unimplemented opcode in a built program |

## `[wsp]`

Used by `ff.py wsp` / `run_wsp` (see [Running without the shell](running_without_shell.md)):
how the IEEE 1500 WSP's integrity program is made. Every key is optional. Report-only: not part
of the campaign fingerprint (a WSP grade keys itself to its program, netlist and blackboxes).

| Key | Format | Default | Meaning |
|---|---|---|---|
| `program` | path | — | A `warptap-wsp-program` JSON file to play; without it warptap builds the program from the ICL of the wrapper (written beside the report as `<top>_wsp.icl`), which needs warptap importable |
| `margin` | integer ≥ 2 | `8` | Sentinel bits fed past each register's length in a warptap-built program |
| `exhaustive_opcodes` | boolean | `true` | Test every code of the WIR in a warptap-built program, not only the instructions' own |

## Notes on legacy and inert keys

```{note}
Some keys that appear in `config.ofs.example` are currently **not read** by the
parser and have no effect: `[simulation] tp_file`, `[report] verbose`, and the
whole `[debug]` section. The CLI also does **not** implement `--debug`/`--trace`;
logging is at INFO level. These are called out here only so you are not surprised
to see them in sample configs — extra observation points come from a separate
`tp_nodes.json` file (see [Architecture overview](../architecture/overview.md)),
not `tp_file`.
```
