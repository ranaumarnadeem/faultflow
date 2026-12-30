# Scan compression (`scan-compress` and `scan-compact`)

How many tester cycles scan compression saves on the same scan pins, and what it costs
in coverage. Five ISCAS-89 circuits, stuck-at and transition, one run each, 2026-12-30.

`logs/results.log` has one line per run, and `scripts/` what produced it. From the
repo root:

```bash
JOBS=3 docs/benchmarks/scan_compression/scripts/run.sh   # results in ~/ff_compression
python3 docs/benchmarks/scan_compression/scripts/compression_table.py ~/ff_compression/results.log
```

## Setup

Every run has two scan-in and two scan-out pins, so tester cycles compare directly and
scan data grows with them.

| Setup | Chains | Between pins and chains | `[atpg] compaction` |
|---|---:|---|---|
| `reverse` | 2 | nothing | `reverse`, the default |
| `dynamic` | 2 | nothing | `dynamic`, which merges patterns |
| `x4`, `x8`, `x16` | 8, 16, 32 | decompressor and compactor | `reverse` |

- **No merging with compression:** FaultFlow can't merge compressed patterns yet, so
  `dynamic` is the fairer baseline and `reverse` the like-for-like one.
- **Designs:** the Verilog in `tests/benchmarks/iscas89`, synthesized to Sky130 HD by
  FaultFlow. s1196, in the other benchmarks here, has only 18 flops: too few for 32
  chains. s15850 takes its place.
- **FaultFlow:** dev at 3b45233, Hybrid ATPG with 128 random vectors, launch on capture,
  fault collapsing off, one worker and one simulation thread a run. `run.sh` writes the
  whole config.
- **Cycles:** those of the tester program FaultFlow writes, each load overlapping the
  unload before. The decompressor's four warm-up shifts per load are included.
- **Machine:** Intel Core Ultra 5 125U, WSL2, 10 logical CPUs (`logs/machine.txt`),
  busy with other work, so the ATPG times in the log are rough. The cycles, pattern
  counts and coverage don't depend on it.

Shifts per load:

| Design | Flops | 2 plain chains | `x4` | `x8` | `x16` |
|---|---:|---:|---:|---:|---:|
| s1423 | 74 | 37 | 14 | 9 | 7 |
| s5378 | 162 | 81 | 25 | 15 | 10 |
| s9234_1 | 135 | 68 | 21 | 13 | 9 |
| s13207 | 225 | 113 | 33 | 19 | 12 |
| s15850 | 157 | 79 | 24 | 14 | 9 |

The decompressor and compactor add 46 cells with `x4`, 70 with `x8` and 108 with `x16`,
9 of them flops, whatever the design (442 to 877 cells with scan).

## Tester cycles

| Design | Fault model | `reverse` | `dynamic` | `x4` | `x8` | `x16` |
|---|---|---:|---:|---:|---:|---:|
| s1423 | stuck-at | 3,837 | 1,937 | 1,391 | 906 | 708 |
| s5378 | stuck-at | 24,681 | 10,331 | 6,678 | 4,124 | 2,647 |
| s9234_1 | stuck-at | 15,869 | 6,140 | 3,802 | 2,460 | 1,476 |
| s13207 | stuck-at | 23,369 | 4,217 | 5,266 | 3,036 | 1,946 |
| s15850 | stuck-at | 11,999 | 3,919 | 2,971 | 1,826 | 816 |
| **Total** | stuck-at | 79,755 | 26,544 | 20,108 | 12,352 | 7,593 |
| s1423 | transition | 5,497 | 3,820 | 2,203 | 1,535 | 1,237 |
| s5378 | transition | 30,625 | 12,448 | 7,447 | 4,670 | 3,139 |
| s9234_1 | transition | 25,478 | 13,368 | 6,964 | 4,405 | 2,734 |
| s13207 | transition | 30,588 | 6,553 | 7,205 | 4,048 | 2,613 |
| s15850 | transition | 16,036 | 6,559 | 3,869 | 2,411 | 1,216 |
| **Total** | transition | 108,224 | 42,748 | 27,688 | 17,069 | 10,939 |

