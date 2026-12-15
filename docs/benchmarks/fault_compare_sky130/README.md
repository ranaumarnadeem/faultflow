# FaultFlow's full-scan flow vs Fault on the cut (Sky130 HD)

The run records behind the paper's Sky130 comparison with the Fault toolchain
(AUCOHL, <https://github.com/AUCOHL/Fault>). The
[OSU035 comparison](../fault_compare/README.md) gives both tools Fault's cut
netlist. Here FaultFlow runs its whole full-scan flow, while Fault runs its ATPG
on the combinational cut of the same netlist, which is all its ATPG grades.
Three repetitions, 2026-12-15.

`logs/results.log` has one line per run, and `scripts/` what produced it. The
scripts are kept as run, with paths under `~/ff_fcmp`.

## Setup

- **Machine:** Intel Core Ultra 5 125U, WSL2, 10 logical CPUs, 23 GB of RAM
  (`logs/machine.txt`). Each repetition waited for a 1-minute load under 1.0 for
  5 minutes, and each run for a load under 1.5; `load0=` is the load at its start.
- **Netlists:** eight ISCAS-89 circuits, synthesized to Sky130 HD by FaultFlow's
  locked Yosys script. Fault cuts that netlist, before scan insertion.
  `same_as_fault_input=yes` marks a FaultFlow run whose own synthesis gave the
  same netlist, Yosys attributes aside: all 24 did.
- **FaultFlow:** main at 018c61e (the header of `run.sh` names the earlier
  0d96db0; `logs/machine.txt` has the commit that ran). Timed as a whole: `init`,
  `scan --techmap` (synthesis and scan insertion), `scan-check`, and `sim --scan`
  (Hybrid ATPG, graded through the scan protocol). `workers = 1`,
  `sim_threads = 1`, fault collapsing off, and the iverilog check off
  (`verify = false`).
- **Fault:** 0.9.4 at rev cf5509f, with the local patch in `scripts/`. Only
  `fault atpg` is timed, not `cut` or `nl2bench`. It ran on its default thread
  pool with two generators: its default pseudo-random one (PRNG), with
  `-v 500 -r 500 -m 100 --ceiling 5000` and a fixed seed, and Quaigh.
  `sky130_config.yml` was written for this run, since Fault ships no Sky130 one.

## Results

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
- **Against Fault with Quaigh:** that flow is 1.9x faster in wall time, and uses
  9.8x the CPU time. It grades the cut only: no scan insertion, no scan check and
  no scan-protocol grading.
- **Coverage is not comparable between the tools.** Fault's is detected over all
  faults on its own list (every gate pin and port of the cut), and it does not
  classify redundant faults. FaultFlow's is test coverage on the scanned design,
  which leaves out the faults SAT proved redundant.
- **Spread:** FaultFlow's runs are short, so one slow run shows: s298 took 5.5,
  5.5 and 10.7 s, and s1423 took 17.2, 10.1 and 11.0 s. Its CPU time varied by
  under 4% in total.

`python3 scripts/collect_sky130.py logs/results.log` recomputes these numbers. In
a FaultFlow line of `results.log`, the second `detected=` is the undetected count:
`run.sh` matched the end of `undetected=`.
