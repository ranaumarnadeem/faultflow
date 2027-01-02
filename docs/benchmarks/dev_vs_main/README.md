# dev against main

Whether `main`'s results hold on `dev`: coverage, redundant faults, vectors and CPU time
from one config. 2027-01-01, `main` e7988f7 and `dev` 856fd0b. Setup and Results are Hybrid
ATPG on 27 ISCAS-89 and 3 ISCAS-85 circuits, stuck-at and transition. The large designs and
the Random ATPG tables have their own sections.

`logs/results.log` has one line per run, `logs/repeats.log` the repeated timings,
`logs/large.log` and `logs/random.log` the later sections' runs (`large_table.py` prints
their tables), and `scripts/` what produced them. With each checkout's core built:

```bash
TREES="main=<main, Release> main-O0=<main, default build> dev=<dev>" UNCHECKED=main-O0 \
  JOBS=3 docs/benchmarks/dev_vs_main/scripts/run.sh   # results in ~/ff_dev_vs_main
python3 docs/benchmarks/dev_vs_main/scripts/dev_vs_main_table.py ~/ff_dev_vs_main/results.log
# The large designs, then Random ATPG (DESIGNS: those of logs/random.log)
TREES=... DESIGNS="iiravg:2 genericfir_small:48 boxcar:113 picorv32a:162" OUT=~/ff_large .../run.sh
ATPG='random_vectors = 10000\nrandom_stop_coverage = 100\nrandom_only = true' \
  TREES=... DESIGNS=... MODELS=stuck_at OUT=~/ff_random .../run.sh
```

## Setup

- **Flow:** synthesis to Sky130 HD, scan insertion, scan check and Hybrid ATPG, all by
  the checkout under test. The three c circuits have no flops and run without scan. The
  chain counts are those of `main`'s tables.
- **Config:** one worker, one simulation thread, fault collapsing off, launch on capture,
  the rest at each version's defaults. `run.sh` writes it.
- **Builds:** `main`'s default build isn't optimised and `dev`'s is Release. `main` was
  built both ways, to tell the build type from the code. It changes no result.
- **Time:** CPU time (user and system) of the whole flow, one run each on a busy laptop
  (Intel Core Ultra 5 125U, WSL2, `logs/machine.txt`). Wall times are in the log but
  mean little: the load was 5 to 23 on 10 CPUs.

## Results

- **No coverage lost:** the fault count and the detected, redundant and
  protocol-unresolved faults are the same on both, on every circuit and for both models.
  They also give the coverage and redundant faults `main`'s tables publish for 29 of the
  circuits; s526n isn't in those.
- **Vectors:** 2,648 against 2,714 for stuck-at (-2.4%) and 2,843 against 2,827 for transition
  (+0.6%).
- **CPU time:** against `main` as it builds by default, 2.7 times less for stuck-at and
  6.6 times less for transition. Against `main` built Release, 1.2 and 1.7 times less.
- **The exported patterns show every credited fault on `dev`, not on `main`:** see
  Credit below.

### Stuck-at

Vectors is what the run reports, Exported what `sim --export-patterns` writes: `main`
writes the patterns before compaction. "Not shown again" is explained under Credit.

