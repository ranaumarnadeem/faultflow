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
- **FaultFlow:** 12c6d59, Hybrid ATPG with 128 random vectors, launch on capture,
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
| Sky130 HD | 3,192 | 14,670 | 100.000% | 99.155% | 1,006 | 99.615% | 70.498% | 1,178 |
| Sky130 HDLL | 3,153 | 14,364 | 100.000% | 99.158% | 976 | 99.606% | 70.349% | 1,142 |
| Sky130 HS, MS, LS¹ | 3,163 | 14,594 | 100.000% | 99.096% | 971 | 99.613% | 70.508% | 1,156 |
| Sky130 LP | 3,190 | 14,664 | 100.000% | 99.100% | 1,016 | 99.615% | 70.526% | 1,143 |
| Sky130 HVL | 3,338 | 14,646 | 100.000% | 99.160% | 920 | 99.617% | 70.982% | 1,090 |
| GF180MCU 7-track | 3,254 | 14,682 | 100.000% | 99.074% | 970 | 99.614% | 70.270% | 1,106 |
| GF180MCU 9-track | 3,264 | 14,706 | 100.000% | 99.109% | 950 | 99.616% | 70.645% | 1,123 |
| IHP SG13G2 | 3,337 | 14,702 | 100.000% | 99.238% | 970 | 99.621% | 71.473% | 1,111 |

¹ Each was run. The three netlists are the same but for the cells' prefix, and so are
the results.

- **Transition test coverage** is short of 100% by 40 faults on every library (1, 4, 18,
  10 and 7 by design): `protocol_unresolved`, not credited.
- **Transition fault coverage** is low because most of the rest is redundant under
  launch on capture, on every library.

### Before 12c6d59

A first set of runs, on dev at be8aa02, gave up on 6 testable stuck-at faults: 1 on LP
(s1196) and 5 on HVL (1 on s1196, 4 on s1423). The SAT solve wasn't told that a scan test
holds the reset inactive, and kept returning tests with it active. It is told now, and
all six are detected. No other run's coverage changed; the pattern
counts moved a little either way, SAT finding other tests.

## Patterns by design

Stuck-at:

| Library | s1196 | s1423 | s5378 | s9234_1 | s13207 |
|---|---:|---:|---:|---:|---:|
| Sky130 HD | 174 | 100 | 299 | 229 | 204 |
| Sky130 HDLL | 171 | 99 | 299 | 208 | 199 |
| Sky130 HS, MS, LS | 162 | 100 | 301 | 209 | 199 |
| Sky130 LP | 181 | 98 | 301 | 235 | 201 |
| Sky130 HVL | 148 | 98 | 278 | 210 | 186 |
| GF180MCU 7-track | 165 | 104 | 296 | 216 | 189 |
| GF180MCU 9-track | 164 | 102 | 287 | 207 | 190 |
| IHP SG13G2 | 164 | 109 | 297 | 211 | 189 |

Transition (pairs):

| Library | s1196 | s1423 | s5378 | s9234_1 | s13207 |
|---|---:|---:|---:|---:|---:|
| Sky130 HD | 42 | 140 | 368 | 363 | 265 |
| Sky130 HDLL | 45 | 135 | 365 | 332 | 265 |
| Sky130 HS, MS, LS | 50 | 140 | 356 | 344 | 266 |
| Sky130 LP | 52 | 129 | 355 | 346 | 261 |
| Sky130 HVL | 45 | 129 | 342 | 319 | 255 |
| GF180MCU 7-track | 45 | 140 | 338 | 326 | 257 |
| GF180MCU 9-track | 46 | 137 | 348 | 341 | 251 |
| IHP SG13G2 | 47 | 142 | 324 | 340 | 258 |

## Not covered

OSU035 (no scan flop, so generic scan), designs on several libraries, compression, the
IEEE 1500 wrapper and memory BIST. What the test suite runs on each library, on small
designs, is in `docs/architecture/cell_libraries.md`.
