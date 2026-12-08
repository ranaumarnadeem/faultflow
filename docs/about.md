# About faultflow

faultflow is a standalone, gate-level **fault simulator** and **automatic test
pattern generator (ATPG)**. It takes a netlist that has already been synthesized to
standard cells, enumerates manufacturing-defect faults on it, and answers two
questions:

1. **How many of those faults can a given set of test vectors detect?** (fault
   simulation / coverage grading)
2. **What test vectors detect the remaining faults?** (ATPG)

It is aimed at post-synthesis netlists from [Yosys](https://yosyshq.net/yosys/),
mapped to a supported standard-cell library (Sky130 HD or OSU035).

## Design in one picture

```mermaid
flowchart TD
    RTL[Verilog RTL] --> Yosys[Yosys synthesis]
    Yosys -->|write_json| PG[ParsedGraph]
    Yosys -->|write_verilog| GateV[Gate-level Verilog]
    PG --> NG[NormalizedGraph]
    NG --> CG[CompiledSimGraph]
    CG --> Enum[Fault enumeration + collapsing]
    Enum --> ATPG[Native SAT ATPG - CaDiCaL]
    ATPG --> Sim[Bit-parallel fault simulation]
    Sim --> Out[coverage.rpt + SQLite campaign DB]
    GateV -.optional.-> Verify[iverilog verification]
    Out -.-> Verify
```

The Python layer orchestrates the flow (synthesis, ATPG loop, reporting); the C++
core does the heavy lifting (IR compilation, simulation, SAT solving). See the
[Architecture overview](architecture/overview.md) for the details.

## Feature matrix

The following capabilities are **implemented and working today**:

| Area | Capability |
|---|---|
| Fault models | Stuck-at (SA0/SA1); transition (slow-to-rise / slow-to-fall) — combinational broadside plus scan launch-on-capture (LOC) and launch-on-shift (LOS) |
| Simulation | 64-lane bit-parallel engine; scalar golden-reference cross-check; binary (two-valued) signals by default, and an opt-in X engine (0/1/X, Z on tristate buses) with latches, combinational loops and possible-detection credit |
| ATPG | Native SAT (CaDiCaL); progressive loop; simulator-verified vectors; redundancy (UNSAT) classification |
| Fault handling | Checkpoint enumeration; equivalence-only collapsing (never dominance, so coverage is provably unchanged); reverse-order and dynamic test-set compaction |
| Sequential | Posedge and negedge D flip-flops; asynchronous set/reset (clear/preset with polarity) |
| Scan | Generic scan-chain insertion and stitching; scan checking; scan SAT ATPG; Sky130 scan-cell techmap |
| Test modes | IEEE 1500 wrapper of sky130 cells (functional / intest / extest), its flops on scan chains of their own |
| Hierarchy | Per-block INTEST plus SoC EXTEST added into one chip coverage number, each fault counted once; block INTEST patterns retargeted onto the SoC |
| Multi-clock | Declared clocks and off levels; one capture domain per pattern (synchronous groups and unrelated domains together); cross-domain transition paths excluded; falling-edge flops scanned by test-mode clock inversion |
| Design rules | `rule_check` — a DFT structural rule check whose rule set continues to grow |
| PDKs | Sky130 HD (default) and OSU035, via JSON cell maps |
| Verification | Optional iverilog gate that re-simulates the gate-level netlist against golden outputs |
| Interfaces | Interactive Tcl shell (the primary interface); the `ff.py` / `faultflow` batch CLI; an OpenTestability "oracle" mode |

An opt-in second engine (`[simulation] engine = x`) simulates with unknown values (0, 1,
X, and Z on tristate buses), level-sensitive latches and combinational loops, in
combinational and scan runs, stuck-at and transition; the default two-valued engine is
unchanged and refuses them. See the [Roadmap](roadmap.md).

## License

faultflow is released under the Apache-2.0 license.
