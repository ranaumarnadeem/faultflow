#include "scan/scan_pattern_sim.hpp"

#include <algorithm>
#include <cmath>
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
#include "sim/engine/bit_parallel_sim.hpp"
#include "sim/state/test_vector.hpp"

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
                         std::map<std::string, bool> values) {
  // LOC launch: one functional clock with the fault INACTIVE establishes the
  // launched (frame-0) state. Sample at the inactive clock level so the
  // transition qualifier can read the good-machine pre-transition value at the
  // fault net; functional POs are read at the capture pulse, not here.
  // Only active-domain clocks are pulsed; others hold at their off-state.
  for (size_t i = 0; i < req.clock_ports.size(); ++i)
    values[req.clock_ports[i]] = clock_off(req, i);
  vec.cycles.push_back(
      make_cycle(parsed, req.clock_ports, req.clock_off_states, values, true, false));
  for (size_t i = 0; i < req.clock_ports.size(); ++i)
    values[req.clock_ports[i]] = is_active(req, i) ? !clock_off(req, i) : clock_off(req, i);
  vec.cycles.push_back(
      make_cycle(parsed, req.clock_ports, req.clock_off_states, values, false, false));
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

TestVector build_scan_pattern_vector(const ParsedGraph& parsed,
                                     const ScanPatternRequest& request) {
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
      append_launch_pulse(vec, parsed, request, values);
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
      !(request.loc_two_capture || request.los_two_capture);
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
  fault.sa_mask = 1ULL;
  fault.exclusion = FaultExclusion::NONE;
  return fault;
}

bool lane_bit(uint64_t word, int bit) {
  return ((word >> bit) & 1ULL) != 0;
}

// The nets a scan protocol fault grade reads, sampled at each sampled cycle:
// the functional output ports, then the scan-out ports, each port once (a
// transition grade appends one batch's fault nets after them). po_slot[i] /
// so_slot[i] is functional output port i's / scan output port i's index into a
// sample.
struct SampleSlots {
  std::vector<uint32_t> nets;
  std::vector<size_t> po_slot;
  std::vector<size_t> so_slot;
};

SampleSlots scan_sample_slots(const ParsedGraph& parsed,
                              const CompiledSimGraph& cg,
                              const ScanPatternRequest& request) {
  SampleSlots slots;
  std::map<std::string, size_t> slot_of;
  const auto add = [&](const std::string& port) {
    const auto found = slot_of.find(port);
    if (found != slot_of.end()) {
      return found->second;
    }
    const int yid = parsed.net_id_by_name(port);
    const auto it = cg.yosys_to_compiled.find(yid);
    if (it == cg.yosys_to_compiled.end()) {
      throw std::runtime_error("scan pattern sample missing port: " + port);
    }
    slot_of.emplace(port, slots.nets.size());
    slots.nets.push_back(static_cast<uint32_t>(it->second));
    return slots.nets.size() - 1;
  };
  for (const auto& port : request.functional_output_ports) {
    slots.po_slot.push_back(add(port));
  }
  for (const auto& port : request.scan_output_ports) {
    slots.so_slot.push_back(add(port));
  }
  return slots;
}

ScanPatternResult extract_scan_lane_observations(
    const SampleSlots& slots, const ScanPatternRequest& request,
    const std::vector<std::vector<uint64_t>>& samples, int bit) {
  const int functional_idx =
      (request.loc_two_capture || request.los_two_capture) ? 1 : 0;
  const int unload_start = functional_idx + 1;
  if (static_cast<int>(samples.size()) !=
      request.max_chain_length + unload_start) {
    throw std::runtime_error("scan pattern sample count mismatch");
  }
  ScanPatternResult result;
  for (size_t i = 0; i < request.functional_output_ports.size(); ++i) {
    result.real_po_values[request.functional_output_ports[i]] = lane_bit(
        samples[static_cast<size_t>(functional_idx)].at(slots.po_slot[i]), bit);
  }
  for (size_t chain_id = 0; chain_id < request.scan_output_ports.size();
       ++chain_id) {
    const size_t slot = slots.so_slot[chain_id];
    std::vector<bool> bits;
    bits.reserve(request.max_chain_length);
    for (int offset = 0; offset < request.max_chain_length; ++offset) {
      bits.push_back(lane_bit(
          samples.at(static_cast<size_t>(unload_start + offset)).at(slot), bit));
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
  const SampleSlots slots = scan_sample_slots(parsed, cg, request);
  const FaultBatch no_faults;
  BitParallelSim sim;
  const auto samples = sim.simulate_batch_samples(cg, vec, no_faults, slots.nets);
  return extract_scan_lane_observations(slots, request, samples, 0);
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

  const TestVector vec = build_scan_pattern_vector(parsed, request.pattern);
  const SampleSlots port_slots = scan_sample_slots(parsed, cg, request.pattern);

  // The fault-free observations every lane is compared against: the same replay
  // as simulate_scan_pattern_bit_parallel (the golden gate's engine), which
  // gives the scalar oracle's observations exactly (test_scan_protocol_reference)
  // at a fraction of the scalar replay's cost -- that replay was nearly all of
  // this call.
  //
  // The protocol's setup, preamble and load (and a transition pattern's launch)
  // run with every fault inactive, the same for every batch: run them once, and
  // let the reference and every batch continue from there.
  const BitParallelSim::FaultFreePrefix prefix =
      BitParallelSim().fault_free_prefix(cg, vec);
  ScanProtocolFaultSimResult result;
  {
    const FaultBatch no_faults;
    BitParallelSim golden_sim;
    const auto golden_samples = golden_sim.simulate_batch_samples_after(
        cg, vec, prefix, no_faults, port_slots.nets);
    result.golden = extract_scan_lane_observations(port_slots, request.pattern,
                                                   golden_samples, 0);
  }

  if (request.faults.empty()) {
    return result;
  }

  const int batch_count = static_cast<int>(std::ceil(
      static_cast<double>(request.faults.size()) /
      static_cast<double>(kScanProtocolFaultBatchSize)));
  const bool transition =
      request.pattern.loc_two_capture || request.pattern.los_two_capture;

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
      if (spec.compiled_net_index >=
          static_cast<uint32_t>(cg.net_count)) {
        throw std::runtime_error(
            "scan protocol fault compiled_net_index out of range");
      }

      CompactFault fault = make_compact_fault(spec);
      const int lane_bit_index = static_cast<int>(fault_idx - begin) + 1;
      fault.bit = static_cast<uint8_t>(lane_bit_index);
      fault.sa_mask = 1ULL << lane_bit_index;
      fault_batch.faults[fault_idx - begin] = fault;
      fault_batch.mask |= fault.sa_mask;
    }

    // Only the sampled ports and (transition) the batch's fault nets, at
    // port_slots.nets.size() + the fault's offset in the batch.
    std::vector<uint32_t> sampled_nets;
    if (transition) {
      sampled_nets = port_slots.nets;
      for (size_t fault_idx = begin; fault_idx < end; ++fault_idx) {
        sampled_nets.push_back(request.faults[fault_idx].compiled_net_index);
      }
    }
    BitParallelSim parallel;
    const auto batch_samples = parallel.simulate_batch_samples_after(
        cg, vec, prefix, fault_batch, transition ? sampled_nets : port_slots.nets);
    for (size_t fault_idx = begin; fault_idx < end; ++fault_idx) {
      ScanProtocolFaultLaneResult lane;
      lane.fault_index = fault_idx;
      const int lane_bit_index = static_cast<int>(fault_idx - begin) + 1;
      const ScanPatternResult faulty_obs = extract_scan_lane_observations(
          port_slots, request.pattern, batch_samples, lane_bit_index);
      bool detected =
          observations_differ(result.golden, faulty_obs, request.unload_mask);

      if (request.capture_diffs) {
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
      // samples. samples[0]=launch, samples[1]=capture; bit 0 is the good lane.
      if (detected && transition) {
        const ScanProtocolFaultSpec& spec = request.faults[fault_idx];
        const size_t net = port_slots.nets.size() + (fault_idx - begin);
        const bool launch_good = (batch_samples[0].at(net) & 1ULL) != 0;
        const bool capture_good = (batch_samples[1].at(net) & 1ULL) != 0;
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

  const TestVector vec = build_scan_pattern_vector(parsed, request.pattern);
  const std::vector<int> yids = scan_sample_yids(parsed, request.pattern);
  GoldenRefSim sim;
  // Every net, for the transition qualifier: a fanout branch carries its
  // stem's Yosys id, and in the good machine a branch equals its stem.
  const auto fault_free = sim.simulate_sequence_fault_free(cg, vec);
  const ScanPatternResult golden =
      extract_scan_observations(parsed, request.pattern, fault_free);
  const bool transition =
      request.pattern.loc_two_capture || request.pattern.los_two_capture;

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

}  // namespace faultflow::scan
