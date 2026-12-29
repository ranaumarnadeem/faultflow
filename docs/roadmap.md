# Roadmap

This is faultflow's forward plan: what is implemented today, what is planned next, and what
stays out of scope.

## Done

Implemented today:

- Bit-parallel combinational simulation, cross-checked against a scalar golden
  reference; binary (two-valued) signals.
- SQLite campaign database, input fingerprinting and resume, the Tcl shell and the
  batch CLI, the Yosys runner, and coverage reporting.
- The optional iverilog verification gate.
- Posedge **and** negedge D flip-flops (simulated, not just mapped), asynchronous
  set/reset, scan-chain insertion, and scan SAT ATPG.
- Native C++ SAT ATPG on CaDiCaL, with cone-of-influence CNF restriction, escalating
  per-fault conflict caps (reproducible under any load), parallel multi-process
  solving, equivalence-only fault
  collapsing (never dominance, so coverage is provably unchanged), and both
  reverse-order and dynamic (sim-verified cube-packing) test-set compaction.
- Two PDKs: SkyWater Sky130 HD (default) and OSU035, driven by JSON cell maps.
- **Transition faults** — slow-to-rise / slow-to-fall, two-frame combinational broadside
  plus scan launch-on-capture (LOC) and launch-on-shift (LOS), with a two-frame iverilog
  verification gate.
- **One pattern set for stuck-at and transition faults** (`model = stuck_at,transition`):
  the transition patterns are graded for stuck-at faults, stuck-at ATPG adds only what
  they leave, as launch-on-capture patterns where that still detects the fault, and the
  whole set is compacted for both models at once. Each model has its own coverage report,
  every exported pattern names the models that need it, and the STIL has one pattern block
  with a launch clock and one without, or a file each.
- **IEEE 1500 wrapper test modes** (functional / INTEST / EXTEST), a native shiftable
  wrapper boundary register, hierarchical block-to-SoC coverage aggregation, and
  scan-pattern retargeting.
- **Multi-clock** scan test: declared clocks with their off levels, one capture set per
  pattern (a domain, its `[clocks] groups`, and domains no data path joins to it),
  transition faults only another domain launches `excluded_cross_domain`, and
  falling-edge flops scanned by test-mode clock inversion.
- A **DFT rule check** command (`rule_check`) whose structural rule set continues to grow.
- OpenTestability test-point insertion (`add_tp` / `reject_tp`) and coverage-oracle mode
  (`run -c`).
- **Blackbox instances** (`[blackbox]`): memories and macros modeled as test
  boundaries, or, in scan, as opaque cells whose unknown outputs are masked.
- **Scan test-pattern compression and response compaction** (`scan-compress` /
  `scan-compact`): a continuous-flow decompressor (a ring generator that takes the channel
  bits on every shift, and a phase shifter) in front of the scan inputs and a static
  XOR-tree space compactor behind the scan outputs, each structurally self-checked. SAT
  ATPG solves through the decompressor, so every compressed pattern is a load it can
  make, and the composed chip is written as sky130 Verilog.
- **Broadcast to copies of one block** in a SoC (`soc.dft.broadcast`): the channel
  network tests every copy with one load, each copy's compacted channels on pins of its
  own; INTEST runs once per group and is replayed on every copy before it counts.
- **A SoC's own compression on the blocks' channel network**: the SoC's decompressor
  and compactor share `dft_ci`/`dft_co` with its compressed blocks, the network's first
  entry, so EXTEST and every block's INTEST run on one chip and one set of pins.
- **Blocks' IEEE 1500 WSPs behind the SoC's TAP** (`soc.test_access`), the IEEE 1687
  way: their WSP chain is a segment of the IJTAG network behind a SIB, each mode's
  program writes every block's WIR through the TAP, and the TAP's program tests the
  WIRs and WBYs at TDO and runs the blocks' 1500 integrity test through the TAP, every
  WIR code included, which sees the instruction decode. Scan tests use the parallel
  instructions (WS_EXTEST as the EXTEST stays on WSP pins).
