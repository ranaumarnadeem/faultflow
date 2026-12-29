# Pattern merging (`compaction = dynamic`)

How many scan patterns `[atpg] compaction = dynamic` saves over the default
`reverse`, for stuck-at, transition and both-model runs. Five ISCAS-89 circuits,
one run each, 2026-12-29, and picorv32a from earlier runs.

`logs/results.log` has one line per run, and `scripts/` what produced it. From the
repo root:

```bash
JOBS=3 docs/benchmarks/pattern_merging/scripts/run.sh   # results in ~/ff_merging
python3 docs/benchmarks/pattern_merging/scripts/table.py ~/ff_merging/results.log
```

## Setup

- **Designs:** the Verilog in `tests/benchmarks/iscas89`, synthesized to Sky130 HD by
  FaultFlow, with scan chains of at most 10 flops.
- **FaultFlow:** dev at 97b0988, Hybrid ATPG with 128 random vectors, launch on capture,
  fault collapsing off, one worker and one simulation thread a run. `run.sh` writes the
  whole config.
- **Check:** `check.py` simulates every exported pattern again on the scanned netlist,
  through the full scan protocol. In all 30 runs the patterns detect every fault the
  run credits (`missed=0`).
- **Machine:** Intel Core Ultra 5 125U, WSL2, 10 logical CPUs (`logs/machine.txt`),
  busy with other work: `load=` is the 1-minute load at the end of a run, 17 to 27. The
  times are rough. The pattern counts and coverage don't depend on it.

## Patterns by step

`dynamic` first drops patterns in reverse order, as `reverse` does, then merges those
whose needed inputs agree, then drops the ones the others make spare.

| Design | Fault model | ATPG | Reverse order | Merged | Spares dropped | Compaction (s) | `reverse` alone (s) |
|---|---|---:|---:|---:|---:|---:|---:|
| s1196 | stuck-at | 263 | 170 | 141 | 140 | 1.0 | 0.3 |
| s1423 | stuck-at | 149 | 101 | 55 | 54 | 0.7 | 0.4 |
| s5378 | stuck-at | 404 | 304 | 126 | 126 | 5.8 | 1.9 |
| s9234_1 | stuck-at | 347 | 226 | 87 | 86 | 2.7 | 1.0 |
| s13207 | stuck-at | 272 | 205 | 36 | 36 | 6.2 | 3.8 |
| **Total** | stuck-at | 1,435 | 1,006 | 445 | 442 | 16.4 | 7.4 |
| s1196 | transition | 147 | 46 | 39 | 37 | 1.2 | 0.4 |
| s1423 | transition | 271 | 137 | 98 | 95 | 10.8 | 2.6 |
| s5378 | transition | 503 | 364 | 145 | 144 | 26.1 | 9.9 |
| s9234_1 | transition | 509 | 372 | 209 | 200 | 25.1 | 8.0 |
| s13207 | transition | 334 | 265 | 59 | 59 | 15.3 | 6.8 |
| **Total** | transition | 1,764 | 1,184 | 550 | 535 | 78.5 | 27.7 |

A run for both models compacts twice: the transition patterns, as in the rows above,
then those with the stuck-at patterns added. The steps here are the second pass's, and
the times are for both.

| Design | Reverse order | Merged | Spares dropped | Compaction (s) | Patterns with `reverse` | `reverse` alone (s) |
|---|---:|---:|---:|---:|---:|---:|
| s1196 | 166 | 155 | 152 | 6.2 | 171 | 2.9 |
| s1423 | 104 | 101 | 100 | 17.2 | 144 | 7.0 |
| s5378 | 274 | 232 | 230 | 83.5 | 479 | 38.3 |
| s9234_1 | 215 | 202 | 198 | 65.1 | 378 | 23.4 |
| s13207 | 86 | 71 | 70 | 41.6 | 285 | 30.4 |
| **Total** | 845 | 761 | 750 | 213.6 | 1,457 | 102.0 |

## Coverage

The same with `reverse` and `dynamic`, and in the runs for both models.

| Design | Stuck-at test cov. | Stuck-at fault cov. | Transition test cov. | Transition fault cov. |
|---|---:|---:|---:|---:|
| s1196 | 100.000% | 98.943% | 99.736% | 19.979% |
| s1423 | 100.000% | 99.903% | 99.745% | 76.019% |
| s5378 | 100.000% | 99.552% | 99.379% | 71.702% |
| s9234_1 | 100.000% | 98.906% | 99.651% | 86.839% |
| s13207 | 100.000% | 98.592% | 99.738% | 78.006% |

## picorv32a

Earlier runs with `dynamic` only (`logs/picorv32a.txt`), not made by `run.sh`: the
netlist was synthesized outside FaultFlow (12,601 cells, 1,613 flops) and isn't in the
repo. Test coverage is 100.000% stuck-at and 99.923% transition.

| Fault model | Reverse order | Merged | Spares dropped | FaultFlow |
|---|---:|---:|---:|---|
| stuck-at | 2,104 | 354 | 338 | dev 1d2b856 with the change now in b16f2aa |
| transition | 2,242 | 966 | 911 | first pass of the run for both |
| both | 932 | 863 | 856 | dev b16f2aa with the change now in 9bd2ee6 |

- **What it would be with `reverse`:** the reverse-order column of the first two rows,
  which is the same pass. For both models it was not run.
- **Check:** the stuck-at and both-model patterns were replayed as above: no credited
  fault is missed. The 911 transition patterns were not replayed on their own.
- **Time:** compaction took 493 s for stuck-at, and 1,092 s for transition on 3 threads.
