# Benchmarking

## SA Faults

### Hybrid ATPG

| Design | Cells | FFs | Chains | Coverage | Redundant | Vectors | Wall |
|---|---:|---:|---:|---:|---:|---:|---:|
| s15850 | 2,644 | 559 | 56 | 100.00% | 223 | 866 | 2,654.3 s |
| s5378 | 845 | 162 | 17 | 100.00% | 18 | 577 | 994.2 s |
| s9234_1 | 715 | 135 | 14 | 100.00% | 59 | 505 | 769.3 s |
| s1423 | 435 | 74 | 8 | 100.00% | 19 | 301 | 192.5 s |
| s1494 | 332 | 6 | 1 | 100.00% | 7 | 370 | 177.9 s |
| s1238 | 320 | 18 | 2 | 100.00% | 52 | 448 | 194.7 s |
| s1488 | 319 | 6 | 1 | 100.00% | 2 | 369 | 178.9 s |
| s1196 | 309 | 18 | 2 | 100.00% | 20 | 426 | 163.8 s |
| s838_1 | 207 | 32 | 4 | 100.00% | 6 | 435 | 179.6 s |
| s832 | 165 | 5 | 1 | 100.00% | 9 | 361 | 112.4 s |
| s820 | 156 | 5 | 1 | 100.00% | 0 | 362 | 115.2 s |
| s510 | 139 | 6 | 1 | 100.00% | 0 | 227 | 73.7 s |
| s641 | 121 | 17 | 2 | 100.00% | 0 | 325 | 108.7 s |
| s526n | 113 | 21 | 3 | 100.00% | 1 | 300 | 87.8 s |
| s526 | 112 | 21 | 3 | 100.00% | 3 | 283 | 87.6 s |
| s713 | 109 | 17 | 2 | 100.00% | 3 | 320 | 107.0 s |
| s444 | 105 | 21 | 3 | 100.00% | 8 | 173 | 46.5 s |
| s420_1 | 105 | 16 | 2 | 100.00% | 2 | 363 | 117.7 s |
| s400 | 102 | 21 | 3 | 100.00% | 7 | 176 | 52.5 s |
| s382 | 102 | 21 | 3 | 100.00% | 3 | 125 | 32.6 s |
| s349 | 97 | 15 | 2 | 100.00% | 1 | 97 | 24.3 s |
| s344 | 97 | 15 | 2 | 100.00% | 1 | 97 | 24.1 s |
| s386 | 87 | 6 | 1 | 100.00% | 0 | 324 | 85.9 s |
| s298 | 76 | 14 | 2 | 100.00% | 1 | 60 | 15.2 s |
| s208_1 | 45 | 8 | 1 | 100.00% | 2 | 321 | 81.3 s |
| s27 | 12 | 3 | 1 | 100.00% | 0 | 37 | 8.5 s |
| c499 | 160 | — | — | 100.00% | 0 | 172 | 30.4 s |
| c432 | 65 | — | — | 100.00% | 4 | 99 | 19.1 s |
| c17 | 3 | — | — | 100.00% | 0 | 13 | 3.0 s |
| iiravg | — | 16 | 2 | 100.00% | 30 | 36 | 16.7 s |
| boxcar | — | 1,130 | 113 | 100.00% | 0 | 1,100 | 1,243.3 s |
| genericfir_small | — | 471 | 48 | 100.00% | 17 | 344 | 338.7 s |
| picorv32a | — | — | 162 | 99.976% | 918 | 1,784 | 13,913.8 s |

### Hybrid ATPG — Re-run (current build, `collapsing = false`, same methodology as above)

Re-run of the same corpus against the current build. Coverage is 100.000% on every design
except `picorv32a`; both figures are within noise of the original 99.976%.

`s5378`, `s13207` and `s15850` were first left out of this pass: synthesis proves some of
their flip-flops' next state constant and ties D to a literal `0`/`1`, which scan stitching
refused (`no_data_pin`) while `scan-check` still passed. Those flops are now scanned like any
other (the scan cell keeps the constant on D, and the constant's fault into D is graded where
the flop captures it), and `scan-check` refuses exactly what `sim --scan` refuses. The three
rows below are from that build, every credit replayed through the full scan protocol (none
failed to reproduce).