| Design | Test cov. | Fault cov. | Redundant | Vectors: main | dev | Exported: main | dev | Not shown again: main | dev | CPU s: main, default build | main, Release | dev |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| c17 | 100.000% | 100.000% | 0 | 7 | 7 | — | — | — | — | 2.4 | 2.5 | 2.9 |
| c432 | 100.000% | 99.303% | 4 | 49 | 49 | — | — | — | — | 4.4 | 3.8 | 3.9 |
| c499 | 100.000% | 100.000% | 0 | 63 | 63 | — | — | — | — | 4.4 | 4.0 | 4.0 |
| s27 | 100.000% | 100.000% | 0 | 8 | 8 | 17 | 8 | 0 | 0 | 5.0 | 5.3 | 4.9 |
| s208_1 | 100.000% | 100.000% | 0 | 36 | 36 | 97 | 36 | 0 | 0 | 6.2 | 5.1 | 6.4 |
| s298 | 100.000% | 100.000% | 0 | 31 | 32 | 59 | 32 | 0 | 0 | 7.3 | 5.6 | 5.7 |
| s344 | 100.000% | 99.761% | 1 | 33 | 25 | 91 | 25 | 0 | 0 | 8.2 | 6.3 | 4.9 |
| s349 | 100.000% | 99.761% | 1 | 33 | 25 | 91 | 25 | 0 | 0 | 8.4 | 6.3 | 5.8 |
| s382 | 100.000% | 100.000% | 0 | 43 | 43 | 97 | 43 | 0 | 0 | 8.3 | 5.8 | 5.5 |
| s386 | 100.000% | 100.000% | 0 | 55 | 55 | 108 | 55 | 0 | 0 | 7.8 | 5.1 | 6.2 |
| s400 | 100.000% | 99.588% | 2 | 43 | 43 | 100 | 43 | 0 | 0 | 8.8 | 6.3 | 5.8 |
| s420_1 | 100.000% | 100.000% | 0 | 68 | 66 | 138 | 66 | 0 | 0 | 10.3 | 6.9 | 6.3 |
| s444 | 100.000% | 99.585% | 2 | 48 | 41 | 100 | 41 | 0 | 0 | 8.7 | 6.2 | 5.1 |
| s510 | 100.000% | 100.000% | 0 | 70 | 67 | 115 | 67 | 0 | 0 | 11.2 | 7.0 | 6.9 |
| s526 | 100.000% | 100.000% | 0 | 50 | 54 | 104 | 54 | 0 | 0 | 9.7 | 6.8 | 6.3 |
| s526n | 100.000% | 100.000% | 0 | 49 | 46 | 105 | 46 | 0 | 0 | 9.6 | 6.9 | 6.5 |
| s641 | 100.000% | 100.000% | 0 | 59 | 56 | 109 | 56 | 0 | 0 | 11.9 | 7.0 | 6.7 |
| s713 | 100.000% | 99.714% | 2 | 56 | 56 | 109 | 56 | 0 | 0 | 11.6 | 7.7 | 6.6 |
| s820 | 100.000% | 100.000% | 0 | 90 | 94 | 160 | 94 | 0 | 0 | 12.5 | 8.8 | 6.7 |
| s832 | 100.000% | 100.000% | 0 | 90 | 97 | 159 | 97 | 0 | 0 | 13.3 | 7.6 | 5.9 |
| s838_1 | 100.000% | 100.000% | 0 | 134 | 140 | 212 | 140 | 0 | 0 | 17.1 | 8.1 | 6.8 |
| s1196 | 100.000% | 98.943% | 20 | 161 | 165 | 246 | 165 | 0 | 0 | 21.0 | 7.9 | 7.9 |
| s1238 | 100.000% | 97.957% | 42 | 188 | 184 | 275 | 184 | 0 | 0 | 40.1 | 14.0 | 6.6 |
| s1423 | 100.000% | 99.903% | 2 | 102 | 100 | 167 | 100 | 0 | 0 | 30.6 | 9.8 | 8.4 |
| s1488 | 100.000% | 99.906% | 2 | 114 | 111 | 166 | 111 | 0 | 0 | 12.6 | 6.3 | 7.5 |
| s1494 | 100.000% | 99.765% | 5 | 114 | 109 | 170 | 109 | 0 | 0 | 22.4 | 10.7 | 8.4 |
| s5378 | 100.000% | 99.552% | 18 | 328 | 308 | 427 | 308 | 1 | 0 | 158.8 | 41.6 | 23.5 |
| s9234_1 | 100.000% | 98.906% | 36 | 226 | 223 | 322 | 223 | 1 | 0 | 97.7 | 26.9 | 22.6 |
| s13207 | 100.000% | 98.579% | 48 | 208 | 193 | 261 | 193 | 1 | 0 | 84.7 | 41.4 | 32.5 |
| s15850 | 100.000% | 99.494% | 12 | 158 | 152 | 213 | 152 | 1 | 0 | 44.0 | 26.4 | 20.3 |
| **Total** | 100.000% | 99.437% | 197 | 2,714 | 2,648 | 4,218 | 2,529 | 4 | 0 | 699 | 314 | 257 |

