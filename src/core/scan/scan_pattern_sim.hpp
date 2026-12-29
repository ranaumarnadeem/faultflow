#pragma once

#include <cstdint>
#include <map>
#include <string>
#include <vector>

#include "common/types.hpp"
#include "sim/xsim/golden_ref_sim_x.hpp"
#include "sim/xsim/logic.hpp"

namespace faultflow::scan {

constexpr int kScanProtocolFaultBatchSize = 63;

// One cycle of a test setup program (faultflow/scan/setup.py): every input at its
// value in `inputs` -- an input it doesn't name at 0 -- with the scan clocks off,
// then the clocks in `pulse` on, then off again with the same inputs (a
// falling-edge flop takes its value with the cycle's inputs, as on a tester).
struct SetupCycle {
  std::map<std::string, bool> inputs;
  std::vector<std::string> pulse;
};

struct ScanPatternRequest {
  std::vector<std::string> clock_ports;
  std::vector<bool> clock_off_states;  // parallel to clock_ports; element i is the
                                       // inactive level for clock i (false = default)
  std::string scan_enable_port;
  std::vector<std::string> scan_input_ports;
  std::vector<std::string> scan_output_ports;
  std::vector<std::string> functional_output_ports;
  int max_chain_length = 0;
  std::map<int, std::vector<bool>> load_seqs;
  std::map<std::string, bool> capture_pi_values;
  // Launch-on-capture transition protocol (Phase 4 Step 2b). When true, a
  // fault-free LAUNCH clock is inserted before the (fault-active) capture clock
  // so the response is a two-frame transition rather than a single stuck-at
  // capture. Functional POs are sampled at the capture (frame 1) pulse.
  bool loc_two_capture = false;
  // Launch-on-shift transition protocol. When true, the fault-free LAUNCH is the
  // last scan shift (scan_enable asserted, one extra shift feeding the per-chain
  // launch scan-in bit) rather than a functional clock. Mutually exclusive with
  // loc_two_capture.
  bool los_two_capture = false;
  std::map<int, bool> los_launch_scan_in;  // chain_id -> launch-shift scan-in bit
  // When non-empty, only the named clocks are pulsed during the launch+capture
  // window (LOC launch/LOS launch-shift/capture pulses). All clocks are still
  // pulsed during load and unload. Empty = pulse all (regression-safe default).
  std::vector<std::string> active_clock_ports;
  // Clock pulses before the load -- scan_enable off, every other input at its
  // shift value (shift_pi_values) or capture value -- so the non-scan flops a
  // scan clock settles (a reset synchronizer with the chip reset held inactive)
  // hold their value before the first shift. Fault-inactive and unsampled, like
  // the load. 0: none.
  int preamble_cycles = 0;
  // Inputs held at these values, in place of capture_pi_values, while the chains
  // shift -- the preamble, the load, the unload and a launch-on-shift shift: an
  // async set/reset input a capture may set active to test the reset, kept
  // inactive while the chains shift (a real scan flop's set/reset acts during
  // shift too). Empty: capture_pi_values throughout.
  std::map<std::string, bool> shift_pi_values;
  // The test setup program, before everything else (the preamble too): what puts
  // the chip in its test mode -- a test-mode register it loads. Fault-inactive
  // and unsampled, like the load: faults that change what it loads aren't
  // credited (faultflow/scan/nonscan.py). Empty: none.
  std::vector<SetupCycle> setup_cycles;
  // Scan inputs that are functional inputs too (scan on functional pins): the
  // launch and capture drive them from capture_pi_values instead of 0. Empty:
  // every scan input is 0 there.
  std::vector<std::string> functional_scan_inputs;
};

// Returns true if clock i should be pulsed during the launch/capture window.
// When active_clock_ports is empty every clock is active (unchanged behaviour).
inline bool is_active(const ScanPatternRequest& req, size_t i) {
  if (req.active_clock_ports.empty()) return true;
  if (i >= req.clock_ports.size()) return false;
  const std::string& name = req.clock_ports[i];
  for (const auto& ap : req.active_clock_ports)
    if (ap == name) return true;
  return false;
}

struct ScanPatternResult {
  std::map<std::string, bool> real_po_values;
  std::map<int, std::vector<bool>> unload_seqs;
};

enum class ScanProtocolFaultOutcome : uint8_t {
  PASS = 0,
  NO_CAPTURE_OR_UNLOAD_EFFECT = 1,
};

struct ScanProtocolFaultSpec {
  uint32_t compiled_net_index = 0;
  uint8_t fault_type = 0;  // 0=SA0, 1=SA1
};

struct ScanProtocolFaultRequest {
  ScanPatternRequest pattern;
  std::vector<ScanProtocolFaultSpec> faults;
  // The faults are stuck-ats even if the pattern launches on capture, whose
  // faults are otherwise transitions: each acts from the launch through the
  // unload (the load stays fault-free, as for a single capture) and needs no
  // transition in the good machine. No effect on a single-capture pattern.
  // Refused with a launch on shift, whose launch is part of the load, and by
  // the X engine.
  bool stuck_at = false;
  // The faults don't act in the unload: they are on scan flops' data pins, which
  // aren't read while the chains shift, or on their clear and preset pins, which this
  // simulator switches off then. Where one net feeds a flop's data and scan-in pins (a
  // shift register) the two are one fault site, and a data-pin fault would else
  // corrupt the shift. Refused by the X engine.
  bool fault_free_unload = false;
  // Opt-in, default false, fully backward-compatible with every existing
  // caller. When true, each lane's per-chain, per-cycle faulty-vs-golden
  // unload diff is additionally retained in ScanProtocolFaultLaneResult
  // (reuses the per-lane observation already computed to decide `outcome` --
  // no new simulation pass). Used by the scan compactor's post-hoc
  // observability check (faultflow.scan.detection_pipeline), which needs the
  // real diff to fold through the compactor's XOR fanout map.
  bool capture_diffs = false;
  // Per chain, per unload offset: false where the good machine's unload bit
  // is unknown -- a flop that captured a blackbox output's value, which no
  // scan test knows (faultflow/scan/x_mask.py). A masked bit never counts as
  // a detection and reads as no difference in diff_unload_seqs. A chain
  // absent here, or an offset past its list, is compared; empty compares all.
  std::map<int, std::vector<bool>> unload_mask;
};

struct ScanProtocolFaultLaneResult {
  size_t fault_index = 0;
  ScanProtocolFaultOutcome outcome =
      ScanProtocolFaultOutcome::NO_CAPTURE_OR_UNLOAD_EFFECT;
  // Populated iff the request's capture_diffs is true (else left empty).
  // chain_id -> per-cycle bool, true where this lane's faulty unload bit
  // differs from the golden unload at that (chain, cycle). Computed
  // unconditionally of `outcome`/detected -- a lane detected solely via a
  // functional-PO diff (no scan-chain diff at all) still needs an all-false
  // map here so a caller can tell "no scan-chain diff exists" apart from "a
  // scan-chain diff exists but folds to zero through some fanout map".
  std::map<int, std::vector<bool>> diff_unload_seqs;
  // capture_diffs only: whether a compared functional output differs at the
  // capture. No compactor hides that, whatever the unload's differences fold to.
  bool po_differs = false;
  // capture_diffs only: the functional outputs that differ, by name.
  std::vector<std::string> diff_outputs;
};

struct ScanProtocolFaultBatchResult {
  int batch_index = 0;
  std::vector<ScanProtocolFaultLaneResult> lanes;
};

struct ScanProtocolFaultSimResult {
  ScanPatternResult golden;
  std::vector<ScanProtocolFaultBatchResult> batches;
};

// `blackbox_instances` must match what every other load of the same netlist
// uses: a blackbox instance's cell type is usually absent from the cell map, so
// without it an `unsupported_policy` of "fail" rejects the netlist outright.
ScanPatternResult simulate_scan_pattern(
    const std::string& json_path, const std::string& cell_map_path,
    const ScanPatternRequest& request, const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances = {});

// simulate_scan_pattern on the bit-parallel engine: the same protocol, the good
// machine's lane (bit 0) of a batch with no faults.
ScanPatternResult simulate_scan_pattern_bit_parallel(
    const std::string& json_path, const std::string& cell_map_path,
    const ScanPatternRequest& request, const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances = {});

// `sim_threads` parallelizes grading across the independent fault batches:
// <= 0 auto, 1 serial, N threads. Batches are written to pre-assigned slots, so
// the result is bit-identical for any thread count.
ScanProtocolFaultSimResult simulate_scan_protocol_faults(
    const std::string& json_path, const std::string& cell_map_path,
    const ScanProtocolFaultRequest& request,
    const std::string& unsupported_policy, int sim_threads = 1,
    const std::vector<std::string>& blackbox_instances = {});

// The scalar oracle for simulate_scan_protocol_faults: each fault graded
// alone through GoldenRefSim, one outcome per request.faults entry, in order.
// capture_diffs is ignored.
std::vector<ScanProtocolFaultOutcome> simulate_scan_protocol_faults_reference(
    const std::string& json_path, const std::string& cell_map_path,
    const ScanProtocolFaultRequest& request,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances = {});

bool scan_observations_equal(const ScanPatternResult& lhs,
                             const ScanPatternResult& rhs);

// ---- The X engine's scan protocol ([simulation] engine = x) ----
//
// The same cycles as simulate_scan_pattern / simulate_scan_protocol_faults, on
// BitParallelSimX: every flop, clock-gate latch and loop net powered up unknown,
// and the nets `unknown_nets` names (Yosys ids: an unknown blackbox's outputs)
// unknown in every cycle. In a graph holding a latch or a loop, a transition
// fault acts from the launch edge, and a load-active stuck-at
// (scan_load_active_x) in every cycle, the load included.

struct ScanPatternResultX {
  std::map<std::string, Logic> real_po_values;
  std::map<int, std::vector<Logic>> unload_seqs;
};

struct ScanProtocolFaultLaneResultX {
  size_t fault_index = 0;
  // Over the functional outputs and the compared unload bits: DEFINITE where the
  // good and the faulty value are known and differ somewhere, POSSIBLE where none
  // does but the good value is known and the faulty one X.
  XDetection outcome = XDetection::NONE;
  // capture_diffs only: the same over the functional outputs alone, and per chain
  // and unload offset whether the bit differs definitely (good and faulty known)
  // and whether the faulty bit is X. A masked bit is neither.
  XDetection po_outcome = XDetection::NONE;
  std::map<int, std::vector<bool>> diff_unload_seqs;
  std::map<int, std::vector<bool>> faulty_unknown_seqs;
};

struct ScanProtocolFaultSimResultX {
  ScanPatternResultX golden;
  // One per request fault, in order.
  std::vector<ScanProtocolFaultLaneResultX> lanes;
};

ScanPatternResultX simulate_scan_pattern_x(
    const std::string& json_path, const std::string& cell_map_path,
    const ScanPatternRequest& request, const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances,
    const std::vector<int>& unknown_nets);

ScanProtocolFaultSimResultX simulate_scan_protocol_faults_x(
    const std::string& json_path, const std::string& cell_map_path,
    const ScanProtocolFaultRequest& request, const std::string& unsupported_policy,
    int sim_threads, const std::vector<std::string>& blackbox_instances,
    const std::vector<int>& unknown_nets);

// Per compiled net of `nets`: whether a stuck-at on it acts in the X protocol's
// load (and setup and preamble). Only in a graph holding a latch or a loop, and
// only off the scan path: no pin a scan flop's load depends on reads it -- its
// clock, scan-in, scan enable, clear, preset -- nor any pin of a non-scan flop.
// Such a fault can't change what the chains load (each scan flop takes its
// scan-in), only state the chains don't reach, as it does on the chip. A
// scan-path fault keeps the fault-free load the ATPG view assumes.
std::vector<bool> scan_load_active_x(const std::string& json_path,
                                     const std::string& cell_map_path,
                                     const std::vector<uint32_t>& nets,
                                     const std::string& unsupported_policy,
                                     const std::vector<std::string>& blackbox_instances);

// The scalar oracle for simulate_scan_protocol_faults_x: each fault graded alone
// through GoldenRefSimX, one outcome per request.faults entry, in order.
std::vector<XDetection> simulate_scan_protocol_faults_x_reference(
    const std::string& json_path, const std::string& cell_map_path,
    const ScanProtocolFaultRequest& request, const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances,
    const std::vector<int>& unknown_nets);

}  // namespace faultflow::scan
