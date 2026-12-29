#include "scan/scan_pattern_sim.hpp"

#include <algorithm>
#include <cmath>
#include <set>
#include <stdexcept>
#include <vector>

#include "common/threads.hpp"
#include "fault/effect/compact_fault.hpp"
#include "ir/compiled_graph/compiled_graph.hpp"
#include "ir/compiled_graph/graph_cache.hpp"
#include "ir/normalized_graph/cell_map.hpp"
#include "ir/normalized_graph/normalized_graph.hpp"
#include "ir/parsed_graph/parsed_graph.hpp"
#include "sim/golden_ref/golden_ref_sim.hpp"
#include "sim/engine/sequence_replay.hpp"
#include "sim/state/test_vector.hpp"
#include "sim/xsim/bit_parallel_sim_x.hpp"
#include "sim/xsim/golden_ref_sim_x.hpp"

namespace faultflow::scan {
namespace {

static bool clock_off(const ScanPatternRequest& req, size_t i) {
  return i < req.clock_off_states.size() ? req.clock_off_states[i] : false;
}

TestCycle make_cycle(const ParsedGraph& parsed,
                     const std::vector<std::string>& clock_ports,
                     const std::vector<bool>& clock_off_states,
                     const std::map<std::string, bool>& values,
                     bool sample_outputs, bool fault_active) {
  TestCycle cycle;
  cycle.sample_outputs = sample_outputs;
  cycle.fault_active = fault_active;
  for (const auto& [name, value] : values) {
    cycle.inputs[parsed.net_id_by_name(name)] = value;
  }
  for (size_t i = 0; i < clock_ports.size(); ++i) {
    if (!values.count(clock_ports[i])) {
      const bool off = i < clock_off_states.size() ? clock_off_states[i] : false;
      cycle.inputs[parsed.net_id_by_name(clock_ports[i])] = off;
    }
  }
  return cycle;
}

void append_clock_pulse(TestVector& vec, const ParsedGraph& parsed,
                        const std::vector<std::string>& clock_ports,
                        const std::vector<bool>& clock_off_states,
                        std::map<std::string, bool> values, bool sample,
                        bool fault_active) {
  for (size_t i = 0; i < clock_ports.size(); ++i)
    values[clock_ports[i]] = i < clock_off_states.size() ? clock_off_states[i] : false;
  vec.cycles.push_back(
      make_cycle(parsed, clock_ports, clock_off_states, values, false, fault_active));
  for (size_t i = 0; i < clock_ports.size(); ++i)
    values[clock_ports[i]] = !(i < clock_off_states.size() ? clock_off_states[i] : false);
  vec.cycles.push_back(
      make_cycle(parsed, clock_ports, clock_off_states, values, sample, fault_active));
}

void append_launch_pulse(TestVector& vec, const ParsedGraph& parsed,
                         const ScanPatternRequest& req,
                         std::map<std::string, bool> values, bool fault_active) {
  // LOC launch: one functional clock establishes the launched (frame-0) state,
  // with a transition fault INACTIVE (a stuck-at acts in it:
  // ScanProtocolFaultRequest::stuck_at). Sample at the inactive clock level so the
  // transition qualifier can read the good-machine pre-transition value at the
  // fault net; functional POs are read at the capture pulse, not here.
  // Only active-domain clocks are pulsed; others hold at their off-state.
  for (size_t i = 0; i < req.clock_ports.size(); ++i)
    values[req.clock_ports[i]] = clock_off(req, i);
  vec.cycles.push_back(
      make_cycle(parsed, req.clock_ports, req.clock_off_states, values, true, fault_active));
  for (size_t i = 0; i < req.clock_ports.size(); ++i)
    values[req.clock_ports[i]] = is_active(req, i) ? !clock_off(req, i) : clock_off(req, i);
  vec.cycles.push_back(
      make_cycle(parsed, req.clock_ports, req.clock_off_states, values, false, fault_active));
}

void append_launch_shift(TestVector& vec, const ParsedGraph& parsed,
                         const ScanPatternRequest& request,
                         std::map<std::string, bool> values) {
  // LOS launch: ONE extra scan shift with scan_enable ASSERTED, feeding the
  // fresh launch scan-in bit at each chain head. Fault INACTIVE; sample frame 0
  // at the inactive clock level so the transition qualifier can read the good
  // pre-transition value. scan_enable is local to this shift (values is taken by
  // value), so the capture pulse built from the SE=0 base map still de-asserts.
  // Only active-domain clocks are pulsed during the LOS launch shift.
  values[request.scan_enable_port] = true;
  for (const auto& [name, value] : request.shift_pi_values) values[name] = value;
  for (size_t chain_id = 0; chain_id < request.scan_input_ports.size();
       ++chain_id) {
    const auto it = request.los_launch_scan_in.find(static_cast<int>(chain_id));
    values[request.scan_input_ports[chain_id]] =
        it != request.los_launch_scan_in.end() && it->second;
  }
  for (size_t i = 0; i < request.clock_ports.size(); ++i)
    values[request.clock_ports[i]] = clock_off(request, i);
  vec.cycles.push_back(make_cycle(parsed, request.clock_ports,
                                  request.clock_off_states, values, true, false));
  for (size_t i = 0; i < request.clock_ports.size(); ++i)
    values[request.clock_ports[i]] =
        is_active(request, i) ? !clock_off(request, i) : clock_off(request, i);
  vec.cycles.push_back(make_cycle(parsed, request.clock_ports,
                                  request.clock_off_states, values, false, false));
}

void append_capture_pulse(TestVector& vec, const ParsedGraph& parsed,
                          const ScanPatternRequest& req,
                          std::map<std::string, bool> values) {
  // Functional POs belong to the loaded-state combinational response. Sample
  // after settling at the inactive clock level, then capture PPO values.
  // Only active-domain clocks are pulsed for the capture edge.
  for (size_t i = 0; i < req.clock_ports.size(); ++i)
    values[req.clock_ports[i]] = clock_off(req, i);
  vec.cycles.push_back(
      make_cycle(parsed, req.clock_ports, req.clock_off_states, values, true, true));
  for (size_t i = 0; i < req.clock_ports.size(); ++i)
    values[req.clock_ports[i]] = is_active(req, i) ? !clock_off(req, i) : clock_off(req, i);
  vec.cycles.push_back(
      make_cycle(parsed, req.clock_ports, req.clock_off_states, values, false, true));
}

void append_unload_pulse(TestVector& vec, const ParsedGraph& parsed,
                         const std::vector<std::string>& clock_ports,
                         const std::vector<bool>& clock_off_states,
                         std::map<std::string, bool> values, bool fault_active) {
  for (size_t i = 0; i < clock_ports.size(); ++i)
    values[clock_ports[i]] = i < clock_off_states.size() ? clock_off_states[i] : false;
  vec.cycles.push_back(
      make_cycle(parsed, clock_ports, clock_off_states, values, true, fault_active));
  for (size_t i = 0; i < clock_ports.size(); ++i)
    values[clock_ports[i]] = !(i < clock_off_states.size() ? clock_off_states[i] : false);
  vec.cycles.push_back(
      make_cycle(parsed, clock_ports, clock_off_states, values, false, fault_active));
}

size_t clock_index(const ScanPatternRequest& req, const std::string& clock) {
  const auto it = std::find(req.clock_ports.begin(), req.clock_ports.end(), clock);
  if (it == req.clock_ports.end()) {
    throw std::runtime_error("test setup pulses " + clock +
                             ", which is not a scan clock");
  }
  return static_cast<size_t>(it - req.clock_ports.begin());
}

void append_setup_cycle(TestVector& vec, const ParsedGraph& parsed,
                        const ScanPatternRequest& req, const SetupCycle& setup) {
  // The cycle's inputs, the clocks off; then the pulsed clocks on and off again
  // with the same inputs. Fault-inactive and unsampled.
  std::map<std::string, bool> values = setup.inputs;
  for (size_t i = 0; i < req.clock_ports.size(); ++i) {
    if (setup.inputs.count(req.clock_ports[i])) {
      throw std::runtime_error("test setup sets scan clock " + req.clock_ports[i] +
                               " as a level; it can only pulse it");
    }
    values[req.clock_ports[i]] = clock_off(req, i);
  }
  vec.cycles.push_back(
      make_cycle(parsed, req.clock_ports, req.clock_off_states, values, false, false));
  if (setup.pulse.empty()) return;
  for (const auto& clock : setup.pulse)
    values[clock] = !clock_off(req, clock_index(req, clock));
  vec.cycles.push_back(
      make_cycle(parsed, req.clock_ports, req.clock_off_states, values, false, false));
  for (const auto& clock : setup.pulse)
    values[clock] = clock_off(req, clock_index(req, clock));
  vec.cycles.push_back(
      make_cycle(parsed, req.clock_ports, req.clock_off_states, values, false, false));
}

std::map<std::string, bool> base_values(const ScanPatternRequest& request) {
  std::map<std::string, bool> values = request.capture_pi_values;
  for (const auto& [name, value] : request.shift_pi_values) values[name] = value;
  values[request.scan_enable_port] = false;
  for (size_t i = 0; i < request.clock_ports.size(); ++i)
    values[request.clock_ports[i]] = clock_off(request, i);
  for (const auto& scan_in : request.scan_input_ports) {
    values[scan_in] = false;
  }
  return values;
}

bool sample_bit(const std::map<int, bool>& sample, const ParsedGraph& parsed,
                const std::string& port) {
  const int yid = parsed.net_id_by_name(port);
  const auto it = sample.find(yid);
  if (it == sample.end()) {
    throw std::runtime_error("scan pattern sample missing port: " + port);
  }
  return it->second;
}

// `stuck_at`, `fault_free_unload`: ScanProtocolFaultRequest's.
TestVector build_scan_pattern_vector(const ParsedGraph& parsed,
                                     const ScanPatternRequest& request,
                                     bool stuck_at = false,
                                     bool fault_free_unload = false) {
  if (request.max_chain_length < 0) {
    throw std::runtime_error("max_chain_length must be >= 0");
  }
  if (request.scan_input_ports.size() != request.scan_output_ports.size()) {
    throw std::runtime_error("scan input/output port count mismatch");
  }

  if (request.preamble_cycles < 0) {
    throw std::runtime_error("preamble_cycles must be >= 0");
  }

  TestVector vec;
  for (const SetupCycle& setup : request.setup_cycles) {
    append_setup_cycle(vec, parsed, request, setup);
  }
  for (int pulse = 0; pulse < request.preamble_cycles; ++pulse) {
    append_clock_pulse(vec, parsed, request.clock_ports, request.clock_off_states,
                       base_values(request), false, false);
  }
  for (int offset = 0; offset < request.max_chain_length; ++offset) {
    std::map<std::string, bool> values = base_values(request);
    values[request.scan_enable_port] = true;
    for (size_t chain_id = 0; chain_id < request.scan_input_ports.size();
         ++chain_id) {
      const auto it = request.load_seqs.find(static_cast<int>(chain_id));
      const std::vector<bool>& bits =
          it == request.load_seqs.end() ? std::vector<bool>{} : it->second;
      const bool bit =
          offset < static_cast<int>(bits.size()) ? bits[offset] : false;
      values[request.scan_input_ports[chain_id]] = bit;
    }
    append_clock_pulse(vec, parsed, request.clock_ports, request.clock_off_states,
                       values, false, false);
  }

  {
    std::map<std::string, bool> values = request.capture_pi_values;
    values[request.scan_enable_port] = false;
    for (size_t i = 0; i < request.clock_ports.size(); ++i)
      values[request.clock_ports[i]] = clock_off(request, i);
    for (const auto& scan_in : request.scan_input_ports) {
      if (std::find(request.functional_scan_inputs.begin(),
                    request.functional_scan_inputs.end(),
                    scan_in) == request.functional_scan_inputs.end()) {
        values[scan_in] = false;
      }
    }
    if (request.loc_two_capture && request.los_two_capture) {
      throw std::runtime_error(
          "loc_two_capture and los_two_capture are mutually exclusive");
    }
    if (request.loc_two_capture) {
      append_launch_pulse(vec, parsed, request, values, stuck_at);
    } else if (request.los_two_capture) {
      append_launch_shift(vec, parsed, request, values);
    }
    append_capture_pulse(vec, parsed, request, values);
  }

  // A delay fault acts in the at-speed launch-to-capture window only: in the slow
  // unload a transition pattern's faults are inactive -- else a fault on a flop's
  // Q, which every bit behind it shifts through, would be credited for corrupting
  // the shift. A stuck-at acts in the unload too.
  const bool unload_faults =
      !fault_free_unload &&
      (stuck_at || !(request.loc_two_capture || request.los_two_capture));
  for (int offset = 0; offset < request.max_chain_length; ++offset) {
    std::map<std::string, bool> values = base_values(request);
    values[request.scan_enable_port] = true;
    append_unload_pulse(vec, parsed, request.clock_ports,
                        request.clock_off_states, values, unload_faults);
  }
  return vec;
}

ScanPatternResult extract_scan_observations(
    const ParsedGraph& parsed, const ScanPatternRequest& request,
    const std::vector<std::map<int, bool>>& samples) {
  if (samples.empty()) {
    throw std::runtime_error("scan pattern produced no samples");
  }
  // LOC inserts a leading launch sample (frame 0); functional POs and the
  // unload then shift one index later. Non-LOC: functional_idx=0, unload at 1.
  const int functional_idx =
      (request.loc_two_capture || request.los_two_capture) ? 1 : 0;
  const int unload_start = functional_idx + 1;
  if (static_cast<int>(samples.size()) !=
      request.max_chain_length + unload_start) {
    throw std::runtime_error("scan pattern sample count mismatch");
  }

  ScanPatternResult result;
  const std::map<int, bool>& capture_sample =
      samples[static_cast<size_t>(functional_idx)];
  for (const auto& port : request.functional_output_ports) {
    result.real_po_values[port] = sample_bit(capture_sample, parsed, port);
  }

  for (size_t chain_id = 0; chain_id < request.scan_output_ports.size();
       ++chain_id) {
    const std::string& scan_out = request.scan_output_ports[chain_id];
    std::vector<bool> bits;
    bits.reserve(request.max_chain_length);
    for (int offset = 0; offset < request.max_chain_length; ++offset) {
      bits.push_back(sample_bit(samples[static_cast<size_t>(unload_start + offset)],
                                parsed, scan_out));
    }
    result.unload_seqs[static_cast<int>(chain_id)] = std::move(bits);
  }
  return result;
}

CompactFault make_compact_fault(const ScanProtocolFaultSpec& spec) {
  CompactFault fault;
  fault.net_index = spec.compiled_net_index;
  fault.type = spec.fault_type == 0 ? FaultType::SA0 : FaultType::SA1;
  fault.bit = 1;
  fault.sa_mask = 1ULL << fault.bit;  // lane 0 is the fault-free machine
  fault.exclusion = FaultExclusion::NONE;
  return fault;
}

bool lane_bit(uint64_t word, int bit) {
  return ((word >> bit) & 1ULL) != 0;
}

bool two_captures(const ScanPatternRequest& request) {
  return request.loc_two_capture || request.los_two_capture;
}

// Whether the request's faults are transitions, credited only where the good
// machine makes the edge.
bool grades_transitions(const ScanProtocolFaultRequest& request) {
  if (request.stuck_at && request.pattern.los_two_capture) {
    throw std::invalid_argument(
        "a stuck-at can't be graded on a launch-on-shift pattern: its launch is "
        "part of the load, which runs fault-free");
  }
  return two_captures(request.pattern) && !request.stuck_at;
}

void refuse_unmodelled_x(const ScanProtocolFaultRequest& request) {
  if (request.stuck_at && two_captures(request.pattern)) {
    throw std::invalid_argument(
        "a stuck-at on a launch-on-capture pattern isn't graded on the X engine");
  }
  if (request.fault_free_unload) {
    throw std::invalid_argument("the X engine has no fault-free unload for stuck-ats");
  }
}

// The nets a replay of the pattern reads at each sampled cycle: a transition pattern's
// launch, `fault_nets`; the capture, the functional outputs and, for a transition pattern,
// `fault_nets` after them; each unload cycle, the scan outputs.
std::vector<std::vector<uint32_t>> scan_sample_nets(
    const ParsedGraph& parsed, const CompiledSimGraph& cg,
    const ScanPatternRequest& request, const std::vector<uint32_t>& fault_nets) {
  const auto nets_of = [&](const std::vector<std::string>& ports) {
    std::vector<uint32_t> nets;
    for (const std::string& port : ports) {
      const auto it = cg.yosys_to_compiled.find(parsed.net_id_by_name(port));
      if (it == cg.yosys_to_compiled.end()) {
        throw std::runtime_error("scan pattern sample missing port: " + port);
      }
      nets.push_back(static_cast<uint32_t>(it->second));
    }
    return nets;
  };
  std::vector<std::vector<uint32_t>> nets;
  std::vector<uint32_t> capture = nets_of(request.functional_output_ports);
  if (two_captures(request)) {
    nets.push_back(fault_nets);
    capture.insert(capture.end(), fault_nets.begin(), fault_nets.end());
  }
  nets.push_back(std::move(capture));
  nets.insert(nets.end(), static_cast<size_t>(request.max_chain_length),
              nets_of(request.scan_output_ports));
  return nets;
}

// One lane's result from a replay that read scan_sample_nets.
ScanPatternResult extract_scan_lane_observations(
    const ScanPatternRequest& request,
    const std::vector<std::vector<uint64_t>>& samples, int bit) {
  const size_t capture = two_captures(request) ? 1 : 0;
  ScanPatternResult result;
  for (size_t i = 0; i < request.functional_output_ports.size(); ++i) {
    result.real_po_values[request.functional_output_ports[i]] =
        lane_bit(samples[capture][i], bit);
  }
  for (size_t chain_id = 0; chain_id < request.scan_output_ports.size();
       ++chain_id) {
    std::vector<bool> bits;
    bits.reserve(static_cast<size_t>(request.max_chain_length));
    for (size_t t = capture + 1; t < samples.size(); ++t) {
      bits.push_back(lane_bit(samples[t][chain_id], bit));
    }
    result.unload_seqs[static_cast<int>(chain_id)] = std::move(bits);
  }
  return result;
}

bool unload_bit_compared(const std::map<int, std::vector<bool>>& unload_mask,
                         int chain_id, size_t offset) {
  const auto it = unload_mask.find(chain_id);
  return it == unload_mask.end() || offset >= it->second.size() ||
         it->second[offset];
}

// !scan_observations_equal, but blind to the unload bits `unload_mask` masks.
bool observations_differ(const ScanPatternResult& golden,
                         const ScanPatternResult& faulty,
                         const std::map<int, std::vector<bool>>& unload_mask) {
  if (golden.real_po_values != faulty.real_po_values ||
      golden.unload_seqs.size() != faulty.unload_seqs.size()) {
    return true;
  }
  for (const auto& [chain_id, golden_bits] : golden.unload_seqs) {
    const auto it = faulty.unload_seqs.find(chain_id);
    if (it == faulty.unload_seqs.end() || it->second.size() != golden_bits.size()) {
      return true;
    }
    for (size_t t = 0; t < golden_bits.size(); ++t) {
      if (golden_bits[t] != it->second[t] &&
          unload_bit_compared(unload_mask, chain_id, t)) {
        return true;
      }
    }
  }
  return false;
}

}  // namespace

bool scan_observations_equal(const ScanPatternResult& lhs,
                             const ScanPatternResult& rhs) {
  return lhs.real_po_values == rhs.real_po_values &&
         lhs.unload_seqs == rhs.unload_seqs;
}

// Yosys net IDs the scan-pattern result actually reads: functional outputs and
// per-chain scan outputs. Restricting snapshots to these turns the per-cycle
// snapshot from O(net_count) into O(ports), which is decisive on large designs.
std::vector<int> scan_sample_yids(const ParsedGraph& parsed,
                                  const ScanPatternRequest& request) {
  std::vector<int> yids;
  yids.reserve(request.functional_output_ports.size() +
               request.scan_output_ports.size());
  for (const auto& port : request.functional_output_ports) {
    yids.push_back(parsed.net_id_by_name(port));
  }
  for (const auto& port : request.scan_output_ports) {
    yids.push_back(parsed.net_id_by_name(port));
  }
  return yids;
}

ScanPatternResult simulate_scan_pattern(
    const std::string& json_path, const std::string& cell_map_path,
    const ScanPatternRequest& request, const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances) {
  const CachedGraph& graph = load_cached_graph(
      json_path, cell_map_path, unsupported_policy, blackbox_instances);
  const ParsedGraph& parsed = graph.parsed;
  const CompiledSimGraph& cg = graph.cg;

  const TestVector vec = build_scan_pattern_vector(parsed, request);
  GoldenRefSim sim;
  const auto samples =
      sim.simulate_sequence_fault_free(cg, vec, scan_sample_yids(parsed, request));
  return extract_scan_observations(parsed, request, samples);
}

ScanPatternResult simulate_scan_pattern_bit_parallel(
    const std::string& json_path, const std::string& cell_map_path,
    const ScanPatternRequest& request, const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances) {
  const CachedGraph& graph = load_cached_graph(
      json_path, cell_map_path, unsupported_policy, blackbox_instances);
  const ParsedGraph& parsed = graph.parsed;
  const CompiledSimGraph& cg = graph.cg;

  const TestVector vec = build_scan_pattern_vector(parsed, request);
  const SequenceReplay replay(cg, vec, scan_sample_nets(parsed, cg, request, {}));
  return extract_scan_lane_observations(request, replay.run(FaultBatch{}), 0);
}

ScanProtocolFaultSimResult simulate_scan_protocol_faults(
    const std::string& json_path, const std::string& cell_map_path,
    const ScanProtocolFaultRequest& request,
    const std::string& unsupported_policy, int sim_threads,
    const std::vector<std::string>& blackbox_instances) {
  const CachedGraph& graph = load_cached_graph(
      json_path, cell_map_path, unsupported_policy, blackbox_instances);
  const ParsedGraph& parsed = graph.parsed;
  const CompiledSimGraph& cg = graph.cg;

  const bool transition = grades_transitions(request);
  const TestVector vec =
      build_scan_pattern_vector(parsed, request.pattern, request.stuck_at,
                                request.fault_free_unload);
  std::vector<uint32_t> fault_nets;
  for (const ScanProtocolFaultSpec& spec : request.faults) {
    if (spec.compiled_net_index >= static_cast<uint32_t>(cg.net_count)) {
      throw std::runtime_error("scan protocol fault compiled_net_index out of range");
    }
    fault_nets.push_back(spec.compiled_net_index);
  }

  // The fault-free observations every lane is compared against: the same replay
  // as simulate_scan_pattern_bit_parallel (the golden gate's engine), which
  // gives the scalar oracle's observations exactly (test_scan_protocol_reference)
  // at a fraction of the scalar replay's cost.
  //
  // The protocol's setup, preamble and load (and a transition pattern's launch)
  // run with every fault inactive, the same for every batch: the replay runs them
  // once, and the reference and every batch continue from there.
  const SequenceReplay replay(cg, vec,
                              scan_sample_nets(parsed, cg, request.pattern, fault_nets));
  const std::vector<std::vector<uint64_t>> golden_samples = replay.run(FaultBatch{});
  ScanProtocolFaultSimResult result;
  result.golden = extract_scan_lane_observations(request.pattern, golden_samples, 0);

  if (request.faults.empty()) {
    return result;
  }

  const int batch_count = static_cast<int>(std::ceil(
      static_cast<double>(request.faults.size()) /
      static_cast<double>(kScanProtocolFaultBatchSize)));

  // resize (not reserve) so each batch writes its own pre-assigned slot — this
  // is what makes the batches safe to grade concurrently and keeps batch order
  // deterministic regardless of thread count.
  result.batches.resize(static_cast<size_t>(batch_count));

  // Grade one independent batch_idx block into result.batches[batch_idx]. Pure
  // compute over the immutable graph + read-only golden; no DB, no shared
  // writes (distinct slots), so it is safe to run concurrently across batches.
  const auto process_batch = [&](int batch_idx) {
    ScanProtocolFaultBatchResult batch;
    batch.batch_index = batch_idx;
    const size_t begin =
        static_cast<size_t>(batch_idx * kScanProtocolFaultBatchSize);
    const size_t end = std::min(begin + static_cast<size_t>(kScanProtocolFaultBatchSize),
                                request.faults.size());
    batch.lanes.reserve(end - begin);

    FaultBatch fault_batch;
    fault_batch.size = static_cast<int>(end - begin);
    for (size_t fault_idx = begin; fault_idx < end; ++fault_idx) {
      const ScanProtocolFaultSpec& spec = request.faults[fault_idx];
      CompactFault fault = make_compact_fault(spec);
      const int lane_bit_index = static_cast<int>(fault_idx - begin) + 1;
      fault.bit = static_cast<uint8_t>(lane_bit_index);
      fault.sa_mask = 1ULL << lane_bit_index;
      fault_batch.faults[fault_idx - begin] = fault;
      fault_batch.mask |= fault.sa_mask;
    }

    const auto batch_samples = replay.run(fault_batch);
    for (size_t fault_idx = begin; fault_idx < end; ++fault_idx) {
      ScanProtocolFaultLaneResult lane;
      lane.fault_index = fault_idx;
      const int lane_bit_index = static_cast<int>(fault_idx - begin) + 1;
      const ScanPatternResult faulty_obs = extract_scan_lane_observations(
          request.pattern, batch_samples, lane_bit_index);
      bool detected =
          observations_differ(result.golden, faulty_obs, request.unload_mask);

      if (request.capture_diffs) {
        for (const auto& [port, good] : result.golden.real_po_values) {
          if (faulty_obs.real_po_values.at(port) != good) {
            lane.diff_outputs.push_back(port);
          }
        }
        lane.po_differs = !lane.diff_outputs.empty();
        for (const auto& [chain_id, faulty_bits] : faulty_obs.unload_seqs) {
          const auto& golden_bits = result.golden.unload_seqs.at(chain_id);
          std::vector<bool> diff(faulty_bits.size());
          for (size_t t = 0; t < faulty_bits.size(); ++t) {
            diff[t] = faulty_bits[t] != golden_bits[t] &&
                      unload_bit_compared(request.unload_mask, chain_id, t);
          }
          lane.diff_unload_seqs[chain_id] = std::move(diff);
        }
      }

      // LOC transition qualifier: a stuck-at observation difference only counts
      // as a transition fault if the GOOD machine actually made the required
      // edge at the fault net between the launch (frame 0) and capture (frame 1)
      // samples (golden_samples[0] and [1], scan_sample_nets).
      if (detected && transition) {
        const ScanProtocolFaultSpec& spec = request.faults[fault_idx];
        const size_t ports = request.pattern.functional_output_ports.size();
        const bool launch_good = lane_bit(golden_samples[0][fault_idx], 0);
        const bool capture_good = lane_bit(golden_samples[1][ports + fault_idx], 0);
        const bool pre = spec.fault_type == 1;   // STF pre=1, STR pre=0
        const bool post = spec.fault_type == 0;  // STR post=1, STF post=0
        if (launch_good != pre || capture_good != post) {
          detected = false;
        }
      }

      lane.outcome = detected ? ScanProtocolFaultOutcome::PASS
                              : ScanProtocolFaultOutcome::NO_CAPTURE_OR_UNLOAD_EFFECT;
      batch.lanes.push_back(lane);
    }
    result.batches[static_cast<size_t>(batch_idx)] = std::move(batch);
  };

  parallel_ranges(batch_count, effective_sim_threads(sim_threads), process_batch);
  return result;
}

std::vector<ScanProtocolFaultOutcome> simulate_scan_protocol_faults_reference(
    const std::string& json_path, const std::string& cell_map_path,
    const ScanProtocolFaultRequest& request,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances) {
  const CachedGraph& graph = load_cached_graph(
      json_path, cell_map_path, unsupported_policy, blackbox_instances);
  const ParsedGraph& parsed = graph.parsed;
  const CompiledSimGraph& cg = graph.cg;

  const bool transition = grades_transitions(request);
  const TestVector vec =
      build_scan_pattern_vector(parsed, request.pattern, request.stuck_at,
                                request.fault_free_unload);
  const std::vector<int> yids = scan_sample_yids(parsed, request.pattern);
  GoldenRefSim sim;
  // Every net, for the transition qualifier: a fanout branch carries its
  // stem's Yosys id, and in the good machine a branch equals its stem.
  const auto fault_free = sim.simulate_sequence_fault_free(cg, vec);
  const ScanPatternResult golden =
      extract_scan_observations(parsed, request.pattern, fault_free);

  std::vector<ScanProtocolFaultOutcome> outcomes;
  outcomes.reserve(request.faults.size());
  for (const ScanProtocolFaultSpec& spec : request.faults) {
    if (spec.compiled_net_index >= static_cast<uint32_t>(cg.net_count)) {
      throw std::runtime_error(
          "scan protocol fault compiled_net_index out of range");
    }
    const CompactFault fault = make_compact_fault(spec);
    const ScanPatternResult faulty = extract_scan_observations(
        parsed, request.pattern,
        sim.simulate_sequence_with_fault(cg, vec, fault, yids));
    bool detected = observations_differ(golden, faulty, request.unload_mask);
    if (detected && transition) {
      const int yid = cg.compiled_to_yosys.at(spec.compiled_net_index);
      const bool launch_good = fault_free.at(0).at(yid);
      const bool capture_good = fault_free.at(1).at(yid);
      detected = launch_good == (spec.fault_type == 1) &&
                 capture_good == (spec.fault_type == 0);
    }
    outcomes.push_back(detected
                           ? ScanProtocolFaultOutcome::PASS
                           : ScanProtocolFaultOutcome::NO_CAPTURE_OR_UNLOAD_EFFECT);
  }
  return outcomes;
}

// ---- The X engine's scan protocol ----

namespace {

// A transition pattern (LOC or LOS) samples its launch first: the capture's
// functional outputs at sample 1, the unload from sample 2.
int functional_sample(const ScanPatternRequest& request) {
  return (request.loc_two_capture || request.los_two_capture) ? 1 : 0;
}

// A transition lane is credited only where the good machine (lane 0) holds the
// fault net known at its pre-transition value in the launch sample and at the
// post one in the capture sample (GoldenRefSimX::simulate_transition_fault).
bool launched_x(Logic launch, Logic capture, uint8_t fault_type) {
  const FaultType type = fault_type == 0 ? FaultType::SA0 : FaultType::SA1;
  return launch == transition_pre(type) && capture == transition_post(type);
}

// Every flop, clock-gate latch and loop net powered up X; `unknown_nets` X in
// every cycle of `vec`.
XRunOptions scan_x_options(const TestVector& vec, const std::vector<int>& unknown_nets) {
  XRunOptions options;
  options.initial_state = Logic::X;
  const std::set<int> unknown(unknown_nets.begin(), unknown_nets.end());
  if (!unknown.empty()) {
    options.unknown_inputs.assign(vec.cycles.size(), unknown);
  }
  return options;
}

// The X protocol's vector: the two-valued one, which switches a transition's
// fault on at the capture sample, a cycle after the launch edge. A latch or a
// loop can change in that cycle, and on the chip the slow net still has its old
// value right after the edge: with the fault off there, the launched flops
// settled a loop fault-free (a slow reset term reset it all the same) and the
// delay hid. So in a graph holding a latch or a loop the fault is on from the
// launch edge's cycle. Any other graph is one the two-valued protocol grades
// too (its flops change at the edges, the capture sample recomputes its logic)
// and gets that vector, so with nothing unknown the results are the same.
// State the chains don't reach and a scan test can change: a latch or a loop.
bool holds_state(const CompiledSimGraph& cg) {
  return !cg.latch_configs.empty() ||
         std::any_of(cg.in_loop.begin(), cg.in_loop.end(),
                     [](uint8_t on) { return on != 0; });
}

// Per compiled net, 1 where a stuck-at acts in the load (scan_load_active_x):
// in a graph holding state, every net off the scan path -- the nets a pin the
// load depends on reads, back through the logic (latches and loops included) to
// the flops and the inputs. A scan flop's load depends on its clock, clear,
// preset, scan-in and scan enable, not on its D or data enable (the scan mux
// passes the scan-in); a non-scan flop's on every pin, as its state a fault
// changes is its release faults' (scan/nonscan.py), not the load's.
std::vector<uint8_t> load_active_nets(const CompiledSimGraph& cg) {
  const size_t net_count = static_cast<size_t>(cg.net_count);
  std::vector<uint8_t> active(net_count, 0);
  if (!holds_state(cg)) {
    return active;
  }
  std::vector<uint8_t> scan_path(net_count, 0);
  std::vector<uint32_t> work;
  const auto reach = [&](uint32_t net) {
    if (net != UNUSED_INPUT && scan_path.at(net) == 0) {
      scan_path[net] = 1;
      work.push_back(net);
    }
  };
  for (const int node : cg.ff_nodes) {
    const SimNode& sn = cg.nodes.at(static_cast<size_t>(node));
    const CompiledFFConfig& cfg = cg.ff_configs.at(sn.ff_cfg);
    const bool scan = cfg.has_scan && sn.in4 != UNUSED_INPUT && sn.in5 != UNUSED_INPUT;
    if (!scan) {
      reach(sn.in0);
    }
    reach(sn.in1);
    if (!scan || !cfg.has_enable) {
      reach(sn.in2);  // a clear; a data enable only matters off the scan mux
    }
    reach(sn.in3);
    reach(sn.in4);
    reach(sn.in5);
  }
  while (!work.empty()) {
    const uint32_t net = work.back();
    work.pop_back();
    const int driver = cg.driver_index.at(net);
    if (driver < 0) {
      continue;
    }
    const SimNode& sn = cg.nodes.at(static_cast<size_t>(driver));
    if (sn.type == GateType::DFF || sn.type == GateType::INPUT) {
      continue;  // a flop's output or an input: the walk stops there
    }
    for (const uint32_t in : {sn.in0, sn.in1, sn.in2, sn.in3, sn.in4, sn.in5}) {
      reach(in);
    }
  }
  for (size_t net = 0; net < net_count; ++net) {
    active[net] = scan_path[net] == 0 ? 1 : 0;
  }
  return active;
}

// `vec` with a fault on in every cycle: a load-active stuck-at's.
TestVector fault_active_throughout(TestVector vec) {
  for (TestCycle& cycle : vec.cycles) {
    cycle.fault_active = true;
  }
  return vec;
}

void check_fault_net(const CompiledSimGraph& cg, const ScanProtocolFaultSpec& spec) {
  if (spec.compiled_net_index >= static_cast<uint32_t>(cg.net_count)) {
    throw std::runtime_error("scan protocol fault compiled_net_index out of range");
  }
}

TestVector build_scan_pattern_vector_x(const CompiledSimGraph& cg,
                                       const ParsedGraph& parsed,
                                       const ScanPatternRequest& request) {
  TestVector vec = build_scan_pattern_vector(parsed, request);
  if (holds_state(cg) && (request.loc_two_capture || request.los_two_capture)) {
    // The launch sample is the first sampled cycle; its clock edge the next.
    const auto launch = std::find_if(vec.cycles.begin(), vec.cycles.end(),
                                     [](const TestCycle& c) { return c.sample_outputs; });
    if (launch == vec.cycles.end() || launch + 1 == vec.cycles.end()) {
      throw std::logic_error("X scan protocol: a transition vector without a launch");
    }
    (launch + 1)->fault_active = true;
  }
  return vec;
}

Logic lane_logic(Dual d, int lane) {
  const bool h = ((d.h >> lane) & 1ULL) != 0;
  const bool l = ((d.l >> lane) & 1ULL) != 0;
  if (h != l) {
    return logic_of(h);
  }
  return Logic::X;  // X, or a floating (Z) output, which reads as X
}

// One lane's result from a replay that read scan_sample_nets.
ScanPatternResultX extract_scan_lane_observations_x(
    const ScanPatternRequest& request, const std::vector<std::vector<Dual>>& samples,
    int lane) {
  const size_t capture = two_captures(request) ? 1 : 0;
  ScanPatternResultX result;
  for (size_t i = 0; i < request.functional_output_ports.size(); ++i) {
    result.real_po_values[request.functional_output_ports[i]] =
        lane_logic(samples[capture][i], lane);
  }
  for (size_t chain_id = 0; chain_id < request.scan_output_ports.size(); ++chain_id) {
    std::vector<Logic> bits;
    for (size_t t = capture + 1; t < samples.size(); ++t) {
      bits.push_back(lane_logic(samples[t][chain_id], lane));
    }
    result.unload_seqs[static_cast<int>(chain_id)] = std::move(bits);
  }
  return result;
}

ScanPatternResultX scan_observations_x(const ParsedGraph& parsed,
                                       const ScanPatternRequest& request,
                                       const std::vector<XSnapshot>& samples) {
  const int functional = functional_sample(request);
  if (static_cast<int>(samples.size()) != request.max_chain_length + functional + 1) {
    throw std::runtime_error("scan pattern sample count mismatch");
  }
  const auto bit = [&](const XSnapshot& sample, const std::string& port) {
    const auto it = sample.find(parsed.net_id_by_name(port));
    if (it == sample.end()) {
      throw std::runtime_error("scan pattern sample missing port: " + port);
    }
    return is_known(it->second) ? it->second : Logic::X;
  };
  ScanPatternResultX result;
  for (const auto& port : request.functional_output_ports) {
    result.real_po_values[port] = bit(samples[static_cast<size_t>(functional)], port);
  }
  for (size_t chain_id = 0; chain_id < request.scan_output_ports.size(); ++chain_id) {
    std::vector<Logic> bits;
    for (int offset = 0; offset < request.max_chain_length; ++offset) {
      bits.push_back(bit(samples[static_cast<size_t>(functional + 1 + offset)],
                         request.scan_output_ports[chain_id]));
    }
    result.unload_seqs[static_cast<int>(chain_id)] = std::move(bits);
  }
  return result;
}

XDetection compare_x(Logic good, Logic faulty) {
  if (!is_known(good)) {
    return XDetection::NONE;  // no credit where the good machine is X
  }
  if (!is_known(faulty)) {
    return XDetection::POSSIBLE;
  }
  return good != faulty ? XDetection::DEFINITE : XDetection::NONE;
}

XDetection stronger(XDetection a, XDetection b) {
  return static_cast<int>(a) >= static_cast<int>(b) ? a : b;
}

// Per lane: the outcome over everything compared, over the functional outputs
// alone, and (capture_diffs) the unload bits' definite differences and faulty Xs.
void classify_lane_x(const ScanPatternResultX& golden, const ScanPatternResultX& faulty,
                     const std::map<int, std::vector<bool>>& unload_mask,
                     bool capture_diffs, ScanProtocolFaultLaneResultX& lane) {
  for (const auto& [port, good] : golden.real_po_values) {
    lane.po_outcome = stronger(lane.po_outcome, compare_x(good, faulty.real_po_values.at(port)));
  }
  lane.outcome = lane.po_outcome;
  for (const auto& [chain_id, good_bits] : golden.unload_seqs) {
    const std::vector<Logic>& faulty_bits = faulty.unload_seqs.at(chain_id);
    std::vector<bool> diff(good_bits.size(), false);
    std::vector<bool> unknown(good_bits.size(), false);
    for (size_t t = 0; t < good_bits.size(); ++t) {
      if (!unload_bit_compared(unload_mask, chain_id, t)) {
        continue;
      }
      const XDetection here = compare_x(good_bits[t], faulty_bits[t]);
      lane.outcome = stronger(lane.outcome, here);
      diff[t] = here == XDetection::DEFINITE;
      unknown[t] = !is_known(faulty_bits[t]);
    }
    if (capture_diffs) {
      lane.diff_unload_seqs[chain_id] = std::move(diff);
      lane.faulty_unknown_seqs[chain_id] = std::move(unknown);
    }
  }
}

}  // namespace

ScanPatternResultX simulate_scan_pattern_x(
    const std::string& json_path, const std::string& cell_map_path,
    const ScanPatternRequest& request, const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances,
    const std::vector<int>& unknown_nets) {
  const CachedGraph& graph = load_cached_graph(json_path, cell_map_path,
                                               unsupported_policy, blackbox_instances);
  const TestVector vec = build_scan_pattern_vector_x(graph.cg, graph.parsed, request);
  const XRunOptions options = scan_x_options(vec, unknown_nets);
  const SequenceReplayX replay(graph.cg, vec, options,
                               scan_sample_nets(graph.parsed, graph.cg, request, {}));
  return extract_scan_lane_observations_x(request, replay.run(FaultBatch{}), 0);
}

ScanProtocolFaultSimResultX simulate_scan_protocol_faults_x(
    const std::string& json_path, const std::string& cell_map_path,
    const ScanProtocolFaultRequest& request, const std::string& unsupported_policy,
    int sim_threads, const std::vector<std::string>& blackbox_instances,
    const std::vector<int>& unknown_nets) {
  refuse_unmodelled_x(request);
  const CachedGraph& graph = load_cached_graph(json_path, cell_map_path,
                                               unsupported_policy, blackbox_instances);
  const CompiledSimGraph& cg = graph.cg;
  const TestVector vec =
      build_scan_pattern_vector_x(graph.cg, graph.parsed, request.pattern);
  const XRunOptions options = scan_x_options(vec, unknown_nets);
  const bool transition = two_captures(request.pattern);
  std::vector<uint32_t> fault_nets;
  for (const ScanProtocolFaultSpec& spec : request.faults) {
    check_fault_net(cg, spec);
    fault_nets.push_back(spec.compiled_net_index);
  }
  const std::vector<std::vector<uint32_t>> nets =
      scan_sample_nets(graph.parsed, cg, request.pattern, fault_nets);
  const SequenceReplayX replay(cg, vec, options, nets);
  const std::vector<std::vector<Dual>> golden_samples = replay.run(FaultBatch{});

  ScanProtocolFaultSimResultX result;
  result.golden = extract_scan_lane_observations_x(request.pattern, golden_samples, 0);
  result.lanes.resize(request.faults.size());

  // A load-active stuck-at (scan_load_active_x) acts in every cycle, the rest
  // from the capture on (`vec`). A cycle's fault activity is every lane's, so
  // each kind is batched apart: the faults in order, the kept-out-of-the-load
  // ones first. A graph holding no state has none load-active.
  const std::vector<uint8_t> load_active =
      transition ? std::vector<uint8_t>{} : load_active_nets(cg);
  const TestVector vec_load = fault_active_throughout(vec);
  const size_t per_batch = static_cast<size_t>(kScanProtocolFaultBatchSize);
  std::vector<std::vector<size_t>> batches;
  std::vector<uint8_t> batch_in_load;
  for (const uint8_t in_load : {uint8_t{0}, uint8_t{1}}) {
    std::vector<size_t> kind;
    for (size_t i = 0; i < request.faults.size(); ++i) {
      const uint32_t net = request.faults[i].compiled_net_index;
      if ((load_active.empty() ? uint8_t{0} : load_active[net]) == in_load) {
        kind.push_back(i);
      }
    }
    for (size_t begin = 0; begin < kind.size(); begin += per_batch) {
      const size_t end = std::min(begin + per_batch, kind.size());
      batches.emplace_back(kind.begin() + static_cast<std::ptrdiff_t>(begin),
                           kind.begin() + static_cast<std::ptrdiff_t>(end));
      batch_in_load.push_back(in_load);
    }
  }
  std::unique_ptr<SequenceReplayX> replay_load;
  if (!batch_in_load.empty() && batch_in_load.back() != 0) {
    replay_load = std::make_unique<SequenceReplayX>(cg, vec_load, options, nets);
  }

  // Each batch writes its own lanes' slots, so batches run concurrently and the
  // result is the same for any thread count.
  const auto process_batch = [&](int batch_idx) {
    const std::vector<size_t>& members = batches[static_cast<size_t>(batch_idx)];
    FaultBatch batch;
    batch.size = static_cast<int>(members.size());
    for (size_t k = 0; k < members.size(); ++k) {
      CompactFault fault = make_compact_fault(request.faults[members[k]]);
      const int bit = static_cast<int>(k) + 1;
      fault.bit = static_cast<uint8_t>(bit);
      fault.sa_mask = 1ULL << bit;
      batch.faults[k] = fault;
      batch.mask |= fault.sa_mask;
    }
    const auto samples =
        (batch_in_load[static_cast<size_t>(batch_idx)] != 0 ? *replay_load : replay)
            .run(batch);
    const ScanPatternResultX good =
        extract_scan_lane_observations_x(request.pattern, samples, 0);
    if (good.real_po_values != result.golden.real_po_values ||
        good.unload_seqs != result.golden.unload_seqs) {
      throw std::runtime_error("X scan protocol: a batch's good machine differs");
    }
    for (size_t k = 0; k < members.size(); ++k) {
      const size_t i = members[k];
      ScanProtocolFaultLaneResultX& lane = result.lanes[i];
      lane.fault_index = i;
      const ScanPatternResultX faulty = extract_scan_lane_observations_x(
          request.pattern, samples, static_cast<int>(k) + 1);
      classify_lane_x(result.golden, faulty, request.unload_mask, request.capture_diffs,
                      lane);
      if (transition) {
        const size_t ports = request.pattern.functional_output_ports.size();
        if (!launched_x(lane_logic(golden_samples[0][i], 0),
                        lane_logic(golden_samples[1][ports + i], 0),
                        request.faults[i].fault_type)) {
          lane.outcome = XDetection::NONE;
          lane.po_outcome = XDetection::NONE;
        }
      }
    }
  };
  parallel_ranges(static_cast<int>(batches.size()), effective_sim_threads(sim_threads),
                  process_batch);
  return result;
}

std::vector<bool> scan_load_active_x(const std::string& json_path,
                                     const std::string& cell_map_path,
                                     const std::vector<uint32_t>& nets,
                                     const std::string& unsupported_policy,
                                     const std::vector<std::string>& blackbox_instances) {
  const CachedGraph& graph = load_cached_graph(json_path, cell_map_path,
                                               unsupported_policy, blackbox_instances);
  const std::vector<uint8_t> active = load_active_nets(graph.cg);
  std::vector<bool> result;
  result.reserve(nets.size());
  for (const uint32_t net : nets) {
    if (net >= active.size()) {
      throw std::runtime_error("scan_load_active_x: compiled net index out of range");
    }
    result.push_back(active[net] != 0);
  }
  return result;
}

std::vector<XDetection> simulate_scan_protocol_faults_x_reference(
    const std::string& json_path, const std::string& cell_map_path,
    const ScanProtocolFaultRequest& request, const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances,
    const std::vector<int>& unknown_nets) {
  refuse_unmodelled_x(request);
  const CachedGraph& graph = load_cached_graph(json_path, cell_map_path,
                                               unsupported_policy, blackbox_instances);
  const CompiledSimGraph& cg = graph.cg;
  const TestVector vec =
      build_scan_pattern_vector_x(graph.cg, graph.parsed, request.pattern);
  const std::vector<int> yids = scan_sample_yids(graph.parsed, request.pattern);
  const XRunOptions options = scan_x_options(vec, unknown_nets);
  const bool transition =
      request.pattern.loc_two_capture || request.pattern.los_two_capture;
  GoldenRefSimX sim;
  // Every net for a transition's launch check (a fanout branch carries its
  // stem's Yosys id; in the good machine a branch equals its stem).
  const std::vector<XSnapshot> fault_free =
      sim.simulate_sequence(cg, vec, nullptr, options, transition ? nullptr : &yids);
  const ScanPatternResultX golden =
      scan_observations_x(graph.parsed, request.pattern, fault_free);
  // A load-active stuck-at acts in every cycle (simulate_scan_protocol_faults_x).
  const std::vector<uint8_t> load_active =
      transition ? std::vector<uint8_t>{} : load_active_nets(cg);
  const TestVector vec_load = fault_active_throughout(vec);
  std::vector<XDetection> outcomes;
  outcomes.reserve(request.faults.size());
  for (const ScanProtocolFaultSpec& spec : request.faults) {
    check_fault_net(cg, spec);
    const bool in_load = !load_active.empty() && load_active[spec.compiled_net_index] != 0;
    const CompactFault fault = make_compact_fault(spec);
    const ScanPatternResultX faulty = scan_observations_x(
        graph.parsed, request.pattern,
        sim.simulate_sequence(cg, in_load ? vec_load : vec, &fault, options, &yids));
    ScanProtocolFaultLaneResultX lane;
    classify_lane_x(golden, faulty, request.unload_mask, false, lane);
    if (transition) {
      const int yid = cg.compiled_to_yosys.at(spec.compiled_net_index);
      if (!launched_x(fault_free.at(0).at(yid), fault_free.at(1).at(yid),
                      spec.fault_type)) {
        lane.outcome = XDetection::NONE;
      }
    }
    outcomes.push_back(lane.outcome);
  }
  return outcomes;
}

}  // namespace faultflow::scan