| Design | Coverage | Vectors | Wall |
|---|---:|---:|---:|
| s5378 | 100.00% | 394 | 62 s |
| s13207 | 100.00% | 227 | 67 s |
| s15850 | 100.00% | 199 | 47 s |
| s9234_1 | 100.00% | 154 | 203.7 s |
| picorv32a | 99.956% | 2,160 | 9,971.6 s |
| s1423 | 100.00% | 74 | 61.1 s |
| s1494 | 100.00% | 98 | 87.0 s |
| s1238 | 100.00% | 74 | 33.6 s |
| s1488 | 100.00% | 25 | 9.8 s |
| s1196 | 100.00% | 161 | 117.1 s |
| s838_1 | 100.00% | 91 | 57.1 s |
| s832 | 100.00% | 80 | 54.3 s |
| s820 | 100.00% | 81 | 51.0 s |
| s510 | 100.00% | 57 | 32.3 s |
| s641 | 100.00% | 57 | 35.6 s |
| s526n | 100.00% | 30 | 20.6 s |
| s526 | 100.00% | 31 | 19.8 s |
| s713 | 100.00% | 54 | 35.4 s |
| s444 | 100.00% | 22 | 16.9 s |
| s420_1 | 100.00% | 46 | 30.2 s |
| s400 | 100.00% | 24 | 17.0 s |
| s382 | 100.00% | 29 | 17.2 s |
| s349 | 100.00% | 30 | 21.5 s |
| s344 | 100.00% | 30 | 21.6 s |
| s386 | 100.00% | 40 | 26.7 s |
| s298 | 100.00% | 25 | 10.4 s |
| s208_1 | 100.00% | 26 | 20.0 s |
| s27 | 100.00% | 9 | 4.9 s |
| c499 | 100.00% | 63 | 8.8 s |
| c432 | 100.00% | 49 | 6.0 s |
| c17 | 100.00% | 7 | 0.9 s |
| iiravg | 100.00% | 37 | 32.3 s |
| boxcar | 100.00% | 2,151 | 4,087.0 s |
| genericfir_small | 100.00% | 404 | 1,606.5 s |

Most designs converge in noticeably fewer vectors and less wall-clock than the original table
(e.g. `s1488` 369→25 vectors, 18x faster; `s1238` 448→74 vectors, 5.8x faster) — plausible given
ATPG/compaction improvements landed on this build since the original run, but not verified
against a specific changelog entry. Three designs went the other way (`boxcar`, `genericfir_small`,
`iiravg` all got slower with more vectors, not fewer) — worth a closer look if a performance
regression matters here; not investigated further in this pass.

### Hybrid ATPG — Re-run (current build, `collapsing = true`)

Same corpus and current build as the re-run above, with fault collapsing enabled this time
(primitive-gate equivalence plus the exhaustively-derived Sky130 compound-cell classes — see
`docs/collapsing_rules.md`). `s5378`/`s13207`/`s15850` were not run with collapsing (see the
constant-D note above). Coverage is
100.000% everywhere except `picorv32a` (99.969%, consistent with the other two runs). The
`Collapsed / Raw faults` column makes the effect concrete: collapsing is folding a real, sizable
fraction of the enumerated fault set away before ATPG ever runs on every design, not just a
handful of trivial cases.

| Design | Coverage | Vectors | Wall | Collapsed / Raw faults |
|---|---:|---:|---:|---:|
| s9234_1 | 100.00% | 146 | 128.4 s | 642 / 4,638 |
| picorv32a | 99.969% | 2,441 | 13,044.3 s | 21,461 / 97,346 |
| s1423 | 100.00% | 71 | 40.8 s | 503 / 2,802 |
| s1494 | 100.00% | 96 | 64.1 s | 522 / 2,192 |
| s1238 | 100.00% | 187 | 93.1 s | 483 / 2,240 |
| s1488 | 100.00% | 104 | 50.8 s | 471 / 2,188 |
| s1196 | 100.00% | 161 | 82.1 s | 468 / 2,076 |
| s838_1 | 100.00% | 81 | 39.7 s | 227 / 1,240 |
| s832 | 100.00% | 80 | 39.1 s | 240 / 1,096 |
| s820 | 100.00% | 81 | 37.9 s | 250 / 1,046 |
| s510 | 100.00% | 56 | 22.7 s | 186 / 908 |
| s641 | 100.00% | 57 | 26.4 s | 186 / 896 |
| s526n | 100.00% | 29 | 14.5 s | 98 / 746 |
| s526 | 100.00% | 28 | 14.5 s | 101 / 734 |
| s713 | 100.00% | 54 | 27.6 s | 170 / 876 |
| s444 | 100.00% | 23 | 17.8 s | 93 / 692 |
| s420_1 | 100.00% | 40 | 25.6 s | 101 / 606 |
| s400 | 100.00% | 24 | 15.2 s | 99 / 696 |
| s382 | 100.00% | 29 | 11.6 s | 94 / 692 |
| s349 | 100.00% | 28 | 13.9 s | 100 / 574 |
| s344 | 100.00% | 28 | 13.7 s | 100 / 574 |
| s386 | 100.00% | 40 | 17.2 s | 94 / 554 |
| s298 | 100.00% | 24 | 6.2 s | 60 / 484 |
| s208_1 | 100.00% | 22 | 15.9 s | 32 / 290 |
| s27 | 100.00% | 9 | 3.8 s | 10 / 96 |
| c499 | 100.00% | 61 | 12.6 s | 164 / 1,022 |
| c432 | 100.00% | 47 | 10.2 s | 64 / 574 |
| c17 | 100.00% | 7 | 1.3 s | 6 / 28 |
| iiravg | 100.00% | 37 | 31.5 s | 150 / 1,174 |
| boxcar | 100.00% | 2,150 | 3,777.7 s | 9,932 / 34,842 |
| genericfir_small | 100.00% | 413 | 1,536.1 s | 4,484 / 29,458 |