- **Scan pattern export**: JSON (`sim --scan --export-patterns`) and STIL (IEEE 1450,
  `write-patterns`), with each load overlapping the previous unload by default. Every
  exported flow is replayed on the sky130 cell models in the test suite.
- **Looking around a design** (`show_cell`, `get_fan_in`, `get_fan_out`, `trace_root`,
  `trace_path`, `show_chain`, `list_faults`, `show_fault`): short names for cells (`C12`, `FF7`),
  what drives a signal and what it drives, and what became of a fault, in the shell and from
  `ff.py`.
- **Waveforms** (`write_vcd`, `view_wave`): the exported pattern that shows a fault, played on
  the good and the faulty chip and written as a VCD for GTKWave or Surfer, or a new pattern ATPG
  makes for that fault alone (`-new`). Plain scan patterns,
  stuck-at and launch on capture, and combinational vectors.
- **New patterns for a finished campaign** (`new_pattern`, `commit_patterns`): made for faults you
  name or taken from a file, then graded with the campaign's own, and the ones no longer needed
  dropped. `write_patterns -append` adds them to an STIL that is there.
- **Why a fault is missed** (`show_block`): whether a pattern activates it, and which gate input
  stops its effect; over all patterns, what stops it most.
- **Logic diagnosis** (`diagnose`): which stuck-at or transition fault explains what a tester, or the
  testbench, saw fail, best first. `write_fail_log` makes the log a fault would give.
- **A Verilog testbench** (`write_testbench`) of the exported patterns, for Icarus Verilog or any
  other simulator, which names every wrong bit.
- **A chain test** before the patterns in the STIL: `00110011` through every scan chain, which
  tells a broken chain from broken logic.
- **Two tester clock speeds** (`[clocks] test_mhz`, `functional_mhz`, by clock where they
  differ): the STIL runs a transition pattern's launch and capture at functional speed.
- **Per-fault CNF export** (`write-cnf`): the CNF native ATPG solves for one fault, as
  DIMACS with a JSON variable map, for other solvers and proof checkers.
- **Scan-cell techmap verification** (`write_netlist -scan -techmap -verify`): the
  techmapped netlist is fault-free simulated against the generic scan design.
- **autoMBIST integration** (`autombist-generate`): autoMBIST's MBIST design
  synthesized for scan test, memories as blackboxes, optionally wrapped for JTAG
  access, with coverage broken down by instance category.
- **MBIST insertion** into a user's chip RTL (`list-memories`, `mbist-insert`): an
  autoMBIST collar, in a shell, in place of each configured memory, optionally behind a
  TAP with a dedicated IJTAG_ACCESS instruction and an IJTAG network (warptap); frozen
  DFT synthesis, settled non-scan reset synchronizers, and RTL and netlist SDCs of the
  inserted crossings. Memories compiled with spare rows and columns, with or without repair.
- **JTAG network-integrity grading** (`jtag`): a TCK program played through the TAP of
  the scanned netlist and graded at TDO, after an X-isolation proof, with scan and JTAG
  coverage combined. On the X engine it also grades the BIST run `mbist-insert` writes,
  the memories' outputs unknown.
- **A cell-level IEEE 1500 wrapper** (`wrap`): boundary cells of real sky130 cells, set by
  mode pins or an IEEE 1500 wrapper serial port (WIR, WBY, test setup programs); INTEST,
  EXTEST, the SoC project flow and retargeting as scan tests that replay on the cells;
  the WSP's own faults graded by its integrity program (`wsp`).
