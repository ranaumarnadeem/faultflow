# Standard-cell libraries

The same five ISCAS-89 circuits through the scan flow on each of the ten libraries
`[design] pdk` / `std_cell_library` supports: Sky130's seven, GF180MCU's two and IHP
SG13G2. Stuck-at and transition, one run each (100 runs), 2026-12-30.

`logs/results.log` has one line per run, and `scripts/` what produced it. From the
repo root, with the PDKs installed by ciel:

```bash
JOBS=3 docs/benchmarks/cell_libraries/scripts/run.sh   # results in ~/ff_libraries
python3 docs/benchmarks/cell_libraries/scripts/library_table.py ~/ff_libraries/results.log
```

## Setup

- **Designs:** the Verilog in `tests/benchmarks/iscas89`, synthesized to each library by
  FaultFlow, with the library's own scan flops in chains of at most 10.
- **Libraries:** `sky130A`, `gf180mcuD` and `ihp-sg13g2`, each at its nominal corner;
  the versions are in `logs/machine.txt`. The cell maps are generated from the Liberty,
  Sky130 HD's too.
- **FaultFlow:** dev at be8aa02, Hybrid ATPG with 128 random vectors, launch on capture,
  `compaction = reverse` (the default), fault collapsing off, one worker and one
  simulation thread a run. `run.sh` writes the whole config.
- **Machine:** Intel Core Ultra 5 125U, WSL2, 10 logical CPUs, shared with other work.
  `sim_s` in the log is the wall time of `sim --scan`, and rough.

## Checks

`check_library_run.py` makes two on the exported patterns of every run. All 100 runs pass
both.

- **Credit (`missed=0`):** simulated again on the scanned netlist through the full scan
  protocol, the patterns detect every fault the run credits.
- **Cells (`mismatches=0`):** replayed in Icarus Verilog on the library's own cell
  models, every compared output and unload bit has the expected value, with each pattern
  applied alone and with overlapped loads. One expected bit flipped by hand is reported
  (tried on GF180MCU 7-track and IHP).

## Totals

The five designs together. Cells are those of the scanned netlists; faults are the
testable and redundant ones.

| Library | Cells | Faults | Stuck-at test cov. | Stuck-at fault cov. | Patterns | Transition test cov. | Transition fault cov. | Patterns |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Sky130 HD | 3,192 | 14,670 | 100.000% | 99.155% | 1,006 | 99.615% | 70.498% | 1,184 |
| Sky130 HDLL | 3,153 | 14,364 | 100.000% | 99.158% | 957 | 99.606% | 70.349% | 1,155 |
| Sky130 HS, MS, LS¹ | 3,163 | 14,594 | 100.000% | 99.096% | 970 | 99.613% | 70.508% | 1,143 |
| Sky130 LP | 3,190 | 14,664 | 99.993%² | 99.093% | 983 | 99.615% | 70.526% | 1,156 |
| Sky130 HVL | 3,338 | 14,646 | 99.966%² | 99.126% | 929 | 99.617% | 70.982% | 1,120 |
| GF180MCU 7-track | 3,254 | 14,682 | 100.000% | 99.074% | 954 | 99.614% | 70.270% | 1,137 |
| GF180MCU 9-track | 3,264 | 14,706 | 100.000% | 99.109% | 939 | 99.616% | 70.645% | 1,113 |
| IHP SG13G2 | 3,337 | 14,702 | 100.000% | 99.238% | 960 | 99.621% | 71.473% | 1,099 |

¹ Each was run. The three netlists are the same but for the cells' prefix, and so are
the results.<br>
² Testable faults the run gives up on: 1 on LP (s1196) and 5 on HVL (1 on s1196, 4 on
s1423). See below.

- **Transition test coverage** is short of 100% by 40 faults on every library (1, 4, 18,
  10 and 7 by design): `protocol_unresolved`, not credited.
- **Transition fault coverage** is low because most of the rest is redundant under
  launch on capture, on every library.

### The 6 stuck-at faults given up

A FaultFlow defect, not the libraries'. A scan test holds the reset input inactive, but
the SAT solve isn't told: for these faults it returns tests with the reset active. With
the reset then held inactive they detect nothing and are rejected, until the run stops at
its 20 rounds (`atpg_terminal: MAX_ROUNDS`). Each of the six has a test with the reset
inactive, found by random search. It understates coverage, and credits nothing wrongly.

## Patterns by design

Stuck-at:

| Library | s1196 | s1423 | s5378 | s9234_1 | s13207 |
|---|---:|---:|---:|---:|---:|
| Sky130 HD | 170 | 101 | 304 | 226 | 205 |
| Sky130 HDLL | 167 | 99 | 294 | 199 | 198 |
| Sky130 HS, MS, LS | 164 | 99 | 298 | 209 | 200 |
| Sky130 LP | 177 | 104 | 295 | 205 | 202 |
| Sky130 HVL | 152 | 95 | 283 | 213 | 186 |
| GF180MCU 7-track | 158 | 98 | 295 | 214 | 189 |
| GF180MCU 9-track | 161 | 98 | 279 | 210 | 191 |
| IHP SG13G2 | 160 | 103 | 299 | 208 | 190 |

Transition (pairs):

| Library | s1196 | s1423 | s5378 | s9234_1 | s13207 |
|---|---:|---:|---:|---:|---:|
| Sky130 HD | 46 | 137 | 364 | 372 | 265 |
| Sky130 HDLL | 49 | 134 | 370 | 339 | 263 |
| Sky130 HS, MS, LS | 49 | 129 | 368 | 334 | 263 |
| Sky130 LP | 51 | 132 | 346 | 365 | 262 |
| Sky130 HVL | 47 | 129 | 352 | 335 | 257 |
| GF180MCU 7-track | 46 | 143 | 352 | 340 | 256 |
| GF180MCU 9-track | 47 | 136 | 347 | 333 | 250 |
| IHP SG13G2 | 46 | 139 | 315 | 342 | 257 |

## Not covered

OSU035 (no scan flop, so generic scan), designs on several libraries, compression, the
IEEE 1500 wrapper and memory BIST. What the test suite runs on each library, on small
designs, is in `docs/architecture/cell_libraries.md`.
