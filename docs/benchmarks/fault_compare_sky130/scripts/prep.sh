#!/bin/bash
# Untimed: synthesize each circuit with FaultFlow main (init only), then Fault cut +
# nl2bench + one Quaigh ATPG run to check the cut netlist simulates. Writes
# $OUT/netlists/<d>.{gate,noattr,cut}.v and .bench; run.sh reuses them and records
# each timed FaultFlow run netlist sha256 so a resynthesis that differs shows.
set -u
M=$HOME/ff_fcmp/main; FB=$HOME/ff_fcmp/fault-patched/bin; OUT=${OUT:-$HOME/ff_fcmp/runs}
CFG=$HOME/ff_fcmp/sky130_config.yml
LIB=$M/cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib; CELLS=$M/cells/sky130/sky130_fd_sc_hd.v
source /mnt/c/Users/Potato/Desktop/faultflow/venv/bin/activate; export PYTHONWARNINGS=ignore
mkdir -p "$OUT/netlists" "$OUT/prep"
for d in ${DESIGNS:-s27 s298 s344 s382 s526 s820 s1238 s1423}; do
  top=${d}_bench; W=$OUT/prep/$d
  [ -e "$W" ] && mv "$W" "$W.prev.$(date +%s)"
  mkdir -p "$W"; cd "$W" || exit 1
  cp "$M/tests/benchmarks/iscas89/$d.v" .
  printf "[design]\nnetlist = $W/$d.v\ntop = $top\ncell_lib = $M/cells/sky130/sky130_fd_sc_hd.json\nliberty = $LIB\n\n[fault_model]\ntype = stuck_at\ncollapsing = false\n\n[simulation]\nunsupported_cells = fail\n" > c.ofs
  declare -A CHAINS=([s27]=1 [s298]=2 [s344]=2 [s382]=3 [s526]=3 [s820]=1 [s1238]=2 [s1423]=8)
  python3 "$M/ff.py" init --top $top -c c.ofs > init.log 2>&1 || { echo "$d INIT FAIL"; continue; }
  # Synthesis runs in the scan step (init only creates the workspace).
  python3 "$M/ff.py" scan --top $top -c c.ofs --scan-chains ${CHAINS[$d]} --techmap >> init.log 2>&1 || { echo "$d SCAN FAIL"; continue; }
  cp output/$top/.faultflow/intermediate/${top}_gate.v "$OUT/netlists/$d.gate.v"
  python3 -c "import re,sys; t=open(sys.argv[1]).read(); open(sys.argv[2],\"w\").write(re.sub(r\"\(\*.*?\*\)\", \"\", t, flags=re.S))" "$OUT/netlists/$d.gate.v" "$OUT/netlists/$d.noattr.v"
  "$FB/fault" cut -o "$OUT/netlists/$d.cut.v" --sclConfig "$CFG" --clock blif_clk_net --reset blif_reset_net "$OUT/netlists/$d.noattr.v" > "$OUT/netlists/$d.cut.log" 2>&1 || { echo "$d CUT FAIL"; continue; }
  "$FB/nl2bench" -o "$OUT/netlists/$d.bench" -l "$LIB" "$OUT/netlists/$d.cut.v" > "$OUT/netlists/$d.nl2bench.log" 2>&1 || echo "$d NL2BENCH FAIL"
  "$FB/fault" atpg -c "$CELLS" -D FUNCTIONAL -o tv.json --output-covered cov.yml -g Quaigh -b "$OUT/netlists/$d.bench" --clock blif_clk_net --reset blif_reset_net "$OUT/netlists/$d.cut.v" > quaigh.log 2>&1; rc=$?
  cells=$(grep -cE "^ +sky130_fd_sc_hd__" "$OUT/netlists/$d.gate.v"); ffs=$(grep -cE "^ +sky130_fd_sc_hd__df" "$OUT/netlists/$d.gate.v")
  left=$(grep -cE "sky130_fd_sc_hd__df" "$OUT/netlists/$d.cut.v")
  sites=$(grep -a -oE "Found [0-9]+ fault sites" quaigh.log | grep -oE "[0-9]+" | head -1)
  cov=$(grep -a -oE "Coverage [0-9.]+" quaigh.log | tail -1)
  echo "$d sha=$(sha256sum "$OUT/netlists/$d.gate.v" | cut -c1-12) cells=$cells ffs=$ffs flops_left_after_cut=$left quaigh_rc=$rc sites=$sites $cov"
done
echo PREP DONE