- **A second simulation engine with unknown values** (`[simulation] engine = x`,
  opt-in; the two-valued engine stays as it is, every result it gives unchanged). Two
  words per net carry 0, 1 and X, checked lane by lane against a scalar reference that
  enumerates the existing truth tables; with no unknown in a run it gives exactly the
  two-valued engine's results. An `x` or `z` bit of the netlist is unknown, a fault
  shown only through an unknown is possibly detected (its own status, credited
  `[fault_model] possible_credit`, 50% by default), and the engine models
  level-sensitive latches, combinational loops (settled from their last values by
  two-phase ternary simulation, so a loop of gates that holds a value keeps it) and
  tristate buffers and buses (one enabled driver gives its value, a conflict or none
  X). SAT test generation solves on the same semantics (a dual-rail CNF) and proves a
  fault redundant only when no value of the unknowns lets any test show it. It grades
  combinational and scan campaigns, stuck-at and transition (`ff.py sim`, `--ext`,
  `--scan`, INTEST, EXTEST, launch on capture or on shift, with compression and
  compaction); a transition counts only where its launch is known in both frames. In
  a scan run a blackbox output of unknown
  value and a frozen non-scan flop are unknown in place of the cone masking, and the
  scan protocol powers every flop up unknown, so an observation point is unknown only
  in the patterns that let an unknown reach it. JTAG and WSP network-integrity grading
  run on it with every flop powered up unknown; a WSP fault counts when every power-up
  state changes some care bit, not necessarily the same one (multiple observation
  times, decided by SAT). With `engine = x`, `ff.py jtag` grades a boundary-scan
  register on a chip with unknown outputs the same way, and credits what stays possible
  at the possible credit; an inout pad the chip drives through a tri-state driver gets
  a control and a bidirectional boundary cell, and the tester drives it through a driver
  of its own where the register has released it. Its synthesis maps a design's latches
  and `1'bz` drivers onto the library's own cells. It doesn't yet model launch-on-shift
  transition faults in a design with several capture sets, which it refuses.

## Planned