### Transition

| Design | Test cov. | Fault cov. | Redundant | Vectors: main | dev | Exported: main | dev | Not shown again: main | dev | CPU s: main, default build | main, Release | dev |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| c17 | 100.000% | 100.000% | 0 | 11 | 12 | — | — | — | — | 2.6 | 2.7 | 3.0 |
| c432 | 100.000% | 99.303% | 4 | 101 | 102 | — | — | — | — | 5.6 | 4.6 | 4.5 |
| c499 | 100.000% | 100.000% | 0 | 165 | 148 | — | — | — | — | 8.1 | 5.4 | 5.0 |
| s27 | 91.304% | 35.000% | 37 | 4 | 4 | 8 | 4 | 5 | 0 | 5.5 | 5.5 | 5.1 |
| s208_1 | 100.000% | 71.569% | 58 | 26 | 28 | 37 | 28 | 64 | 0 | 9.3 | 6.7 | 5.0 |
| s298 | 100.000% | 78.107% | 74 | 32 | 33 | 58 | 33 | 2 | 0 | 11.5 | 7.2 | 6.4 |
| s344 | 100.000% | 87.081% | 54 | 43 | 38 | 63 | 38 | 18 | 0 | 13.0 | 7.4 | 6.2 |
| s349 | 100.000% | 87.081% | 54 | 42 | 38 | 62 | 38 | 16 | 0 | 16.3 | 7.6 | 7.2 |
| s382 | 100.000% | 75.934% | 116 | 42 | 41 | 61 | 41 | 20 | 0 | 15.1 | 7.2 | 7.3 |
| s386 | 100.000% | 55.943% | 215 | 41 | 43 | 65 | 43 | 85 | 0 | 13.9 | 7.2 | 7.9 |
| s400 | 100.000% | 76.337% | 115 | 47 | 46 | 64 | 46 | 20 | 0 | 16.1 | 7.7 | 7.6 |
| s420_1 | 100.000% | 75.000% | 110 | 55 | 58 | 72 | 58 | 152 | 0 | 16.8 | 7.7 | 6.8 |
| s444 | 100.000% | 75.726% | 117 | 45 | 50 | 64 | 50 | 20 | 0 | 16.2 | 7.4 | 7.7 |
| s510 | 100.000% | 75.059% | 210 | 63 | 65 | 78 | 65 | 139 | 0 | 22.8 | 10.9 | 9.8 |
| s526 | 100.000% | 61.969% | 197 | 44 | 45 | 61 | 45 | 12 | 0 | 18.3 | 9.1 | 8.8 |
| s526n | 100.000% | 62.830% | 197 | 48 | 51 | 62 | 51 | 12 | 0 | 18.3 | 9.2 | 8.5 |
| s641 | 99.760% | 57.639% | 304 | 50 | 52 | 72 | 52 | 121 | 0 | 27.8 | 10.4 | 10.3 |
| s713 | 99.746% | 56.143% | 306 | 52 | 45 | 73 | 45 | 111 | 0 | 27.4 | 10.7 | 11.8 |
| s820 | 100.000% | 57.677% | 419 | 60 | 61 | 93 | 61 | 139 | 0 | 25.7 | 11.5 | 10.3 |
| s832 | 100.000% | 59.327% | 423 | 62 | 65 | 99 | 65 | 171 | 0 | 25.3 | 11.8 | 14.3 |
| s838_1 | 100.000% | 76.149% | 218 | 131 | 121 | 156 | 121 | 322 | 0 | 46.6 | 12.4 | 11.8 |
| s1196 | 99.736% | 19.979% | 1,513 | 43 | 44 | 66 | 44 | 219 | 0 | 61.4 | 17.0 | 21.8 |
| s1238 | 99.740% | 18.677% | 1,671 | 46 | 49 | 73 | 49 | 237 | 0 | 41.9 | 14.7 | 16.6 |
| s1423 | 99.745% | 76.019% | 490 | 133 | 138 | 192 | 138 | 36 | 0 | 137.2 | 28.0 | 25.7 |
| s1488 | 100.000% | 81.998% | 382 | 125 | 132 | 173 | 132 | 761 | 0 | 62.5 | 21.0 | 16.0 |
| s1494 | 100.000% | 79.915% | 427 | 124 | 131 | 156 | 131 | 748 | 0 | 67.4 | 20.5 | 17.8 |
| s5378 | 99.379% | 71.702% | 1,119 | 342 | 362 | 434 | 362 | 698 | 0 | 715.4 | 137.2 | 28.6 |
| s9234_1 | 99.651% | 86.839% | 423 | 367 | 365 | 443 | 365 | 95 | 0 | 478.1 | 107.6 | 43.2 |
| s13207 | 99.734% | 77.798% | 743 | 276 | 268 | 307 | 268 | 47 | 0 | 555.9 | 125.1 | 42.2 |
| s15850 | 98.402% | 70.110% | 682 | 207 | 208 | 248 | 208 | 2 | 0 | 213.3 | 53.0 | 32.3 |
| **Total** | 99.704% | 69.293% | 10,678 | 2,827 | 2,843 | 3,340 | 2,581 | 4,272 | 0 | 2,695 | 695 | 410 |

