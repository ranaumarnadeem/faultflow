# Cell defect tables

Stuck-at and transition faults sit on the nets between cells. Many real defects are inside
a cell: two of its wires touch, or a transistor never switches. A cell defect table says,
for one standard cell, which input patterns show each such defect at the cell's outputs.

FaultFlow makes the tables by breaking every cell on purpose in a SPICE simulator. That is
done once per library and set of conditions; after that the tables are only read, as the
Liberty file is.

```{note}
FaultFlow builds, checks and compares the tables today. Grading patterns against them, and
generating patterns for them, are the next steps.
```

## Building

::::{tab-set}
:::{tab-item} Tcl shell
```tcl
build_cell_defects -pdk sky130A -library sky130_fd_sc_hd
build_cell_defects -corner ss -volts 1.60 -temp 100 -load 20f
```
:::
:::{tab-item} Command line
```bash
python3 ff.py build-cell-defects --pdk sky130A --library sky130_fd_sc_hd
python3 ff.py build-cell-defects -c config.ofs --corner ss --volts 1.60 --temp 100 --load 20f
```
:::
::::

Without a PDK and library, it is the design's. ngspice builds the tables, and Xyce builds
them again to compare; each needs to be on `PATH` or
[named](configuration.md#tools). `--check-with none` leaves the comparison out.

A **spec** is the conditions a table holds for. Each spec has a folder of its own,
`cell_defects/<library>/<name>`, named like `tt_1v80_25C` unless `--name` says otherwise.

| Flag | Meaning | Default |
|---|---|---|
| `--pdk`, `--library`, `--pdk-root` | As in [`[design]`](configuration.md#design) | The design's |
| `--corner` | Transistor corner, as the PDK names it | The typical one |
| `--volts`, `--temp` | Supply voltage and temperature | The library's nominal ones |
| `--load` | Load on each output (`20f`, `0.02p`) | `5f` |
| `--low-below`, `--high-above` | Volts read as 0 and as 1 | 30% and 70% of the supply |
| `--short-ohms` | A short's resistance | `1` |
| `--cells` | Only these cells: globs, comma-separated | Every combinational cell |
| `--smallest` | Only the smallest size of each function | Off |
| `--simulator`, `--check-with` | What builds the tables, and what builds them again | `ngspice`, the other |
| `--workers` | Simulator processes at once | `4` |
| `--name`, `--out` | The spec's name; the folder of the library's specs | See above |
| `--rebuild` | Build finished cells again too | Off |

A cell with four or five inputs takes minutes, and a whole library many hours. A build that
is stopped goes on where it was: a finished cell is built again only if the PDK's netlists
or models, the conditions, the simulator or FaultFlow's method changed.

### Which libraries

| PDK | Libraries | Notes |
|---|---|---|
| Sky130 | All seven | |
| GF180MCU | The 5 V libraries, 7 and 9 tracks | |
| IHP SG13G2 | `sg13g2_stdcell` | ngspice only, with its transistor model compiled by OpenVAF. Xyce's own model lacks seven of its parameters, so the comparison runs both simulators without them, in folders of its own |
| Any other | | By hand: `--netlist`, `--models` (and `--model-corner`), `--cell-map` and `--volts` |

Flip-flops, latches, clock gates and tristate cells are skipped for now. Every skipped cell
is listed in the index with its reason.

## Checking, listing, comparing

| Tcl shell | Command line | What it does |
|---|---|---|
| `check_cell_defects FOLDER` | `check-cell-defects FOLDER` | Checks the files against the schema and their checksums, and that each cell is built or skipped with a reason |
| `report_cell_defects ?FOLDER?` | `list-cell-defects [FOLDER]` | Lists the tables: conditions, cells, simulator, date, and how many defects show where |
| `compare_cell_defects A B` | `compare-cell-defects A B` | Counts the rows in one table only: two specs, or a spec and its `check-xyce` folder |

## What the tables hold

`index.json` has the conditions, every cell with its checksum and its comparison, and the
skipped ones. Each cell has one file
([schema](https://github.com/ranaumarnadeem/faultflow/blob/main/schemas/cell_defects.schema.json)):

```json
{
  "cell": "sky130_fd_sc_hd__nand2_1",
  "inputs": ["A", "B"],
  "outputs": ["Y"],
  "behaviours": [
    {"defects": ["on:X2"], "one": ["01>0"], "two": [], "shows": "output"},
    {"defects": ["off:X0"], "one": [], "two": ["11,01>0"], "shows": "output"}
  ]
}
```

- **`one`**: one pattern is enough. `01>0`: at A=0, B=1 the output is 0 and should be 1.
- **`two`**: the pattern before it matters. `11,01>0`: so it is after A=1, B=1, because a
  net floats and keeps its value.
- After the `>` there is one character per output: the wrong value, `X` for a voltage in
  between, or `-` where the output is right. A `?` at the end marks a voltage within 0.1 V
  of a limit.
- **`shows`**: `output`; `x_only`, only voltages in between; `current_only`, right outputs
  but over 20 µA of extra supply current; `depends_on_earlier_state`, nothing certain;
  `none`; or `failed`, it didn't simulate and nothing is known.

The defects are shorts between nets that share a transistor (`short:A,Y`) and between
inputs, each transistor always on (`on:X2`) or always off (`off:X0`), and each input cut
(`open:A`).

## How a row is decided

Each input is driven by the library's smallest inverter, as another gate would drive it.
Each pattern pair is a simulation of its own, run twice: nets that nothing drives start
low, then high.

Which nets float is worked out from the connections, not from the voltages. If every net
that matters is driven, one pattern is enough. If one floats or may float, the row names a
set-up pattern, and it counts only when both starts give the same result. Set-up patterns
must themselves drive every net that matters; where a cell has none, any that doesn't float
is used.

Before any defect, the good cell must give its known function for every pattern pair, or
the cell is refused.

## Limits

- The tables are simulated: no silicon data stands behind them.
- The defects come from the transistor netlist, not from the layout, so a coverage figure
  from them can't be compared with one from a foundry's cell-aware models.
- Defects that only make a cell slow aren't in the tables yet.
