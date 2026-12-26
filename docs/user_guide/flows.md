# Flows: what is required and what is optional

Which commands a run needs, in what order, and which you may leave out. Solid teal
steps are required on that path; dashed grey steps are optional and can each be
skipped on their own: scan without MBIST, compression without compaction, a wrapper
without a TAP, and so on. Every command is described in
[Running without the shell](running_without_shell.md), and each has a
[Tcl shell](tcl_shell.md) equivalent.

## 1. From your design to the scan decision

`mbist-insert` and `insert-tap` change your RTL, so they come first. Synthesis is not a
step of its own: Yosys runs inside the first command that needs a netlist.

```mermaid
flowchart TD
    D["Your design<br/>RTL or netlist + .ofs"]:::start
    M["mbist-insert<br/>memory BIST into RTL"]:::opt
    T["insert-tap<br/>TAP, IJTAG, boundary scan"]:::opt
    I["init<br/>workspace + fault database"]:::must
    R["rule_check<br/>DFT structural rules"]:::opt
    Q{"Scan-based test?"}:::start
    S["sim<br/>combinational or broadside ATPG"]:::must
    F["Scan flow<br/>section 2"]:::start
    D --> M --> T --> I --> R --> Q
    Q -- No --> S
    Q -- Yes --> F
    classDef must fill:#E1F5EE,stroke:#0F6E56,color:#085041
    classDef opt fill:#F1EFE8,stroke:#5F5E5A,stroke-dasharray:5 4,color:#444441
    classDef start fill:#FFFFFF,stroke:#888780,color:#2C2C2A
```

`autombist-generate` is another way in: it writes the `.ofs` from an autoMBIST
manifest, and you continue from `init`.

## 2. The scan flow

`scan-check` must pass before `scan-compress`, `scan-compact` or `sim --scan` will run.
Compression and compaction are independent: either, both or neither. Each needs its
section enabled (`[compression] enabled = true`, `[compaction] enabled = true`).
`intest` and `extest` need the wrapper.

```mermaid
flowchart TD
    A["After init<br/>(and rule_check)"]:::start
    W["IEEE 1500 wrapper<br/>[wrap] enabled = true"]:::opt
    S["scan<br/>insert + stitch chains"]:::must
    C["scan-check<br/>must PASS"]:::must
    P["scan-compress<br/>decompressor on inputs"]:::opt
    K["scan-compact<br/>XOR compactor on outputs"]:::opt
    G["Grade: sim --scan<br/>or intest / extest if wrapped"]:::must
    O["Results<br/>section 3"]:::start
    A --> W --> S --> C
    C --> P --> G
    C --> K --> G
    G --> O
    classDef must fill:#E1F5EE,stroke:#0F6E56,color:#085041
    classDef opt fill:#F1EFE8,stroke:#5F5E5A,stroke-dasharray:5 4,color:#444441
    classDef start fill:#FFFFFF,stroke:#888780,color:#2C2C2A
```

Every grading command takes the same choices, which are options, not steps:

| Option | Values |
|---|---|
| `--model` | `stuck-at`, `transition`; with `sim --scan` also `stuck-at,transition`, [one pattern set for both](configuration.md#one-pattern-set-for-both-fault-models) |
| `--launch` | `loc`, `los` (scan transition only) |
| `--engine` | `two_valued`, `x` (latches, combinational loops, tristate buses) |
| `--export-patterns` | write the patterns `write-patterns` turns into STIL |

## 3. Results

After any grade, `status` (or `report`) gives the coverage. The rest are optional and
each applies only when you built the part it needs.

```mermaid
flowchart TD
    A["After grading<br/>sim, sim --scan, intest, extest"]:::start
    R["status / report<br/>coverage numbers + report"]:::must
    A --> R
    R --> P["write-patterns<br/>STIL; needs exported scan patterns"]:::opt
    R --> H["shell-coverage<br/>needs scan-compress or scan-compact"]:::opt
    R --> J["jtag<br/>needs a TAP"]:::opt
    R --> W["wsp<br/>needs a 1500 wrapper"]:::opt
    classDef must fill:#E1F5EE,stroke:#0F6E56,color:#085041
    classDef opt fill:#F1EFE8,stroke:#5F5E5A,stroke-dasharray:5 4,color:#444441
    classDef start fill:#FFFFFF,stroke:#888780,color:#2C2C2A
```

## 4. A hierarchical SoC

Each block runs the scan flow of section 2 on its own, with the wrapper on, before it
joins the project. See [Placing test logic in the hierarchy](hierarchy.md).

```mermaid
flowchart TD
    B["Each block: scan flow<br/>wrapper on, scan-check PASS"]:::must
    C["project-create<br/>SoC glue + manifest"]:::must
    A["project-add-block<br/>once per block"]:::must
    H["project-channels<br/>share pins across blocks"]:::opt
    T["project-test-access<br/>static inputs behind a TAP"]:::opt
    P["project<br/>block INTEST + SoC EXTEST"]:::must
    X["project retarget / write-patterns<br/>block patterns at SoC pins"]:::opt
    B --> C --> A
    A --> H --> P
    A --> T --> P
    P --> X
    classDef must fill:#E1F5EE,stroke:#0F6E56,color:#085041
    classDef opt fill:#F1EFE8,stroke:#5F5E5A,stroke-dasharray:5 4,color:#444441
```

## Example paths

| What you want | Commands |
|---|---|
| ATPG only, no DFT | `init`, `sim`, `status` |
| Scan only | `init`, `scan`, `scan-check`, `sim --scan`, `status` |
| Scan with compression and compaction, no MBIST | `init`, `scan`, `scan-check`, `scan-compress`, `scan-compact`, `sim --scan`, `status`, `shell-coverage` |
| Compaction without compression | the row above without `scan-compress` |
| MBIST and JTAG, no scan | `mbist-insert`, `init`, `sim`, `jtag` |
| Everything on one chip | `mbist-insert`, `insert-tap`, `init`, `rule_check`, `scan` with `[wrap] enabled`, `scan-check`, `scan-compress`, `scan-compact`, `intest` and `extest`, `jtag` and `wsp`, `write-patterns` |