## The large designs

picorv32a, boxcar, genericfir_small and iiravg, from the RTL in `examples/`, which each
checkout synthesizes itself (2027-01-01 and 02, `main` Release, the config above). `main`
against `dev` in each pair of columns; "not shown again" as under Credit.

| Design | Fault model | Test cov.: main | dev | Fault cov.: main | dev | Redundant: main | dev | Vectors: main | dev | Not shown again: main | dev | CPU s: main | dev |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| iiravg | stuck-at | 100.000% | 100.000% | 97.115% | 97.115% | 30 | 30 | 37 | 37 | 0 | 0 | 7 | 7 |
| genericfir_small | stuck-at | 100.000% | 100.000% | 99.934% | 99.934% | 17 | 17 | 406 | 406 | 0 | 0 | 235 | 78 |
| boxcar | stuck-at | 100.000% | 100.000% | 100.000% | 100.000% | 0 | 0 | 2,151 | 2,151 | 0 | 0 | 1,340 | 305 |
| picorv32a | stuck-at | 99.987% | 99.997% | 98.914% | 98.913% | 935 | 944 | 2,420 | 2,417 | 213 | 0 | 6,486 | 3,020 |
| iiravg | transition | 100.000% | 100.000% | 75.385% | 75.385% | 256 | 256 | 52 | 49 | 0 | 0 | 14 | 11 |
| genericfir_small | transition | 99.801% | 100.000% | 85.410% | 85.580% | 3,722 | 3,722 | 459 | 516 | 2 | 0 | 3,053 | 230 |
| boxcar | transition | — | 99.996% | — | 80.824% | — | 5,366 | — | 4,035 | — | 0 | — | 3,407 |
| picorv32a | transition | — | 99.918% | — | 96.934% | — | 2,602 | — | 2,278 | — | 0 | — | 7,462 |

- **No coverage lost:** `dev` detects every fault `main` detects, on every design and for
  both models, the unfinished runs below included.
- **More settled:** on genericfir_small transition `dev` detects the 44 faults `main` leaves
  open, and on picorv32a stuck-at it leaves 3 open against 11.
- **Open on `dev`:** the 3 picorv32a stuck-at faults are open on `main` too. In transition,
  one on boxcar (`full`, structurally unresolved) and 69 on picorv32a.
- **CPU time:** 3,652 s against 11,136 s, 3.0 times less, on the six runs both
  finished. The load was 10 to 36 on 10 CPUs, so take it as rough.
- **Time limit:** 3 hours of wall time per run (`LIMIT=10800`). picorv32a stuck-at on `main`
  and transition on `dev` reached it close to done and were rerun without one.
