#!/bin/bash
# One scan run per library, design and fault model, then check_library_run.py on its
# patterns. Each finished run is one line of $OUT/results.log: rerunning resumes. From
# the repo root, with the C++ core built, Yosys and Icarus Verilog on PATH and the PDKs
# installed by ciel (PDK_ROOT, else ~/.ciel):
#   JOBS=3 docs/benchmarks/cell_libraries/scripts/run.sh
set -u
M=$(cd "$(dirname "$0")/../../../.." && pwd)
S=$M/docs/benchmarks/cell_libraries/scripts
export M S OUT=${OUT:-$HOME/ff_libraries} PY=${PY:-$M/venv/bin/python}
export PYTHONPATH=$M:$M/tests/python PYTHONWARNINGS=ignore PYTHONDONTWRITEBYTECODE=1
export FAULTFLOW_MAX_THREADS=1 XDG_CACHE_HOME=$OUT/cache
LIBRARIES=${LIBRARIES:-"sky130_fd_sc_hd sky130_fd_sc_hdll sky130_fd_sc_hs
  sky130_fd_sc_ms sky130_fd_sc_ls sky130_fd_sc_lp sky130_fd_sc_hvl
  gf180mcu_fd_sc_mcu7t5v0 gf180mcu_fd_sc_mcu9t5v0 sg13g2_stdcell"}
DESIGNS=${DESIGNS:-"s1196 s1423 s5378 s9234_1 s13207"}
MODELS=${MODELS:-"stuck_at transition"}

# The first installed root with $2, a library of PDK $1.
root_with() {
  local base=${PDK_ROOT:-$HOME/.ciel} r
  for r in "$base" "$base"/ciel/*/versions/*; do
    [ -d "$r/$1/libs.ref/$2/lib" ] && { realpath "$r/$1/.."; return; }
  done
}
SKY130=$(root_with sky130A sky130_fd_sc_lp)  # a version with all seven libraries
GF180=$(root_with gf180mcuD gf180mcu_fd_sc_mcu7t5v0)
IHP=$(root_with ihp-sg13g2 sg13g2_stdcell)
export SKY130 GF180 IHP

one() {
  local lib=$1 d=$2 model=$3 W=$OUT/$1/$2/$3 pdk root step start
  grep -qs "^$lib $d $model " "$OUT/results.log" && return
  case $lib in
    sky130*) pdk=sky130A root=$SKY130 ;;
    gf180*) pdk=gf180mcuD root=$GF180 ;;
    *) pdk=ihp-sg13g2 root=$IHP ;;
  esac
  rm -rf "$W"; mkdir -p "$W"; cd "$W" || return
  cp "$M/tests/benchmarks/iscas89/$d.v" .
  cat > run.ofs <<OFS
[design]
netlist = $W/$d.v
top = ${d}_bench
output_root = $W/ff
pdk = $pdk
std_cell_library = $lib
pdk_root = $root

[fault_model]
model = $model
collapsing = false

[simulation]
unsupported_cells = fail
verify = false
sim_threads = 1

[atpg]
random_vectors = 128
compaction = reverse
workers = 1

[scan]
max_chain_length = 10

[report]
threshold = 100
OFS
  [ "$model" = stuck_at ] || sed -i 's/^collapsing.*/&\nlaunch = loc/' run.ofs
  for step in init scan scan-check \
      "sim --scan --clean --export-patterns $W/patterns.json"; do
    start=$(date +%s)
    "$PY" "$M/ff.py" $step --top "${d}_bench" -c run.ofs > "${step%% *}.log" 2>&1 ||
      { echo "FAIL $lib $d $model $step: $(tail -1 "${step%% *}.log")" >&2; return; }
  done
  local took=$(($(date +%s) - start)) line
  line=$("$PY" "$S/check_library_run.py" "$W" "${d}_bench" "$model" 2> check.err) ||
    { echo "FAIL $lib $d $model check: $(tail -1 check.err)" >&2; return; }
  echo "$lib $d $model $line sim_s=$took load=$(cut -d' ' -f1 /proc/loadavg)" \
    >> "$OUT/results.log"
}
export -f one
mkdir -p "$OUT"
{
  echo "date $(date -Is)"
  echo "faultflow ${COMMIT:-$(git -C "$M" rev-parse --short HEAD)}"
  echo "sky130 ${SKY130##*/}"; echo "gf180mcu ${GF180##*/}"; echo "ihp-sg13 ${IHP##*/}"
  yosys -V; iverilog -V 2> /dev/null | head -1; uname -r
  lscpu | grep -E "Model name|^CPU\(s\)"; free -g | sed -n 2p
} > "$OUT/machine.txt"
for d in $DESIGNS; do for lib in $LIBRARIES; do for model in $MODELS; do
  echo "$lib $d $model"
done; done; done | xargs -P "${JOBS:-1}" -L 1 bash -c 'one "$@"' _