### Random ATPG

Random ATPG never invokes SAT, so it has no meaningful redundant-fault count to
report (the `Redundant` column is omitted here for that reason).

| Design | Cells | FFs | Chains | Coverage | Vectors | Wall |
|---|---:|---:|---:|---:|---:|---:|
| c17 | 3 | — | — | 100.00% | — | 10.5 s |
| c432 | 65 | — | — | 100.00% | — | 11.9 s |
| c499 | 160 | — | — | 100.00% | — | 17.1 s |
| s27 | 12 | 3 | 1 | 100.00% | — | 12.0 s |
| s208_1 | 45 | 8 | 1 | 100.00% | — | 20.0 s |
| s298 | 76 | 14 | 2 | 99.36% | — | 13.2 s |
| s344 | 97 | 15 | 2 | 100.00% | — | 17.2 s |
| s349 | 97 | 15 | 2 | 100.00% | — | 16.6 s |
| s382 | 102 | 21 | 3 | 100.00% | — | 22.4 s |
| s386 | 87 | 6 | 1 | 99.05% | — | 30.2 s |
| s400 | 102 | 21 | 3 | 99.59% | — | 25.7 s |
| s420_1 | 105 | 16 | 2 | 97.25% | — | 22.8 s |
| s444 | 105 | 21 | 3 | 98.92% | — | 21.2 s |
| s510 | 139 | 6 | 1 | 98.91% | — | 24.8 s |
| s526 | 112 | 21 | 3 | 98.66% | — | 24.9 s |
| s526n | 113 | 21 | 3 | 99.22% | — | 22.2 s |
| s641 | 121 | 17 | 2 | 99.47% | — | 22.6 s |
| s713 | 109 | 17 | 2 | 100.00% | — | 19.4 s |
| s820 | 156 | 5 | 1 | 98.99% | — | 33.8 s |
| s832 | 165 | 5 | 1 | 97.98% | — | 31.4 s |
| s838_1 | 207 | 32 | 4 | 97.66% | — | 29.5 s |
| s1196 | 309 | 18 | 2 | 99.33% | — | 50.7 s |
| s1238 | 320 | 18 | 2 | 97.42% | — | 63.7 s |
| s1423 | 435 | 74 | 8 | 99.68% | — | 40.7 s |
| s1488 | 319 | 6 | 1 | 99.49% | — | 39.7 s |
| s1494 | 332 | 6 | 1 | 99.57% | — | 38.4 s |
| s5378 | 845 | 162 | 17 | 99.48% | — | 141.9 s |
| s9234_1 | 715 | 135 | 14 | 99.17% | — | 106.8 s |
| s15850 | 2,644 | 559 | 56 | 99.16% | — | 690.9 s |
| iiravg | — | 16 | 2 | 100.00% | 30 | 7.0 s |
| boxcar | — | 1,130 | 113 | 98.926% | 288 | 336.1 s |
| genericfir_small | — | 471 | 48 | 99.981% | 287 | 590.0 s |
| picorv32a | — | — | 162 | 99.785% | 1,164 | 4,387.8 s |

## Comparison with Fault

### OSU035

