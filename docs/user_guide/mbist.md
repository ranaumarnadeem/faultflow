# MBIST insertion

`ff.py mbist-insert` puts memory BIST into your own chip or block RTL, the way a
commercial insertion flow does: for every memory an *insertion file* names, it
generates an [autoMBIST](../external_tools.md) collar, wraps it in a small FaultFlow
*shell*, and swaps it in for the memory instance, keeping your hierarchy. Optionally it
puts the BIST's test ports behind a JTAG TAP and an IJTAG network
([warptap](../external_tools.md)), writes the program that runs every BIST over JTAG,
and, given your `.ofs`, synthesizes the result with its DFT frozen and writes an `.ofs`
ready for the scan and JTAG flow.

```bash
python3 ff.py list-memories --top chip_top --spec mbist.yml
python3 ff.py mbist-insert --top chip_top --spec mbist.yml -c chip.ofs
```

Needs autoMBIST with its spec flow (the file's `autombist_cmd`; mbist-insert runs its
`convert` and `generate`), Yosys on `PATH`, PyYAML, and warptap with `jtag`.

---

## The insertion file

FaultFlow never guesses which memories to test or how their extra pins are driven:
the file says, and FaultFlow checks it against your design.

```yaml
design:
  sources: [rtl/chip.v, rtl/core.sv]       # read_verilog -sv
  libs: [macros/sram_stubs.v]              # memory macro models or stubs, read -lib
  include_dirs: [rtl/include]
  defines: [SYNTHESIS]
reset: {port: rst_n, active: low}          # the chip reset input
jtag: {tck_max_mhz: 20}                    # or false: the test ports become pins
autombist_cmd: autombist
memory_patterns: ["*sram*"]                # memory macro types list-memories lists
schedule: [[core0_ram], [top_ram]]         # steps run in order; default one per step
# controls: [{port: test_mode, value: 1}]  # static controls behind the TAP
# boundary_scan: {clocks: [clk]}           # a boundary-scan register on the pins
memories:
  - name: core0_ram                        # becomes part of port names
    instance: u_core0.u_mem                # as list-memories prints it
    autombist_config: mbist/sram.yml       # autoMBIST's config for this memory
    algo: march-c
    tie: {wmask0: 0xF, csb1: 1, addr1: 0}  # driven by these constants in your RTL
    share_clock: [clk1]                    # on the same net as the memory's clock
    unused_outputs: [dout1]                # read by nothing
```

Paths are relative to the file. A JSON file with the same keys needs nothing extra.

- **`reset`** reaches every collar and shell, and with `jtag` the control TDRs too.
- **`jtag`** needs `tck_max_mhz`, the fastest TCK the chip takes, which only its timing
  knows (it goes in the BSDL); `idcode` (32-bit, bit 0 set) and `bsdl_entity` are
  optional. `jtag: true` is refused.
- **`memories`**: each `instance` is a path through your hierarchy, generate blocks
  included (`g_bank[0].u_mem`). The collar drives the memory's first port; every other
  pin must be declared:
  - `tie`: the pin is driven by exactly that constant in your RTL;
  - `share_clock`: the pin is on the same net as the memory's clock (a plain `assign`
    alias counts, a buffered or gated copy doesn't);
  - `unused_outputs`: nothing reads the pin.

  Each is checked against your RTL before anything is generated, then reproduced
  inside the shell. Any other pin, or a mismatch, is refused. Only dedicated,
  single-port collars are supported.
