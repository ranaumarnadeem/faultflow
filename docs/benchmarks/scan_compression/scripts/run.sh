#!/bin/bash
# One scan run per design, fault model and scan setup, all with CHANNELS scan-in and
# CHANNELS scan-out pins, then check_compression_run.py on its patterns. Each finished
# run is one line of $OUT/results.log: rerunning resumes. From the repo root, with the
# C++ core built and Yosys and Icarus Verilog on PATH:
#   JOBS=3 docs/benchmarks/scan_compression/scripts/run.sh
# Setups: `reverse` and `dynamic` are CHANNELS plain chains with that [atpg] compaction,
# `xN` is N times as many chains between a decompressor and a compactor.
set -u
M=$(cd "$(dirname "$0")/../../../.." && pwd)
S=$M/docs/benchmarks/scan_compression/scripts
export M S OUT=${OUT:-$HOME/ff_compression} PY=${PY:-$M/venv/bin/python}
export PYTHONPATH=$M:$M/tests/python PYTHONWARNINGS=ignore PYTHONDONTWRITEBYTECODE=1
export FAULTFLOW_MAX_THREADS=1 XDG_CACHE_HOME=$OUT/cache CHANNELS=${CHANNELS:-2}
DESIGNS=${DESIGNS:-"s1423 s5378 s9234_1 s13207 s15850"}
MODELS=${MODELS:-"stuck_at transition"}
SETUPS=${SETUPS:-"reverse dynamic x4 x8 x16"}

one() {
  local d=$1 model=$2 setup=$3 W=$OUT/$1/$2/$3 chains=$CHANNELS mode=$3 step start
  grep -qs "^$d $model $setup " "$OUT/results.log" && return
  [[ $setup == x* ]] && chains=$((CHANNELS * ${setup#x})) mode=reverse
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

[report]
threshold = 100
OFS
  [ "$model" = stuck_at ] || sed -i 's/^collapsing.*/&\nlaunch = loc/' run.ofs
  local steps=(init "scan --techmap --scan-chains $chains" scan-check)
  [[ $setup == x* ]] &&
    steps+=("scan-compress --channels $CHANNELS" "scan-compact --channels $CHANNELS")
  steps+=("sim --scan --clean --export-patterns $W/patterns.json")
  for step in "${steps[@]}"; do
    start=$(date +%s)
    "$PY" "$M/ff.py" $step --top "${d}_bench" -c run.ofs > "${step%% *}.log" 2>&1 ||
      { echo "FAIL $d $model $setup $step: $(tail -1 "${step%% *}.log")" >&2; return; }
  done
  local took=$(($(date +%s) - start)) line
  line=$("$PY" "$S/check_compression_run.py" "$W" "${d}_bench" "$model" 2> check.err) ||
    { echo "FAIL $d $model $setup check: $(tail -1 check.err)" >&2; return; }
  echo "$d $model $setup $line sim_s=$took load=$(cut -d' ' -f1 /proc/loadavg)" \
    >> "$OUT/results.log"
}
export -f one
mkdir -p "$OUT"
{
  echo "date $(date -Is)"
  echo "faultflow ${COMMIT:-$(git -C "$M" rev-parse --short HEAD)}"
  yosys -V; iverilog -V 2> /dev/null | head -1; uname -r
  lscpu | grep -E "Model name|^CPU\(s\)"; free -g | sed -n 2p
} > "$OUT/machine.txt"
for d in $DESIGNS; do for model in $MODELS; do for setup in $SETUPS; do
  echo "$d $model $setup"
done; done; done | xargs -P "${JOBS:-1}" -L 1 bash -c 'one "$@"' _
