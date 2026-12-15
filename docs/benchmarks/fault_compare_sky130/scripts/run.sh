#!/bin/bash
# Matched FaultFlow vs Fault on Sky130 HD, the eight ISCAS-89 circuits of the OSU035
# comparison (docs/benchmarks/fault_compare). Per circuit and repetition:
#   faultflow  main 0d96db0: init (locked Yosys synthesis) + scan insertion + scan check
#              + Hybrid ATPG graded through the full scan protocol; one worker; timed whole.
#   prng       Fault 0.9.4 (patched, README) ATPG on the combinational cut of the SAME
#              gate-level netlist FaultFlow synthesized; settings as the OSU035 run; only
#              `fault atpg` timed; Fault default thread pool.
#   quaigh     the same with Quaigh as Fault`s generator.
# Each RESULT line in $OUT/results.log is one finished run: rerunning resumes.
#   SKIP_IDLE=1  smoke test: do not wait for an idle machine (times mean nothing)
set -u
M=${M:-$HOME/ff_fcmp/main}
FB=${FB:-$HOME/ff_fcmp/fault-patched/bin}
OUT=${OUT:-$HOME/ff_fcmp/runs}
CFG=$HOME/ff_fcmp/sky130_config.yml
VENV=${VENV:-/mnt/c/Users/Potato/Desktop/faultflow/venv}
DESIGNS=${DESIGNS:-"s27 s298 s344 s382 s526 s820 s1238 s1423"}
REPS=${REPS:-"1 2 3"}
TOOLS=${TOOLS:-"faultflow prng quaigh"}
SEED=DEADCAFEDEADF00D
LIB=$M/cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib
CELLS=$M/cells/sky130/sky130_fd_sc_hd.v
declare -A CHAINS=([s27]=1 [s298]=2 [s344]=2 [s382]=3 [s526]=3 [s820]=1 [s1238]=2 [s1423]=8)
for f in "$M/ff.py" "$FB/fault" "$FB/nl2bench" "$LIB" "$CELLS" "$CFG" "$VENV/bin/activate"; do
  [ -e "$f" ] || { echo "missing: $f" >&2; exit 1; }
done
source "$VENV/bin/activate"
export PYTHONWARNINGS=ignore
mkdir -p "$OUT/netlists"
LOG=$OUT/results.log
{
  echo "date $(date -Is)"
  echo "faultflow $(cat "$M/.commit")"
  echo "fault $("$FB/fault" --version 2>&1 | head -1) (patched: String.swift waits while task.isRunning)"
  yosys -V; iverilog -V 2>&1 | head -1
  uname -r; lscpu | grep -E "Model name|^CPU\(s\)"; free -g | sed -n 2p
} > "$OUT/machine.txt"

wait_idle() {
  local ok=0
  [ "${SKIP_IDLE:-0}" = 1 ] && return
  while [ $ok -lt 5 ]; do
    l=$(cut -d" " -f1 /proc/loadavg)
    if awk -v l="$l" "BEGIN{exit !(l < 1.0)}"; then ok=$((ok+1)); else ok=0; fi
    sleep 60
  done
}
settle() {
  [ "${SKIP_IDLE:-0}" = 1 ] && return
  while ! awk -v l="$(cut -d" " -f1 /proc/loadavg)" "BEGIN{exit !(l < 1.5)}"; do sleep 10; done
}

run_faultflow() {
  local d=$1 W=$2 top=${1}_bench
  cp "$M/tests/benchmarks/iscas89/$d.v" "$W/$d.v"
  cat > c.ofs <<OFS
[design]
netlist = $W/$d.v
top = $top
cell_lib = $M/cells/sky130/sky130_fd_sc_hd.json
liberty = $LIB

[fault_model]
type = stuck_at
collapsing = false
include_clock_faults = false
include_reset_faults = false

[simulation]
unsupported_cells = fail
verify = false
sim_threads = 1

[atpg]
tool = native
mode = comb
output = patterns.test
workers = 1

[report]
output = coverage.rpt
threshold = 100.0
OFS
  cat > timed.sh <<TIMED
set -e
python3 $M/ff.py init --top $top -c c.ofs
python3 $M/ff.py scan --top $top -c c.ofs --scan-chains ${CHAINS[$d]} --techmap
python3 $M/ff.py scan-check --top $top -c c.ofs
python3 $M/ff.py sim --top $top -c c.ofs --scan --export-patterns $W/patterns.json
TIMED
  /usr/bin/time -f "%e %U %S" -o time.txt bash timed.sh > run.log 2>&1
  local rc=$?
  python3 "$M/ff.py" status --top "$top" -c c.ofs --scan > status.txt 2>&1
  local gate=output/$top/.faultflow/intermediate/${top}_gate.v
  local sha=$(sha256sum "$gate" 2>/dev/null | cut -c1-12)
  [ -f "$OUT/netlists/$d.gate.v" ] || cp "$gate" "$OUT/netlists/$d.gate.v"
  # Fault cuts $OUT/netlists/$d.gate.v: flag a resynthesis that differs from it.
  # (* src *) attributes hold absolute paths, so compare with them stripped.
  local same=no
  python3 -c "import re,sys; s=lambda f: re.sub(r'\(\*.*?\*\)', '', open(f).read(), flags=re.S); sys.exit(0 if s(sys.argv[1]) == s(sys.argv[2]) else 1)" \
    "$gate" "$OUT/netlists/$d.gate.v" && same=yes
  local st=$(grep -oE "coverage=[^ ]+|detected=[0-9]+|denominator=[0-9]+|redundant=[0-9]+|atpg_seconds=[^ ]+|fault_sim_seconds=[^ ]+|atpg_terminal=[A-Z_]+" status.txt | tr "\n" " ")
  local vec=$(grep -oE "sim complete .* vectors=[0-9]+" run.log | grep -oE " vectors=[0-9]+" | head -1 | cut -d= -f2)
  RESULT="rc=$rc netlist_sha=$sha same_as_fault_input=$same vectors=${vec:-} $st"
}