- **`autombist_config`** is autoMBIST's one-controller config for the memory (its
  `memory_name`, `wrapper_module_name`, widths and the six port roles), and **`algo`**
  the test (without it, the config's own, else march-c). autoMBIST builds a controller
  only from a spec (`mbist.yml`) and names its wrapper `<spec name>_<controller>`, so
  mbist-insert runs `autombist convert` on the config, names the spec and its one
  controller so the collar is the config's `wrapper_module_name`, and runs `autombist
  generate` on it (in `work/gen<k>/`). The name therefore needs an underscore before a
  letter (`sram_mbist`, not `collar1`). Memories with the same config and `algo` share
  one collar.
- **`schedule`**: the BIST program runs one step after another, a step's memories
  together. Sequential (one memory per step) by default, for peak power.

`ff.py list-memories --top T --spec S [--pattern G ...]` lists every memory macro
instance the patterns match: whether the file configures it, each pin with what it
connects to (a constant, "same net as X", unread, or a net), and an entry you can paste.
It never writes the file.

---

### Memories with spare rows and columns

A compiled memory with spares is wider than the words you use: a Sky130 OpenRAM memory of 256 words
of 32 bits has 9 address bits, 33 data bits and a `spare_wen0` pin. Give its autoMBIST config the
size you use, and say that the memory's own size is fixed:

```yaml
addr_width: 8
data_width: 32
memory_has_fixed_geometry: true
ports: {clk: clk0, addr: addr0, din: din0, dout: dout0, we: web0, csb: csb0, spare_wen: spare_wen0}
redundancy: {num_spare_rows: 1, num_spare_cols: 1}   # leave both out for no repair
repair_ports:
  - {name: row_repair_en, dir: input, width: 1}
  - {name: faulty_row_addr, dir: input, width: 8}
  - {name: col_repair_en, dir: input, width: 1}
  - {name: faulty_bit, dir: input, width: 5}
```

The collar takes over the bits above those you use, so your RTL must not use them, or it is refused:

| Bits above the word | Your RTL |
|---|---|
| Address | ties them to 0 where it instantiates the memory |
| Data in | ties them, or leaves them open |
| Data out | reads none of them |
| The `spare_wen` pin | ties it to 0, or leaves it open |

A memory too narrow for the spares its config gives is refused too.

The repair inputs become test inputs of the chip, like `test_mode`: `<memory>_row_repair_en` and so
on. **A repair works only while they are held**, in the BIST and in normal use, because the memory's
address and data go through it. With `jtag` they are registers that clear on every chip reset: load
the repair again after each. A repair that must survive a reset needs pins, or autoMBIST's own
on-chip repair. The BIST program `mbist-insert` writes runs without one.

## What `mbist-insert` writes

In `--out` (default `mbist_<top>`):

| File | |
|---|---|
| `<top>_mbist.v` | Your design with the shells in, written by Yosys: hierarchy kept, comments, generate blocks and parameters baked in |
| `manifest.json` | Every inserted instance, in autoMBIST's instance-manifest format, with its category (`mbist_shell` for the shell's own logic). With `jtag`, a `test_access` block: the network, the instruction that selects it, the chip reset the TDRs clear on |
| `<top>_mbist.sdc` | Every clock-domain crossing inserted, by hierarchical pin of that RTL. A test input wider than one bit is only listed, without a constraint: hold it steady and constrain it yourself |
| `insertion.json` | What was inserted where |
| `<top>_mbist.icl`, `<top>_mbist.bsd` | With `jtag`: the IJTAG network's ICL, and the TAP-only BSDL |
| `<top>_run_mbist.pdl`, `<top>_run_mbist.vec` | With `jtag`: the program that runs every BIST and checks it, as PDL and as TCK and clock vectors |
| `<top>_run_mbist.tck.json` | With `jtag`: the same run as the program `ff.py jtag` grades ([below](#grading-the-bist-run)) |
| `<top>_mbist.ofs`, `synth/` | With `-c`: the synthesized chip, and the `.ofs` for it |

The written RTL is elaborated again before `mbist-insert` returns: Yosys's `check` may
report nothing the original design didn't. A module on the path to a configured memory
that is instantiated more than once gets its own copy, `<module>__mbist_<path>`; no
name FaultFlow creates may collide with a module of your design or a cell of your
libraries.

### The shell

Each memory's shell is the collar plus:

- a reset synchronizer (asserted asynchronously, released on the memory's clock);
- a two-flop synchronizer on each control input (`test_mode`, `bist_start`);
- a two-cycle delay on `bist_done`, so `bist_fail` is final when `done` rises.

The synchronizers and the delay reset from the synchronized reset. Without `jtag`, the
control and status ports reach the top as `<name>_<port>` pins.

### With JTAG

A TAP (`tck`, `tms`, `tdi`, `trst_n`, `tdo`) and an IJTAG network take the ports
instead; the chip gains those five pins and nothing else. A chip that already has one
of them is refused.

- A dedicated **IJTAG_ACCESS** instruction (opcode `1100`) selects the network, so a
  board-level EXTEST can't start a BIST. Without [boundary scan](#boundary-scan) there
  is no boundary register: EXTEST, SAMPLE and PRELOAD select BYPASS, and the BSDL says
  so in its `DESIGN_WARNING`.
- Each control port is a WRITE TDR that also clears on the chip reset, through a
  two-flop TCK synchronizer: `test_mode` can't come up 1 without TRST. If TCK is
  parked after a chip reset, the TDRs stay cleared, by design.
- Each status port is a READ TDR that captures through two TCK flops.

The BIST program writes `test_mode`, then `bist_start` in a later Update-DR, runs each
step's clock for the step's longest BIST, reads `done`, then `fail` in a later capture,
and releases the controls. Every latency the inserted logic adds is a named term,
never absorbed by margin: two clock cycles each for the reset release, the control
synchronizer and the done delay, and two TCK edges after a run before a status capture
and after the chip reset before the first Update-DR. The BIST length is autoMBIST's own
bound. warptap retargets one instrument per scan, so a step's memories start a few TCK
scans apart.

---

## Synthesis and the scan flow

With `-c chip.ofs`, `mbist-insert` synthesizes the result on that `.ofs`'s libraries:
its `[design] liberty`, or the `pdk`, `std_cell_library` and `extra_libraries` it
names. Your design may instantiate cells of them (a level shifter, a library flop):
they are read as cells when the design is elaborated and synthesized, kept as they
are, and scanned with a scan flop of their own library.
The DFT is never optimized together with your logic: each controller and repair block,
then each shell, then the TAP and the network, is synthesized alone and spliced in.

It then writes `<top>_mbist.ofs`: your `.ofs`, every section kept, with:

- `[design] netlist`: the synthesized chip, and `output_root`: `<out>/output`, so the
  inserted chip, whose top has the original's name, keeps its own outputs;
- `[blackbox] instances`: your blackboxes, less the memories now inside shells, plus the
  chip's memories;
- `[clocks] ports`: the scan clocks;
- `[scan]`: your settings, at least one chain per clock domain, each shell's reset
  synchronizer in `nonscan_cells`, and the chip reset held inactive;
- `[autombist] manifest`: the chip's manifest.

With `jtag`, the TAP and the network run non-scan too, `trst_n` and `tck` held at 0,
for `ff.py jtag` to test: they are test instruments, which scan ATPG doesn't grade
(`--scan-tap` scans them on a clock of their own instead, and the `.ofs` says `[scan]
scan_test_access = true`; `--tap-nonscan` is accepted and does nothing). An `.ofs` that
holds the chip reset active, or `trst_n` at 1, or names the reset as a scan port or a
clock, is refused before anything is inserted.

Then the usual flow runs from that `.ofs`:

```bash
python3 ff.py init --top chip_top -c mbist_chip_top/chip_top_mbist.ofs
python3 ff.py scan --top chip_top -c mbist_chip_top/chip_top_mbist.ofs
python3 ff.py scan-check --top chip_top -c mbist_chip_top/chip_top_mbist.ofs
python3 ff.py sim --scan --top chip_top -c mbist_chip_top/chip_top_mbist.ofs
python3 ff.py jtag --top chip_top -c mbist_chip_top/chip_top_mbist.ofs
```

- Each shell's reset synchronizer stays out of scan and **settles**: with the chip reset
  held inactive, it reads 1 two clock pulses in. Scan ties it there, and every pattern
  starts with a two-pulse *preamble* (`preamble_cycles` in exported patterns). Its own
  faults are reset faults (`excluded_reset`). See `[scan] nonscan_cells` in
  [Configuration](configuration.md).
- The control synchronizers and the done delay are ordinary scan flops. A control TDR
  bit is held at its reset value in scan, so its branch into the synchronizer stuck at
  0 is `hold_unresolved`: only freeing the hold would show it, and a BIST run over
  JTAG does.
- `ff.py jtag` builds its program for IJTAG_ACCESS, reads the manifest's IDCODE, and
  pulses the chip reset during the TRST lead-in, then holds it inactive (held active,
  the control TDRs would stay at 0). Its X-isolation proof follows each reset through
  the synchronizers to the collars. See [Running without the shell](running_without_shell.md).
- `ff.py scan` writes `<top>_scan.sdc` beside `<top>_scan.v`: the inserted crossings by
  pin of the scanned netlist. `scan-compress` and `scan-compact` write
  `<top>_compressed.sdc` and `<top>_compacted.sdc` beside `<top>_compressed.v` and
  `<top>_compacted.v`, where the chip is `core_inst` (with both, the compacted
  netlist is the whole chip).
  With a TAP, the `.ofs` names the compression and compaction channels `comp_si` and
  `comp_so`, away from the TAP's `tdi` and `tdo`.
- The coverage report breaks coverage down by category, `mbist_shell` included
  ([Outputs](outputs.md)).

### Grading the BIST run

With `[simulation] engine = x`, `ff.py jtag` also grades the run that tests the
memories: after the integrity program, it plays `<top>_run_mbist.tck.json` against the
faults that program didn't detect.

- The program is the vectors of `<top>_run_mbist.vec` behind its own TRST and chip
  reset. **The memory clock runs only in the run loops**: the tester stops it during
  TCK periods. That is the protocol graded.
- The memories' outputs are unknown. So `bist_fail` can't be checked in simulation
  (`unverified_checks`, one per memory) and nothing is credited at those bits; on
  silicon the read still tests the memory.
- As for the integrity program, a fault is credited at any shifted TDO bit that differs
  from the fault-free value, not only at the bits the PDL reads.
- Faults first detected here are listed under the test `mbist_run`, and the report's
  `jtag` block gains `mbist`.

Expect little: the run mostly repeats what scan and the integrity program already
detect. What it adds is the path scan holds still -- a control TDR bit stuck at its
reset value, `bist_done` stuck low.

The two-valued engine leaves the run out (`mbist=not_graded`): it has no unknown value
to give the memories' data.

---

## Static controls behind the TAP

A chip can have test inputs that stay put during a scan test: a test mode, a
compression bypass, a mux select. Naming them under `controls`, with or without
`memories`, puts each behind the TAP, as a WRITE TDR of the IJTAG network, and the
chip loses those pins:

```yaml
design: {sources: [rtl/chip.v]}
reset: {port: rst_n, active: low}
jtag: {tck_max_mhz: 20}
controls:
  - {port: test_mode, value: 1}     # the value the setup program writes
  - {port: sel, value: 0b10}        # a bus: one TDR, as wide as the port
```

`controls` needs `jtag` and the chip reset, and takes ports of the top that are
inputs (not the reset, and no wider than the value needs). The control's net keeps the
port's name, driven by the TDR, which is 0 until written (it clears on TRST and on the
chip reset, as every control TDR does).

With `memories`, their test ports and the controls are TDRs of one network. The setup
program writes the controls only, leaving every memory's BIST idle for the scan test;
the BIST program (`<top>_run_mbist.pdl`) is a separate run.

Besides the usual files, it writes:

| File | |
|---|---|
| `<top>_access_setup.json` | The test setup program (`[scan] test_setup`): TRST and the chip reset asserted, released, then the TCK periods of the IJTAG write of every control, played through `tck`, `tms`, `tdi` and `trst_n`, ending at rest with TCK low |
| `<top>_access.pdl` | The same writes as IEEE 1687 PDL (`set_controls`) |

With `-c`, the `.ofs` it writes names that program as `[scan] test_setup` and holds `rst_n`
and `trst_n` at 1 and `tck` at 0. The TAP, the network and every TDR run non-scan:
the program leaves each TDR at its value from any power-up state (proved by a
three-valued simulation of the program, [Configuration](configuration.md) `[scan]
nonscan_cells`) and they keep it with TCK stopped. Scan ties each at its value, so it
grades the chip's logic as if the controls were pins held at those values; the TDR
bits' own nets and their branches into the logic are test access, graded by
`ff.py jtag` with the rest of the network. The logic the chip builds from the controls
-- a decode, a gate with a constant -- stays scan's.

### The compression bypass behind the TAP

The [compression bypass](configuration.md#bypass) is a pin of the chip by default. An
exported control makes it a register bit instead, so the chip needs no pin for it:

```yaml
controls:
  - {port: comp_bypass, value: 0, export: true}
```

`export: true` names a bit the design does *not* have. Its TDR drives an output port of
the inserted chip, and `scan-compress` reads that port when `[compression] bypass_port`
names it (`comp_bypass` is the default), leaving it inside the composed chip. The value is
0 or 1, and 0 for the compression bypass. Besides the usual program (the bit at `value`: load through the decompressor),
`<top>_access_setup_comp_bypass.json` writes the other value, and the PDL gets a
`set_controls_comp_bypass` procedure. The `.ofs` names both: `[scan] test_setup` and
`[compression] bypass_setup`.

`sim --scan` and `sim --scan --bypass` then each start their patterns with their own
program. A run whose program leaves the bit at the other value, or doesn't set it, is
refused. `scan-compress` and `scan-compact` check that the head muxes follow the TDR's own
cell. The bit is test access: `ff.py jtag` grades it, scan doesn't.

The bypass of an SoC's own compression goes behind the SoC's TAP the same way: name
`comp_bypass` among [`soc.test_access`'s controls](running_without_shell.md#project).

---

## Boundary scan

`boundary_scan` puts an IEEE 1149.1 boundary-scan register on the chip's pins, on the
TAP that `jtag` adds. With `memories` or `controls`, their IJTAG network is on the
same TAP:

```yaml
design: {sources: [rtl/chip.v]}
reset: {port: rst_n, active: low}
jtag: {tck_max_mhz: 20}
boundary_scan: {clocks: [clk]}       # or true; also {exclude: [some_port]}
```

Every bit of every input and output of your chip gets a cell, except the control ports
and the ports you `exclude`. An inout gets two (see Inout pads below; on the X engine
only). The clocks you list get an
**observe-only** cell (`BC_4`: it captures the pin and drives nothing), and the chip reset
an input cell, so every pin of the chip is observed, as IEEE 1149.1 asks. If you
`exclude` the reset, the clocks get no cell either: the test program moves a clock only
while it holds the chip in reset. A port that
clocks flops after synthesis but has an ordinary cell is refused: list it under `clocks`
(every memory's clock too). It needs warptap with clock cells
(`build_bsr_plan(observe_clocks=...)`, warptap 0.0.8 or later).

The register is warptap's two-state one: no tri-state buffer (the two-valued engine
holds none), so TDO is driven low outside the shift states, which the BSDL states. Each
output's **mode mux** is a cell of its own: the chip drives the pin, except under
EXTEST. `EXTEST`, `SAMPLE` and `PRELOAD` select the register, `IJTAG_ACCESS` the
network of the controls.

The BSDL (`<top>_mbist.bsd`) describes the chip: every port, the register cell by cell
and the instructions. It describes the chip as inserted: the scan ports `ff.py scan`
adds later aren't in it.

In the flow:

- The cells, the decode and the TAP are **test instruments**: non-scan, left to
  `ff.py jtag` (exclusion `jtag`), never graded by scan ATPG. Scan holds TRST active
  (or, with controls, inactive after the setup program) and TCK at 0.
- The **mode muxes stay scan's**: the chip's outputs go through them, so scan tests
  their functional input and the pin. What the TAP drives into them (the mode and the
  update stage) is test access, `ff.py jtag`'s.
- `ff.py jtag` builds warptap's **version 2** integrity program: besides TMS, TDI,
  TRST_N and TDO, it drives the chip's input pins and says what each output pin must
  read while EXTEST drives it. The golden gate and `--verify` check the pins too, and
  a fault is detected at TDO or at a checked pin.
- The wire from the clock or reset pin into its cell is the register's: `ff.py jtag`
  grades it. The pins themselves stay the clock's and the reset's.
- The program asserts the chip reset through every TRST, and samples the reset at both
  levels and each clock at 0 and 1 in its last boundary test, holding the reset while a
  clock moves. `ff.py jtag` refuses a program that moves a clock with the reset released,
  since the chip would then be clocked with values the grade doesn't track.

Grading a boundary register needs the chip's outputs to be known during the program,
since the register captures them: every flop an output comes from must be reset by the
chip reset (which the program asserts) or held, and no memory's read data may reach an
output through logic alone (a memory is unknown to the two-valued simulator).
Otherwise `ff.py jtag` refuses, naming the outputs an unknown value can reach and the
memories it comes from. Register such a path, or `exclude` those outputs -- or grade
the chip on the X engine.

With `[simulation] engine = x` an output may be unknown, and so may a memory's read
data: `ff.py jtag` then needs a known TDO only where the program compares it, credits
no fault where the fault-free chip is unknown, and decides a fault that only possibly
differs over multiple observation times (detected if every value of the unknowns shows
it somewhere, perhaps at a different bit for each). What stays possible is reported as
`possible` and credited at `[fault_model] possible_credit`.

### Inout pads

A chip may have inout pads its own logic drives through a tri-state driver (`assign pad =
oe ? v : 1'bz;`) and reads back. That is tri-state logic, which only the X engine models,
so `mbist-insert` accepts it only when the design's `.ofs` says `[simulation] engine = x`
(otherwise it refuses, naming the engine), and synthesizes the driver onto the library's
tri-state buffer.

Each bit of an inout gets a **control cell** (`BC_1`, holding the driver's enable) and a
**bidirectional cell** (`BC_7`, holding its data and always capturing the pad itself,
whoever drives it). The chip's own driver is kept: its enable and data come through a
mode mux each, so under EXTEST the register drives the pad (control cell 1) or releases it
(0), and the pad -- the net the chip reads -- is never moved.

`ff.py jtag` drives a released pad as a tester does: the integrity program has an `inout`
pin per pad bit with a `value`, a `drive` column (1 where the tester drives the value,
the register having released the pad) and a `care` column (1 where the register drives
the pad and the program checks it). The simulator gives each such pad a tester driver of
its own, a value and an enable input into the pad's bus, so a pad the register drives and
the tester drives at once reads X, and one nothing drives floats (X) and is compared
nowhere. The graph that has these drivers has the same fault sites as the scan
campaign's, and `ff.py jtag` finds each fault in it by its site key.

An inout in a program graded on the two-valued engine is refused. Scan patterns don't
drive an inout pad: it is an output the chip drives, and X where it doesn't.

#### Not supported yet

- **Scan on inout pads (deferred).** Only `ff.py jtag` drives a pad as a tester does. The
  scan flow (`sim --scan`, ATPG, exported patterns, STIL, the replays) never puts a value on
  a pad whose driver the chip has released, so that pad reads X in a scan pattern and logic
  behind it is observed only as *possible* where the chip's own driver is off. An inout
  adds no over-credit to scan: its patterns replay on the sky130 cells. What is lost is
  coverage of the logic behind a pad, and only a chip with bidirectional buses has any.
  The register's own EXTEST program, graded by `ff.py jtag`, still tests the pads
  themselves. Giving the scan protocol and the ATPG view a tester driver on each such pad
  is a large change and is not planned for now.
- **Only the pattern above is built and tested**: a pad the chip's own logic drives
  through one tri-state driver (`assign pad = oe ? v : 1'bz;`) and reads back.
- **A known gap on a boundary-scan chip (not fixed).** On the X engine, the scan campaign
  of the test chip `boundary.yml` credits 9 faults (Q-stem and Q-mux faults) that the scalar
  X scan protocol does not show. It happens without inout pads too, so it predates them; the
  test that would catch it is a strict expected failure in `test_boundary_x.py`. Until it is
  fixed, do not trust X-engine scan credit on a chip with a boundary register as
  protocol-reproduced.

---

## Limits

- The RTL is written by Yosys: hierarchy is kept, but comments, generate blocks and
  parameters are baked in.
- Collars are dedicated (one memory each) and single-port.
- One TAP; a chip that already has one is refused. Without `boundary_scan` the BSDL
  is TAP-only and non-conformant.
- A chip reset during a JTAG session clears the MBIST controls, by design.
- Timing sign-off of the inserted synchronizers is yours; the SDCs say what was
  inserted, they are not a CDC analysis.
- `share_clock` means the same net as the memory's clock: a clock reaching it through a
  buffer or a gate is refused.
- No credit is given for the BIST run itself: the memories are blackboxes, unknown to
  the two-valued simulator.
- Inout pads in a boundary register work on the X engine only, and not in the scan flow
  (see [Inout pads](#inout-pads), "Not supported yet").
