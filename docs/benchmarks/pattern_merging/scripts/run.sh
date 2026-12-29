#!/bin/bash
# One scan run per design, fault model and compaction mode, then a replay of its
# patterns (check.py). Each finished run is one line of $OUT/results.log: rerunning
# resumes. From the repo root, with the C++ core built and Yosys on PATH:
#   JOBS=3 docs/benchmarks/pattern_merging/scripts/run.sh
set -u
M=$(cd "$(dirname "$0")/../../../.." && pwd)
S=$M/docs/benchmarks/pattern_merging/scripts
export M S OUT=${OUT:-$HOME/ff_merging} PY=${PY:-$M/venv/bin/python}
export PYTHONPATH=$M:$M/tests/python PYTHONWARNINGS=ignore PYTHONDONTWRITEBYTECODE=1
export FAULTFLOW_MAX_THREADS=1
DESIGNS=${DESIGNS:-"s1196 s1423 s5378 s9234_1 s13207"}
MODELS=${MODELS:-"stuck_at transition stuck_at,transition"}
MODES=${MODES:-"reverse dynamic"}

one() {
  local d=$1 model=$2 mode=$3 W=$OUT/$1/$2/$3 step
  grep -qs "^$d $model $mode " "$OUT/results.log" && return
  rm -rf "$W"; mkdir -p "$W"; cd "$W" || return
  cp "$M/tests/benchmarks/iscas89/$d.v" .
  cat > run.ofs <<OFS
[design]
netlist = $W/$d.v
top = ${d}_bench
output_root = $W/ff
cell_lib = $M/cells/sky130/sky130_fd_sc_hd.json
liberty = $M/cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib

[fault_model]
model = $model
collapsing = false

[simulation]
unsupported_cells = fail
verify = false
sim_threads = 1

[atpg]
random_vectors = 128
compaction = $mode
workers = 1

[scan]
max_chain_length = 10

[report]
threshold = 100
OFS
  [ "$model" = stuck_at ] || sed -i 's/^collapsing.*/&\nlaunch = loc/' run.ofs
  for step in init "scan --techmap" scan-check \
      "sim --scan --clean --export-patterns $W/patterns.json"; do
    "$PY" "$S/logged.py" "$W/ctx.pkl" $step --top "${d}_bench" -c run.ofs \
      > "${step%% *}.log" 2>&1 ||
      { echo "FAIL $d $model $mode $step: $(tail -1 "${step%% *}.log")" >&2; return; }
  done
  local line; line=$("$PY" "$S/check.py" "$W" "${d}_bench" "$model" 2> check.err) ||
    { echo "FAIL $d $model $mode check: $(tail -1 check.err)" >&2; return; }
  echo "$d $model $mode $line load=$(cut -d' ' -f1 /proc/loadavg)" >> "$OUT/results.log"
}
export -f one
mkdir -p "$OUT"
{
  echo "date $(date -Is)"
  echo "faultflow ${COMMIT:-$(git -C "$M" rev-parse --short HEAD)}"
  yosys -V; uname -r; lscpu | grep -E "Model name|^CPU\(s\)"; free -g | sed -n 2p
} > "$OUT/machine.txt"
for d in $DESIGNS; do for model in $MODELS; do for mode in $MODES; do
  echo "$d $model $mode"
done; done; done | xargs -P "${JOBS:-1}" -L 1 bash -c 'one "$@"' _