Each item links to its GitHub issue; contributions are welcome there. First, every
feature on `dev` gets benchmark numbers so `dev` can be merged into `main`
([#31](https://github.com/ranaumarnadeem/faultflow/issues/31)).

Then one test set graded and topped up across more fault models. Stuck-at and transition
faults share one today (`[fault_model] model = stuck_at,transition`): each detection is
credited to every model it serves, only what is left is topped up, and compaction loses no
model's coverage. The models below join it. In build order:

- **Detection counts** ([#13](https://github.com/ranaumarnadeem/faultflow/issues/13)). Each fault keeps how many patterns detect it, not only the
  first. That gives n-detect grading, the nmin and navg metrics, and a bridging-coverage
  estimate with no new fault list.
- **The rest of the stuck-at and transition set** ([#14](https://github.com/ranaumarnadeem/faultflow/issues/14)). It covers plain scan runs today. Next
  come compression and response compaction, then blackboxes and non-scan cells, the X
  engine and the wrapper modes.
- **A conditional stuck-at fault type** in the SAT encoder ([#15](https://github.com/ranaumarnadeem/faultflow/issues/15)): a stuck-at that counts only
  under a condition on other nets. Built once, it carries the three models below.
- **Bridging faults** ([#16](https://github.com/ranaumarnadeem/faultflow/issues/16), [#17](https://github.com/ranaumarnadeem/faultflow/issues/17)). A bridge list weighted by critical area, extracted from the
  routed layout (OpenROAD), graded with the stuck-at set first, with ATPG only on the
  bridges left.
- **Cell-aware faults** ([#18](https://github.com/ranaumarnadeem/faultflow/issues/18), [#19](https://github.com/ranaumarnadeem/faultflow/issues/19)). Defects inside each Sky130 cell characterized with ngspice into
  per-cell detection conditions, then graded and topped up.
- **IDDQ strobe selection** ([#20](https://github.com/ranaumarnadeem/faultflow/issues/20)). No new ATPG: the existing set is graded for leakage faults,
  and a small number of patterns (about 10 to 20) is picked to be measured.

After that:

- **More diagnosis** ([#21](https://github.com/ranaumarnadeem/faultflow/issues/21)). The broken flop of a scan chain, two faults at once, and
  compressed or compacted patterns.
- **On-chip clock controller** ([#22](https://github.com/ranaumarnadeem/faultflow/issues/22)). Inserted at-speed launch and capture pulses from the
  chip's PLL, so launch-on-capture patterns don't need at-speed clocks from the tester.
- **Timing-aware transition test** ([#23](https://github.com/ranaumarnadeem/faultflow/issues/23)). Path slack from OpenSTA steers detections onto
  long paths, for small-delay defects.
- **Logic BIST** ([#24](https://github.com/ranaumarnadeem/faultflow/issues/24)). A pattern generator and signature register (PRPG and MISR), with
  X-bounding and OpenTestability test points, for in-system test.
- **Low-power test** ([#25](https://github.com/ranaumarnadeem/faultflow/issues/25), [#26](https://github.com/ranaumarnadeem/faultflow/issues/26)). Shift and capture power estimated per pattern, and don't-care
  bits filled to cut switching instead of randomly.
- **Integrations.** OpenSTA as an optional timing source
  ([#27](https://github.com/ranaumarnadeem/faultflow/issues/27)), FaultFlow as Difetto's
  ATPG and fault simulator ([#28](https://github.com/ranaumarnadeem/faultflow/issues/28)),
  reading OpenROAD's scan chains ([#29](https://github.com/ranaumarnadeem/faultflow/issues/29)),
  and a LibreLane flow step ([#30](https://github.com/ranaumarnadeem/faultflow/issues/30)).
- **Visualization** (`ff.py viz`): scan chains, the cone around a fault, and where
  undetected faults cluster, as one self-contained HTML file built from a run's outputs,
  with no change to the simulator. Static views come first: scan chains coloured by
  coverage, one fault's cone, and coverage by instance. An interactive viewer follows only
  if those prove useful.

## Not supported yet

Hierarchical compression, IJTAG static control and boundary scan are in; these parts are
not, and are put off until asked for:

- **A `[scan] test_setup` program of your own in a project**: refused, since the blocks
  and the SoC would each need their own.

## Deferred

Decided against for now, so that the limits are written down:

- **Scan on inout pads.** `ff.py jtag` drives a released inout pad as a tester does; the
  scan flow (simulation, ATPG, pattern export, STIL, the replays) does not, so logic
  behind a pad the chip's own driver has released reads X and is only possibly detected.
  It adds no over-credit. It matters only to chips with bidirectional buses. The work is
  a tester driver on each pad in the scan protocol, the ATPG view and the pattern
  formats. See [Inout pads](user_guide/mbist.md#inout-pads).

## Scope boundaries

The default engine stays two-valued: a latch is a cell it does not model, a netlist
with a combinational loop is refused, a tristate cell is a hard error, and an `x` or
`z` bit in a netlist is tied to 0. The X engine (`[simulation] engine = x`) models all
of them, in combinational and scan runs, stuck-at and transition. These were
once listed as
permanent exclusions. That decision was reversed on 2026-11-10: latches need an unknown
state, and the earlier reason (that Verilator took years to get X-state right) does not hold,
since Verilator is a two-state simulator by design.

These stay out of scope:

- **Clock-domain-crossing (CDC) verification is out of scope.** Metastability and
  synchronizer checking are a separate signoff concern, not a fault-testing one. Multi-
  clock *fault testing* (modeling more than one clock so flip-flops clock correctly
  during the test protocol) is in scope; CDC *verification* is not.
- **OpenSTA is an optional, later timing source only** — real path delays for the
  at-speed capture window — never a CDC provider. Transition testing ships on metadata
  timing first.

See [External tools](external_tools.md) for the autoMBIST integration and the planned
OpenSTA direction.
