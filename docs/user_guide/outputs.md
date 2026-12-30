# Outputs

Every campaign writes into a per-design workspace, `output/<top>/`. The user-facing
deliverables live at the top of that directory; transient internal state lives in
`output/<top>/.faultflow/` and is what `--clean` removes.

## Directory layout

```text
output/<top>/
├── coverage.rpt           # human-readable coverage report
├── coverage_transition.rpt # the transition faults' (model = stuck_at,transition)
├── coverage_summary.rpt   # both models at a glance (model = stuck_at,transition)
├── rule_check.rpt         # DFT rule-check report (rule_check command)
├── report.rpt             # unified report (shell `report` command)
├── <top>_wrapped.v        # wrap deliverable: the design in its IEEE 1500 wrapper, sky130 cells
├── <top>_wrapped.json     # the same, JSON
├── wrap.rpt               # which port bits the wrapper wraps, and why
├── <top>_scan.v           # scan deliverable (after scan + techmap)
├── <top>_scan.json        # scanned generic JSON
├── <top>_compressed.v     # scan-compress deliverable: the decompressor around the design
├── <top>_compressed.json  # the same, generic JSON
├── <top>_compacted.v      # scan-compact deliverable: the compactor around it (with both: the chip)
├── <top>_compacted.json   # the same, generic JSON
├── scan.rpt               # scan-insertion report
└── .faultflow/            # internal workspace (removed by --clean)
    ├── faultflow.sqlite    # campaign database (combinational + scan)
    ├── logs/               # Yosys / nl2bench / quaigh logs
    ├── manifests/          # scan_manifest.json
    ├── intermediate/       # <top>.json, <top>_gate.v, coverage_report.json
    ├── verification/       # iverilog verification reports
    └── generated_scripts/  # rendered yosys_synth.tcl
```

In OpenTestability oracle mode (`run`), an `oracle_response.json` is written to the
output root.

## `scan_manifest.json`

