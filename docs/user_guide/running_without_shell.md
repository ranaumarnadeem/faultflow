# Running without the shell

faultflow's primary interface is the interactive [Tcl shell](tcl_shell.md). This
page documents the **batch CLI** — the same core operations as one-shot,
non-interactive commands driven entirely by `config.ofs`, for scripts and CI where
a live session isn't needed.

```bash
python3 ff.py <command> [options]
```

The `bin/faultflow` wrapper is exactly equivalent (it execs the project's
`venv/bin/python ff.py "$@"`), so once the venv is on your `PATH` you can write:

```bash
faultflow <command> [options]
```

## Common options

These apply to `init`, `sim`, `intest`, `extest`, `status`, `scan`, `scan-status`,
`scan-check`, `scan-techmap`, `rule_check` and the other commands that work on one
design:

| Option | Required | Default | Meaning |
|---|---|---|---|
| `--top NAME` | yes | — | Top module name |
| `-c`, `--config PATH` | no | `config.ofs` | Path to the `.ofs` config file |
| `--set SECTION.KEY=VALUE` | no | — | Override any option of the `.ofs` for this run, e.g. `--set atpg.workers=4` (repeatable). The file doesn't change |

`project`, `add-clock`, `shell`, and `run` each take a different shape
of options — see their own sections below.

## `init`

```bash
python3 ff.py init --top <top> -c config.ofs
```

Create the `output/<top>/` workspace and its `.faultflow/` internals (including the
SQLite database), and record the input fingerprint. Run this once before `sim`.

## `sim`

```bash
python3 ff.py sim --top <top> -c config.ofs [options]
```

Run combinational stuck-at (or transition) ATPG and fault simulation. This is the main
command.

