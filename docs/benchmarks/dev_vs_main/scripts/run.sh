#!/bin/bash
# The Hybrid ATPG tables of docs/benchmarking.md on several FaultFlow checkouts, from one
# config: per design and fault model each checkout runs its whole flow in turn, then
# check_credit.py replays the patterns it exported. Each finished run is one line of
# $OUT/results.log: rerunning resumes. Each checkout has its core built; Yosys on PATH.
#   TREES="main=/path/a main-O0=/path/b dev=/path/c" JOBS=3 .../dev_vs_main/scripts/run.sh
set -u
S=$(cd "$(dirname "$0")" && pwd); M=$(cd "$S/../../../.." && pwd)
export S OUT=${OUT:-$HOME/ff_dev_vs_main} PY=${PY:-$M/venv/bin/python} TREES=${TREES:-dev=$M}
export PYTHONWARNINGS=ignore PYTHONDONTWRITEBYTECODE=1 XDG_CACHE_HOME=$OUT/cache
# UNCHECKED: checkouts whose credit isn't replayed (another build of one that is).
export CHECKER=${CHECKER:-$M} UNCHECKED=${UNCHECKED:-}
# ATPG: more [atpg] lines, \n between them. LIMIT: seconds per flow, 0 for no limit.
export ATPG=${ATPG:-} LIMIT=${LIMIT:-0}
# design:chains, the chains of main's tables; the c circuits have no flops. The large
# ones, from examples/: picorv32a:162 boxcar:113 genericfir_small:48 iiravg:2
DESIGNS=${DESIGNS:-"s13207:64 s5378:17 s15850:56 s9234_1:14 s1238:2 s1196:2 s1488:1 s1423:8
 s838_1:4 s1494:1 s208_1:1 s820:1 s832:1 s386:1 s400:3 s641:2 s298:2 s344:2 s382:3 s420_1:2
 s444:3 s510:1 s526:3 s526n:3 s713:2 s349:2 s27:1 c432:0 c17:0 c499:0"}
MODELS=${MODELS:-"stuck_at transition"}

one() {
  local d=${1%:*} chains=${1#*:} model=$2 tree side T W top
  top=$d; [[ $d == s[0-9]* ]] && top=${d}_bench
  for tree in $TREES; do
    side=${tree%%=*} T=${tree#*=} W=$OUT/runs/$d/$2/${tree%%=*}
    grep -qs "^$d $model $side " "$OUT/results.log" && continue
    rm -rf "$W"; mkdir -p "$W"; cd "$W" || return
    cp "$(ls "$T"/tests/benchmarks/iscas8[59]/"$d.v" "$T/examples/dsp_$d.v" \
      "$T/examples/soc/soc1_picorv32a_uart/$d.v" 2> /dev/null)" "$d.v"
    cat > run.ofs <<OFS
[design]
netlist = $W/$d.v
top = $top
cell_lib = $T/cells/sky130/sky130_fd_sc_hd.json
liberty = $T/cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib

[fault_model]
model = $model
collapsing = false
include_clock_faults = false
include_reset_faults = false

[simulation]
unsupported_cells = fail
verify = false
sim_threads = 1

[atpg]
workers = 1
$(printf '%b' "$ATPG")

[report]
threshold = 100
OFS
    [ "$model" = stuck_at ] || sed -i 's/^collapsing.*/&\nlaunch = loc/' run.ofs
    local ff="$PY $T/ff.py" on="--top $top -c run.ofs"
    {
      echo "set -e; $ff init $on"
      if [ "$chains" = 0 ]; then echo "$ff sim $on"; else
        echo "$ff scan $on --techmap --scan-chains $chains"
        echo "$ff scan-check $on"
        echo "$ff sim $on --scan --export-patterns $W/patterns.json"
      fi
    } > flow.sh
    PYTHONPATH=$T /usr/bin/time -f "%e %U %S" -o time.txt timeout "$LIMIT" bash flow.sh > run.log 2>&1 ||
      { echo "FAIL $d $model $side: $(tail -1 run.log | cut -c1-300)" >&2; continue; }
    local line check=$CHECKER; [[ " $UNCHECKED " == *" $side "* ]] && check=
    line=$("$PY" "$S/check_credit.py" "$W" "$top" "$T" "$check" 2> check.err) ||
      { echo "FAIL $d $model $side check: $(tail -1 check.err | cut -c1-300)" >&2; continue; }
    echo "$d $model $side $line load=$(cut -d' ' -f1 /proc/loadavg)" >> "$OUT/results.log"
  done
}
export -f one
mkdir -p "$OUT"
{
  echo "date $(date -Is)"
  echo "commits ${COMMITS:-not given}"
  for tree in $TREES; do
    T=${tree#*=}
    echo "${tree%%=*}: $(cat "$T/VERSION"), CMAKE_BUILD_TYPE" \
      "'$(sed -n 's/^CMAKE_BUILD_TYPE:STRING=//p' "$T/build/CMakeCache.txt")'"
  done
  yosys -V; uname -r; lscpu | grep -E "Model name|^CPU\(s\)"; free -g | sed -n 2p
} > "$OUT/machine.txt"
for d in $DESIGNS; do for model in $MODELS; do echo "$d $model"; done; done |
  xargs -P "${JOBS:-1}" -L 1 bash -c 'one "$@"' _