- **`main`'s transition runs on boxcar and picorv32a** were not rerun. They stopped
  with 10,999 and 16,894 faults open (`logs/unfinished.log`). `main`'s page gives
  them about 11.7 and 10.5 hours, the picorv32a run stopped after two rounds.

`main`'s page has boxcar at 1,100 stuck-at vectors and 100.00% transition coverage. Both are
from before its over-credit fix, and `main` now gives 2,151 vectors, like `dev`.

## Random ATPG

The 30 designs of `main`'s Random table: stuck-at, 10,000 random vectors, no SAT, stopping
early at 100%. Nothing is proven redundant, so test and fault coverage are the same.

| Design | Coverage: main | dev | Vectors: main | dev | Not shown again: main | dev | CPU s: main | dev |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| c17 | 100.000% | 100.000% | 7 | 7 | — | — | 3 | 4 |
| c432 | 99.303% | 99.303% | 69 | 69 | — | — | 97 | 81 |
| c499 | 100.000% | 100.000% | 81 | 81 | — | — | 16 | 13 |
| s27 | 100.000% | 100.000% | 10 | 9 | 0 | 0 | 6 | 6 |
| s208_1 | 100.000% | 100.000% | 44 | 44 | 0 | 0 | 106 | 49 |
| s298 | 100.000% | 100.000% | 33 | 33 | 0 | 0 | 9 | 7 |
| s344 | 99.761% | 99.761% | 35 | 33 | 0 | 0 | 336 | 107 |
| s349 | 99.761% | 99.761% | 35 | 33 | 0 | 0 | 218 | 108 |
| s382 | 100.000% | 100.000% | 51 | 47 | 0 | 0 | 32 | 10 |
| s386 | 100.000% | 100.000% | 72 | 68 | 0 | 0 | 107 | 34 |
| s400 | 99.588% | 99.588% | 49 | 54 | 0 | 0 | 250 | 137 |
| s420_1 | 80.455% | 84.091% | 57 | 64 | 0 | 0 | 209 | 103 |
| s444 | 99.585% | 99.585% | 55 | 53 | 0 | 0 | 340 | 130 |
| s510 | 100.000% | 100.000% | 92 | 87 | 0 | 0 | 51 | 20 |
| s526 | 100.000% | 100.000% | 54 | 56 | 0 | 0 | 81 | 41 |
| s641 | 98.472% | 98.472% | 89 | 82 | 0 | 0 | 410 | 173 |
| s713 | 98.143% | 98.143% | 83 | 74 | 0 | 0 | 373 | 144 |
| s820 | 97.273% | 98.990% | 133 | 138 | 0 | 0 | 310 | 166 |
| s832 | 97.404% | 99.135% | 137 | 140 | 0 | 0 | 288 | 127 |
| s838_1 | 59.628% | 56.018% | 53 | 56 | 0 | 0 | 328 | 149 |
| s1196 | 96.142% | 96.459% | 233 | 224 | 0 | 0 | 568 | 209 |
| s1238 | 94.893% | 95.282% | 265 | 246 | 0 | 0 | 590 | 211 |
| s1423 | 98.932% | 99.417% | 140 | 135 | 0 | 0 | 669 | 260 |
| s1488 | 99.246% | 99.859% | 167 | 174 | 0 | 0 | 445 | 132 |
| s1494 | 99.247% | 99.765% | 176 | 171 | 0 | 0 | 470 | 149 |
| s9234_1 | 91.884% | 93.860% | 210 | 236 | 1 | 0 | 1,144 | 453 |
| iiravg | 97.115% | 97.115% | 42 | 42 | 0 | 0 | 319 | 152 |
| genericfir_small | — | 99.934% | — | 180 | — | 0 | — | 1,267 |
| boxcar | 100.000% | 100.000% | 626 | 626 | 0 | 0 | 4,435 | 628 |
| picorv32a | — | 95.803% | — | 747 | — | 0 | — | 4,458 |

- **28 designs finished on both:** `dev` detects as many faults on 18, more on 9 and fewer
  on one, s838_1. It takes 3,803 s of CPU against 12,212 s, 3.2 times less.
