#include "sim/engine/bit_parallel_sim.hpp"

#include <map>
#include <stdexcept>
#include <type_traits>

#include "sim/gate_eval.hpp"

namespace faultflow {
namespace {

uint64_t gather_input(const std::vector<uint64_t>& nv, uint32_t slot) {
  return slot == UNUSED_INPUT ? 0ULL : nv[slot];
}

// One cycle of a grade, pointing at its inputs instead of holding a copy: a
// TestCycle owns its input map, and every grade runs once per 63-fault batch, so
// building TestCycles there copied each input map (a node per input) per batch.
struct CycleView {
  const std::map<int, bool>* inputs = nullptr;
  bool sample_outputs = true;
  int settle_cycles = 0;
  bool fault_active = true;
};

CycleView view_of(const TestCycle& cycle) {
  return {&cycle.inputs, cycle.sample_outputs, cycle.settle_cycles,
          cycle.fault_active};
}

void broadcast_map(SimState& state, const CompiledSimGraph& cg,
                   const std::map<int, bool>& inputs) {
  auto& nv = state.current_values();
  if (cg.pi_nets_by_yosys.size() == cg.pi_nets.size()) {
    // Both in Yosys-id order: one pass over the map, no search per input. An
    // input the map does not name is 0, as below.
    auto it = inputs.begin();
    for (int pi_idx : cg.pi_nets_by_yosys) {
      const int yid = cg.compiled_to_yosys[pi_idx];
      while (it != inputs.end() && it->first < yid) {
        ++it;
      }
      const bool val = it != inputs.end() && it->first == yid && it->second;
      nv[pi_idx] = val ? ~0ULL : 0ULL;
    }
    return;
  }
  for (int pi_idx : cg.pi_nets) {
    const int yid = cg.compiled_to_yosys[pi_idx];
    const auto it = inputs.find(yid);
    const bool val = (it != inputs.end()) ? it->second : false;
    nv[pi_idx] = val ? ~0ULL : 0ULL;
  }
}

uint64_t active_mask(uint64_t value, Polarity polarity) {
  return polarity == Polarity::ACTIVE_HIGH ? value : ~value;
}

uint64_t edge_mask(uint64_t prev, uint64_t cur, TriggerType trigger) {
  if (trigger == TriggerType::POSEDGE) {
    return ~prev & cur;
  }
  return prev & ~cur;
}

uint64_t apply_value_mask(uint64_t original, uint64_t mask, uint8_t value) {
  return value == 0 ? (original & ~mask) : (original | mask);
}

}  // namespace

void BitParallelSim::broadcast_inputs(SimState& state, const CompiledSimGraph& cg,
                                    const TestVector& vec) const {
  TestCycle cycle;
  cycle.inputs = vec.inputs;
  broadcast_cycle_inputs(state, cg, cycle);
}

void BitParallelSim::broadcast_cycle_inputs(SimState& state,
                                            const CompiledSimGraph& cg,
                                            const TestCycle& cycle) const {
  broadcast_map(state, cg, cycle.inputs);
}

void BitParallelSim::inject_faults(std::vector<uint64_t>& nv,
                                   const FaultBatch& batch,
                                   uint32_t net_index) const {
  for (int i = 0; i < batch.size; ++i) {
    const CompactFault& f = batch.faults[i];
    if (f.net_index != net_index) {
      continue;
    }
    if (f.type == FaultType::SA0) {
      nv[net_index] &= ~f.sa_mask;
    } else {
      nv[net_index] |= f.sa_mask;
    }
  }
}

void BitParallelSim::evaluate_combinational(SimState& state,
                                            const CompiledSimGraph& cg,
                                            const FaultBatch& batch) const {
  auto& nv = state.current_values();
  // Reused across every node so the hot eval does not heap-allocate a fresh
  // 6-element vector per gate (the dominant cost at CVA6 scale).
  std::vector<uint64_t> ins(6);

  // Mark the <=63 fault nets so non-fault nodes skip the per-node inject_faults
  // batch scan; cleared at the end so fault_present stays all-zero between calls.
  auto& fp = state.fault_present;
  for (int i = 0; i < batch.size; ++i) {
    fp[batch.faults[i].net_index] = 1;
  }

  const auto eval_level = [&](int start, int end) {
    for (int i = start; i < end; ++i) {
      const SimNode& sn = cg.nodes[i];
      if (sn.type == GateType::INPUT || sn.type == GateType::DFF) {
        continue;
      }
      if (sn.type == GateType::CONST0) {
        nv[sn.out] = 0ULL;
        if (fp[sn.out]) inject_faults(nv, batch, sn.out);
        continue;
      }
      if (sn.type == GateType::CONST1) {
        nv[sn.out] = ~0ULL;
        if (fp[sn.out]) inject_faults(nv, batch, sn.out);
        continue;
      }
      ins[0] = gather_input(nv, sn.in0);
      ins[1] = gather_input(nv, sn.in1);
      ins[2] = gather_input(nv, sn.in2);
      ins[3] = gather_input(nv, sn.in3);
      ins[4] = gather_input(nv, sn.in4);
      ins[5] = gather_input(nv, sn.in5);
      if (is_icg(sn.type)) {
        if (state.latches.size() < nv.size()) {
          state.latches.resize(nv.size(), 0ULL);
        }
        nv[sn.out] =
            eval_icg(sn.type, ins[0], ins[1] | ins[2], state.latches[sn.out]);
      } else {
        nv[sn.out] = eval_gate(sn.type, ins);
      }
      if (fp[sn.out]) inject_faults(nv, batch, sn.out);
    }
  };

  if (cg.level_starts.size() >= 2) {
    for (size_t lvl = 0; lvl + 1 < cg.level_starts.size(); ++lvl) {
      eval_level(cg.level_starts[lvl], cg.level_starts[lvl + 1]);
    }
  } else {
    eval_level(0, static_cast<int>(cg.nodes.size()));
  }

  for (int i = 0; i < batch.size; ++i) {
    fp[batch.faults[i].net_index] = 0;
  }
}

void BitParallelSim::seed_ff_outputs(SimState& state, const CompiledSimGraph& cg,
                                     const FaultBatch& batch) const {
  auto& nv = state.current_values();
  for (size_t idx = 0; idx < cg.ff_nodes.size(); ++idx) {
    const SimNode& sn = cg.nodes.at(cg.ff_nodes[idx]);
    nv[sn.out] = state.ff_states.at(idx);
    inject_faults(nv, batch, sn.out);
  }
}

void BitParallelSim::update_ff_states(SimState& state,
                                      const CompiledSimGraph& cg) const {
  const auto& nv = state.current_values();
  // In place: each flop's next state reads only its own current state (and the
  // net values), so updating one flop never changes what another reads.
  std::vector<uint64_t>& next = state.ff_states;
  for (size_t idx = 0; idx < cg.ff_nodes.size(); ++idx) {
    const SimNode& sn = cg.nodes.at(cg.ff_nodes[idx]);
    const CompiledFFConfig& cfg = cg.ff_configs.at(sn.ff_cfg);
    const bool scan_mux =
        cfg.has_scan && sn.in4 != UNUSED_INPUT && sn.in5 != UNUSED_INPUT;
    // Scan shift gates async set/reset off: a scannable async-reset/set FF
    // (sdfrtp/sdfstp) behaves as a pure shift element while scan-enable is
    // asserted, so the chain is not wiped by an active reset during shift. The
    // set/reset apply normally at capture (SE inactive). No-op for plain-scan or
    // non-scan FFs (scan_active == 0).
    const uint64_t scan_active =
        scan_mux ? active_mask(nv[sn.in5], cfg.scan_enable_polarity) : 0ULL;
    const uint64_t clear =
        (cfg.has_clear && sn.in2 != UNUSED_INPUT)
            ? active_mask(nv[sn.in2], cfg.clear_polarity) & ~scan_active
            : 0ULL;
    const uint64_t preset =
        (cfg.has_preset && sn.in3 != UNUSED_INPUT)
            ? active_mask(nv[sn.in3], cfg.preset_polarity) & ~scan_active
            : 0ULL;
    const uint64_t conflict = clear & preset;
    const uint64_t clear_only = clear & ~preset;
    const uint64_t preset_only = preset & ~clear;
    const uint64_t edge =
        edge_mask(state.prev_values[sn.in1], nv[sn.in1], cfg.trigger) &
        ~(clear | preset);
    // What an edge latches -- D, the scan mux, the enable -- as it settled before
    // this cycle (SimState::settled): the same whatever the inputs this cycle
    // changes with the clock, and whatever the net's fanout.
    const auto& sampled = state.settled ? state.prev_values : nv;
    const uint64_t scan_select =
        scan_mux ? active_mask(sampled[sn.in5], cfg.scan_enable_polarity) : 0ULL;
    uint64_t capture = sampled[sn.in0];
    if (scan_mux) {
      capture = (capture & ~scan_select) | (sampled[sn.in4] & scan_select);
    }
    // Data-enable (edfxtp DE): a synchronous D/hold mux, not an async force.
    // Where enable is inactive, capture holds at the FF's current state
    // instead of the (possibly faulted) D value. Scan shift takes precedence
    // (ORed into enable_active) so a hypothetical combined enable+scan cell
    // would still shift correctly; unreachable for the current cell set since
    // no such cell exists today.
    if (cfg.has_enable && sn.in2 != UNUSED_INPUT) {
      const uint64_t enable_active =
          active_mask(sampled[sn.in2], cfg.enable_polarity) | scan_select;
      capture = (capture & enable_active) | (next[idx] & ~enable_active);
    }

    uint64_t value = next[idx];
    value = apply_value_mask(value, conflict, cfg.clear_preset_conflict_value);
    value = apply_value_mask(value, clear_only, cfg.clear_value);
    value = apply_value_mask(value, preset_only, cfg.preset_value);
    value = (value & ~edge) | (capture & edge);
    next[idx] = value;
  }
}

uint64_t BitParallelSim::check_observation(const SimState& state,
                                           const CompiledSimGraph& cg,
                                           const FaultBatch& batch) const {
  const auto& nv = state.current_values();
  uint64_t detected = 0;
  for (int obs : cg.observable) {
    const uint64_t word = nv[obs];
    const uint64_t ff = (word & 1ULL) ? ~0ULL : 0ULL;
    detected |= (word ^ ff);
  }
  return detected & batch.mask;
}

bool BitParallelSim::simulate_single_fault(const CompiledSimGraph& cg,
                                           const TestVector& vec,
                                           const CompactFault& fault) const {
  if (fault.exclusion != FaultExclusion::NONE) {
    return false;
  }
  FaultBatch batch;
  CompactFault f = fault;
  f.bit = 1;
  f.sa_mask = 1ULL << 1;
  batch.faults[0] = f;
  batch.size = 1;
  batch.mask = f.sa_mask;

  return simulate_batch(cg, vec, batch) != 0;
}

namespace {

// This thread's SimState, reset to exactly what SimState::init(net_count, 1,
// ff_count) leaves, without reallocating: a grade runs once per 63-fault batch,
// and allocating (and freeing) its net-sized arrays each time was most of the
// cost of a small graph's grade. One SimState per thread, over the shared graph.
SimState& thread_state() {
  thread_local SimState state;
  return state;
}

SimState& fresh_state(int net_count, int ff_count) {
  SimState& state = thread_state();
  state.frames.resize(1);
  state.frames[0].assign(static_cast<size_t>(net_count), 0ULL);
  state.current_frame = 0;
  state.ff_states.assign(static_cast<size_t>(ff_count), 0ULL);
  state.initial_ff_state.assign(static_cast<size_t>(ff_count), 0ULL);
  state.prev_values.assign(static_cast<size_t>(net_count), 0ULL);
  state.fault_present.assign(static_cast<size_t>(net_count), 0);
  state.latches.clear();
  state.settled = false;
  return state;
}

// seed_ff_outputs over `outs` (flop i's output net, in ff_nodes order),
// injecting only on the flops listed in `faulted` (those whose output carries a
// fault of `batch`) instead of scanning the batch per flop: inject_faults
// touches only the net it is given, and no two flops share one.
void seed_ffs(const BitParallelSim& sim, SimState& state,
              const std::vector<uint32_t>& outs, const FaultBatch& batch,
              const std::vector<size_t>& faulted) {
  auto& nv = state.current_values();
  const std::vector<uint64_t>& ff_states = state.ff_states;
  for (size_t idx = 0; idx < outs.size(); ++idx) {
    nv[outs[idx]] = ff_states[idx];
  }
  for (size_t idx : faulted) {
    sim.inject_faults(nv, batch, outs[idx]);
  }
}

// The cycle loop every grade runs over `count` cycles, `cycle_at(i)` giving
// cycle i: `on_sample(index, net values)` at each sampled cycle, in order. A
// callback returning bool ends the loop by returning true. With `prefix`, the
// run starts where that fault-free prefix left off (its state, after its
// cycles and samples) instead of from cycle 0.
template <typename CycleAt, typename OnSample>
void run_cycles(const BitParallelSim& sim, const CompiledSimGraph& cg,
                const std::map<uint32_t, bool>& initial_ff_state, size_t count,
                CycleAt&& cycle_at, const FaultBatch& batch, OnSample&& on_sample,
                const BitParallelSim::FaultFreePrefix* prefix = nullptr) {
  constexpr bool can_stop = std::is_same_v<
      std::invoke_result_t<OnSample&, size_t, const std::vector<uint64_t>&>,
      bool>;
  size_t first = 0;
  size_t sample_index = 0;
  SimState* state_ptr = nullptr;
  if (prefix != nullptr && prefix->cycles > 0) {
    state_ptr = &thread_state();
    *state_ptr = prefix->state;  // reuses this thread's capacity
    first = prefix->cycles;
    sample_index = prefix->samples.size();
  } else {
    state_ptr = &fresh_state(cg.net_count, static_cast<int>(cg.ff_configs.size()));
    for (const auto& [idx, value] : initial_ff_state) {
      if (idx < state_ptr->initial_ff_state.size()) {
        state_ptr->initial_ff_state[idx] = value ? ~0ULL : 0ULL;
      }
    }
    state_ptr->reset_ff_states();
  }
  SimState& state = *state_ptr;

  // Per-call lists, bound to locals once (a thread_local named inside a loop
  // costs a TLS lookup per use in a shared library):
  // - outs: each flop's output net, in ff_nodes order;
  // - held: the nets update_ff_states reads from prev_values -- each flop's D,
  //   clock, enable or clear, scan in and scan enable; copying those alone
  //   between cycles leaves every prev_values read as the full copy did (and a
  //   graph without flops copies nothing);
  // - faulted: the flops whose output carries a fault of the batch, each once.
  thread_local std::vector<uint32_t> tls_outs;
  thread_local std::vector<uint32_t> tls_held;
  thread_local std::vector<size_t> tls_faulted;
  std::vector<uint32_t>& outs = tls_outs;
  std::vector<uint32_t>& held = tls_held;
  std::vector<size_t>& faulted = tls_faulted;
  outs.clear();
  held.clear();
  faulted.clear();
  for (size_t idx = 0; idx < cg.ff_nodes.size(); ++idx) {
    const SimNode& sn = cg.nodes.at(cg.ff_nodes[idx]);
    (void)state.ff_states.at(idx);  // as seed_ff_outputs: a flop needs a state
    outs.push_back(sn.out);
    for (uint32_t in : {sn.in0, sn.in1, sn.in2, sn.in4, sn.in5}) {
      if (in != UNUSED_INPUT) {
        held.push_back(in);
      }
    }
  }
  if (batch.size > 0 && !outs.empty()) {
    auto& fp = state.fault_present;
    for (int i = 0; i < batch.size; ++i) {
      fp[batch.faults[i].net_index] = 1;
    }
    for (size_t idx = 0; idx < outs.size(); ++idx) {
      if (fp[outs[idx]]) {
        faulted.push_back(idx);
      }
    }
    for (int i = 0; i < batch.size; ++i) {
      fp[batch.faults[i].net_index] = 0;
    }
  }
  static const std::vector<size_t> kNone;
  const FaultBatch inactive_batch;

  const auto eval = [&](const FaultBatch& b) {
    sim.evaluate_combinational(state, cg, b);
  };

  for (size_t c = first; c < count; ++c) {
    const CycleView cycle = cycle_at(c);
    const FaultBatch& active_batch = cycle.fault_active ? batch : inactive_batch;
    const std::vector<size_t>& active_ffs = cycle.fault_active ? faulted : kNone;
    broadcast_map(state, cg, *cycle.inputs);
    for (int i = 0; i < active_batch.size; ++i) {
      sim.inject_faults(state.current_values(), active_batch,
                        active_batch.faults[i].net_index);
    }
    seed_ffs(sim, state, outs, active_batch, active_ffs);
    eval(active_batch);
    // With no flop and no clock gate there is no edge to take and nothing that
    // changes between evaluations: a second (or settle) evaluation would
    // recompute exactly the values the first one left.
    if (!cg.stateless) {
      sim.update_ff_states(state, cg);
      seed_ffs(sim, state, outs, active_batch, active_ffs);
      eval(active_batch);
      for (int i = 0; i < cycle.settle_cycles; ++i) {
        seed_ffs(sim, state, outs, active_batch, active_ffs);
        eval(active_batch);
      }
    }
    if (cycle.sample_outputs) {
      const size_t index = sample_index++;
      if constexpr (can_stop) {
        if (on_sample(index, state.current_values())) {
          return;
        }
      } else {
        on_sample(index, state.current_values());
      }
    }
    {
      const std::vector<uint64_t>& nv = state.current_values();
      std::vector<uint64_t>& prev = state.prev_values;
      for (uint32_t net : held) {
        prev[net] = nv[net];
      }
    }
    state.settled = true;
  }
}

// run_cycles over a TestVector: its cycles, or one sampled, fault-active cycle
// of its inputs when it has none.
template <typename OnSample>
void for_each_sample(const BitParallelSim& sim, const CompiledSimGraph& cg,
                     const TestVector& vec, const FaultBatch& batch,
                     OnSample&& on_sample) {
  if (vec.cycles.empty()) {
    const CycleView only{&vec.inputs, true, 0, true};
    run_cycles(sim, cg, vec.initial_ff_state, 1, [&](size_t) { return only; },
               batch, on_sample);
    return;
  }
  run_cycles(sim, cg, vec.initial_ff_state, vec.cycles.size(),
             [&](size_t c) { return view_of(vec.cycles[c]); }, batch, on_sample);
}

// run_cycles over a two-frame transition test: the launch cycle (v1's inputs,
// fault inactive) and the capture cycle (v2's inputs, fault active), both
// sampled, from the all-zero flop state (v1's and v2's own cycles and flop
// states play no part).
template <typename OnSample>
void for_each_transition_sample(const BitParallelSim& sim, const CompiledSimGraph& cg,
                                const TestVector& v1, const TestVector& v2,
                                const FaultBatch& batch, OnSample&& on_sample) {
  static const std::map<uint32_t, bool> kNoFlopState;
  const CycleView frames[2] = {{&v1.inputs, true, 0, false}, {&v2.inputs, true, 0, true}};
  run_cycles(sim, cg, kNoFlopState, 2, [&](size_t c) { return frames[c]; }, batch,
             on_sample);
}

}  // namespace

uint64_t BitParallelSim::simulate_batch(const CompiledSimGraph& cg,
                                        const TestVector& vec,
                                        const FaultBatch& batch) const {
  // Fold detection over cg.observable as each sample cycle completes, instead
  // of copying the net vector into a samples buffer only to read that subset.
  uint64_t detected = 0ULL;
  for_each_sample(*this, cg, vec, batch,
                  [&](size_t, const std::vector<uint64_t>& nv) {
                    for (int obs : cg.observable) {
                      const uint64_t word = nv[obs];
                      const uint64_t golden = (word & 1ULL) ? ~0ULL : 0ULL;
                      detected |= word ^ golden;
                    }
                  });
  return detected & batch.mask;
}

uint64_t BitParallelSim::simulate_batch_observed(
    const CompiledSimGraph& cg, const TestVector& vec, const FaultBatch& batch,
    const std::vector<uint32_t>& observe, std::array<int32_t, 64>& first_sample,
    bool early_exit, std::vector<std::vector<bool>>* lane0) const {
  first_sample.fill(-1);
  uint64_t detected = 0ULL;
  for_each_sample(
      *this, cg, vec, batch, [&](size_t index, const std::vector<uint64_t>& nv) {
        uint64_t diff = 0ULL;
        for (uint32_t obs : observe) {
          const uint64_t word = nv[obs];
          diff |= word ^ ((word & 1ULL) ? ~0ULL : 0ULL);
        }
        if (lane0 != nullptr) {
          std::vector<bool> values;
          values.reserve(observe.size());
          for (uint32_t obs : observe) {
            values.push_back((nv[obs] & 1ULL) != 0);
          }
          lane0->push_back(std::move(values));
        }
        const uint64_t fresh = diff & batch.mask & ~detected;
        if (fresh != 0ULL) {
          for (int lane = 1; lane < 64; ++lane) {
            if ((fresh >> lane) & 1ULL) {
              first_sample[static_cast<size_t>(lane)] =
                  static_cast<int32_t>(index);
            }
          }
          detected |= fresh;
        }
        return early_exit && detected == batch.mask;
      });
  return detected;
}

std::vector<std::vector<uint64_t>> BitParallelSim::simulate_batch_samples(
    const CompiledSimGraph& cg, const TestVector& vec,
    const FaultBatch& batch) const {
  std::vector<std::vector<uint64_t>> samples;
  for_each_sample(*this, cg, vec, batch,
                  [&](size_t, const std::vector<uint64_t>& nv) {
                    samples.push_back(nv);
                  });
  return samples;
}

BitParallelSim::FaultFreePrefix BitParallelSim::fault_free_prefix(
    const CompiledSimGraph& cg, const TestVector& vec) const {
  FaultFreePrefix prefix;
  size_t inactive = 0;
  while (inactive < vec.cycles.size() && !vec.cycles[inactive].fault_active) {
    ++inactive;
  }
  if (inactive == 0) {
    return prefix;  // nothing every batch shares: each runs whole
  }
  const FaultBatch no_faults;
  run_cycles(*this, cg, vec.initial_ff_state, inactive,
             [&](size_t c) { return view_of(vec.cycles[c]); }, no_faults,
             [&](size_t, const std::vector<uint64_t>& nv) {
               prefix.samples.push_back(nv);
             });
  prefix.state = thread_state();
  prefix.cycles = inactive;
  return prefix;
}

std::vector<std::vector<uint64_t>> BitParallelSim::simulate_batch_samples_after(
    const CompiledSimGraph& cg, const TestVector& vec, const FaultFreePrefix& prefix,
    const FaultBatch& batch, const std::vector<uint32_t>& nets) const {
  if (prefix.cycles == 0) {
    return simulate_batch_samples(cg, vec, batch, nets);
  }
  for (uint32_t net : nets) {
    if (net >= static_cast<uint32_t>(cg.net_count)) {
      throw std::runtime_error("sampled net index out of range");
    }
  }
  const auto pick = [&](const std::vector<uint64_t>& nv) {
    std::vector<uint64_t> words;
    words.reserve(nets.size());
    for (uint32_t net : nets) {
      words.push_back(nv[net]);
    }
    return words;
  };
  std::vector<std::vector<uint64_t>> samples;
  for (const std::vector<uint64_t>& nv : prefix.samples) {
    samples.push_back(pick(nv));
  }
  run_cycles(*this, cg, vec.initial_ff_state, vec.cycles.size(),
             [&](size_t c) { return view_of(vec.cycles[c]); }, batch,
             [&](size_t, const std::vector<uint64_t>& nv) {
               samples.push_back(pick(nv));
             },
             &prefix);
  return samples;
}

std::vector<std::vector<uint64_t>> BitParallelSim::simulate_batch_samples(
    const CompiledSimGraph& cg, const TestVector& vec, const FaultBatch& batch,
    const std::vector<uint32_t>& nets) const {
  for (uint32_t net : nets) {
    if (net >= static_cast<uint32_t>(cg.net_count)) {
      throw std::runtime_error("sampled net index out of range");
    }
  }
  std::vector<std::vector<uint64_t>> samples;
  for_each_sample(*this, cg, vec, batch,
                  [&](size_t, const std::vector<uint64_t>& nv) {
                    std::vector<uint64_t> words;
                    words.reserve(nets.size());
                    for (uint32_t net : nets) {
                      words.push_back(nv[net]);
                    }
                    samples.push_back(std::move(words));
                  });
  return samples;
}

bool BitParallelSim::simulate_transition_single_fault(const CompiledSimGraph& cg,
                                                       const TestVector& v1,
                                                       const TestVector& v2,
                                                       const CompactFault& fault) const {
  if (fault.exclusion != FaultExclusion::NONE) {
    return false;
  }

  FaultBatch batch;
  CompactFault f = fault;
  f.bit = 1;
  f.sa_mask = 1ULL << 1;
  batch.faults[0] = f;
  batch.size = 1;
  batch.mask = f.sa_mask;

  // Transition check: bit 0 (good machine) must have made the required
  // transition; detection: bit 1 differs from bit 0 at any observable in the
  // capture frame.
  const bool pre_val = (fault.type == FaultType::SA0) ? false : true;
  const bool post_val = (fault.type == FaultType::SA0) ? true : false;
  bool launched = false;
  bool detected = false;
  for_each_transition_sample(*this, cg, v1, v2, batch,
                  [&](size_t index, const std::vector<uint64_t>& nv) {
                    const bool good = (nv.at(f.net_index) & 1ULL) != 0;
                    if (index == 0) {
                      launched = good == pre_val;
                      return;
                    }
                    if (!launched || good != post_val) {
                      return;
                    }
                    for (int obs : cg.observable) {
                      const uint64_t word = nv.at(obs);
                      const uint64_t golden = (word & 1ULL) ? ~0ULL : 0ULL;
                      if ((word ^ golden) & batch.mask) {
                        detected = true;
                        return;
                      }
                    }
                  });
  return detected;
}

uint64_t BitParallelSim::simulate_transition_batch(const CompiledSimGraph& cg,
                                                   const TestVector& v1,
                                                   const TestVector& v2,
                                                   const FaultBatch& batch) const {
  uint64_t qualified = 0ULL;
  uint64_t propagated = 0ULL;
  for_each_transition_sample(*this, cg, v1, v2, batch,
                  [&](size_t index, const std::vector<uint64_t>& nv) {
                    if (index == 0) {
                      // Transition qualification: the good machine (bit 0) at
                      // each lane's fault net must hold the pre-transition
                      // value in the init frame. The init frame has the fault
                      // inactive, so every lane equals the golden value there.
                      // STR(SA0) pre=0, STF(SA1) pre=1.
                      for (int i = 0; i < batch.size; ++i) {
                        const CompactFault& f = batch.faults[i];
                        const bool init_good = (nv[f.net_index] & 1ULL) != 0;
                        if (init_good == (f.type == FaultType::SA1)) {
                          qualified |= f.sa_mask;
                        }
                      }
                    } else {
                      // Capture-frame stuck-at propagation: any observable lane
                      // that differs from the golden (bit 0) value.
                      for (int obs : cg.observable) {
                        const uint64_t word = nv[obs];
                        const uint64_t golden = (word & 1ULL) ? ~0ULL : 0ULL;
                        propagated |= word ^ golden;
                      }
                    }
                  });
  return propagated & batch.mask & qualified;
}

}  // namespace faultflow
