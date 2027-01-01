# External tools

faultflow is a standalone tool, but it integrates with a small set of external EDA
programs. Some are in the critical path; others are optional or reserved for the
future. Tools are resolved on your `PATH`, or where
[`[tools]`](user_guide/configuration.md#tools) says; `ff.py check-tools` lists them.

## In the flow today

### Yosys — synthesis

[Yosys](https://yosyshq.net/yosys/) turns RTL into the flat, standard-cell netlist
faultflow grades. When the input is Verilog, faultflow renders the locked
[synthesis template](user_guide/tcl_shell.md#the-yosys-synthesis-script) and runs
`yosys -s`. One run emits both the JSON netlist (for the core) and a gate-level Verilog
netlist (for verification). Yosys is also used to techmap generic scan cells onto Sky130
scan flip-flops.

faultflow starts Yosys with `COLUMNS=10000`. Without it, Yosys hangs in ABC when there is no
terminal (`TERM` unset or `dumb`, as in a service or CI) and `TMPDIR` is longer than 35
characters. Set it too when you run a generated script by hand in such a place.

Configured with `[design] netlist`, `cell_lib`, `liberty`, and `yosys_ver`.

### CaDiCaL — SAT solving

[CaDiCaL](https://github.com/arminbiere/cadical) is the SAT engine behind the native
ATPG. Unlike the others it is **not** a subprocess — it is linked directly into the C++
core (`-lcadical`). It must be installed at build time; see
[Installation](getting_started/installation.md). Tuned with `[atpg]
sat_conflict_schedule` and `sat_ceiling_seconds` (or the wall-clock `sat_timeout_schedule`
and `sat_conflict_limit`).

### Icarus Verilog — verification gate

When `[simulation] verify = true`, [Icarus Verilog](https://steveicarus.github.io/iverilog/)
(`iverilog` + `vvp`) compiles the gate-level netlist together with the PDK behavioral
cell models and a generated testbench, then checks the faultflow-generated vectors
against golden outputs. This is an independent correctness gate on the simulation, off by
default. Configured with `verify_tool = iverilog` and `verilog_models`.

### ngspice and Xyce — cell defect tables

[ngspice](https://ngspice.sourceforge.io/) builds the
[cell defect tables](user_guide/cell_defects.md) and [Xyce](https://xyce.sandia.gov/) builds
them again to compare. Only building needs them. IHP's cells also need
[OpenVAF](https://github.com/arpadbuermen/OpenVAF), which compiles their transistor model
for ngspice. `nix develop .#celldefects` has both simulators.

### OpenTestability — test-point insertion

OpenTestability is faultflow's test-point insertion partner. There are two integration
paths:

- **Interactive (`add_tp` / `reject_tp`).** In the [Tcl shell](user_guide/tcl_shell.md),
  `add_tp` calls OpenTestability's `analyze_and_add_tp` on the current netlist, re-runs
  ATPG on the resulting test-point-inserted netlist, and prints a Baseline / +TP / Δ
  coverage comparison. Iterations are pushed onto a version stack; `reject_tp` pops the
  last one. Driven by the `[testpoint]` config (`opentest`, `metric`, `threshold`,
  `max_points`). See [Test-point insertion](user_guide/testpoints.md) for the full
  workflow, including the version-stack format and PDK TPI cell support.
- **Oracle (`run -c <ot.ofs>`).** faultflow acts as the coverage *oracle* for an
  OpenTestability-driven optimization loop. It reads an OT-format `.ofs`, runs a stuck-at
  ATPG campaign, and writes a flat `oracle_response.json` (coverage, vector count,
  terminal reason, undetected faults) that the caller consumes. See
  [Outputs](user_guide/outputs.md).

The OT-format `.ofs` is distinct from a normal `config.ofs` — it is a small handoff file
naming the post-test-point netlist and where to write the response:

```ini
[input]
netlist = path/to/post_tpi_netlist.json

[design]
top_module = my_core
cell_lib   = cells/sky130/sky130_fd_sc_hd.json

[output]
dir = path/to/output
```

### Quaigh + nl2bench — reference ATPG (optional)

With `[atpg] tool = quaigh`, faultflow converts the gate-level Verilog to BENCH using
`nl2bench`, then runs `quaigh atpg` to produce reference patterns for comparison.
[Quaigh](https://github.com/coloquinte/quaigh) receives BENCH only (never BLIF) and is a
reference/comparison path — the native SAT ATPG remains the default. `nl2bench` may be
present at `venv/bin/nl2bench`.

### autoMBIST — memory built-in self-test logic (optional)

autoMBIST generates memory-BIST wrapper RTL for SRAM macros. faultflow grades the logic
it adds — the MBIST controller, self-repair, diagnosis and repair-remap logic — with a
scan test, the memory itself staying a blackbox. faultflow only runs autoMBIST as a
subprocess and reads the files it writes. To put autoMBIST collars into your own chip's
RTL in place of its memories, see [MBIST insertion](user_guide/mbist.md).

```bash
python3 ff.py autombist-generate --config mbist.yml --out build \
    --liberty cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib \
    --cell-lib cells/sky130/sky130_fd_sc_hd.json
```

This runs autoMBIST's spec flow: `autombist generate mbist.yml --out build`
(`--autombist-cmd` names another command, e.g. `'python3 -m autombist.cli'`), which
writes every controller the spec names (each with its `manifest.json`), the MBIST top,
`jtag.yml` and `build.json`. The spec picks each controller's test; `--algo` is refused.
faultflow then elaborates the MBIST top as autoMBIST's `add_jtag` would, without a TAP
(`build/autombist_elaborated/<top>_elaborated.v`, recorded with its SHA-256 and
`build.json` in `build_record.json` beside it), and builds the design from it: every
distinct controller module (parameter-specialized, `$paramod$<hash>\march_c_top`, used
verbatim) synthesized once on its own, the rest -- the MBIST top and the controllers'
wrappers -- as glue with the controllers and the memories as blackboxes, and the
controllers' netlists spliced back in; each memory is a blackbox named under its
wrapper's instance (`u_mbist1.u_mem_ram0`), with the stub its manifest names. It writes
the composed netlist and a `.ofs` for it: `[blackbox] instances` names the memories, and
`[autombist] manifest` names the build record. The Tcl shell's `autombist_generate` does
the same and loads the design into the session.

Instead of `--liberty` and `--cell-lib`, a PDK's library can be named as an `.ofs`
names it: `--pdk sky130A --std-cell-library sky130_fd_sc_hd`, with
`--extra-libraries` for further libraries whose cells the design instantiates and
`--pdk-root` (Tcl: `-pdk`, `-std_cell_library`, `-extra_libraries`, `-pdk_root`). The
design is synthesized on it, and the `.ofs` names the same keys.

A memory's outputs are unknown to a scan test: every scan-flop capture and primary output
they reach is masked (`[blackbox] output_value`), and a fault only a memory pin could
reveal counts as `blackbox_unresolved`.

**JTAG access (`--test-access`, `-test_access` in the shell).** autoMBIST then also runs
`add_jtag build/jtag.yml`, which puts the controllers' control and status ports behind a
JTAG TAP -- an IJTAG network (a SIB per branch and per port, one TDR bit per port bit),
or with `access: jtag` in `jtag.yml` plain JTAG (a data register per branch behind an
instruction of its own) -- and records the chip in `build/jtag/chip.json` (it needs the
[warptap](https://github.com/ranaumarnadeem/warptap) package). `jtag.yml` is the one
`generate` proposed; to review or edit it first, run autoMBIST yourself and pass the chip
with `--chip`. The control ports (`test_mode`, `bist_start`, ...) become JTAG-only: their
pins are left without fanout. The status ports stay readable at their pins.

faultflow builds the chip from what autoMBIST recorded: `chip.json` (the netlist and its
SHA-256, the access, the network's branches, the TAP's IDCODE, IR length and
instructions), `build.json` (each controller's wrapper and pins), each controller's
`manifest.json` (its memories with their stubs, its controller and repair logic), and the
netlist itself, read with Yosys. Every warptap cell (`tap_core` or `tap_core_tdr`,
`sib_cell`, `scan_mux_cell`, the WRITE and READ bit cells, `tck_reset_sync`) and every
controller instance is synthesized once per module from the netlist, and the
controllers' wrappers flatten into the glue as above. A wrapped port is the set of bit
cells that carry one port name in the `warptap_*` attributes `add_jtag` puts on them
(behind that port's SIB, or in its branch's register with plain JTAG): its role is the
cells' type, its width their count, its bits numbered from 0 without a gap, and it must be
a `build.json` pin. The netlist is refused if its SHA-256 is not the one `chip.json`
records (it was changed after `add_jtag`), and so is a warptap cell without its
attributes ("the warptap attributes are missing: use the netlist add_jtag wrote"): a tool
that rewrote the netlist may have dropped them, and a cell's role is never guessed from
its instance name. `[autombist] manifest` in the `.ofs` names the `chip.json`. `ff.py
jtag` tests such a chip's network too, the branch SIBs included: it traces the SIBs'
order and nesting along the netlist's scan path, from the TAP's TDI back to the TAP, and
refuses a path that is no chain of SIBs over the ports' registers. A plain-JTAG chip
(`access: jtag`) has no network, and `ff.py jtag` refuses it.

**A chip autoMBIST already built (`--chip`).** `ff.py autombist-generate --chip
build/jtag/chip.json --out ff --liberty ... --cell-lib ...` builds a chip as above without
running autoMBIST, e.g. after editing `jtag.yml` and rerunning `add_jtag`. It takes no
`--test-access`.

**Older autoMBIST (`test_access` block).** A `manifest.json` that autoMBIST's removed
`wrap-test-access` wrapped holds a `test_access` block, which faultflow still reads (e.g.
as `[autombist] manifest`): each distinct module of the wrapped netlist is synthesized
once and spliced into every instance of it, and the glue's own non-library cells must be
exactly the listed instances.

**Test instruments are tested by their own programs, not by scan ATPG.** The TAP, the
SIBs and the TDRs are test instruments: an industrial flow tests them through TCK with an
integrity program, and scan ATPG grades the core and the inserted logic that is ordinary
logic (the MBIST controller and shell, an IEEE 1500 wrapper's boundary cells). So the
`.ofs` keeps the TAP and the network out of scan: `[scan] nonscan_cells` names the
JTAG-category instances, and `[scan] hold = trst_n:0, tck:0` keeps them in reset through
the whole scan test, which leaves `clk` as the only scan clock and one chain. The scan
view ties each of their flops at the value its reset forces. Scan leaves their faults to
`ff.py jtag` (`excluded_jtag`):

- the non-scan cells' own, and the faults only they see -- the TAP's inputs, the decode
  that selects the network;
- the access path they drive: a TDR bit's net, and a buffer or gate that carries it on,
  is connectivity of the instrument. Its stem and each branch, down to the D pin of the
  first scan flop on the other side (the MBIST shell's synchronizer, say), are JTAG's. A
  gate that mixes in a core signal drives a net that is the core's, but the pin the JTAG
  side enters by is not;
- the stuck-ats that would release a flop held in reset.

`ff.py jtag` grades them, and its `combined` block counts every one. A fault the held
values alone block in the core, like MBIST logic a TDR held at its reset value gates, is
`hold_unresolved` (Tessent's AU.PC): undetected and in the denominator, not redundant.

**Scanning the TAP anyway (`--scan-tap`, `-scan_tap` in the shell).** The old behaviour,
for a flow that wants scan to grade them too: the TAP and the network run on
`tck`/`trst_n`, the MBIST logic on `clk`/`rst_n`, two clock domains. The `.ofs` declares
both in `[clocks]`, asks for one scan chain per domain, and holds `trst_n` inactive like
`rst_n`, and says `[scan] scan_test_access = true`. Without that key `ff.py scan` and
`scan-check` refuse a test instrument on a scan chain -- a flop clocked from `[jtag]
tck`, an instance of a JTAG category of the manifest, or a `warptap_*` cell -- and
with it, `ff.py scan` records them in the scan manifest (`test_access_scanned`).
`--tap-nonscan` is accepted, does nothing and warns: non-scan is the default.

**Coverage by category.** With `[autombist] manifest` set, the coverage report breaks
detected faults, the denominator, `blackbox_unresolved` and `hold_unresolved` down by
the manifest's instance categories (`autombist_categories` in `coverage_report.json`, a table in
`coverage.rpt`): memory, mbist_controller, self_repair, diagnosis, repair_remap and, for a
wrapped design, jtag_tap, ijtag_sib, ijtag_tdr, ijtag_scan_mux (and, with a boundary-scan
register, bscan_cell and bscan_mux, the output path's mode muxes). A fault belongs to the
instance of the cell it sits on; what no instance owns — the wrapper's own logic, its
ports, constant nets — counts as `glue`, so the categories add up to the totals. Each
category's `graded_by` counts its faults by the test that grades them: scan ATPG, `ff.py
jtag` (the faults scan leaves to it) and `ff.py wsp`. The report's own `graded_by`
block says the same for the whole chip, names the memories MBIST tests, and gives
the coverage with every test together once `ff.py jtag` or `ff.py wsp` has run.

**The TAP and the IJTAG network over JTAG.** `ff.py jtag` (the shell's `run_jtag`)
plays the network-integrity program a production flow uses -- IDCODE, the instruction
register's capture and length, BYPASS and every unimplemented opcode, every TAP state
transition with each TAP register held in Pause at 0 and at 1, each SIB opened alone, the
network held still under SAMPLE/PRELOAD and through Pause, each control TDR written and
read back, and held while its gate is shut, a TMS reset -- through the TAP of the scanned
netlist, grades the scan campaign's faults at TDO, and reports the credit beside the scan
coverage (`jtag` and `combined`, per category too). The program is built by warptap's
`build_integrity_program` from the network the manifest describes, or the one a chip's
netlist holds (it needs warptap with `warptap.tap_integrity`), or read from a
`warptap-tck-program` file. What it leaves
undetected in the TAP is mostly beyond any TCK sequence: a register's behaviour under
another instruction (every read starts with a capture), decodes of opcodes the TAP never
latches, and TDO outside the shift states.

```{admonition} warptap 0.0.2 and earlier
:class: warning

The IJTAG network is the data register of EXTEST: its top-level SIBs are selected by a
decode of the TAP's instruction, so reading or writing it needs EXTEST loaded, and
Test-Logic-Reset (five TMS=1 cycles) deselects it. warptap 0.0.2 and earlier tie that
select high instead, so their network moves on every DR scan, whatever the instruction
(two all-ones scans under IDCODE start the BIST); re-wrap a design built with them.
```

## Future and planned integrations

```{note}
The items below are **not implemented**. They are recorded here as direction, so the
external-tools story is complete.
```

### OpenSTA — at-speed timing

[OpenSTA](https://github.com/parallaxsw/OpenSTA) is a possible *future* source of real
path delays for at-speed transition testing (replacing the metadata-based timing used
today). It is strictly a timing input — faultflow does **not** use it, and would never
use it, for clock-domain-crossing verification, which is out of scope. A vendored copy of
OpenSTA exists in the source tree but is not wired into the flow.

### Verilator

[Verilator](https://www.veripool.org/verilator/) is mentioned as a possible alternative
verification backend, but only `iverilog` is implemented as a `verify_tool` today.