- **`main` didn't finish two:** genericfir_small reached 3 hours after 6,093 patterns, and
  picorv32a was stopped at 16 GB of memory after 443. `dev` detects every fault they had
  detected.
- **Why ten differ: the reset.** Both versions draw the same random vectors, but `dev` holds
  an asynchronous reset off for the whole test, and `main` lets about half the patterns set
  it in the capture. `scripts/reset_check.py` replays `main`'s patterns with the reset held
  off: they then detect everything `dev` detects, and of `main`'s own faults lose exactly the
  ones `dev` doesn't have. Left over on s9234_1 is the constant-net fault under Credit.
- **s838_1:** 48 faults are detected only with the reset set and 15 only without, so `dev`
  ends 3.6 points lower. Hybrid ATPG reaches 100% on both.
- **Two rows of `main`'s Random table aren't random runs.** picorv32a's 99.785% in 4,387.8 s
  is a run with SAT from the first vector, in the page's history at 375979b: 202.3 s of ATPG
  and 4,185.5 s of fault simulation. boxcar's 98.926% in 336.1 s is listed there as native SAT
  ATPG too. 10,000 random vectors give 95.803% on picorv32a and 100% on boxcar.

## Credit

`check_credit.py` replays each scan run's exported patterns through the full scan
protocol, comparing only what the patterns give an expected value, and counts the
credited faults none of them shows. Both versions' patterns go through `dev`'s checker,
which is stricter than `main`'s.

- **`dev`:** none, on all 54 scan runs, nor on the large designs or with Random ATPG.
- **`main`, transition:** 4,272 faults. Its patterns give the functional outputs no
  expected value, so a tester compares only the unload. With those outputs compared,
  every one is shown, on all 27 scan circuits. Fixed on `dev` in e19fee5.
- **`main`, stuck-at:** 4 faults, one each on s5378, s9234_1, s13207 and s15850,
  all on a net tied to a constant. Fixed on `dev` in 1d2b856. s9234_1 has it with Random
  ATPG too.
- **`main`, picorv32a stuck-at:** 213 faults. Its patterns give an output bus one value, so
  its bits aren't compared. With every output bit compared, all 213 are shown, and so are
  the 2 missed on genericfir_small transition.

So `main`'s coverage is right for a tester that compares the outputs too, but the files
it exports don't make one do so.

## Repeated timings

On some small circuits one run of `dev` took more CPU than `main` built Release. Seven of
them, run four times each, smallest to largest:

| Design | Fault model | main, Release (s) | dev (s) | dev / main, medians |
|---|---|---:|---:|---:|
| s208_1 | stuck-at | 4.8 to 5.8 | 4.4 to 6.4 | 1.04 |
| s386 | stuck-at | 5.1 to 5.9 | 5.2 to 6.2 | 1.04 |
| s713 | stuck-at | 5.5 to 7.7 | 4.6 to 6.6 | 0.86 |
| s832 | stuck-at | 6.2 to 8.4 | 5.5 to 7.2 | 0.83 |
| s1196 | stuck-at | 7.9 to 12.9 | 6.8 to 9.8 | 0.84 |
| s1238 | stuck-at | 9.9 to 15.1 | 6.6 to 11.4 | 0.65 |
| s1488 | stuck-at | 6.3 to 9.9 | 5.8 to 7.7 | 0.93 |
| s208_1 | transition | 4.8 to 6.7 | 4.6 to 6.0 | 0.87 |
| s386 | transition | 6.4 to 7.4 | 6.6 to 7.9 | 1.06 |
| s713 | transition | 7.3 to 10.7 | 6.0 to 11.8 | 0.98 |
| s832 | transition | 8.7 to 12.7 | 12.4 to 14.3 | 1.12 |
| s1196 | transition | 15.4 to 23.8 | 17.4 to 25.7 | 1.13 |
| s1238 | transition | 14.7 to 28.5 | 16.6 to 26.3 | 0.94 |
| s1488 | transition | 19.8 to 22.9 | 13.5 to 17.8 | 0.76 |

The largest differences between medians, 12% on s832 and 13% on s1196 transition, are 1.5
and 2.6 seconds, and the ranges overlap.