prepare_cut() {
  local d=$1 W=$2
  [ -f "$OUT/netlists/$d.cut.v" ] && return 0
  # Same netlist without Yosys (* src *) attributes: Fault's cut moves a removed flop's
  # attribute onto an `assign`, which iverilog and Yosys reject.
  python3 -c "import re,sys; t=open(sys.argv[1]).read(); open(sys.argv[2],'w').write(re.sub(r'\(\*.*?\*\)', '', t, flags=re.S))" \
    "$OUT/netlists/$d.gate.v" "$OUT/netlists/$d.noattr.v" || return 1
  "$FB/fault" cut -o "$OUT/netlists/$d.cut.v" --sclConfig "$CFG" --clock blif_clk_net --reset blif_reset_net \
    "$OUT/netlists/$d.noattr.v" > "$OUT/netlists/$d.cut.log" 2>&1 || return 1
  "$FB/nl2bench" -o "$OUT/netlists/$d.bench" -l "$LIB" "$OUT/netlists/$d.cut.v" > "$OUT/netlists/$d.nl2bench.log" 2>&1 || true
}

run_fault() {
  local d=$1 gen=$2 W=$3 opts rc try
  [ -f "$OUT/netlists/$d.gate.v" ] || { RESULT="rc=1 tries=0 no_gate_netlist"; return; }
  prepare_cut "$d" "$W" || { RESULT="rc=1 tries=0 cut_failed"; return; }
  if [ "$gen" = prng ]; then
    opts="-v 500 -r 500 -m 100 --ceiling 5000 --rng-seed $SEED"
  else
    [ -s "$OUT/netlists/$d.bench" ] || { RESULT="rc=1 tries=0 nl2bench_failed"; return; }
    opts="-g Quaigh -b $OUT/netlists/$d.bench"
  fi
  # Fault can die at start-up with SIGILL (a race, README); a retry is not timed.
  for try in $(seq 1 15); do
    /usr/bin/time -f "%e %U %S" -o time.txt "$FB/fault" atpg -c "$CELLS" -D FUNCTIONAL \
      -o tv.json --output-covered cov.yml $opts --clock blif_clk_net --reset blif_reset_net \
      "$OUT/netlists/$d.cut.v" > run.log 2>&1
    rc=$?
    [ $rc -lt 128 ] && break
  done
  local sites cov tvs
  sites=$(grep -a -oE "Found [0-9]+ fault sites" run.log | grep -oE "[0-9]+" | head -1)
  cov=$(grep -a -oE "Simulations concluded: Coverage [0-9.]+" run.log | grep -oE "[0-9.]+$" | tail -1)
  tvs=$(grep -a -oE "Compacted TV Count: [0-9]+" run.log | grep -oE "[0-9]+$" | tail -1)
  RESULT="rc=$rc tries=$try faults=$((2*${sites:-0})) coverage=${cov:-} vectors=${tvs:-}"
  rm -f tv.json
}

# Hold until $HOME/ff_fcmp/GO exists (set by hand once the FaultFlow build to time is final).
if [ "${SKIP_IDLE:-0}" != 1 ]; then
  echo "HOLD for $HOME/ff_fcmp/GO $(date -Is)"
  while [ ! -e "$HOME/ff_fcmp/GO" ]; do sleep 60; done
  echo "GO $(date -Is) faultflow=$(cat "$M/.commit")" | tee -a "$OUT/machine.txt"
fi
for rep in $REPS; do
  echo "WAIT rep=$rep $(date -Is)"; wait_idle
  for d in $DESIGNS; do
    for tool in $TOOLS; do
      key="$tool $rep $d "
      grep -q "^RESULT $key" "$LOG" 2>/dev/null && continue
      settle
      W=$OUT/$tool/r$rep/$d
      [ -e "$W" ] && mv "$W" "$W.prev.$(date +%s)"
      mkdir -p "$W"; cd "$W" || exit 1
      load0=$(cut -d" " -f1 /proc/loadavg)
      RESULT="rc=1"
      if [ "$tool" = faultflow ]; then run_faultflow "$d" "$W"; else run_fault "$d" "$tool" "$W"; fi
      read -r wall user sys < <(tail -1 time.txt 2>/dev/null)
      echo "RESULT $key$RESULT wall=${wall:-} user=${user:-} sys=${sys:-} load0=$load0 load1=$(cut -d" " -f1 /proc/loadavg) end=$(date +%s)" | tee -a "$LOG"
    done
  done
done
echo "ALL DONE $(date -Is)" | tee -a "$LOG"