FaultFlow against Fault 0.9.4 on 16 ISCAS netlists mapped to OSU035 (not Sky130):
239.2 s against 5,150.3 s for Fault's default pseudo-random ATPG, 21.5x in total
and 14.7x as the geometric mean of the per-design ratios. With Quaigh as its ATPG,
Fault takes 111.6 s, so FaultFlow is 2.1x slower than that flow. One run per design,
Fault on 10 threads and FaultFlow on one worker. Setup, per-design table, logs,
scripts and a rerun harness (three repetitions a point, fixed thread counts; not run
yet): [docs/benchmarks/fault_compare](https://github.com/ranaumarnadeem/faultflow/tree/dev/docs/benchmarks/fault_compare).

### Sky130 HD

Fault's ATPG grades only a design's combinational cut. Here FaultFlow runs its whole
full-scan flow (synthesis, scan insertion, scan check, and Hybrid ATPG graded through
the scan protocol) on one worker, and Fault runs its ATPG on the cut of the same
Sky130 HD netlist with its default thread pool, once with its default pseudo-random
generator (PRNG) and once with Quaigh. Eight ISCAS-89 circuits, three repetitions
each (2026-12-15); FaultFlow at main 018c61e, Fault 0.9.4.

Wall time in seconds, mean of three runs. A range is the spread over the runs.

| Design | FaultFlow | Fault PRNG | Fault + Quaigh | PRNG / FaultFlow | Quaigh / FaultFlow | Vectors: FaultFlow | PRNG | Quaigh | FaultFlow test cov. | Redundant | PRNG cov. | Quaigh cov. |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| s27 | 4.7 | 6.3 | 1.0 | 1.3x | 0.21x | 8 | 5-6 | 6-7 | 100.000% | 0 | 86.36% | 86.36% |
| s298 | 7.2 | 357.5 | 2.0 | 49.6x | 0.28x | 31 | 7-8 | 7-8 | 100.000% | 0 | 88.24% | 88.24% |
| s344 | 7.6 | 377.5 | 2.1 | 49.5x | 0.27x | 33 | 7 | 9 | 100.000% | 1 | 90.07% | 90.07% |
| s382 | 6.8 | 382.0 | 2.2 | 55.8x | 0.32x | 43 | 10 | 10 | 100.000% | 0 | 87.39% | 87.39% |
| s526 | 7.6 | 389.1 | 3.0 | 51.4x | 0.40x | 50 | 10-11 | 12-14 | 100.000% | 0 | 88.43% | 88.43% |
| s820 | 9.5 | 435.9 | 7.5 | 46.0x | 0.79x | 90 | 37-39 | 40-42 | 100.000% | 0 | 98.19% | 98.35% |
| s1238 | 14.6 | 587.4 | 9.2 | 40.1x | 0.63x | 188 | 48-51 | 58-60 | 100.000% | 42 | 94.37% | 95.54% |
| s1423 | 12.8 | 650.6 | 10.9 | 51.0x | 0.85x | 102 | 23-24 | 25-29 | 100.000% | 2 | 89.10% | 89.28% |

| Total over the eight designs | FaultFlow | Fault PRNG | Fault + Quaigh |
|---|---:|---:|---:|
| Wall time, mean ± standard deviation (s) | 70.8 ± 7.4 | 3186.4 ± 14.9 | 37.9 ± 2.7 |
| CPU time, user + system, mean (s) | 30.8 | 30971.8 | 301.9 |

- **Against Fault's default generator:** FaultFlow is 45.0x faster in total, and
  faster on every design.
- **Against Fault with Quaigh:** that flow is 1.9x faster in wall time and uses 9.8x
  the CPU time. It grades the cut only: no scan insertion, no scan check and no
  scan-protocol grading.
- **Coverage is not comparable between the tools.** Fault's is detected over all
  faults on its own list (every gate pin and port of the cut), and it doesn't
  classify redundant faults. FaultFlow's is test coverage on the scanned design,
  which leaves out the faults SAT proved redundant.

Machine, exact settings, per-run records and the scripts that produced them:
[docs/benchmarks/fault_compare_sky130](https://github.com/ranaumarnadeem/faultflow/tree/dev/docs/benchmarks/fault_compare_sky130).

## Transition Delay Faults

### Hybrid ATPG

| Design | Cells | FFs | Chains | Coverage | Fault cov. | Redundant | Wall |
|---|---:|---:|---:|---:|---:|---:|---:|
| s15850 | 2,644 | 559 | 56 | 99.05% | 65.41% | 4,837 | 1.80 h |
| s5378 | 845 | 162 | 17 | 100.00% | 71.52% | 1,323 | 995.7 s |
| s9234_1 | 715 | 135 | 14 | 99.91% | 86.06% | 549 | 834.4 s |
| s1423 | 435 | 74 | 8 | 100.00% | 74.82% | 613 | 440.6 s |
| s1494 | 332 | 6 | 1 | 100.00% | 81.24% | 416 | 179.9 s |
| s1238 | 320 | 18 | 2 | 100.00% | 20.19% | 1,668 | 197.7 s |
| s1488 | 319 | 6 | 1 | 100.00% | 80.78% | 412 | 176.3 s |
| s1196 | 309 | 18 | 2 | 100.00% | 20.41% | 1,560 | 231.9 s |
| s838_1 | 207 | 32 | 4 | 100.00% | 74.83% | 289 | 230.4 s |
| s832 | 165 | 5 | 1 | 100.00% | 60.15% | 432 | 135.6 s |
| s820 | 156 | 5 | 1 | 100.00% | 58.72% | 440 | 143.2 s |
| s510 | 139 | 6 | 1 | 100.00% | 76.00% | 216 | 112.1 s |
| s641 | 121 | 17 | 2 | 99.75% | 53.49% | 346 | 141.5 s |
| s526n | 113 | 21 | 3 | 100.00% | 61.13% | 248 | 116.2 s |
| s526 | 112 | 21 | 3 | 100.00% | 61.76% | 244 | 119.1 s |
| s713 | 109 | 17 | 2 | 99.74% | 53.38% | 330 | 197.7 s |
| s444 | 105 | 21 | 3 | 100.00% | 67.87% | 196 | 160.5 s |
| s420_1 | 105 | 16 | 2 | 100.00% | 73.84% | 147 | 150.8 s |
| s400 | 102 | 21 | 3 | 100.00% | 67.61% | 195 | 126.5 s |
| s382 | 102 | 21 | 3 | 100.00% | 68.05% | 193 | 126.1 s |
| s349 | 97 | 15 | 2 | 100.00% | 85.26% | 74 | 104.8 s |
| s344 | 97 | 15 | 2 | 100.00% | 85.26% | 74 | 103.9 s |
| s386 | 87 | 6 | 1 | 100.00% | 58.02% | 225 | 140.2 s |
| s298 | 76 | 14 | 2 | 100.00% | 74.28% | 107 | 146.2 s |
| s208_1 | 45 | 8 | 1 | 100.00% | 73.97% | 63 | 104.2 s |
| s27 | 12 | 3 | 1 | 100.00% | 37.50% | 40 | 44.7 s |
| c499 | 160 | — | — | 100.00% | 100.00% | 0 | 64.3 s |
| c432 | 65 | — | — | 100.00% | 99.30% | 4 | 52.6 s |
| c17 | 3 | — | — | 100.00% | 100.00% | 0 | 26.3 s |
| iiravg | — | 16 | 2 | 100.00% | — | 256 | 774.2 s |
| boxcar¹ | — | 1,130 | 113 | 100.00% | 80.98% | 5,326 | ~11.7 h |
| genericfir_small | — | 471 | 48 | 100.00% | — | 3,682 | 4,012.4 s |
| picorv32a | — | — | 162 | 94.73% | 89.81% | 3,861 | ~10.5 h |

¹ Restarted mid-run after diagnosing a WSL 9P-bridge I/O bottleneck (the SQLite DB, grown
large, was living on `/mnt/c`; relocated to native ext4 storage via symlink, preserving all
prior progress with no data loss). `atpg_terminal=COMPLETE`, 0 timeouts, 0 unknowns —
fully converged. Killed intentionally after all 27,988 faults resolved (0 undetected), once
a subsequent vector-compaction phase began growing the DB unboundedly (29 GB in <1 h) with
no further effect on the coverage numerator/denominator.

### Random ATPG

Random ATPG never invokes SAT, so it has no meaningful redundant-fault count to
report (the `Redundant` column is omitted here for that reason; most rows below
had inherited their Hybrid row's Redundant count before this column was dropped,
which was never itself a real random-campaign measurement).

| Design | Cells | FFs | Chains | Coverage | Fault cov. | Wall |
|---|---:|---:|---:|---:|---:|---:|
| s15850 | 2,644 | 559 | 56 | 99.05% | 65.41% | 1.43 h |
| s5378 | 845 | 162 | 17 | 100.00% | 71.52% | 954.1 s |
| s9234_1 | 715 | 135 | 14 | 99.91% | 86.06% | 604.4 s |
| s1423 | 435 | 74 | 8 | 100.00% | 74.82% | 181.4 s |
| s1494 | 332 | 6 | 1 | 100.00% | 81.24% | 117.7 s |
| s1238 | 320 | 18 | 2 | 100.00% | 20.19% | 114.8 s |
| s1488 | 319 | 6 | 1 | 100.00% | 80.78% | 104.2 s |
| s1196 | 309 | 18 | 2 | 100.00% | 20.41% | 103.5 s |
| s838_1 | 207 | 32 | 4 | 100.00% | 74.83% | 91.9 s |
| s832 | 165 | 5 | 1 | 100.00% | 60.15% | 57.5 s |
| s820 | 156 | 5 | 1 | 100.00% | 58.72% | 61.6 s |
| s510 | 139 | 6 | 1 | 100.00% | 76.00% | 40.9 s |
| s641 | 121 | 17 | 2 | 99.75% | 53.49% | 53.0 s |
| s526n | 113 | 21 | 3 | 100.00% | 61.13% | 38.6 s |
| s526 | 112 | 21 | 3 | 100.00% | 61.76% | 38.7 s |
| s713 | 109 | 17 | 2 | 99.74% | 53.38% | 51.0 s |
| s444 | 105 | 21 | 3 | 100.00% | 67.87% | 37.9 s |
| s420_1 | 105 | 16 | 2 | 100.00% | 73.84% | 44.1 s |
| s400 | 102 | 21 | 3 | 100.00% | 67.61% | 39.1 s |
| s382 | 102 | 21 | 3 | 100.00% | 68.05% | 37.9 s |
| s349 | 97 | 15 | 2 | 100.00% | 85.26% | 31.1 s |
| s344 | 97 | 15 | 2 | 100.00% | 85.26% | 31.2 s |
| s386 | 87 | 6 | 1 | 100.00% | 58.02% | 34.5 s |
| s298 | 76 | 14 | 2 | 100.00% | 74.28% | 26.0 s |
| s208_1 | 45 | 8 | 1 | 100.00% | 73.97% | 22.9 s |
| s27 | 12 | 3 | 1 | 100.00% | 37.50% | 14.2 s |
| c499 | 160 | — | — | 100.00% | 100.00% | 41.8 s |
| c432 | 65 | — | — | 100.00% | 99.30% | 22.0 s |
| c17 | 3 | — | — | 100.00% | 100.00% | 5.6 s |
| iiravg | — | 16 | 2 | 100.00% | 75.38% | 57.8 s |
| boxcar² | 1,243 | 1,130 | 113 | 74.696% | 74.696% | 4.887 h |
| genericfir_small | — | 471 | 48 | 100.00% | 85.73% | 2.49 h |
| picorv32a | — | — | 162 | 98.89% | 93.22% | ~7 h |

² Run 2026-08-16/17 as a genuinely fresh, isolated `random_only=true` campaign
(separate output directory, no shared DB with the Hybrid run above) — never invokes
SAT, so Coverage == Fault cov. (no SAT-proven-redundant faults to exclude). 1 round,
5,000 candidate vectors generated / 2,589 accepted (2,411 rejected as non-detecting).
Run in two phases (an initial `sim_threads=4` phase to 390 accepted vectors, then
restarted with `sim_threads=8` for the remainder — `sim_threads` is not part of the
resume fingerprint, so this did not require a fresh campaign); Wall is the sum of
each phase's active compute time (~1.0 h + 3.887 h), excluding an intervening pause.
This is a different provenance than most other rows in this table -- see the note
above the table.

## dev Against main

Whether `main`'s Hybrid ATPG results hold on `dev`: totals of 30 small circuits (27
ISCAS-89, 3 ISCAS-85), one config, Sky130 HD (2027-01-01, `main` e7988f7, `dev` 856fd0b):

| | Stuck-at: `main` | `dev` | Transition: `main` | `dev` |
|---|---:|---:|---:|---:|
| Test coverage | 100.000% | 100.000% | 99.704% | 99.704% |
| Fault coverage | 99.437% | 99.437% | 69.293% | 69.293% |
| Vectors | 2,714 | 2,648 | 2,827 | 2,843 |
| Credited faults the exported patterns don't show¹ | 4 | 0 | 4,272 | 0 |
| CPU time, default build | 699 s | 257 s | 2,695 s | 410 s |
| CPU time, both built Release | 314 s | 257 s | 695 s | 410 s |

- **No coverage is lost:** the detected and redundant fault counts are the same on every
  circuit, for both models, and agree with the tables `main` publishes.
- **`dev` is faster:** mostly because it builds optimised by default, which `main` doesn't,
  and still 1.2 (stuck-at) and 1.7 (transition) times with both optimised.
- **The large designs** (picorv32a, boxcar, genericfir_small, iiravg): `dev` detects every
  fault `main` detects, with 3.0 times less CPU time on the six runs both finished. `main`
  didn't finish boxcar and picorv32a transition in 3 hours.
- **Random ATPG** (30 designs, 10,000 vectors): of the 28 that finished on both, `dev` detects as
  many faults on 18, more on 9 and fewer on s838_1 (56.0% against 59.6%), as it holds the
  reset off during the test. Hybrid ATPG reaches 100% there on both.

¹ `main`'s transition patterns give the functional outputs no expected value, so a tester
doesn't compare them. Compared, they show all 4,272.

Setup, numbers by design and scripts:
[docs/benchmarks/dev_vs_main](https://github.com/ranaumarnadeem/faultflow/tree/dev/docs/benchmarks/dev_vs_main).

## Pattern Merging

`[atpg] compaction = dynamic` merges scan patterns whose needed inputs agree, then drops
the ones the others make spare. The default, `reverse`, only drops patterns. Both keep
the same coverage. Patterns on five ISCAS-89 circuits, Sky130 HD, one run each
(2026-12-29, dev 97b0988):

| Design | Stuck-at: `reverse` | `dynamic` | Transition: `reverse` | `dynamic` | Both models: `reverse` | `dynamic` |
|---|---:|---:|---:|---:|---:|---:|
| s1196 | 170 | 140 | 46 | 37 | 171 | 152 |
| s1423 | 101 | 54 | 137 | 95 | 144 | 100 |
| s5378 | 304 | 126 | 364 | 144 | 479 | 230 |
| s9234_1 | 226 | 86 | 372 | 200 | 378 | 198 |
| s13207 | 205 | 36 | 265 | 59 | 285 | 70 |
| **Total** | 1,006 | 442 | 1,184 | 535 | 1,457 | 750 |
| **Change** | | -56% | | -55% | | -49% |
| picorv32a¹ | 2,104 | 338 | 2,242 | 911 | not run | 856 |

- **No fault is lost:** every fault a run credits is detected again when its exported
  patterns are simulated on the scanned netlist through the full scan protocol.²
- **Cost:** compaction takes 2 to 3 times as long: 309 s against 137 s over the 15 ISCAS
  runs, on a busy machine.
- **One set for both models is smaller than two:** 750 patterns against 442 + 535 = 977
  with `dynamic`.

¹ Earlier runs with `dynamic`, on a netlist synthesized outside FaultFlow. The `reverse`
counts are those of its first step, which is the same pass.<br>
² Except picorv32a's 911 transition patterns, which were not checked on their own.

Setup, coverage, counts by step, times and scripts:
[docs/benchmarks/pattern_merging](https://github.com/ranaumarnadeem/faultflow/tree/dev/docs/benchmarks/pattern_merging).

## Standard-Cell Libraries

The same five ISCAS-89 circuits (s1196, s1423, s5378, s9234_1, s13207), synthesized,
scanned and tested on every library `[design] std_cell_library` supports. Totals of the
five, one run each (2026-12-30, 12c6d59, `compaction = reverse`):

| Library | Cells | Stuck-at test cov. | Fault cov. | Patterns | Transition test cov. | Fault cov. | Patterns |
|---|---:|---:|---:|---:|---:|---:|---:|
| Sky130 HD | 3,192 | 100.000% | 99.155% | 1,006 | 99.615% | 70.498% | 1,178 |
| Sky130 HDLL | 3,153 | 100.000% | 99.158% | 976 | 99.606% | 70.349% | 1,142 |
| Sky130 HS, MS, LS¹ | 3,163 | 100.000% | 99.096% | 971 | 99.613% | 70.508% | 1,156 |
| Sky130 LP | 3,190 | 100.000% | 99.100% | 1,016 | 99.615% | 70.526% | 1,143 |
| Sky130 HVL | 3,338 | 100.000% | 99.160% | 920 | 99.617% | 70.982% | 1,090 |
| GF180MCU 7-track | 3,254 | 100.000% | 99.074% | 970 | 99.614% | 70.270% | 1,106 |
| GF180MCU 9-track | 3,264 | 100.000% | 99.109% | 950 | 99.616% | 70.645% | 1,123 |
| IHP SG13G2 | 3,337 | 100.000% | 99.238% | 970 | 99.621% | 71.473% | 1,111 |

- **The patterns work on the real cells:** in all 100 runs they give the expected value
  on every compared output when replayed on the library's own Verilog models.
- **No fault is lost:** they also detect every fault the run credits when simulated
  again through the full scan protocol.

¹ Each was run; the netlists differ only in the cells' prefix.

Setup, numbers by design and scripts:
[docs/benchmarks/cell_libraries](https://github.com/ranaumarnadeem/faultflow/tree/dev/docs/benchmarks/cell_libraries).

## Scan Compression

`scan-compress` and `scan-compact` put many short chains behind a few scan pins. Tester
cycles on five ISCAS-89 circuits (s1423, s5378, s9234_1, s13207, s15850), all with two
scan-in and two scan-out pins, Sky130 HD, one run each (2026-12-30, dev 3b45233):

| Setup | Chains | Stuck-at cycles | Test cov. | Transition cycles | Test cov. |
|---|---:|---:|---:|---:|---:|
| Plain, `compaction = reverse` | 2 | 79,755 | 100.000% | 108,224 | 99.438% |
| Plain, `compaction = dynamic` | 2 | 26,544 | 100.000% | 42,748 | 99.438% |
| Compressed 4x | 8 | 20,108 | 100.000% | 27,688 | 99.377% |
| Compressed 8x | 16 | 12,352 | 99.920% | 17,069 | 98.659% |
| Compressed 16x | 32 | 7,593 | 97.848% | 10,939 | 94.413% |

- **8x compression takes 6 times fewer cycles** than plain chains with the default
  compaction, and 2.1 (stuck-at) to 2.5 (transition) times fewer than with merged
  patterns. Compressed patterns can't be merged yet.
- **16x is too much for circuits this small** (74 to 225 flops): two pins bring in too
  few bits per load to set up some tests. Nearly all of the coverage lost is this; the
  compactor hides no fault.
- **The patterns work on the whole chip:** through the decompressor and compactor they
  detect every fault the run credits, and they give the expected values on the library's
  own Verilog models.

Setup, numbers by design and scripts:
[docs/benchmarks/scan_compression](https://github.com/ranaumarnadeem/faultflow/tree/dev/docs/benchmarks/scan_compression).

## Hierarchical Testing

| SoC | Chip denominator | Chip detected | Chip coverage | Guards |
|---|---:|---:|---:|---|
| SoC1 (picorv32a+uart) | 70,713 | 70,507 | 99.71% | 4/4 pass |
| SoC2 (serv+uart) | 8,768 | 8,732 | 99.59% | 4/4 pass |
| SoC3 (tiny_aes+uart+controller) | 191,263 | 191,203 | 99.97% | 4/4 pass |
| SoC4 (iiravg+boxcar+genericfir_small) | 40,643 | 40,643 | 100.00% | 4/4 pass |

### SoC1 (picorv32a + uart)

| Scope | Kind | Denominator | Detected | Coverage |
|---|---|---:|---:|---:|
| picorv32a | block (INTEST) | 65,986 | 65,945 | 99.94% |
| uart | block (INTEST) | 3,774 | 3,774 | 100.00% |
| soc1_extest | interconnect (EXTEST) | 953 | 788 | 82.69% |

| Block | Chain length | Patterns verified |
|---|---:|---:|
| picorv32a | 1,613 (162 chains) | 2/2 |
| uart | 131 (2 chains) | 5/5 |

### SoC2 (serv + uart)

| Scope | Kind | Denominator | Detected | Coverage |
|---|---|---:|---:|---:|
| serv | block (INTEST) | 4,217 | 4,217 | 100.00% |
| uart | block (INTEST) | 3,774 | 3,774 | 100.00% |
| soc2_extest | interconnect (EXTEST) | 777 | 741 | 95.37% |

| Block | Chain length | Patterns verified |
|---|---:|---:|
| serv | 164 (20 chains) | 10/10 |
| uart | 131 (2 chains) | 5/5 |

### SoC3 (tiny_aes + uart + controller)

| Scope | Kind | Denominator | Detected | Coverage |
|---|---|---:|---:|---:|
| tiny_aes | block (INTEST) | 179,354 | 179,354 | 100.00% |
| uart | block (INTEST) | 3,774 | 3,774 | 100.00% |
| controller | block (INTEST) | 7,157 | 7,157 | 100.00% |
| soc3_extest | interconnect (EXTEST) | 978 | 918 | 93.87% |

| Block | Chain length | Patterns verified |
|---|---:|---:|
| tiny_aes | 5,568 (600 chains) | 1/1 |
| uart | 131 (2 chains) | 5/5 |
| soc3_controller | 411 (45 chains) | 5/5 |

### SoC4 (iiravg + boxcar + genericfir_small)

| Scope | Kind | Denominator | Detected | Coverage |
|---|---|---:|---:|---:|
| iiravg | block (INTEST) | 924 | 924 | 100.00% |
| boxcar | block (INTEST) | 18,148 | 18,148 | 100.00% |
| genericfir_small | block (INTEST) | 21,409 | 21,409 | 100.00% |
| soc4_extest | interconnect (EXTEST) | 162 | 162 | 100.00% |

| Block | Chain length | Patterns verified |
|---|---:|---:|
| iiravg | 16 (2 chains) | 78/78 |
| boxcar | 1,130 (113 chains) | 30/30 |
| genericfir_small | 471 (48 chains) | 30/30 |
