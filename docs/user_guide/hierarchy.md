# Placing test logic in the hierarchy

Which command puts what where, for a single chip and for an SoC of blocks. Every
command here also exists in the [Tcl shell](tcl_shell.md), with underscores and single
dashes: `scan-compress --ring-width 16` is `scan_compress -ring_width 16`.

## Scan compression

Compression and compaction go **around the design you run them on**: its top becomes
the instance `core_inst` of a wrapper that holds the decompressor and the compactor. So
you choose the level by choosing the design, not an instance inside it.

```bash
python3 ff.py scan          --top alu -c alu.ofs
python3 ff.py scan-check    --top alu -c alu.ofs
python3 ff.py scan-compress --top alu -c alu.ofs --channels 4
python3 ff.py scan-compact  --top alu -c alu.ofs --channels 4
```

| Where | How |
|---|---|
| A flat chip | The commands above, on the chip |
| Each block of an SoC | The same commands on each block, with `[wrap] enabled = true`, before the block joins the project |
| SoC pins shared by the blocks' channels | `project-channels --in N --out M` |
| Copies of one block tested at once on those pins | `project-channels --in N --out M --broadcast` |
| The SoC's own wrapper chains | `[compression]` and `[compaction]` in the project's config; with `project-channels`, on the same shared pins |

## TAP, JTAG and IJTAG

FaultFlow generates the TAP (with [warptap](../external_tools.md)); you say what goes
behind it.

| What | How |
|---|---|
| Static test inputs of a chip as IJTAG registers | `insert-tap --control PORT=VALUE` |
| A boundary-scan register on a chip's pins | `insert-tap --boundary-scan --boundary-clock CLK` |
| Memory BIST behind the same TAP | An [insertion file](mbist.md) and `mbist-insert` |
| Static test inputs of an SoC | `project-test-access --control PORT` |
| Which block the shared channel pins show | `project-test-access --control dft_sel`, with `project-channels` |
| The bypass of the SoC's own compression | `project-test-access --control comp_bypass`, with `[compression] bypass = true` in the project's config |
| Blocks' IEEE 1500 WSPs (their instructions) | `soc.test_access` on a SoC of WSP blocks built with `[wrap] wir_reset = true` |

```bash
python3 ff.py insert-tap --top chip --source rtl/chip.v -c chip.ofs \
    --reset rst_n --tck-max-mhz 20 \
    --control test_mode=1 --boundary-scan --boundary-clock clk
```

The TAP's pins are `tck`, `tms`, `tdi`, `trst_n` and `tdo`. Each control port leaves the
chip and becomes a register of the IJTAG network, which the instruction `IJTAG_ACCESS`
selects. The ICL, BSDL and PDL are written beside the RTL, and `ff.py jtag` grades the
TAP and the network. `[jtag]` in the `.ofs` only describes a TAP to that command; it
doesn't create one.

Not supported: a chip that already has a TAP, instruments or opcodes of your own, and
your own arrangement of the network.

## An SoC, step by step

```bash
python3 ff.py project-create    -p soc.json --top soc_top --rtl glue.v
python3 ff.py project-add-block -p soc.json --block alu --instance u_alu -c alu.ofs
python3 ff.py project-add-block -p soc.json --block dma --instance u_dma -c dma.ofs
python3 ff.py project-channels  -p soc.json --in 4 --out 4
python3 ff.py project           -p soc.json
```

Each block is wrapped, scanned, checked and compressed on its own first. What the glue
must connect, and what the run does, is in
[`project`](running_without_shell.md#project).