What `ff.py scan` inserted, validated against
[`schemas/scan_manifest.schema.json`](https://github.com/ranaumarnadeem/faultflow/blob/main/schemas/scan_manifest.schema.json):
the scanned netlist and its sky130 Verilog, the scan ports, every chain (its `kind`,
`core` or `wrapper`, its scan ports and its cells in shift order), every scan cell's
nets, and the flip-flops left out of scan with the reason. A design scanned with
`[wrap] enabled` also gets a `wrapper` entry
([`schemas/wrapper.schema.json`](https://github.com/ranaumarnadeem/faultflow/blob/main/schemas/wrapper.schema.json)):
its mode pins and clock, and per boundary cell its port bit, side, mux, gate and flop
instances, the nets on its system and core sides, and its flop's chain and position.
`clock_nets` are the scan clocks' nets and `clock_ports` the input ports carrying
them, in the same order; `clock_paths` gives, per port, the nets from it to its
flops' clock pins (through buffers, clock gates and cells `[scan] hold` keeps
open), those holds, the cells driving those nets (`cells`), and the nets among them
that a cell with other inputs drives (`cell_outputs`). A scan cell clocked through
such cells also has its pin's
net (`pin_clock_net`). The flops left out of scan are listed with their reason,
among them `clock_not_from_port` (a clock no input port pulses), and
`negedge_clock` and `inverted_clock` (a falling-edge flop behind a clock gate). A
design whose falling-edge flops were scanned on test mode records the test-mode input
as `test_mode_port`: every scan test holds it at 1.
Later steps add their own entries (`latest_check`, `compression`, `compaction`).

## `coverage.rpt`

A plain-text summary of the campaign: the coverage headline, the fault classification
counts, the policy in effect, and per-node detail. The file name is set by
`[report] output`. (The interactive shell additionally writes `report.rpt`, a unified
report with a scan-focused headline; the batch CLI flow produces `coverage.rpt`.)

## `coverage_summary.rpt`

Written by a run for both fault models
([`model = stuck_at,transition`](configuration.md#one-pattern-set-for-both-fault-models)),
whose `coverage.rpt` is the stuck-at faults' report and `coverage_transition.rpt` the
transition faults'. It gives the patterns of each kind (`two_clock`, `one_clock`), and per
model its coverage and the patterns it needs. Then it says what the `one_clock` patterns
are there for: how many detected stuck-at faults show on no `two_clock` pattern. Last come
the patterns ATPG made for each model, before both were compacted together.

`.faultflow/intermediate/coverage_summary.json` holds the same: `patterns` (`total`,
`two_clock`, `one_clock`), `models` (per model `coverage_percent`, `detected`,
`denominator`, its `patterns` by kind and its `report`; the stuck-at one also
`only_on_one_clock`) and `atpg` (`for_transitions`, the patterns made for the transition
faults; `stuck_ats_on_those`, the stuck-at faults they detect too; `two_clock` and
`one_clock`, the patterns added for the rest).

## `coverage_report.json`

The machine-readable report, written to
`output/<top>/.faultflow/intermediate/coverage_report.json` and validated against
[`schemas/coverage.schema.json`](https://github.com/ranaumarnadeem/faultflow/blob/main/schemas/coverage.schema.json).
Its top-level structure is:

| Section | Contents |
|---|---|
| `metadata` | Tool/run identity and input fingerprints |
| `policy` | The active policies (collapsing, clock/reset inclusion, unsupported-cell mode, how `[blackbox]` instances were modeled and, for scan, what their outputs hold; `scan_access: bypass` for a run through the compression bypass) |
| `summary` | The coverage and fault-count totals (see below) |
| `run` | Per-run statistics, including ATPG round counts and timing |
| `per_node` | Per-net fault counts and detection status |
| `undetected_faults` | The remaining undetected/redundant faults |
| `possible_faults` | Only with `[simulation] engine = x` and some possibly detected faults: those faults (id, net, type, site), labelled as `undetected_faults` is (`str`/`stf` in a transition run, a scan flop's pseudo-ports as `FF.Q`/`FF.D`). `policy` then also gives `engine` and `possible_credit_percent`, and a `per_node` entry with any gives its `possible` count, its coverage credited |
| `autombist_categories` | Only with `[autombist] manifest`: `detected`, `denominator`, `blackbox_unresolved`, `hold_unresolved` and `coverage_percent` per autoMBIST instance category, `glue` holding what no instance owns; they add up to the `summary` totals. After `ff.py jtag`, also `combined_detected`, `combined_denominator` and `combined_coverage_percent` (scan and JTAG credit together). `coverage.rpt` shows the same as a table. See [External tools](../external_tools.md) |
| `graded_by` | Scan campaigns: which test grades which faults -- `scan` (its faults and `detected`), `jtag` and `wsp` (the faults scan leaves to those test instruments' own tests, and what each detected: `null` where the test hasn't run), `reset`, the `memories` MBIST tests, and `combined`, every population together once `ff.py jtag` or `ff.py wsp` has run. Each `autombist_categories` entry has the same split as `graded_by` (`scan`, `jtag`, `wsp` fault counts) |
| `jtag` | Only after `ff.py jtag`: the latest JTAG network-integrity grade of this campaign's faults -- the program (`program_digest`, `tck_periods`, `tests`), `graded`, `detected`, `detected_by_test` (each fault credited to the first test that detects it), `detected_only_by_jtag`, `reset_path_ungraded` (faults that could keep a flop out of reset, which a two-valued grade can't judge), `possible` (only with `[simulation] engine = x` and some: faults the program only possibly detects), `scan_redundant_conflicts` (scan-redundant faults JTAG detects; expected empty) and the `holds` used. `mbist` (only when the [BIST run](mbist.md#grading-the-bist-run) was graded too): its `program_digest`, `tck_periods`, `clock_cycles` per clock and `unverified_checks`; `tests`, `tck_periods` and `detected_by_test` then cover both programs. The `summary` block is unchanged |
| `combined` | Only after `ff.py jtag`: scan and JTAG credit together -- `detected` by either, `redundant` only if scan proved it and JTAG didn't detect it, and the two coverage figures over them. With `[simulation] engine = x`, `possible` counts the faults neither detects but scan or JTAG possibly does, each credited `possible_credit_percent` in both figures. The Policy-3 totals hold with these numbers too |
| `wsp` | Only after `ff.py wsp`, for a block an IEEE 1500 WSP controls: the latest grade of the faults its scan test left to the WSP (`excluded_wsp`) -- the program (`program_digest`, `cycles`, `tests`), `graded`, `detected`, `init_dependent` (faults that change a care bit from some power-up states of the flops but that another power-up state lets through every care bit unchanged; not credited), `detected_by_test` -- and `combined`: the scan's and the WSP program's credit together over the scan's faults and the WSP's. The `summary` block is unchanged |
| `wrapper` | Only for `intest` and `extest` on the wrapper `ff.py wrap` puts on: the `mode`, the number of boundary `cells`, and per part -- `core` (in EXTEST, the core blackbox's boundary nets alone), `boundary` (the boundary cells' faults, an input cell's port bit among them) and `mode` (the mode pins') -- `detected`, `denominator`, `decoupled` (left to the other mode, `excluded_wbr_decoupled`), `blackbox_unresolved`, `hold_unresolved` and `coverage_percent`. The parts add up to the `summary` totals. `coverage.rpt` shows the same as a table |

### The `summary` block

| Field | Meaning |
|---|---|
| `total_raw_faults` | Every enumerated fault, including all tagged exclusions |
| `structural_eligible` | Faults eligible by structure: supported cell, not collapsed, not clock/reset (the structural denominator) |
| `denominator` | The effective (testable) denominator: `structural_eligible` minus proven-redundant faults |
| `detected` | Faults detected by the test set |
| `undetected` | Faults neither detected nor proven redundant (nor, with `engine = x`, possibly detected) |
| `possible` | With `[simulation] engine = x`: faults only possibly detected -- the good output known, the faulty one unknown -- and never detected definitely. Always `0` two-valued |
| `possible_credit_percent` | The credit of each `possible` fault in both percentages, in percent of a detection (`[fault_model] possible_credit`, default 50) |
| `redundant` | Faults proven untestable (SAT UNSAT) under the current model |
| `collapsed` | Faults removed by collapsing |
| `excluded_blackbox` | Faults on blackboxed-cell outputs |
| `excluded_clock` | Clock-net faults (unless `include_clock_faults`) |
| `excluded_reset` | Reset-net faults (unless `include_reset_faults`) |
| `excluded_scan`, `excluded_scan_internal`, `excluded_scan_chain` | Scan-cell-internal and scan-path-only faults (scan campaigns) |
| `excluded_jtag` | Scan campaigns with `[scan] nonscan_cells`: faults scan leaves to `ff.py jtag` -- the non-scan cells' own, those whose every path ends at a non-scan flop or `tdo`, the access path they drive (every net only they, the TAP's inputs and constants drive: its stem and each branch, down to the first scan flop's D pin), the stuck-ats that would release a flop held in reset or a programmed one, and those that would change what the test setup program loads. The `combined` block counts every one of them |
| `excluded_wsp` | Scan campaigns of a wrapper an IEEE 1500 WSP controls (`[wrap] control = wsp`): the WSP's own faults -- its ports', its instruction and bypass registers', its decode's and its serial path's -- which a scan test, the instruction programmed and held, leaves to the WSP's own test |
| `blackbox_unresolved` | Scan campaigns: faults, counted in `undetected`, that have a test only if a `[blackbox]` instance could be driven, observed or known, which no scan test can do (Tessent's AU.BB) |
| `hold_unresolved` | Scan campaigns: faults, counted in `undetected`, that have a test only if an input every pattern holds were free -- a scan flop's reset, held inactive (unless `include_reset_faults`), or a `[scan] hold` input and the non-scan flops it keeps in reset (Tessent's AU.PC) |
| `test_coverage_percent` | `(detected + possible x possible_credit_percent / 100) / denominator x 100` — credits proven-redundant faults by removing them from the denominator; the **headline** figure. Two-valued, `possible` is 0 and this is `detected / denominator x 100` |
| `fault_coverage_percent` | The same credited count over `structural_eligible` — counts proven-redundant faults against you; the **conservative** figure |
| `coverage_percent` | The headline coverage figure (equal to `test_coverage_percent`) |

```{note}
`total_raw_faults = denominator + redundant + collapsed + excluded_blackbox +
excluded_clock + excluded_reset + excluded_scan + excluded_cross_domain +
excluded_wbr_decoupled + excluded_jtag + excluded_wsp`. Exclusions
are always *tagged and counted*, never silently dropped, and a zero denominator is
raised as an error rather than producing a NaN.
```

## `patterns.test`

```{important}
Despite being a documented config key (`[atpg] output`, default `patterns.test`),
this file is **not** written by a normal `sim` / `run_atpg` run — combinational or
scan. It is only ever written as an internal fallback inside `scan_check`'s
vector-source resolution, when the optional Quaigh comparison path (`quaigh atpg
... -o patterns.test`) runs because no vectors were found any other way. In
practice it is rarely present — don't rely on it as a routine deliverable.
```

The reliable ways to get generated vectors out are the campaign database
(`faultflow.sqlite`) and `coverage_report.json` below, or
`sim --scan --export-patterns PATH` — a distinct, JSON-format mechanism (see
[Running without the shell](running_without_shell.md)). With `[atpg] compaction`
on (`reverse` by default) the export holds only the patterns compaction kept, in
their order; with `compaction = none`, every pattern ATPG accepted. When a `[blackbox]`
output of unknown value reaches a scan flop, each exported pattern carries an
`unload_mask` parallel to `expected_unload` (per chain, `true` = compare): a
`false` bit is don't-care, since that flop captured the unknown value (with
`[simulation] engine = x`, the bits the X engine finds unknown in that pattern,
and the unknown primary outputs left out of its values). When a
non-scan flop settles during the test (a reset synchronizer, see `[scan]
nonscan_cells`), each pattern carries `preamble_cycles`: the scan-clock pulses,
scan enable off and the holds applied, to give before its load. With scan
compression every pattern carries at least one: it clears the decompressor's ring,
which a load right after the previous unload wouldn't. It also carries
`channel_seqs`, what a tester drives on the compression channels while the chains
load: per channel (the k-th bit of the channel port), one bit per shift of the load,
the `warmup` shifts that only fill the ring first, so `warmup` more than the longest
chain; `load_seqs` is the stream the decompressor makes of it, from shift `warmup` on.
A `patterns.json` from before the continuous decompressor carries `seed`, or one word
held all the load, and has to be exported again. With
`include_reset_faults`, a pattern may set a reset input active in its
`capture_pi_values` to test the reset; it then carries `shift_pi_values`, the values
those inputs hold everywhere but the capture (inactive: a scan flop's reset acts
during shift too). A transition pattern carries `launch`: `loc`, a functional clock
pulse between the load and the capture, or `los`, one more shift with scan enable on
and each chain's `launch_scan_in` bit at its scan input. In a design with more than one
capture set (see [`[clocks]`](configuration.md)), every pattern carries
`capture_clocks`, the scan clocks its launch and capture pulse: the others stay at their
off levels, their flops holding the load, while the load and unload shift every chain.
A run for both fault models
exports its patterns with a launch first, then the ones without, each with `models`: the
fault models that need it (`stuck_at`, `transition`). A model's patterns alone show every
fault its report counts.
`capture_pi_values` holds the
primary inputs' values and the primary outputs' expected values at the capture
(but an output a blackbox's unknown value reaches); a bus port's bits are named
`port[i]`. With `[scan] test_setup`, every pattern carries the program as `setup`, the cycles to give before everything else. An EXTEST pattern of the wrapper `ff.py wrap` puts on loads and unloads
the wrapper chains alone: it carries `shift_length`, their longest, the shifts its
load and its unload take; the core's chains shift as many bits, uncompared. `write-patterns` writes the export as STIL, the cycles a tester applies
(see [Running without the shell](running_without_shell.md#write-patterns)). External
vectors supplied
with `sim --ext` use the same plain-text format as `patterns.test` and require a
same-stem `.bench` sidecar that fixes the primary-input order; they are graded for
stuck-at faults only, on designs without flip-flops.

## `faultflow.sqlite`

The campaign database under `.faultflow/`. It holds the fault list, per-fault
detection records, generated vectors, run metadata, and timing — and is shared by the
combinational and scan campaigns. `status` reads its current state; `--clean` deletes
it. `ff.py jtag` keeps its grades in side tables (`jtag_runs`, `jtag_detections`,
`jtag_possible`, `jtag_mbist`), keyed to the scan campaign's fault rows: a new scan
campaign has new fault rows, so an older JTAG grade simply stops applying.

`cell_names` holds a short name for every cell of a netlist, keyed by the netlist file's
hash: `C12` for the gate the netlist calls `_1234_`, `FF7` for a flip-flop, `L` for a
latch, `CG` for a clock gate, `BB` for a blackbox. The design's cells keep their names
when scan insertion, a wrapper or compression adds others. An added block's cells have
its tag in front (`DEC` and `CMP`, the decompressor and compactor; `TAP`, `IJ` and `BS`,
the TAP, its IJTAG network and boundary register; `WSP`; `MB`, memory BIST), as in
`TAP_FF3`, and a wrapper boundary cell has one name for its mux, gate and flop, `WI5` on
an input and `WO5` on an output. A netlist with names of its own like `C12` gets `C_12`
instead. The commands that [look around the netlist](tcl_shell.md#look-around) take and
show these names.

```{warning}
The database uses the default (rollback) SQLite journal mode, not WAL. WAL is not
reliable on a Windows drive mounted into WSL (`/mnt/c/...`), so do not switch it on
when the workspace lives on such a path.
```

## `oracle_response.json`

Produced by `run` (OpenTestability oracle mode). A flat JSON document — validated
against [`schemas/oracle_response.schema.json`](https://github.com/ranaumarnadeem/faultflow/blob/main/schemas/oracle_response.schema.json)
— carrying `backend`, `coverage_percent`, `fault_coverage_percent`, `vector_count`,
a `terminal_reason` (`target_reached` / `exhausted` / `timeout`), and the
`undetected_faults` and `per_node` arrays. See [External tools](../external_tools.md).