Where merging works best, on s13207, `x4` takes more cycles than two plain chains with
merged patterns. `x16`'s cycles are partly low because it tests fewer faults.

## Patterns

| Design | Fault model | `reverse` | `dynamic` | `x4` | `x8` | `x16` |
|---|---|---:|---:|---:|---:|---:|
| s1423 | stuck-at | 100 | 50 | 92 | 90 | 88 |
| s5378 | stuck-at | 300 | 125 | 256 | 257 | 240 |
| s9234_1 | stuck-at | 229 | 88 | 172 | 175 | 147 |
| s13207 | stuck-at | 204 | 36 | 154 | 151 | 149 |
| s15850 | stuck-at | 149 | 48 | 118 | 121 | 81 |
| **Total** | stuck-at | 982 | 347 | 792 | 794 | 705 |
| s1423 | transition | 140 | 97 | 137 | 139 | 137 |
| s5378 | transition | 368 | 149 | 275 | 274 | 261 |
| s9234_1 | transition | 363 | 190 | 302 | 293 | 248 |
| s13207 | transition | 265 | 56 | 205 | 192 | 186 |
| s15850 | transition | 197 | 80 | 148 | 150 | 110 |
| **Total** | transition | 1,333 | 572 | 1,067 | 1,048 | 942 |

## Coverage

Test coverage; `reverse` and `dynamic` have the same. In brackets, the faults no channel
word can load a test for (`compression_unresolved`), which count as not detected. The
compactor hides none (`compaction_unresolved` is 0 in every run).

| Design | Fault model | 2 plain chains | `x4` | `x8` | `x16` |
|---|---|---:|---:|---:|---:|
| s1423 | stuck-at | 100.000% | 100.000% | 99.903% (1) | 99.320% (14) |
| s5378 | stuck-at | 100.000% | 100.000% | 100.000% | 99.046% (33) |
| s9234_1 | stuck-at | 100.000% | 100.000% | 99.754% (8) | 94.342% (174) |
| s13207 | stuck-at | 100.000% | 100.000% | 100.000% | 99.821% (6) |
| s15850 | stuck-at | 100.000% | 100.000% | 99.916% (2) | 96.574% (81) |
| **All five** | stuck-at | 100.000% | 100.000% | 99.920% (11) | 97.848% (308) |
| s1423 | transition | 99.746% | 99.682% (1) | 99.555% (1) | 97.898% (24) |
| s5378 | transition | 99.380% | 99.380% | 99.379% | 98.092% (31) |
| s9234_1 | transition | 99.651% | 99.442% (3) | 96.717% (75) | 85.969% (368) |
| s13207 | transition | 99.739% | 99.738% | 99.738% | 98.871% (22) |
| s15850 | transition | 98.425% | 98.421% | 98.181% (4) | 92.208% (97) |
| **All five** | transition | 99.438% | 99.377% (4) | 98.659% (80) | 94.413% (542) |

A load carries two channel bits a shift: on s9234_1, 18 bits with `x16` for 135 flops.
A fault that needs more flops set than that allows has no test. These circuits are
small; a larger one has longer chains, so more bits a load at the same ratio.

The runs' fault lists differ by up to 1.2%, as the scan chains are part of the netlist.

## Checks

`check_compression_run.py` checks every run's exported patterns on the whole chip,
decompressor and compactor included:

- **No fault is lost** (`missed=0` in all 50 runs): the patterns detect again every fault
  the run credits. Compressed stuck-at runs are simulated on the chip's own netlist from
  pins to pins. Compressed transition runs go through the scan protocol simulation, each
  unload difference folded through the compactor as the tester compares it. That
  simulation starts from the chain loads, so a further check simulates the
  decompressor's gates and compares what they shift into the chains. It was added after
  the runs and passes on the patterns of all 30 compressed ones.
- **The patterns work on the real cells** (`mismatches=0` in all 50): Icarus Verilog
  replays them on the Sky130 models and every compared output has the expected value.
- **The checks can fail:** removing half of a compressed run's patterns, corrupting a
  channel bit, or making the compactor cancel every difference is reported. Some single
  bits change no compared output; FaultFlow's simulator and Icarus Verilog agree on
  which, on three runs with a bit flipped in every pattern.
