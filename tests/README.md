# Tests

Two suites: C++ (Catch2) for the engine, and Python (pytest) for everything above it and
for the whole flows. Build the core first (`docs/getting_started/installation.md`), and make
the ISCAS netlists the tests read, once per clone:

```bash
python3 tools/make_benchmarks.py
```

## Running them

```bash
ctest --test-dir build --output-on-failure -j4                # C++
ctest --test-dir build -R "Scan"                              # C++, by test name
pytest tests/python -q -m smoke                               # about a minute, before a pull request
pytest tests/python -q -n 5 --dist loadfile                   # all of Python
pytest tests/python/scan -q                                   # one folder
black --check . && flake8 . && mypy .                         # lint (the first two run in CI)
```

- Run the smoke tier serially: on so short a run each pytest-xdist worker's collection
  costs more than it saves.
- For the full suite use `--dist loadfile` (a file's tests share module fixtures) and about
  half the CPUs. The heaviest tests peak at about 3.5 GB each. `conftest.py` caps each
  worker's grading threads to its share of the CPUs (`FAULTFLOW_MAX_THREADS`).
- `-rs` lists the skipped tests and why. A test skips when a tool it needs is missing:
  Yosys, iverilog, warptap, a ciel PDK, OpenTestability, Quaigh.

These turn a missing part into a failure, for a run that is meant to have it:

| Variable | With `1` |
|---|---|
| `FAULTFLOW_REQUIRE_CORE` | pytest stops at once if the C++ core doesn't load |
| `FAULTFLOW_REQUIRE_WARPTAP` | a test that needs warptap fails without it |
| `FAULTFLOW_REQUIRE_BOUNDARY` | so does a boundary-scan test |

## Where things are

| Folder | Tests |
|---|---|
| `cpp/atpg` | SAT encoding against truth tables, solving, limits, compaction |
| `cpp/db` | The SQLite store |
| `cpp/fault` | Fault enumeration, collapsing, batches |
| `cpp/ir` | The three graphs: parsing, normalization, compilation |
| `cpp/scan` | The scan protocol and its fault simulation |
| `cpp/sim` | The engines, each against the scalar reference (`golden_ref`), two-valued and X |
| `cpp/benchmarks` | Coverage of c17 |
| `cpp/fixtures`, `cpp/helpers`, `fixtures` | Small hand-made netlists, and helpers |
| `python/atpg` | The ATPG loops, worker processes, compaction, limits |
| `python/cli` | Commands, the Tcl shell, configs |
| `python/celldefects` | Cell defect tables: a toy library built on ngspice and Xyce |
| `python/diagnosis` | Finding the fault behind a fail log |
| `python/integrations` | autoMBIST manifests |
| `python/jtag` | The TAP's integrity program, boundary scan, grading at TDO |
| `python/mbist` | Inserting memory BIST and grading it |
| `python/netlist` | Cells' short names, tracing |
| `python/patterns` | New patterns for a finished campaign, writing over files |
| `python/pdk` | Cell maps made from a Liberty, the other PDKs and libraries |
| `python/project` | Hierarchical SoCs |
| `python/scan` | Insertion, protocol, ATPG, compression, export |
| `python/sim` | Combinational runs, clocks, the verification gate, the X engine |
| `python/wave` | Waveforms and testbenches |
| `python/wrap` | IEEE 1500 wrappers: INTEST, EXTEST, WSP |
| `benchmarks` | ISCAS-85 and ISCAS-89 Verilog; the netlists made from it are not tracked |

Tests directly under `python/` cover the config, campaigns, reports and cell library.
Modules there without a `test_` prefix are helpers any test imports by their bare name. The
ones to know:

- `scan_credit.py`: `credit_not_reproduced`, which plays a campaign's exported patterns
  through the full scan protocol and returns every credited fault they don't detect.
- `scan_replay.py`: plays exported patterns, cycle by cycle, on the chip's netlist with the
  PDK's cell models in iverilog.
- `x_scan_replay.py`: the scalar X reference for a scan pattern.
- `campaign_fixtures.py`, `soc_v2_fixtures.py`: small campaigns and SoCs.

## Writing one

- Write it first and see it fail.
- Check a result against something independent: the scalar engine, a replay, a truth table,
  a value worked out by hand. A count that is merely above zero shows little.
- Name it for what it states: `test_a_missing_netlist_is_an_error_not_another_file`.
- Mark it: `unit` (fast, no external tools; also puts it in the smoke tier), `integration`
  (needs a tool), `golden` (the scalar engine), `slow` (over 30 s).
- Write under `tmp_path` only. A campaign's default output folder is `output/` in the current
  directory, so set `[design] output_root` or call `monkeypatch.chdir(tmp_path)`. Otherwise
  the test overwrites the user's own results, and two workers can clash.
- Use fixed seeds.
- A new C++ file goes into `tests/cpp/CMakeLists.txt`.
- If it changes how a fault's verdict is reached, `test_pipeline_version.py` asks whether
  older campaigns may still resume.

## CI

`.github/workflows/nix.yml` runs on every pull request and every push to `main` or `dev`:
flake8 and black, then `nix flake check` with the whole of both suites and the documentation
build. The sandbox has Yosys, iverilog and warptap, but no ciel PDK, OpenTestability or
Quaigh; its log lists the tests that skip for that.