| Option | Meaning |
|---|---|
| `--purge` | Remove transient junk inside `.faultflow/` before the run |
| `--clean` | Remove the entire `.faultflow/` internal workspace first; deliverables under `output/<top>/` are kept |
| `-v`, `--verify VALUE` | Override `[simulation] verify` for this run (a boolean) |
| `--ext PATH` | Use external `.test` vectors instead of ATPG; requires a same-stem `.bench` sidecar for PI order. Stuck-at only: refused with `fault_model = transition` (or `--model transition`), since each vector is one combinational vector, not a launch/capture pair. Combinational designs only: refused on a design with flip-flops (each vector is graded on its own from power-up, the clock low before it, while a tester applies the vectors in sequence, so the flops' state and clock edges on the chip differ from the grade's); run ATPG with `--scan` instead |
| `--max ROUNDS` | Maximum progressive ATPG rounds (default: `[atpg] max_rounds`, which itself defaults to 20); must be ≥ 1 |
| `--scan` | Run full-scan stuck-at ATPG on the reduced pseudo-PI/PO view |
| `--bypass` | With `--scan`: through the [compression bypass](configuration.md#bypass), the chains on their plain pins, as without compression. A campaign of its own, beside the compressed one |
| `--serial-ref` | Run isolated serial reference diagnostics; does not update production coverage. Cannot be combined with `--ext` |
| `-t PCT` | Target coverage percent at which to stop ATPG (default: `[report] threshold`); must be in `(0, 100]` |
| `--model {stuck-at,transition,"stuck-at,transition"}` | Override `[fault_model] model` for this run. `transition` with `collapsing = true` is rejected. Both, with `--scan`, make [one pattern set for the two](configuration.md#one-pattern-set-for-both-fault-models) |
| `--engine {two_valued,x}` | Override `[simulation] engine` for this run ([the X engine](configuration.md)) |
| `--launch {loc,los}` | Override `[fault_model] launch` for this run: a scan transition test launches on capture or on shift |
| `--export-patterns PATH` | Export scan ATPG patterns as JSON to `PATH` (requires `--scan`); input for `write-patterns --patterns`. With `[atpg] compaction` (`reverse` by default) only the patterns compaction kept, in their order; with `compaction = none`, every pattern ATPG accepted. A resumed campaign's export holds its earlier runs' patterns too (carried from their export, then this run's), so it always reproduces the campaign's coverage; if no unchanged export of the earlier runs exists, the run is refused and asks for `--clean` |

The `--ext` sidecar (`.bench`) is a BENCH-format netlist of the same circuit; faultflow
reads it only to recover the primary-input ordering that the `.test` vector columns map
onto.

## `wrap`

```bash
python3 ff.py wrap --top <top> -c config.ofs [options]
```

Put an IEEE 1500 wrapper on the design's ports, as `[wrap]` says. Every data input
and every output bit gets a boundary cell of three sky130 cells: a mux choosing the
bit's functional value or the cell's flop, an and2b gate driving the bit's safe value
(0) when the cell's side is decoupled, and a flop capturing the mux's output (scan
insertion makes it a scan cell). Two mode pins choose the mode:

| `intest` | `extest` | Mode | Input cells | Output cells |
|---|---|---|---|---|
| 0 | 0 | functional | pass the port bit to the core | pass the core's value to the port |
| 1 | 0 | INTEST | drive the core from their flops, holding them | drive their ports at 0, capture the core |
| 0 | 1 | EXTEST | drive the core at 0, capture their ports | drive their ports from their flops, holding them |

Clocks and asynchronous clears and presets stay unwrapped. So do the ports or bits
`[wrap] exclude` names. An input that reaches a clock, clear or preset only through
other logic is refused, and so is an inout port: name it in `exclude`. The design
must not be scanned yet.

It writes `<top>_wrapped.json` and `<top>_wrapped.v` under `output/<top>/`, and the
table of port bits (wrapped or not, and why) as `wrap.rpt`.

| Option | Meaning |
|---|---|
| `--dry-run` | Only print which port bits get a boundary cell, and why |
| `--clock`, `--exclude`, `--intest`, `--extest`, `--control`, `--extest-instruction` | [`[wrap]`](configuration.md)'s `clock`, `exclude`, `intest_pin`, `extest_pin`, `control` and `extest_instruction`. What you give is kept in the `.ofs`, with `enabled = true` |

To scan a wrapped design, set `[wrap] enabled = true`: `ff.py scan` then wraps the
netlist first and scans the result. The wrapper's flops go on chains of their own after
the core's (`[scan] wrapper_chains`), and the scan manifest's `wrapper` entry records
each boundary cell, its nets and its place on those chains. A scan test of the wrapped
design holds both mode pins at 0, so it tests the core and the wrapper in functional
mode; its patterns replay on the sky130 cells and export as STIL like any other. INTEST
and EXTEST of this wrapper are `intest` and `extest`.

## `intest`

```bash
python3 ff.py intest --top <top> -c config.ofs [options]
```

IEEE 1500 INTEST: a scan test of the core through the wrapper. Equivalent to
`sim --scan` with the test mode forced to `intest`. It needs the wrapper `ff.py
wrap` puts on (`[wrap] enabled`); a design without it is refused.

It is a scan test of the
wrapped block with the INTEST mode pin held at 1 and the EXTEST one at 0: each input
cell drives the core from its flop and holds that value, each output cell drives its
port at 0 and captures the core. The block sits in its SoC, so whatever drives its
wrapped inputs is unknown, and nothing observes its wrapped outputs. FaultFlow models
that surroundings as a blackbox whose outputs are unknown, X:
- A pattern sets no wrapped input and compares no wrapped output, and every credit
  holds whatever the surroundings drive. The input cells' held muxes keep their
  value out of the core, in shift as in capture, so it costs nothing: a clock gate a
  wrapped input enables is tested like any other.
- A stuck-at that would let it in -- the INTEST mode pin, or an input cell's mux
  select, stuck at 0 -- is `blackbox_unresolved` from the start. So is any fault
  only the surroundings could test.
- The system side of the wrapper is EXTEST's to test: each input cell's port bit,
  each output cell's mux input from its flop, its gate's input from the mux and its
  port bit, and the stuck-ats on a mode pin at the value EXTEST holds it from
  (INTEST at 1, EXTEST at 0). INTEST leaves them to it, `excluded_wbr_decoupled`.

With transition faults, launch-on-capture launches nothing at an input cell, which
holds through launch and capture: a transition starting there needs the
surroundings (`blackbox_unresolved`). Launch-on-shift launches it with the last
shift. The coverage report's `wrapper` entry breaks the result down by part: the
core, the boundary cells and the mode pins.

| Option | Meaning |
|---|---|
| `--purge` | Remove transient junk inside `.faultflow/` before the run |
| `--clean` | Remove the `.faultflow/` internal workspace before the run; deliverables are kept. Needed when switching between `sim --scan` and `intest` — test mode is part of the campaign fingerprint; `extest` is a campaign of its own |
| `--max ROUNDS` | Maximum progressive ATPG rounds (default: `[atpg] max_rounds`) |
| `-t PCT` | Target coverage percent (default: `[report] threshold`) |
| `--export-patterns PATH` | Export the scan patterns as JSON, for `write-patterns`. On the wrapper `ff.py wrap` puts on they replay on its sky130 cells with the wrapped inputs at X |
| `--bypass` | Through the [compression bypass](configuration.md#bypass), as `sim --scan --bypass` |

## `extest`

```bash
python3 ff.py extest --top <top> -c config.ofs [options]
```

IEEE 1500 EXTEST: the wrapper's own test, at the block's ports. Takes the same
options as `intest`.

It needs the wrapper `ff.py wrap` puts on (`[wrap] enabled`), as `intest` does.
It is a scan test of the block's graybox, with the INTEST mode pin held at 0 and
the EXTEST one at 1: each
output cell drives its port from its flop and holds it, each input cell captures its
port and keeps the core at 0. The graybox is the block's boundary cells; everything
else, the core, is one blackbox whose outputs are unknown -- the held output cells'
muxes keep them out, so the core costs nothing and none of its faults is graded:
- The test shifts the wrapper chains alone. Each exported pattern says how long
  (`shift_length`); the core's chains shift along, uncompared. Nothing the core
  drives is compared, its chains' scan outputs included.
- With a WSP and `[wrap] extest_instruction = WS_EXTEST` it shifts the boundary
  register through the WSP alone, `wsi` to `wso` on `shiftwr`, the core unclocked
  (see [Configuration](configuration.md), "EXTEST through the WSP"); each pattern
  says so (`access`).
- A stuck-at that would let the core out -- the EXTEST mode pin, or an output
  cell's mux select, stuck at 0 -- is `blackbox_unresolved` from the start.
- What INTEST owns (see `intest`) is left to it, `excluded_wbr_decoupled`.
- The core's asynchronous resets are held inactive, as the block's own scan test
  holds them.
- It is a campaign of its own, beside INTEST's: switching between the two needs no
  `--clean`.
- At speed it launches on shift (`[fault_model] launch = los`): on capture it
  launches nothing at the boundary, where the output cells hold and the input cells
  capture the same port values twice, so `launch = loc` is refused.

## `project`

```bash
python3 ff.py project -p project.json [--clean] [--max ROUNDS] [-t PCT] [--export-patterns PATH] [--bypass]
```

The hierarchical test of an SoC: each block's INTEST and the SoC's EXTEST, added
into one chip coverage number in which every fault counts once. This command takes
**`-p`/`--project` instead of `--top`** — the manifest names the blocks and the SoC.

| Option | Required | Meaning |
|---|---|---|
| `-p`, `--project PATH` | yes | Project manifest JSON (`faultflow_project_v2`) |
| `--clean` | no | Clean each scope's workspace before running |
| `--max ROUNDS` | no | Maximum progressive ATPG rounds per scope |
| `-t PCT` | no | Target coverage percent per scope |
| `--export-patterns PATH` | no | Write the SoC's EXTEST patterns, as the composed SoC takes them (as STIL: `project write-patterns`) |
| `--bypass` | no | The SoC's EXTEST through the [bypass](configuration.md#bypass) of the SoC's own compression: a campaign of its own, and the chip number with it |

Each block is wrapped and scanned on its own first: `[wrap] enabled = true`, then
`ff.py scan` and `ff.py scan-check`. The project composes the SoC from those frozen
scan netlists and the glue's RTL, never re-synthesizing across a block's boundary.
The manifest (paths resolve against its directory):

```json
{ "schema": "faultflow_project_v2", "name": "soc2", "base_config": "config.ofs",
  "blocks": [ {"name": "blkA", "top": "alu_acc", "soc_instance": "u_a",
               "generic_json": "output/alu_acc/alu_acc_scan.json",
               "scan_manifest": "output/alu_acc/.faultflow/manifests/scan_manifest.json"} ],
  "soc": {"top": "soc_top", "rtl": "soc_glue.v", "hold": {"test_en": 1}} }
```

- `base_config` (default `config.ofs`): the cell map and Liberty the glue is
  synthesized with, and the settings every scope runs with.
- Each block: its `name`, its `top` module, `soc_instance` (its instance in the
  glue), and what `ff.py scan` wrote for it (`generic_json`, `scan_manifest`).
- `soc`: the glue's `top` and `rtl`; `hold` (optional), SoC inputs the SoC's tests
  hold, beside `[scan] hold`; `dft` (optional), `{"channels_in": N, "channels_out": M}`:
  the pin budget for the channels of blocks with scan compression (below), and
  `"broadcast": true` to test copies of one block at once (below);
  `test_access` (optional), SoC inputs put behind a JTAG TAP instead of pins
  (below).

What the glue must do:
- bring every block's chains to SoC pins, directly or through other blocks' chains;
  each SoC chain is all wrapper flops or all core flops;
- drive each block's mode pins (`wbr_intest`, `wbr_extest`) from SoC inputs,
  through buffers or inverters at most;
- drive each block's test-mode input (the `test_mode_port` its scan manifest records,
  where `ff.py scan` turned falling-edge flops onto it) from one SoC input, through
  buffers: the SoC's scan test holds that input at 1;
- share one scan enable, an SoC input;
- be combinational.

**Static test inputs behind a TAP.** With `soc.test_access` the mode pins (or other
inputs a test holds) need no SoC pins:

```json
"test_access": {"controls": ["wbr_intest", "wbr_extest"],
                "reset": {"port": "rst_n", "active": "low"},
                "jtag": {"tck_max_mhz": 20}}
```

`controls` names one-bit glue inputs, each a mode pin or held by `soc.hold` or
`[scan] hold`; `reset` is a SoC input the SoC's tests hold inactive; `jtag` takes the
keys of the `mbist-insert` file's (`tck_max_mhz`, `idcode`, `bsdl_entity`). FaultFlow
puts a TAP and an IJTAG network (warptap) into the composed SoC under
`faultflow_access__`: the controls leave the chip, the pins `tck`, `tms`, `tdi`,
`tdo` and `trst_n` join it, and each control becomes a WRITE TDR that clears on TRST
and the chip reset. Per test mode a setup program loads the mode's values through the
TAP; the SoC's patterns (EXTEST and retargeted INTEST) start with it, and the tests
hold `trst_n` at 1, `tck` at 0 and the reset inactive. The ICL and BSDL are written
in the SoC scope's workspace (`.faultflow/test_access/`).

The SoC's own compression and compaction (below) go with a TAP: their channel ports are
then named `comp_si` and `comp_so`, since `tdi` and `tdo` are the TAP's, unless
`channel_port` names them otherwise. With `[compression] bypass = true`, `comp_bypass`
(`bypass_port`) may be one of the `controls` too, though it is no glue input: the bypass
is then a TDR and no pin of the chip. Each mode gets a second program that opens it, which
the patterns of a `--bypass` run start with.

The TAP's faults are JTAG's (`excluded_jtag`), never graded by scan; where a control
enters a boundary cell, the fault is the cell's and scan grades it, as with a pin. After
EXTEST the project grades them as [`ff.py jtag`](#jtag) does a chip's: warptap's integrity
program for the TAP and network it inserted (`<soc>_tap_program.json`, beside the ICL) is
played through the composed SoC, with `[jtag]`'s `margin` and `exhaustive_opcodes`. The
report then has a `jtag` block (the TAP's faults, and those detected) and a `combined`
number with scan's; `chip` stays scan's alone. Stuck-at projects only.
With `soc.dft` (below), `dft_sel` may be one of the `controls` in the same way: the network
then reads a TDR as wide as the select, and the chip has no select pins. The modes'
programs leave it at 0, and each compressed block gets an INTEST program of its own with
its number, which its retargeted patterns start with.

Blocks a WSP controls go behind the TAP too, as IEEE 1687 has it: their WSP chain
becomes a segment of the TAP's IJTAG network behind a SIB, and the SoC's WSP pins
(`wrck`, `wrstn`, `selectwir`, `shiftwr`, `capturewr`, `updatewr`, `wsi`, `wso`) leave
the chip. `controls` may then be empty. Each mode's program writes the mode's
instruction into every block's WIR through the TAP (PDL `iWrite u_a.WIR`), WRCK is TCK,
and a scan test pulses TCK as the wrapper cells' clock with TMS held at 0, so the TAP
stays in Run-Test/Idle. Build the blocks with `[wrap] wir_reset = true` (the TAP reads
the WIR, which must start known); the TAP's program then tests the WIRs and WBYs at TDO
and owns the WSPs' faults. It also runs the blocks' own IEEE 1500 integrity test through
the TAP (warptap's `wsp_<segment>_*` tests): every WIR code, a serial one with the block's
boundary register on the scan path, so it sees the instruction decode and the serial
paths too. What it can't see is a boundary cell that holds where it should capture (what
it should capture comes from the SoC, unknown to the program), and WBY's hold, which every
read's capture hides. WS_EXTEST as the SoC's EXTEST (the boundary register on WSO for the
scan test) and `ff.py wsp` (no WSP pins left) are refused.

Not yet with a TAP: a block's test-mode input behind the TAP.

A block with scan compression or compaction is spliced as `scan-compress` and
`scan-compact` left it: the glue instantiates it by the ports of its composed chip --
its channel bus (`tdi`, `tdo`), and for the wrapper chains EXTEST loads, the plain
ports `<scan-in>_ext` and, with compaction, `<scan-out>_ext` (see
[EXTEST of a compressed or compacted block](configuration.md#extest-of-a-compressed-or-compacted-block))
-- each on SoC pins of its own, and the core chains' scan ports it no longer has are
left out. The composed chip is spliced in the core's own coordinates, so fault
identities and every block's INTEST are what they are for the scanned block (run
compressed, with the block manifest's decompressor and compactor). The decompressors
and compactors are the *shell*: cells tagged `faultflow_dft`, not part of any scope's
chip number. The SoC's chains are the wrapper chains alone, traced from the SoC's
inputs through each block's plain head port while the EXTEST pin holds its mux open;
the blocks' own chains are checked in their own flows. Blocks a WSP controls aren't
supported with compression yet.

With `soc.dft` the glue leaves every compressed block's channel ports (`tdi`, `tdo`)
unconnected and FaultFlow generates the network to the SoC's pins from the budget
(`faultflow.project.channel_network`): the chip a tester connects to is `<soc>_dft`, the
SoC wrapped in it -- `dft_ci[N]` fans out to every block's channel inputs (a block of
fewer channels reads the low bits), `dft_co[M]` carries the compacted channels of the
block the select bus `dft_sel` names (its low bits, the rest 0), and `dft_sel`'s width is
the blocks' count in bits (pins, or a register [behind a TAP](#project)). A block wider
than the budget is refused. The generated cells
are checked against the budget for every value of `dft_sel` before anything runs. The
graded SoC (the EXTEST scope, the fault identities) is the one without the network;
the network is part of the shell. Every pattern file is the wrapped chip's, EXTEST's too:
its STIL drives `dft_ci` and the select pins at 0.

The base config's `[compression]` and `[compaction]` are the SoC's own: the project runs
`scan-compress` (and `scan-compact`) on the SoC's scope after its scan-check, and its
EXTEST loads the SoC's chains -- the wrapper chains, every one of them -- by channel
words through that decompressor. The patterns are the composed SoC's
(`<soc>_compressed`, or `<soc>_compacted`); they replay on its cells and every credit is
reproduced in the full protocol and on the composed chip. With `[compression] bypass =
true` each chain also has a plain head and tail, and `ff.py project --bypass` runs EXTEST
through them: the same patterns and verdicts as without the SoC's compression. Blocks run
INTEST with the decompressor and compactor their own manifests record, not the base
config's. A SoC whose chains include core chains (blocks scanned without compression,
their chains brought to pins) can't have its own decompressor yet.

With `soc.dft` too, the SoC's own channels share the network's pins: its decompressor
reads `dft_ci` as the blocks' do, and its compactor is the network's first entry,
`dft_sel` = 0, so the blocks take the values after it. Every pin idles at 0 and every TAP
mode program leaves `dft_sel` at 0, so EXTEST's patterns set no select. The SoC's
decompressor and compactor are composed around a copy of the SoC with its blocks'
channel ports punched (the scan manifest's `compose_json`; ATPG still grades the SoC
itself), and the network wraps that composed chip: `<soc>_dft` is the one chip a tester
connects to, the SoC's cells two levels in (`core_inst__core_inst__`). The budget must
cover the SoC's own channels as it covers a block's, the SoC's `[compaction]` needs its
`[compression]`, and their `channel_port`s can't be `dft_ci`, `dft_co` or `dft_sel`.
The bypass pins pass through the network, so `--bypass` and a bypass behind the TAP work
on the same chip.

`project retarget` of a compressed block keeps its INTEST patterns channel data: the
words the tester drives on the block's channel bits -- the SoC pins the glue brought
them to, which the SoC manifest's `compressed_blocks` record -- and the unload it
compares on the block's compactor pins (`access: block:<instance>`; every other SoC pin
idles at 0), on the chip a tester connects to: the SoC in its own decompressor and
compactor, or in its channel network. Every pattern is replayed on that chip first, alone
and each load unloading the one before, and the command stops if one output differs. Without
compaction every chain the pattern compares must end at a SoC output pin; a wrapper
chain that ends at the next block's plain head port doesn't, and the patterns are not
retargeted: compact the block, or bring the chain to a pin.

**Copies of one block, tested at once.** With `"broadcast": true` in `soc.dft`
(`project-channels --broadcast`), blocks that are copies of one block share a select
value too. `dft_ci` already reaches every block, so one load tests every copy, and in
that value each copy's compacted channels come out side by side on `dft_co`: the first
copy on the lowest bits, each on pins of its own, so a failing copy is still told apart.
Copies must be provably the same: the same `top`, the same scanned netlist, and scan
manifests that differ only in where their files are (each file they name compared by
content); each needs scan compression and a compactor, and the copies' decompressors
must take their clock from one SoC pin. A group holds as many copies as `channels_out`
fits side by side (`channels_out` / the compactor's channels); a copy left over, or one
that differs, is tested alone, and the SoC manifest's `dft.broadcast.alone` says why.
The groups (`bcast0`, `bcast1`, ...) take the select values after the blocks', which
keep their own, so the select may need a bit more.

The group's INTEST runs once, on its first copy, and its campaign stands for every copy
in the chip number, each copy's faults under its own name. That holds because the
project then retargets the patterns onto every copy at once (`broadcast_<group>.json` in
the first copy's output directory, `access: group:<name>`) and replays them on the chip,
alone and overlapped, before anything is reported; the run stops if one output differs.
Behind a TAP each group gets an INTEST program of its own, setting `dft_sel` to the
group's value. `project retarget --block bcast0` writes a group's patterns again;
`--block` with a copy's name gives the first copy's patterns on that copy alone. The
report's `broadcast` entries give each group's patterns and tester cycles against the
same patterns applied to one copy after another.

The run:
1. **Compose.** The glue is synthesized with each block as a blackbox, and each
   block's cells are spliced in. The SoC's chains are traced on its cells; per mode,
   the SoC inputs that set the blocks' mode pins are found; the SoC is scan-checked.
2. **INTEST.** Each block's INTEST runs in its own workspace,
   `output/<project>/<block>/`.
3. **EXTEST.** The SoC's EXTEST runs in `output/<project>/soc/`, on the wrapper
   chains alone: each block's core is a stub, and the glue and the boundary cells
   are graded.
4. **Aggregate.** A fault of the SoC stands for the block faults on its net (a wire
   between two blocks' ports is both blocks' port stems) or is the glue's own. Each
   scope owns the faults its own test grades and leaves the rest to the other mode
   (`wbr_decoupled`). Three guards hold, or the run stops:
   - the scopes are distinct;
   - no fault is owned twice;
   - every fault a scope leaves to another is owned there, or accounted for:
     excluded by design, collapsed, proven redundant, or tied to a constant by the
     glue.

It writes `output/<project>/soc_coverage.json` (`faultflow_soc_coverage_v2`) and
`soc_coverage.rpt`: the chip number, and per scope the faults it owns (and
detects), leaves to the other mode, and excludes, and its total. With a graded TAP
(`soc.test_access`) also `jtag` and `combined`, the chip number with the TAP's faults.

A `faultflow_project_v1` manifest (the abstract wrapper's, with an `interconnect`)
is refused, with what to write instead.

### `project retarget`

```bash
python3 ff.py project retarget -p project.json --block NAME --out PATH
```

A block's INTEST patterns, from the project's run, as the SoC takes them. They are
written to `--out` as exported scan patterns, so `project write-patterns` writes
their STIL. No ATPG runs at the top.

- Each block chain is one piece of a SoC chain, as the run traced them. Each
  pattern's load and expected unload go to those positions; every other position
  is fill, loaded 0 and not compared.
- The block inputs a pattern sets come from the SoC inputs that drive them,
  through buffers and inverters. A pattern is refused if it sets one the glue
  ties the other way, or drives from logic.
- Every block is in INTEST: the SoC inputs that set the mode pins are held as the
  run's wrapper record says. Each block's input cells hold, and its output cells
  drive their safe 0, so nothing on the SoC's other inputs reaches this block's
  flops.
- Launching on shift, each block chain's head takes the bit before it on its SoC
  chain. That fill bit is set to the pattern's launch bit; when the block chain
  heads its SoC chain, the SoC chain's launch bit is set instead.

### `project write-patterns`

```bash
python3 ff.py project write-patterns -p project.json --patterns PATH --out PATH [--no-overlap] [--overwrite TRUE]
```

The SoC's scan patterns -- its EXTEST's (`--export-patterns`) or a block's
retargeted onto it -- as STIL: the cycles a tester applies to the composed SoC, as
[`write-patterns`](#write-patterns) writes a chip's.

## `write-patterns`

```bash
python3 ff.py write-patterns --top <top> -c config.ofs --patterns patterns.json -o chip.stil
```

Write the scan patterns `sim --scan --export-patterns` exported as STIL (IEEE 1450):
the cycles a tester applies to the chip, one pattern after another. Each load also
unloads the pattern before, the usual way, with half the shifts: the test setup
program (`[scan] test_setup`) and then the preamble are given once, first, and a last
unload ends the patterns. With `--no-overlap` each pattern is applied alone, as
FaultFlow grades it -- its test setup program, preamble, load, launch, capture and
unload. Nothing an unload compares depends on what shifts in at the same time or on
the inputs a load holds, what the setup program loads holds through every pattern,
the holds keep every flop a preamble settles settled, and each capture's pulse arms
the decompressor's ring clear for the next load, so both give the same results; the test
suite checks both on the cells.
The chip is the scanned netlist, or with scan compression or compaction the one
`scan-compress` or `scan-compact` wrote (with both, the compacted one). Patterns of a
`--bypass` run go through its plain pins, the bypass pin at 1; a file holds either those
or the compressed ones, not both.
The first pattern block, `chain_test`, tests the scan chains themselves: `00110011...` through
every chain at once, with no capture, compared as it comes out. It takes every flop through both
values and both changes, so a tester that fails it has a broken chain, not broken logic. It runs
under the patterns' own test setup and input values, and its expected values are simulated on the
chip's netlist. It adds no coverage: the scan path's faults stay `excluded_scan`.
`--no-chain-test` leaves it out. A chip taken through a decompressor or a compactor has none, nor
has a run on the X engine: the command's output says why.
The patterns of a run for
[both fault models](configuration.md#one-pattern-set-for-both-fault-models) are two
pattern blocks in one burst: `two_clock`, the patterns with a launch and a capture pulse,
then `one_clock`, the ones with a capture alone. Each block is complete in itself, its
first load and its last unload included, so a tester can run either alone, and a
pattern's number is its place in the exported file. With `--split` each block is a file:
`-o chip.stil` gives `chip_two_clock.stil` and `chip_one_clock.stil` (none when no
pattern is of that kind). The patterns are compacted before they are split, so two files
and one file with two blocks are the same test.
The Tcl shell's `write_patterns -patterns PATH -o PATH [-no_overlap] [-split]
[-no_chain_test]` does the same.

| Option | Required | Meaning |
|---|---|---|
| `--patterns PATH` | yes | The patterns `sim --scan --export-patterns` wrote for this scan campaign |
| `-o PATH`, `--output PATH` | yes | The STIL file to write |
| `--no-overlap` | no | Apply each pattern alone: its unload doesn't overlap the next load |
| `--split` | no | Patterns of a run for both fault models: a file for the two-clock patterns and one for the one-clock ones |
| `--no-chain-test` | no | Leave out the chain test |
| `--overwrite TRUE\|FALSE` | no | `TRUE`: write over a file that is there. `FALSE`, the default: an error |
| `--append` | no | Add the patterns the file doesn't have |

What the STIL holds:

- A signal per pin bit (a bus bit is `"port[i]"`), in groups: `_pi` (the inputs but
  the scan clocks, scan enable and scan inputs), `_po` (the outputs but the scan
  outputs), `_si` (the scan inputs; with compression, the channels a pattern's words
  are driven on), `_so` (the scan outputs; with compaction, the compactor's channels),
  `_clk` (the scan clocks) and `_se`.
- WaveformTable `_wft_`: a 100 ns period, inputs changing at 0 ns, outputs
  strobed at 40 ns, the scan clocks pulsing high from 50 ns to 80 ns.
- A transition pattern's launch and capture use a WaveformTable of their own, `_at_speed_`,
  with a period of 10 ns: the two clock edges are that far apart, and the strobe and the
  edges at the same parts of the period. The `[clocks]` keys `test_mhz` and
  `functional_mhz` set both periods. Where a pattern captures clocks of different speeds,
  the launch and the capture have a table each, as long as the slowest clock needs, and
  each clock's edges sit in them one of its own periods apart.
- Without compression or compaction, ScanStructures: each chain's scan input and
  output, length and cells, scan input first.
- One procedure, `load_unload`, which sets every signal itself, since readers
  differ on whether a procedure keeps its caller's signal states: a call passes it
  the inputs' values to hold, it turns scan enable on, then a Shift takes a bit per
  scan input and per scan output each shift. With compression the scan inputs are the
  channels: the decompressor makes the load from the words shifted onto them.
- Per pattern: a `load_unload` call for its load -- comparing the unload of the
  pattern before, or nothing -- a vector for a transition pattern's launch and one
  for its capture (the outputs strobed); then a last `load_unload` call for the
  last unload.
  An unload compares the expected bits, X where a flop captured an unknown value or
  the decompressor's bits come out of a shorter chain. The first of those bits is
  compared: the decompressor always shifts in a 0 first. The preamble is a Loop, once
  first, or before each pattern's load with `--no-overlap`.
- With a test setup program, the `test_setup` macro (MacroDefs): a vector per cycle,
  each setting every signal, the clocks it pulses `P` and the others `0`, nothing
  compared. It is called first, or before each pattern with `--no-overlap`.

These are exactly the cycles the test suite replays on the chip's sky130 cell models,
and an independent STIL parser, Semi-ATE-STIL, reads every file it writes. Version
0.3.2 of that parser crashes on a chip with one data input, at `"_pi" = #`; the tests
read such a file past that one crash.

A file that is there already is an error: `chip.stil already exists: choose a new filename or set
-overwrite TRUE`. `--overwrite TRUE` writes it again. `--append` adds only the patterns it doesn't
have, as a pattern block of their own (`added_1`), and leaves the blocks that are there as they
are. That is right only when the patterns in it are still the first ones of the pattern file, as
after [`commit-patterns --keep-all`](#new-pattern-and-commit-patterns), so the file's header says
which patterns it holds, and it is refused when they changed, or when the file was edited or
written with other options. `write-testbench` follows the same rules.

## `write-testbench`

```bash
python3 ff.py write-testbench --top <top> -c config.ofs --patterns patterns.json -o tb.v
sh tb.sh
```

The same tester cycles as a Verilog testbench, chain test included: it drives the chip's pins,
compares every bit the STIL compares, at the STIL's times, prints each wrong one, and ends in a
line `PASS` or `FAIL`:

```
MISMATCH pattern 12 capture, cycle 340, any: expected 1, got 0
MISMATCH pattern 12 unload, in pattern 13's load, cycle 344, shift 3, scan_out_0: expected 0, got 1
FAIL: 2 of 9120 compares wrong
```

[`diagnose`](#diagnose-and-write-fail-log) reads this output and says which fault explains it.

| File | Holds |
|---|---|
| `tb.v` | The testbench, module `tb` around the chip `dut`: plain Verilog, for any simulator |
| `tb.dat` | The cycles, which it reads with `$readmemh`: run it in their directory |
| `tb.sh` | Compiles and runs it in Icarus Verilog with the chip's netlist and its library's cell models (`verilog_models`), and exits with 0 on `PASS`. `sh tb.sh +dump` also writes the waveform `tb.vcd` |

In another simulator, compile `tb.v` with the two files `tb.sh` names and its two defines:
`FUNCTIONAL`, and a small `UNIT_DELAY`, which the Sky130 flop models need so that a flop takes its
neighbour's old value.

| Option | Required | Meaning |
|---|---|---|
| `--patterns PATH` | yes | The patterns `sim --scan --export-patterns` wrote for this scan campaign |
| `-o PATH`, `--output PATH` | yes | The testbench to write |
| `--pattern N` | no | Only this pattern, or these: `17` or `17,18`. A waveform of a whole set gets large |
| `--no-overlap` | no | Apply each pattern alone |
| `--no-chain-test` | no | Leave out the chain test |
| `--overwrite TRUE\|FALSE` | no | `TRUE`: write over the files that are there. `FALSE`, the default: an error if any is |
| `--append` | no | Add the patterns the testbench doesn't have |

The chip is the fault-free one, with scan compression or compaction the composed one, and a
blackbox's outputs are unknown. Gates have no delay: it checks the patterns, not the chip's timing.

## `shell-coverage`

```bash
python3 ff.py shell-coverage --top <top> -c config.ofs --patterns patterns.json [-o shell.json]
```

Grade the decompressor's and the compactor's own stuck-at faults -- the *shell*
`scan-compress` and `scan-compact` added, which no campaign grades: it grades the core --
by the scan patterns `sim --scan --export-patterns` exported, on the composed chip
itself. A shell fault sits on a net a shell cell drives, on a pin only shell cells read
(the channels') or on a branch into a shell cell; none is a site of the core. Each is
active the whole tester program, the load included, and detected when a compared output
differs from the fault-free chip's with every flop starting at 0 and at 1. FaultFlow's
own simulator runs it, the same cycles `write-patterns` writes. The report (`-o`;
`shell_coverage.json` in the output directory by default) holds the site and fault
counts, the detected count, the percentage and the undetected faults. The count is its
own: it adds nothing to a campaign's denominator or verdicts. A chip with neither
decompressor nor compactor has no shell and is refused.

## `show-cell`, `get-fan-in` and the like

```
python3 ff.py show-cell C12 --top <top> -c config.ofs
python3 ff.py get-fan-in C12/A --depth 3 --top <top> -c config.ofs
python3 ff.py trace-root FF7/D --top <top> -c config.ofs
python3 ff.py list-faults --status undetected --at "C12*" --top <top> -c config.ofs
```

They look around the scanned netlist, or the synthesized one before `scan`, and change nothing in
the campaign. The commands are `show-cell`, `show-chain`, `get-fan-in`, `get-fan-out`,
`trace-root`, `trace-path`, `list-faults` and `show-fault`; the
[shell's](tcl_shell.md#look-around) take the same arguments, and that page says how to name a
place. `--json` prints JSON for a script. Each call reads the netlist again, so on a large design
the shell, which keeps it, is quicker.

## `write-vcd` and `view-wave`

```
python3 ff.py write-vcd --fault 1234 --top <top> -c config.ofs [-o f.vcd]
python3 ff.py write-vcd --node C12/Y --sa0 --top <top> -c config.ofs
python3 ff.py write-vcd --pattern 17,18 --top <top> -c config.ofs
python3 ff.py view-wave --fault 1234 --top <top> -c config.ofs
```

A waveform (VCD) of a pattern on FaultFlow's own simulator, the good chip beside the faulty
one, for GTKWave, Surfer or any other viewer. `view-wave` also opens it.

- **The fault** is a number from `list-faults`, or `--node` with `--sa0`, `--sa1`, `--str` or
  `--stf`. A gate's input pin is that branch alone; a net or an output pin is the stem.
  Without a fault the waveform is the good chip's.
- **The pattern** is the first exported one that shows the fault, found by simulating it, or the
  one `--pattern` names, which also works for a fault no pattern shows. Two or more are
  applied in a row, each loading while the one before unloads. `--chain-test` shows the STIL's
  chain test, alone or before them, with `chain_test` and `scan_test` in `info`. Numbers are places in the
  exported file, from 0. The file is the scan campaign's last `--export-patterns`, or `--patterns`.
- **A new pattern**, with `--new`: ATPG makes one for this fault alone, on the scan campaign's own
  view, and writes it beside the waveform as an export of its own (`f.json`), which
  `write-testbench` and `write-patterns` take. The campaign, its database and its patterns stay as
  they are. A fault the campaign proved untestable is refused, and so is one it leaves out.
- **Without scan**, the vectors of the last `sim` campaign, for a design without flip-flops.

| Group | Holds |
|---|---|
| `info` | `phase`, `pattern`, `shift_count`, `fault_active`, and `fail`: 1 from the strobe where the tester sees a wrong value to the end of that cycle |
| `pins` | The inputs, as the tester drives them |
| `good`, `faulty` | `outputs`; `chains`, each scan chain as one vector, its scan input on the left; `fault_path`, the fault's net and what it reaches; `side_inputs`, the other inputs of those gates |
| `diff` | The same signals, 1 where the good and the faulty chip differ |
| `expected` | What the tester compares; `x` where it doesn't |

To follow a fault, go to `fail`, then back along `diff` to the first signal of `fault_path`.
Beside the VCD is a `.gtkw` file that opens it in GTKWave with these groups, and with the
[short names](tcl_shell.md#look-around) of the gates that drive the nets.

`--signals GLOB` adds nets or cells, `--all-nets` everything, `--depth N` stops the path after `N`
cells, and `--phase capture` (repeatable) writes only that part. Things to know:

- There are no gate delays: signals change at a clock edge or at the start of a cycle.
- A flop that hasn't been loaded yet is `x`. FaultFlow finds these by simulating from four power-up
  states, so a net that is unknown only in a rarer one may show a value before the load ends.
- The fault acts when it acts in the grade that credits it, as `fault_active` shows: not in the
  setup, the preamble or a load, except a load that also unloads the pattern before.
- Not shown yet, and refused: scan compression and compaction, launch on shift, INTEST and
  EXTEST, blackboxes, and the X engine.

## `show-block`

```
python3 ff.py show-block --fault 1234 --top <top> -c config.ofs
python3 ff.py show-block --fault 1234 --pattern 17 --top <top> -c config.ofs
```

Why patterns miss a fault. In one pattern, it says whether the fault is activated, then where its
effect stops:

```
sa0 at C133/A, pattern 3: not detected
  activated: the net is 1, faulty 0
  C133/A  sky130_fd_sc_hd__nor3_1  blocked: C133/B is 1 and C133/C is 1
```

| It says | Meaning |
|---|---|
| `not activated` | The net has the stuck value anyway or, for a transition fault, doesn't make the change |
| `blocked: X is 1` | That input holds the gate's output: the other way, the effect would go on. `or` between inputs: any one would do; `and`: they hold it together |
| `cancelled` | The effect comes in by several inputs, which undo each other |
| `captured` | A scan flop takes it |
| `not captured` | It reaches a flop that doesn't take it in this pattern |
| `an output the tester compares`, `the tester doesn't compare it` | It reaches an output |

Without `--pattern` it goes over every pattern: how many activate the fault, the one its effect
gets farthest in, and what stops it most often. The input at the top of that list is what a test
has to control. For a fault the campaign proved redundant it says so first: no pattern can
detect that one.

The fault and the patterns are given as for [`write-vcd`](#write-vcd-and-view-wave), and the
values are the ones its waveform shows, at the capture. `--limit N` shows more places, and `--json`
prints everything. It covers and refuses the same runs as `write-vcd`.

## `new-pattern` and `commit-patterns`

```
python3 ff.py new-pattern --fault 1234 --top <top> -c config.ofs
python3 ff.py list-new-patterns --top <top> -c config.ofs
python3 ff.py commit-patterns --dry-run --top <top> -c config.ofs
python3 ff.py commit-patterns --top <top> -c config.ofs
```

Add patterns to a finished scan campaign without running it again: for the few faults ATPG gave up
on, say, with its limit raised (`--set atpg.sat_conflict_schedule=10000000`).

- `new-pattern` makes one for a fault, as [`write-vcd --new`](#write-vcd-and-view-wave) does, and
  puts it on a waiting list. `--patterns FILE` puts patterns of your own there, once they are found
  to fit the design. `list-new-patterns` shows the list and how many undetected faults each
  detects, and `drop-new-pattern N` (or `--all`) takes patterns off it. The campaign isn't touched.
- `commit-patterns` puts them into the campaign. Fault simulation runs again on the old patterns
  and the new together, each fault by the full scan protocol, and the patterns no longer needed are
  dropped, old or new. The database, the exported pattern file and the coverage report change
  together, and the old pattern file is kept beside the new one (`p.before_commit.json`).

```
patterns changed: 316 -> 314: 3 new, 5 old ones no longer needed
  2 more faults detected
```

| Option | Meaning |
|---|---|
| `--dry-run` | Say what would change, and change nothing |
| `--keep-all` | Keep every old pattern, with its number, and add the new ones at the end |
| `--json` | Print JSON |

No fault is lost: if the patterns don't show one the campaign credits, nothing changes. Dropping
patterns renumbers the rest, so the STIL and testbench files from before are out of date: run
`write-patterns` and `write-testbench` again with `--overwrite TRUE`, or after `--keep-all` with
`--append`.

The campaign must be the last scan campaign, run with `--export-patterns`, its file unchanged since.
Refused for now: a run for both fault models, and the runs `write-vcd` doesn't show.

## `diagnose` and `write-fail-log`

```bash
python3 ff.py diagnose --fail-log fails.csv --top <top> -c config.ofs
```

A chip fails some patterns: which fault would make it fail exactly like that?

```
12 failing bits in patterns 3, 17, 40
1. sa0 at C41/A (fault 310): explains 12 of 12, predicts none that passed
   the same on these patterns: sa0 at C41/B, sa1 at C41/Y
2. sa1 at FF7/Q (fault 58): explains 10 of 12, predicts 3 that passed
```

Every stuck-at fault of the logic is played on the patterns that failed, by the full scan protocol,
and the best of them on the patterns that passed; with launch-on-capture patterns the transition
faults are too (`str`, slow to rise, and `stf`, slow to fall). The places are named as
[`show-cell`](#show-cell-get-fan-in-and-the-like) and [`write-vcd`](#write-vcd-and-view-wave) take them.

The fail log is the output of [`write-testbench`](#write-testbench)'s testbench as it is, or a CSV
with a line for each wrong bit:

```
pattern,where,seen
3,any,0
3,scan_out_1:12,1
17,chain0:5,0
stopped
```

| `where` | Is |
|---|---|
| `any`, `q[2]` | An output, at the capture |
| `scan_out_1:12` | A scan output, and the shift of the unload the bit came out in; the first is 0 |
| `chain0:5` | The same by the flop, with its place in the chain as `show-chain` counts |

`seen` may be left out. The chain test's bits have `chain_test` for a pattern. A tester gives up
after so many failures: a last line `stopped`, or `--max-fails N`, says so, and then no fault is
held to what comes after the last failure.

| Option | Meaning |
|---|---|
| `--pattern 17` or `17,18` | Only these patterns were applied (default: all) |
| `--patterns FILE` | The exported pattern file (default: the last the campaign exported) |
| `--max-fails N` | The tester stops after this many failures |
| `--limit N` | Explanations shown at most (default: 5) |
| `--json` | Print JSON |

`write-fail-log --fault 1234 -o fails.csv` writes the log a chip with that fault would give, to try
it out; the fault is given as for `write-vcd`, and `--max-fails` cuts it.

What it can't say:

- **One fault at a time.** If no single fault explains the log, it says so and shows the closest:
  there may be two defects, or one of another kind, such as a bridge.
- **A broken scan chain** spoils what every pattern loads. If the chain test fails, it names the
  chain and stops.
- FaultFlow takes a pattern's load as fault-free. A fault that also changes what is loaded, without
  failing the chain test, may not be found.

It covers and refuses the same runs as `write-vcd`: plain scan patterns.

## `write-cnf`

```bash
python3 ff.py write-cnf --top <top> -c config.ofs --site y1 --type sa0 -o y1_sa0.cnf
```

Write the CNF native SAT ATPG solves for one fault of the combinational campaign, as
DIMACS, so another solver or a proof checker can be run on it. Under
`[fault_model] model = transition` it is the broadside two-frame CNF (`sa0` / `sa1`
are slow-to-rise / slow-to-fall); the launch frame is encoded in full, so every input
variable is constrained. The CNF is the one ATPG builds for the fault: the fault-free
and faulty copies of its cone (`[atpg] cone_restrict`), the fault forced on the faulty
copy, and a clause asking for a difference at some observable. A fault that reaches
no observable is written as the empty clause. The file is written before the solve,
and the solve's verdict (within `[atpg] sat_timeout_seconds`) goes into the map.
Any fault of the campaign can be written, whatever its status. Scan campaigns are not
covered.
The Tcl shell's `write_cnf -site ... -type sa0|sa1 -o PATH` does the same.

| Option | Required | Meaning |
|---|---|---|
| `--site NAME` | yes | The fault's site key, or its net name when only one site has it (a fanout stem's net names its branches too; the error lists their site keys) |
| `--type sa0\|sa1` | yes | The fault type |
| `-o PATH`, `--output PATH` | yes | The DIMACS file to write; the variable map goes to `PATH.json` |

`PATH.json` (`"format": "faultflow-fault-cnf"`, version 1) holds the fault (`id`,
`site_key`, `net_name`, `type`, `model`), `result` (`SAT`, `UNSAT`, `TIMEOUT` or
`UNKNOWN`), `structurally_unsat`, `inputs` (each primary input's variable; the
capture frame in a transition CNF), `launch_inputs` (the launch frame's, transition
only), `fault_var` (the faulty copy of the fault net) and `diff_vars` (one variable per
observable reached, true where the two copies differ; the CNF has their OR as a
clause). A model of the CNF, read through `inputs` (and `launch_inputs`), is a test
for the fault.

## `status`

```bash
python3 ff.py status --top <top> -c config.ofs [--scan [--bypass]]
```

Print the current coverage status from the campaign database.

| Option | Meaning |
|---|---|
| `--scan` | Report status from the scan campaign instead of the combinational one |
| `--bypass` | With `--scan`: from the campaign run through the compression bypass |

## `scan`

```bash
python3 ff.py scan --top <top> -c config.ofs [options]
```

Insert and stitch generic scan chains. With `[wrap] enabled`, it puts the IEEE 1500
wrapper on first (see `wrap`), and the wrapper's flops get wrapper chains on
`wbr_si`/`wbr_so`.

| Option | Meaning |
|---|---|
| `--scan-chains N` | Requested scan-chain count |
| `--max-chain-length N` | Maximum flip-flops per chain (may increase the chain count) |
| `-SI`, `--scan-in NAME` | Scan input port base name |
| `-SO`, `--scan-out NAME` | Scan output port base name |
| `-SE`, `--scan-enable NAME` | Scan enable port name |
| `--techmap` / `--no-techmap` | Run / skip the Sky130 scan-cell techmap after stitching |
| `--dry-run` | Print the scan plan only |

## `scan-status`

```bash
python3 ff.py scan-status --top <top> -c config.ofs
```

Print scan-insertion status.

## `scan-check`

```bash
python3 ff.py scan-check --top <top> -c config.ofs [options]
```

Validate the inserted scan chains (structural and normal-mode checks). With `[simulation]
engine = x` the normal-mode comparison of the scanned design with the original runs on
the X engine, every flop and latch powered up 0 as in a two-valued check, so a design
with latches, combinational loops or tristate buses can be checked. Each scan flop's
scan input must be the flop before's output, or its chain's scan input, and its scan
enable the scan enable: directly, or through gates the scan test's held inputs
(`[scan] hold`) and the non-scan flops it ties keep passing the signal on -- a chain-head
mux a held select steers, an OR a held 0 keeps open -- but never inverted. It also fails
on a scan flop whose asynchronous clear or preset isn't held inactive while the chains
shift -- a scanned reset synchronizer's output, say: a real scan flop's clear and preset
act during shift, which FaultFlow's simulation doesn't model. The error names each flop
and what drives its pin; see `[scan] shift_controls` in [Configuration](configuration.md).

| Option | Meaning |
|---|---|
| `--vectors PATH` | Explicit `.test` vector file |
| `--require-techmap` | Require the generated Sky130 Verilog artifact to be present |

## `scan-techmap`

```bash
python3 ff.py scan-techmap --top <top> -c config.ofs
```

Regenerate the Sky130 techmap output from the scanned JSON.

## `jtag`

```bash
python3 ff.py jtag --top <top> -c config.ofs [--program FILE] [--verify] [--force]
```

Grade the scan campaign's stuck-at faults with a JTAG network-integrity program played
through the TAP of the scanned netlist and compared at TDO, and report the credit beside
the scan coverage (the `jtag` and `combined` blocks, see [Outputs](outputs.md)). Needs a
completed `sim --scan`; stuck-at only. With `[compression]` or `[compaction]`, their
`channel_port` can't be a TAP pin's name (the defaults, `tdi` and `tdo`, are).

On a chip `mbist-insert` built, `[simulation] engine = x` also grades the BIST run, after
this program, on the faults it didn't detect
([Grading the BIST run](mbist.md#grading-the-bist-run)).

The program is a `warptap-tck-program` JSON file (`--program` or `[jtag] program`), or,
for a design built from an autoMBIST manifest with `test_access`, it's built from that
network with warptap's `build_integrity_program`, reaching the network the way the
manifest's TAP does -- EXTEST, or a dedicated IJTAG_ACCESS instruction (`mbist-insert`)
-- and reading the manifest's IDCODE. For a chip autoMBIST's `add_jtag` built
(`chip.json`), the network is the one its netlist holds, a branch SIB per controller
over the SIBs of its ports, and the TAP's instruction length and IDCODE (or that it has
none) are the chip's. A program file must reach the network the same way. Before grading, faultflow proves TDO can't see an unknown value and checks the
netlist's own TDO against the program on every bit it expects; either failure refuses
the run and writes nothing. The proof: every TAP flop is reset by `trst_n` at 0; every
other flop sits still at a known reset value, or its output can't reach TDO; blackbox
outputs can't either. A reset is followed through buffers, inverters and any AND/OR-type
gate an input holds at its controlling value (`trst_n & clr_n` at `trst_n` = 0), and up
a chain of flops (a reset synchronizer resetting a collar). The grade then simulates with
every flop powered up unknown (X), so it checks the proof too: the netlist's TDO must be
known at every shift, and a fault that leaves TDO unknown where the good TDO is known
refuses the run.

The inputs the program doesn't drive are held, at 0 or at the level that keeps a flop's
reset active (`[jtag] hold` overrides) -- except the chip reset of a manifest whose
control TDRs also clear on it: holding it active would keep them at 0, so the program
pulses it during its TRST lead-in, then holds it inactive.

For a chip with a [boundary-scan register](mbist.md#boundary-scan) the program is
version 2: it also drives the chip's inputs and names what each output pin reads in the
periods it checks. Those inputs aren't held, the proof covers the checked outputs as
well as TDO (they come from known state or `jtag` refuses), the golden gate checks
them, and a fault that differs from the fault-free machine on a checked pin is detected
there, as at TDO. A clock pin the register observes moves only while the program holds
the chip reset asserted around it; a program that moves one otherwise is refused.

The TAP and the network run non-scan by default (`[scan] nonscan_cells`): the faults
scan left to JTAG (`excluded_jtag`) are graded too, and the `combined` block counts every
one of them, detected or not.

| Option | Meaning |
|---|---|
| `--program FILE` | TCK program to play, instead of `[jtag] program` or building one |
| `--verify` | Also replay the program on the techmapped netlist in Icarus Verilog, four-state, and require the golden TDO at every shift |
| `--force` | Grade again when an identical grade (program, netlist, holds) is recorded |
| `--threads N` | Grading threads (default: `[simulation] sim_threads`) |
| `--export FILE` | Write the TCK program played |

## `wsp`

```bash
python3 ff.py wsp --top <top> -c config.ofs [--program FILE] [--export FILE]
                  [--force] [--threads N]
```

Grade the faults a scan test of a block wrapped with an IEEE 1500 WSP (`[wrap]
control = wsp`) leaves to the WSP (`excluded_wsp`) with the WSP's integrity program,
compared at `wso`, at the wrapped outputs and at the wrapper chains' scan-outs. Needs a
completed scan test of the block in the current `[testmode] mode` (`sim --scan`,
`intest` or `extest`); stuck-at only. It grades a block's WSP, and a SoC's chain of
them (a project's SoC scope, `[wrap] control = wsp` on its blocks): the blocks share the SoC's
`wrck` and controls, some through inverters, and chain WSI to WSO. A SoC's block ports are
the SoC's own nets, not pins, so the program drives none of them and observes WSO alone;
one scan loads every block's WIR, the far block's bits first, and each block's codes are
tested in turn with the others in bypass (`u0_code_001`, `u1_code_100`, ...).

The program is warptap's. faultflow writes the wrapper as ICL (an IEEE 1687 description
of the WIR, WBY, the boundary registers and their decode, from the wrapper record and the
scan manifest's wrapper chains; `<top>_wsp.icl`, in the intermediate directory), warptap reads
the ICL back, and builds the program from the model it describes -- so the ICL alone
suffices. The program resets the WSP, checks the WIR's and the bypass register's lengths with
a sentinel, loads each code of the WIR in turn (an unused code acts as WS_BYPASS) and shifts
and captures the data register it selects -- WBY, or in a serial instruction the boundary
register, scanned three times so that a cell is seen holding against a port value that
differs from it and capturing both port values -- and checks that WBY holds across a WIR
scan, that an update without `selectwir` changes nothing, and that `capturewr` with
`selectwir` captures nothing. What the WSP's behavioural model can't know -- the core's
outputs, which the program never clocks -- is no care. Every input but the WSP's and the
wrapped data inputs is 0. `[wsp] program`, or `--program`, plays a `warptap-wsp-program`
file instead; `--export` writes the program that was played. Without warptap and without a
program file the run says so.

With the program warptap builds, the test setup programs are checked too: each mode's
program that loads its instruction into the WIR (what a scan test of that mode starts with)
must equal, cycle by cycle on the chip's inputs, what warptap's PDL interpreter retargets
`iReset; iWrite WIR <instruction>; iApply` to, the instruction codes taken from the wrapper
record (the codes its decode was built with). The PDL is written beside the ICL, as
`<top>_wsp_setup_functional.pdl`, `..._intest.pdl` and `..._extest.pdl`.

Before the netlist is touched the program is replayed on faultflow's own model of the WSP,
independent of warptap's, and refused if the two disagree at any care bit. Then the
netlist's own outputs must be the program's at every care bit, simulated with every flop
powered up unknown (X), so whatever the flops power up to; otherwise the run is refused
and writes nothing. A fault is credited when, whatever the flops power up to, it changes
a care bit (a 0 against a 1): the same bit for every power-up state, or different bits for
different states, since a tester comparing every care bit fails the chip either way
(multiple observation times, decided exactly by a SAT solver over the program). A fault
that some power-up state lets through every care bit unchanged is counted
`init_dependent` and not credited; so is one the solver gives up on (a minute each),
which the run reports as `undecided`.
The result is written to
`wsp_report.json` in the intermediate directory, kept beside the scan campaign, and
reported as the coverage report's `wsp` block: what the program detected, and with the
scan's credit, the combined coverage over the scan's faults and the WSP's.

| Option | Meaning |
|---|---|
| `--program FILE` | `warptap-wsp-program` to play, instead of `[wsp] program` or building one |
| `--export FILE` | Write the WSP program played |
| `--force` | Grade again when an identical grade (program, netlist) is recorded |
| `--threads N` | Grading threads (default: `[simulation] sim_threads`) |

## `rule_check`

```bash
python3 ff.py rule_check --top <top> -c config.ofs [--strict | --advisory]
```

Run DFT structural rules (a design rule check) on the synthesized netlist. Writes
`output/<top>/rule_check.rpt`.

| Option | Meaning |
|---|---|
| `--strict` | Treat warnings as blocking (non-zero exit) |
| `--advisory` | Report violations but always exit 0 (no gate) |

By default the command exits non-zero only if a blocking violation is found.

## `add-clock`

```bash
python3 ff.py add-clock <port> [-c config.ofs] [--off 0|1] [--mhz N]
```

Declare a clock domain by **editing `config.ofs`'s `[clocks]` section** — a
one-shot CLI counterpart to the Tcl shell's session-scoped `add_clock`. Unlike the
shell command, this doesn't touch a live session; it writes the declaration to the
config file so subsequent `init` / `sim` / etc. runs pick it up.

| Argument | Required | Default | Meaning |
|---|---|---|---|
| `port` (positional) | yes | — | Clock port name |
| `-c`, `--config PATH` | no | `config.ofs` | Config file to edit |
| `--off {0,1}` | no | `0` | Clock's off level, where it idles between pulses (`0` idles low and pulses high, `1` idles high and pulses low) |
| `--mhz N` | no | `100` | Its functional speed, between a transition pattern's launch and capture ([`functional_mhz`](configuration.md)) |

A design with more than one scan clock must declare each of them before `ff.py scan`
(see [`[clocks]`](configuration.md)); `ff.py scan` records the off levels, so declare
them first or re-run `scan` after.

## `add-blackbox`

```bash
python3 ff.py add-blackbox <instance> [-c config.ofs]
```

Add an instance to the `.ofs`'s `[blackbox] instances`.

## `set-option` and `unset-option`

```bash
python3 ff.py set-option scan.chains 8 [-c config.ofs]
python3 ff.py unset-option scan.chains [-c config.ofs]
```

Set an option of the `.ofs`, or take it out so its default applies. Any `section.key` of
[Configuration](configuration.md) works. Only that line changes, and a value the file
couldn't be loaded with is refused. For one run, use `--set`.

## `scan-compress` and `scan-compact`

```bash
python3 ff.py scan-compress --top <top> -c config.ofs [--channels N] [options]
python3 ff.py scan-compact --top <top> -c config.ofs [--channels N] [options]
```

Put a decompressor in front of the scan chains, and a compactor behind them, after
`scan` and `scan-check`. The flags are the keys of
[`[compression]` and `[compaction]`](configuration.md). What you give is kept in the
`.ofs`, with `enabled = true`, once the insertion has worked: `sim --scan` then tests the
same chip. [Placing test logic](hierarchy.md) says at which level to run them.

| Option | `scan-compress` | `scan-compact` |
|---|---|---|
| `--channels N` | Input pins, 1 to 64 | Output pins |
| `--channel-port NAME` | The input bus (`tdi`) | The output bus (`tdo`) |
| `--ring-width N`, `--warmup N` | The ring generator's stages; the extra shifts of a load | — |
| `--bypass on\|off` | A pin that loads the chains from plain ports | Each chain's end on a plain output |
| `--bypass-port NAME` | That pin's name (`comp_bypass`) | — |

## `insert-tap`

```bash
python3 ff.py insert-tap --top <top> --source chip.v [--source ...] \
    --reset rst_n --tck-max-mhz 20 [--control PORT=VALUE ...] [--export-control NAME=VALUE ...] \
    [--boundary-scan] [--boundary-clock CLK ...] [-c chip.ofs]
```

Put a JTAG TAP into a chip's RTL, with static controls behind it, a boundary-scan
register, or both. It is [`mbist-insert`](mbist.md) without an insertion file: the file
the flags stand for is written to `<out>/<top>_tap.json`, to edit and run again.

| Option | Meaning |
|---|---|
| `--source`, `--lib`, `--include-dir`, `--define` | The chip's Verilog, macro models, include directories and defines (each repeatable) |
| `--reset PORT`, `--reset-active low\|high` | The chip reset (active low by default) |
| `--tck-max-mhz N` | The fastest TCK the chip takes, for the BSDL |
| `--control PORT=VALUE` | An input that becomes an IJTAG register, and what the test setup writes to it (repeatable) |
| `--export-control NAME=VALUE` | A new one-bit register for a wrapper FaultFlow generates: `comp_bypass=0` puts the [compression bypass](mbist.md#the-compression-bypass-behind-the-tap) behind the TAP (repeatable) |
| `--boundary-scan` | An IEEE 1149.1 register on the pins |
| `--boundary-clock PORT`, `--boundary-exclude PORT` | Pins that are only observed, and pins without a cell (repeatable) |
| `--idcode`, `--bsdl-entity` | The TAP's IDCODE and the BSDL's entity name |
| `--out DIR` | Where to write (default `tap_<top>`) |
| `-c`, `--config` | The chip's `.ofs`: the result is synthesized, and an `.ofs` written for it |

## `project-create`, `project-add-block`, `project-channels`, `project-test-access`

```bash
python3 ff.py project-create -p soc.json --top soc_top --rtl glue.v [-c config.ofs] [--hold PORT=0|1 ...]
python3 ff.py project-add-block -p soc.json --block NAME --instance INST [--top MODULE] [-c block.ofs]
python3 ff.py project-channels -p soc.json --in N --out M
python3 ff.py project-test-access -p soc.json --control PORT [--control ...] --reset PORT --tck-max-mhz N
```

Write the manifest [`project`](#project) runs, instead of by hand. `project-add-block`
takes the files `ff.py scan` wrote for the block from the `.ofs` it was scanned with
(the project's unless `-c` names one); a block of the same name is replaced.
`project-channels` is `soc.dft` and `project-test-access` is `soc.test_access`; `--remove`
takes either out again. An edit that would make the manifest invalid is refused.

## `check-cells`, `synth`, `report`, `write-netlist`

```bash
python3 ff.py check-cells --top <top> -c config.ofs [--allow GLOB ...]
python3 ff.py synth --top <top> -c config.ofs
python3 ff.py report --top <top> -c config.ofs
python3 ff.py write-netlist --top <top> -c config.ofs [--scan [--techmap [--verify]]] [-o PATH]
```

List the netlist's cells the cell map doesn't have (exit code 1 if there are any);
synthesize now instead of when another command needs it; write the coverage report
again; write the design or its scanned netlist as Verilog, on the library's scan cells
with `--techmap`.

## `check-tools`

```bash
python3 ff.py check-tools [-c config.ofs]
```

List the outside programs FaultFlow runs: where each was found, its version, and for a
missing one what needs it and how to install it. With `-c`, the file's
[`[tools]`](configuration.md#tools) count. Exit code 1 if a setting names a program that
isn't there; a tool that just isn't installed is no error.

## `build-cell-defects` and the other table commands

```bash
python3 ff.py build-cell-defects --pdk <pdk> --library <library> [--corner C] [--volts V] ...
python3 ff.py check-cell-defects <folder>
python3 ff.py list-cell-defects [<folder>]
python3 ff.py compare-cell-defects <folder> <folder>
```

Build a library's [cell defect tables](cell_defects.md) in SPICE, check that a folder of
them is whole, list what there is, and compare two.

## `add-tp` and `reject-tp`

```bash
python3 ff.py add-tp --top <top> -c config.ofs [--metric M] [--threshold N] [--max-points N]
python3 ff.py reject-tp --top <top> -c config.ofs
```

[Test points](testpoints.md) by OpenTestability, after a `sim` campaign: insert them, run
ATPG on the result and print the comparison. The netlist with the points is printed, to
use with `set-option design.netlist`. `reject-tp` drops the last round.

## `cell-map`

```bash
python3 ff.py cell-map --liberty LIB.lib -o MAP.json [--report REPORT.json]
```

Write the cell map of a standard-cell library from its Liberty, for any PDK: each
combinational cell's `function` matched to one of the engine's gate types by exhaustive
truth table (the C++ core's own gate evaluation is the oracle), each flop read from its
`ff` group and, for a scan flop, its `test_cell`, each latch from its `latch` group
(modelled by the X engine only, `[simulation] engine = x`). Every other cell is listed,
with why, rather than guessed: tristates, tie and physical cells, and functions no gate
type has. FaultFlow's own
internal cells (the scan flop it stitches, its observe buffers) are carried into the
map. Drive strengths share a `<name>_*` pattern unless it would match another cell. Point
`[design] cell_lib` at the map. `--report` writes the listed cells as JSON.

## `list-memories`

```bash
python3 ff.py list-memories --top <top> --spec mbist.yml [--pattern GLOB ...]
```

List the memory macro instances of the design an MBIST insertion file names, to help
write it: each instance, whether the file configures it, each pin with what drives or
reads it, and an entry to paste. `--pattern` (repeatable) replaces the file's
`memory_patterns`. See [MBIST insertion](mbist.md).

## `mbist-insert`

```bash
python3 ff.py mbist-insert --top <top> --spec mbist.yml [--out DIR] [-c chip.ofs] [--scan-tap]
```

Insert an autoMBIST collar, in a shell, in place of every memory the insertion file
configures, keeping the design's hierarchy; with `jtag` in the file, behind a TAP and an
IJTAG network, with the BIST program. With `-c`, also synthesize the result, its DFT
frozen, and write `<top>_mbist.ofs` for the scan and JTAG flow; the TAP and the network,
test instruments, run non-scan there unless `--scan-tap`. See [MBIST insertion](mbist.md).

| Option | Default | Meaning |
|---|---|---|
| `--out DIR` | `mbist_<top>` | Where everything is written |
| `-c`, `--config PATH` | — | The design's `.ofs`: its liberty names cells no new module may take, synthesizes the result, and is merged into `<top>_mbist.ofs` |
| `--scan-tap` | off | With `jtag` and `-c`: make the TAP and the network scan flops in the written `.ofs` (`[scan] scan_test_access = true`), graded by scan ATPG though `ff.py jtag` tests them. By default they run non-scan, `trst_n` and `tck` held at 0 |
| `--tap-nonscan` | — | Deprecated, does nothing: non-scan is the default |

## `run` (OpenTestability oracle mode)

```bash
python3 ff.py run -c <ot.ofs>
```

Oracle mode for [OpenTestability](../external_tools.md): translate an OT-format
`.ofs`, run ATPG, and write `oracle_response.json`. The top module is taken from the
OT config, so there is **no `--top`** here. Has no Tcl shell equivalent.

| Option | Required | Meaning |
|---|---|---|
| `-c`, `--config PATH` | yes | Path to an OpenTestability-format `.ofs` |

## `shell`

```bash
python3 ff.py shell [options]
```

Start the interactive Tcl shell. See [The Tcl shell](tcl_shell.md) for the full
command reference.

| Option | Default | Meaning |
|---|---|---|
| `-f`, `--file PATH` | — | Execute a Tcl script non-interactively, then exit |
| `-c`, `--config PATH` | — | Preload a project config (reads `[design] top`) |
| `--out PATH` | `output` | Output root directory |
| `--verbose` | off | More verbose result formatting |

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Success (or `rule_check --advisory`) |
| `1` | Oracle (`run`) failure; a blocking `rule_check` violation |
| `2` | Configuration or runner error |

## Shell ↔ CLI mapping

Every feature has a command on both sides. A Tcl command takes the same flags with a
single dash and underscores: `--ring-width 16` is `-ring_width 16`.

| Operation | Tcl shell | Batch CLI |
|---|---|---|
| Load the design, choose its library | `read_netlist`, `load_json`, `use_lib_cells` | `[design]` |
| Set up the output directory | done when needed | `init` |
| Synthesize | `synth` | `synth`, or implicit |
| Set an option | `set_option`, `unset_option` | `set-option`, `unset-option` (edit the `.ofs`), `--set` (one run) |
| Declare a clock | `add_clock` | `add-clock` |
| Declare a blackbox | `add_blackbox` | `add-blackbox` |
| Check the cells against the cell map | `check_cells` | `check-cells` |
| List the outside programs and where they are | `check_tools` | `check-tools` |
| Build a library's cell defect tables | `build_cell_defects` | `build-cell-defects` |
| Check a folder of tables | `check_cell_defects` | `check-cell-defects` |
| List the tables | `report_cell_defects` | `list-cell-defects` |
| Compare two tables | `compare_cell_defects` | `compare-cell-defects` |
| Write a library's cell map | `cell_map` | `cell-map` |
| DFT rule check | `rule_check` | `rule_check` |
| IEEE 1500 wrapper | `wrap` | `wrap` |
| Combinational ATPG | `run_atpg` | `sim` |
| Insert scan | `add_scan` | `scan` |
| Check scan | `check_scan` | `scan-check` |
| Scan ATPG | `run_atpg -scan` | `sim --scan` |
| Scan status | `status -scan` | `scan-status`, `status --scan` |
| Scan compression | `scan_compress` | `scan-compress` |
| Response compaction | `scan_compact` | `scan-compact` |
| Grade the compression logic itself | `shell_coverage` | `shell-coverage` |
| Look around the netlist | `show_cell`, `show_chain`, `get_fan_in`, `get_fan_out`, `trace_root`, `trace_path`, `list_faults`, `show_fault` | `show-cell`, `show-chain`, `get-fan-in`, `get-fan-out`, `trace-root`, `trace-path`, `list-faults`, `show-fault` |
| Write a testbench of the patterns | `write_testbench` | `write-testbench` |
| See a pattern as a waveform | `write_vcd`, `view_wave` | `write-vcd`, `view-wave` |
| Add patterns to a campaign | `new_pattern`, `list_new_patterns`, `drop_new_pattern`, `commit_patterns` | `new-pattern`, `list-new-patterns`, `drop-new-pattern`, `commit-patterns` |
| See why patterns miss a fault | `show_block` | `show-block` |
| Find the fault behind a fail log | `diagnose`, `write_fail_log` | `diagnose`, `write-fail-log` |
| INTEST | `set_testmode intest`, `run_atpg -scan` | `intest` |
| EXTEST | `set_testmode extest`, `run_atpg -scan` | `extest` |
| TAP, IJTAG controls, boundary scan | `insert_tap` | `insert-tap` |
| Memory BIST | `list_memories`, `mbist_insert`, `autombist_generate` | `list-memories`, `mbist-insert`, `autombist-generate` |
| Grade the JTAG network | `run_jtag` | `jtag` |
| Grade the IEEE 1500 serial port | `run_wsp` | `wsp` |
| Describe an SoC | `project_create`, `project_add_block`, `project_channels`, `project_test_access` | `project-create`, `project-add-block`, `project-channels`, `project-test-access` |
| Test an SoC | `project` | `project` |
| Retarget a block's patterns | `project retarget` | `project retarget` |
| Test points | `add_tp`, `reject_tp` | `add-tp`, `reject-tp` |
| Status, report | `status`, `report` | `status`, `report` |
| Write the netlist | `write_netlist` | `write-netlist`, `scan-techmap` |
| Write patterns as STIL | `write_patterns` | `write-patterns` |
| Write one fault's CNF | `write_cnf` | `write-cnf` |
| OpenTestability oracle | none: another tool calls it | `run` |
