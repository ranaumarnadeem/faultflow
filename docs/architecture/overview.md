# Architecture overview

faultflow is a Python control plane over a C++17 simulation core. The Python layer
orchestrates synthesis, the ATPG loop, and reporting; the C++ core compiles the
netlist into an execution-ready form and does all simulation and SAT solving. The two
are joined by a [pybind11](https://pybind11.readthedocs.io/) module named
`_faultflow_core`.

## The three-layer IR

The single most important design decision is that the netlist passes through **three
distinct intermediate representations**, each with a clear job:

```mermaid
flowchart TD
    subgraph Parsed["ParsedGraph — maps, raw Yosys IDs"]
        P1[faithful mirror of the Yosys JSON]
    end
    subgraph Normalized["NormalizedGraph — maps, semantics resolved"]
        N1["cell-map lookup -> GateType"]
        N2["const folding, alias resolution"]
        N3["levelization, clock/reset tagging"]
    end
    subgraph Compiled["CompiledSimGraph — flat arrays, immutable"]
        C1["SimNode array, exactly one output each"]
        C2["CSR fanout, level_starts"]
        C3["yosys_to_compiled / compiled_to_yosys maps"]
    end
    Parsed --> Normalized --> Compiled
    Compiled --> Sim["SimState — the only mutable structure"]
```

- **ParsedGraph** (`src/core/ir/parsed_graph/`) is a faithful, map-based mirror of the
  Yosys JSON. It preserves raw integer net IDs, separates blackbox modules, and finds
  the top module. No cell semantics live here.
- **NormalizedGraph** (`src/core/ir/normalized_graph/`) resolves meaning: it looks up
  each cell in the JSON cell map, applies the unsupported-cell policy, folds constants
  into `CONST0`/`CONST1` driver nodes, creates a source pseudo-node for every net (so
  every net has exactly one driver), resolves net aliases, levelizes the graph, and
  identifies clock and reset nets.
- **CompiledSimGraph** (`src/core/ir/compiled_graph/`) is flat and immutable: arrays of
  `SimNode`s (each with a fixed set of input indices and exactly one output), CSR
  fanout, level boundaries, the observable set, and bidirectional maps between the
  sparse Yosys net IDs and the dense compiled indices. This is the only form the
  simulation hot loop ever touches.

The pipeline is assembled and cached in
`src/core/ir/compiled_graph/graph_cache.cpp`, keyed on the netlist and cell-map files
so edits force a rebuild.

### Lowering rules

The `GraphCompiler` enforces two invariants that the simulator relies on:

- **One output per node.** Multi-output cells are split: a full adder becomes separate
  sum and carry nodes (`ADDF_S`, `ADDF_CO`); a flip-flop with a `QN` pin becomes the
  flip-flop node plus an inverter.
- **Every fanout branch is its own net.** A `BUF` node is inserted per branch so that a
  fault on a branch is an ordinary net fault. This realizes the checkpoint fault model
  (see below) structurally:

```mermaid
flowchart TD
    subgraph Before["before lowering"]
        S1[stem net N] --> G1[gate 1]
        S1 --> G2[gate 2]
        S1 --> G3[gate 3]
    end
    subgraph After["after lowering — each branch is its own fault site"]
        S2[stem net N] --> B1[BUF] --> BN1[branch net N_b1] --> H1[gate 1]
        S2 --> B2[BUF] --> BN2[branch net N_b2] --> H2[gate 2]
        S2 --> B3[BUF] --> BN3[branch net N_b3] --> H3[gate 3]
    end
```

## The simulation engine

The engine (`src/core/sim/engine/`) is **64-lane bit-parallel**: each net's value is a
`uint64_t` where **bit 0 is the fault-free (golden) value and bits 1–63 are 63
independent faulty universes**. A primary-input value is broadcast to all 64 lanes;
faults are injected into the faulty lanes after a node evaluates (SA0 clears the bit,
SA1 sets it); detection compares each observable lane against the golden bit.

```mermaid
flowchart LR
    subgraph Word["one uint64_t net value"]
        B0["bit 0: golden (fault-free)"]
        B1["bits 1-63: up to 63 faulty universes"]
    end
    PI["primary input"] -->|broadcast to all 64 lanes| Word
    Word --> Eval["gate evaluation<br/>branch-free bitwise, no virtual calls"]
    Eval --> Inject["fault injection<br/>SA0 clears the bit, SA1 sets it"]
    Inject --> Cmp["compare each lane vs bit 0 -> detected mask"]
```

Gate evaluation (`src/core/sim/gate_eval.cpp`) is a branch-free bitwise table with no
virtual calls — one `uint64_t` operation evaluates 64 universes at once. The engine is
strictly **binary**; there is no X/Z value. A second engine with X and Z, chosen per run
and leaving this one unchanged, is on the [roadmap](../roadmap.md).

A campaign seldom needs the whole design evaluated, so two graders around this engine skip
what nothing reads. Both give its results exactly, and the tests hold them to it on every
cell type and random designs:

- **Patterns on a design without state** (a combinational design, or the view scan ATPG
  works on) are graded by `pattern_grade.cpp`: 64 patterns a word, each fault followed
  only through the gates its difference reaches. Every fault of a fanout-free region comes
  down to a flip of the region's last net, which is followed once for all of them.
- **The scan protocol** is replayed by `sequence_replay.cpp`. Before a clock edge it
  evaluates only what the flops' clocks, resets and scan enables depend on. After it, only
  what the next edge latches: while every scan flop shifts, its scan input alone.

The X engine (`src/core/sim/xsim/`) has its own of each, `pattern_grade_x.cpp` and
`SequenceReplayX`, with the same results as evaluating the whole design. Patterns on a
design with latches or tristate buses, and anything on one with a combinational loop, are
still graded that way.

Every result is cross-checked against a scalar **golden-reference simulator**
(`src/core/sim/golden_ref/`) that simulates one fault at a time with plain maps. If the
bit-parallel engine and the golden reference ever disagree, the bit-parallel engine has
a bug — see [Testing & verification](../testing.md) for how this is enforced as a hard
regression gate. The same golden reference also re-verifies every SAT-generated vector
before it is trusted.

The only mutable state during simulation is `SimState` (`src/core/sim/state/`), which
owns the working net values, flip-flop state, and previous-cycle values for edge
detection. One immutable `CompiledSimGraph` can back many `SimState`s.

## Sequential and scan

Sequential simulation is implemented: the engine detects clock edges from the
previous-vs-current clock value, applies clear/preset with polarity and conflict
resolution, and steps flip-flop state across the cycles of a test vector. Flip-flop
configuration (trigger edge, clock/data/output nets, set/reset, scan pins) comes from
the JSON cell map, not from decoding primitive name strings.

Scan support (`src/core/scan/`) extracts and validates chains, then simulates the
load/launch/capture/unload protocol with the flip-flops modeled as pseudo-primary
inputs and outputs — which reduces scan ATPG to the combinational SAT problem.

## IEEE 1500 wrapper and hierarchy

`ff.py wrap` (and the shell's `wrap`) puts an IEEE 1500 wrapper on a synthesized
netlist's ports (`faultflow/wrap/`): on each data port bit a boundary cell of three
sky130 cells -- a `mux2_1` choosing the functional value or the cell's flop, an
`and2b_1` gating to the safe 0, and a `dfxtp_1` capturing the mux -- and two mode
pins. They are ordinary cells to the simulator, and scan insertion gives the
wrapper's flops chains of their own. A wrapper mode is a scan test with the mode
pins held (`ff.py intest` / `extest`, or the shell's `set_testmode`):

```mermaid
flowchart TD
    subgraph INTEST["INTEST — test the core, its surroundings unknown"]
        direction LR
        I1[input cells] -->|drive from their flops, hold| I2[core inputs]
        I3[core outputs] -->|captured| I4[output cells]
    end
    subgraph EXTEST["EXTEST — test the boundary, the core a blackbox"]
        direction LR
        E1[output cells] -->|drive from their flops, hold| E2[ports]
        E3[ports] -->|captured| E4[input cells]
    end
```

For a chip built from several wrapped blocks, `faultflow/project/` composes the SoC
from the blocks' frozen scan netlists (`assemble.py`), runs each block's INTEST and
the SoC's EXTEST (`soc_flow.py`), and adds them into one chip coverage number with
each fault counted once (`identity.py`, `soc_aggregate.py`) — the `project` CLI
command runs it. Each
block's INTEST patterns can also be retargeted onto the SoC's chains
(`faultflow/retarget/`, `project retarget`) without re-running ATPG. See [Flow recipes](../user_guide/examples.md) for worked
examples of both.

## The fault model

- **Enumeration** (`src/core/fault/enumerator/`) walks every compiled net — which
  already includes primary-input source nets and materialized fanout branches — and
  emits SA0 and SA1. Exclusions (clock, reset, blackbox) are tagged on the fault, not
  skipped.
- **Collapsing** (`src/core/fault/collapser/`) shrinks the list by verified
  **equivalence** only (never dominance) — INV/BUF, the controlling-value input of
  AND/OR/NAND/NOR, and the compound AOI/OAI cells; see
  [Collapsing rules](../collapsing_rules.md).
- Faults are carried at runtime as flat `CompactFault` records, batched 63 at a time to
  match the 63 faulty lanes.
- The observable set is primary outputs plus any net tagged as a test point (`is_tp`).
  Test points come from an optional `tp_nodes.json` file — a JSON array of
  `{"net": "<name>"}` and/or `{"net_id": <id>}` entries — or from the `add_tp`
  OpenTestability flow (see [Test-point insertion](../user_guide/testpoints.md)). A
  missing `tp_nodes.json` is silently ignored.

## Native SAT ATPG

The ATPG (`src/core/atpg/`) is native and built on
[CaDiCaL](https://github.com/arminbiere/cadical):

1. `cnf_encoder.cpp` builds a CNF for the circuit, one clause group per gate (derived
   from the same gate-evaluation semantics the simulator uses).
2. `fault_solver.cpp` builds fault-free and faulty CNF copies, ties the primary inputs
   together except at the fault net, forces the stuck-at value, and adds a miter
   constraint that some observable output must differ.
3. The solver returns **SAT** (a test vector, which is then re-simulated to confirm),
   **UNSAT** (the fault is redundant under the current model), or **TIMEOUT/UNKNOWN**
   (left undetected — never marked redundant).

```mermaid
flowchart TD
    A[Random-fill vectors] --> B[Fault-simulate]
    B --> C{coverage target met?}
    C -- yes --> Z([done: THRESHOLD_MET])
    C -- no --> D["Per-fault SAT — CaDiCaL<br/>cone-restricted, escalating conflict caps"]
    D -- SAT --> E[Golden-ref verify] --> F[Fault-simulate vs. remaining faults]
    D -- UNSAT --> G[mark redundant]
    D -- TIMEOUT / UNKNOWN --> H[leave undetected]
    F --> I{round found anything new?}
    G --> I
    H --> I
    I -- yes --> A
    I -- no --> Y([done: STALLED])
```

The progressive loop lives partly in C++ (`progressive_atpg.cpp`) and partly in the
Python harness (`faultflow/runner/progressive_atpg.py`), which decides when the
campaign has stalled. Redundant classifications are tagged with a
`redundancy_model_id` so they can be invalidated if the design fingerprint or model
changes.

## End-to-end flow

1. `python3 ff.py sim` (or the equivalent shell commands) → `faultflow/cli.py` /
   `faultflow/shell/` → `faultflow/service/flow.py` → `faultflow/runner/runner.py`.
2. If the input is Verilog, Yosys is run with the locked synthesis template, producing
   `<top>.json` and `<top>_gate.v`.
3. The Python layer imports `_faultflow_core` and calls into it; the C++ core builds
   the three-layer IR, enumerates and collapses faults, runs SAT ATPG, verifies and
   fault-simulates the vectors, and writes the SQLite campaign database.
4. `faultflow/reporter/coverage.py` queries the database and emits `coverage.rpt` and
   `coverage_report.json`.
5. Optionally, `faultflow/verify/gate.py` compiles the gate-level netlist plus the PDK
   behavioral models with iverilog and checks the vectors against golden outputs — see
   [Testing & verification](../testing.md).

## Files worth reading first

| File | Why |
|---|---|
| `src/core/ir/compiled_graph/graph_cache.cpp` | The IR pipeline entry point |
| `src/core/ir/compiled_graph/compiled_graph.hpp` | The flat execution model |
| `src/core/sim/engine/bit_parallel_sim.cpp` | The 64-lane simulation core |
| `src/core/sim/engine/pattern_grade.cpp` | Grading patterns by fault cone |
| `src/core/sim/engine/sequence_replay.cpp` | Replaying the scan protocol |
| `src/core/sim/gate_eval.cpp` | Authoritative gate semantics |
| `src/core/common/types.hpp` | Every enum and struct |
| `src/core/atpg/fault_solver.cpp` | Native SAT ATPG |
| `src/core/bindings/python_bindings.cpp` | The exact Python ↔ C++ surface |
| `faultflow/runner/runner.py` | Yosys invocation and orchestration |
| `faultflow/wrap/block.py` | IEEE 1500 wrapper insertion |
| `faultflow/project/soc_flow.py` | Hierarchical block-to-SoC test and aggregation |
