#include "sim/engine/sequence_replay.hpp"

#include <algorithm>
#include <stdexcept>
#include <utility>

#include "sim/engine/bit_parallel_sim.hpp"
#include "sim/gate_eval.hpp"

namespace faultflow {
namespace {

void inject(std::vector<uint64_t>& nv, const CompactFault& f) {
  if (f.type == FaultType::SA0) {
    nv[f.net_index] &= ~f.sa_mask;
  } else {
    nv[f.net_index] |= f.sa_mask;
  }
}

// Evaluates `nodes` in their order, each output with its faults of `batch` on.
void evaluate(const CompiledSimGraph& cg, const std::vector<uint32_t>& nodes,
              const FaultBatch& batch, SimState& state) {
  std::vector<uint64_t>& nv = state.current_values();
  thread_local std::vector<uint64_t> tls_in(6);
  std::vector<uint64_t>& in = tls_in;
  for (uint32_t i : nodes) {
    const SimNode& n = cg.nodes[i];
    const uint32_t slots[6] = {n.in0, n.in1, n.in2, n.in3, n.in4, n.in5};
    for (size_t k = 0; k < 6; ++k) {
      in[k] = slots[k] == UNUSED_INPUT ? 0ULL : nv[slots[k]];
    }
    if (n.type == GateType::CONST0) {
      nv[n.out] = 0ULL;
    } else if (n.type == GateType::CONST1) {
      nv[n.out] = ~0ULL;
    } else if (is_icg(n.type)) {
      nv[n.out] = eval_icg(n.type, in[0], in[1] | in[2], state.latches[n.out]);
    } else {
      nv[n.out] = eval_gate(n.type, in);
    }
    if (state.fault_present[n.out]) {
      for (int f = 0; f < batch.size; ++f) {
        if (batch.faults[f].net_index == n.out) {
          inject(nv, batch.faults[f]);
        }
      }
    }
  }
}

// Whether every scan flop takes its scan input, in every lane.
bool all_shifting(const CompiledSimGraph& cg, const std::vector<uint64_t>& nv) {
  return std::all_of(cg.ff_nodes.begin(), cg.ff_nodes.end(), [&](int node) {
    const SimNode& n = cg.nodes[static_cast<size_t>(node)];
    const CompiledFFConfig& cfg = cg.ff_configs[n.ff_cfg];
    if (!cfg.has_scan || n.in4 == UNUSED_INPUT || n.in5 == UNUSED_INPUT) {
      return true;  // not a scan flop: shift_nodes has its data
    }
    const uint64_t off =
        cfg.scan_enable_polarity == Polarity::ACTIVE_HIGH ? 0ULL : ~0ULL;
    return nv[n.in5] == ~off;
  });
}

}  // namespace

ReplayPlan::ReplayPlan(const CompiledSimGraph& cg, const TestVector& vec,
                       std::vector<std::vector<uint32_t>> sampled_nets)
    : nets(std::move(sampled_nets)) {
  const auto sampled =
      std::count_if(vec.cycles.begin(), vec.cycles.end(),
                    [](const TestCycle& cycle) { return cycle.sample_outputs; });
  if (static_cast<size_t>(sampled) != nets.size()) {
    throw std::invalid_argument("SequenceReplay: one list of nets per sampled cycle");
  }
  for (const auto& list : nets) {
    for (uint32_t net : list) {
      if (net >= static_cast<uint32_t>(cg.net_count)) {
        throw std::invalid_argument("SequenceReplay: sampled net out of range");
      }
    }
  }
  if (!cg.ordered) {
    return;  // the whole design is evaluated
  }

  std::vector<uint8_t> known(cg.nodes.size(), 0);
  for (uint32_t i : cg.control_nodes) {
    known[i] = 1;
  }
  for (uint32_t i = 0; i < cg.nodes.size(); ++i) {
    const GateType type = cg.nodes[i].type;
    if (!known[i] && type != GateType::DFF && type != GateType::INPUT) {
      rest.push_back(i);
    }
  }
  for (uint32_t i : cg.shift_nodes) {
    known[i] = 1;
  }
  for (size_t t = 0; t < nets.size(); ++t) {
    if (t > 0 && nets[t] == nets[t - 1]) {
      extra.push_back(extra.back());
      continue;
    }
    std::vector<uint8_t> seen = known;
    extra.push_back(fanin_nodes(cg, nets[t], seen));
  }
  for (int node : cg.ff_nodes) {
    const SimNode& n = cg.nodes[static_cast<size_t>(node)];
    for (uint32_t in : {n.in0, n.in1, n.in2, n.in4, n.in5}) {
      if (in != UNUSED_INPUT) {
        held.push_back(in);
      }
    }
  }
  while (first_active < vec.cycles.size() && !vec.cycles[first_active].fault_active) {
    ++first_active;
  }
}

SequenceReplay::SequenceReplay(const CompiledSimGraph& cg, const TestVector& vec,
                               std::vector<std::vector<uint32_t>> nets)
    : cg_(cg), vec_(vec), plan_(cg, vec, std::move(nets)) {
  if (!cg.ordered || cg.x_mode) {
    return;  // run() evaluates the whole design
  }
  state_.init(cg.net_count, 1, static_cast<int>(cg.ff_configs.size()));
  for (const auto& [idx, value] : vec.initial_ff_state) {
    if (idx < state_.initial_ff_state.size()) {
      state_.initial_ff_state[idx] = value ? ~0ULL : 0ULL;
    }
  }
  state_.reset_ff_states();
  if (!cg.stateless) {
    state_.latches.assign(static_cast<size_t>(cg.net_count), 0ULL);
  }
  run_cycles(state_, 0, plan_.first_active, FaultBatch{}, samples_);
}

std::vector<std::vector<uint64_t>> SequenceReplay::run(const FaultBatch& batch) const {
  if (!cg_.ordered || cg_.x_mode) {
    const Samples all = BitParallelSim().simulate_batch_samples(cg_, vec_, batch);
    Samples samples(all.size());
    for (size_t t = 0; t < all.size(); ++t) {
      for (uint32_t net : plan_.nets[t]) {
        samples[t].push_back(all[t][net]);
      }
    }
    return samples;
  }
  thread_local SimState state;
  state = state_;  // keeps this thread's capacity
  Samples samples = samples_;
  run_cycles(state, plan_.first_active, vec_.cycles.size(), batch, samples);
  return samples;
}

void SequenceReplay::run_cycles(SimState& state, size_t begin, size_t end,
                                const FaultBatch& batch, Samples& samples) const {
  const BitParallelSim sim;
  const FaultBatch none;
  std::vector<uint64_t>& nv = state.current_values();
  for (size_t c = begin; c < end; ++c) {
    const TestCycle& cycle = vec_.cycles[c];
    const FaultBatch& active = cycle.fault_active ? batch : none;
    for (int f = 0; f < active.size; ++f) {
      state.fault_present[active.faults[f].net_index] = 1;
    }
    const auto seed = [&] {
      for (size_t i = 0; i < cg_.ff_nodes.size(); ++i) {
        nv[cg_.nodes[static_cast<size_t>(cg_.ff_nodes[i])].out] = state.ff_states[i];
      }
      for (int f = 0; f < active.size; ++f) {
        const int driver = cg_.driver_index[active.faults[f].net_index];
        if (driver >= 0 &&
            cg_.nodes[static_cast<size_t>(driver)].type == GateType::DFF) {
          inject(nv, active.faults[f]);
        }
      }
    };

    sim.broadcast_cycle_inputs(state, cg_, cycle);
    for (int f = 0; f < active.size; ++f) {
      inject(nv, active.faults[f]);
    }
    seed();
    if (!cg_.stateless) {
      evaluate(cg_, cg_.control_nodes, active, state);
      if (!state.settled) {
        // The first edge latches what this pass gives: no cycle settled before it.
        evaluate(cg_, plan_.rest, active, state);
      }
      sim.update_ff_states(state, cg_);
    }
    // After the edge (and again for each settle cycle): what the next edge latches, and
    // what is sampled here.
    const bool next = c + 1 < vec_.cycles.size();
    for (int pass = 0; pass <= cycle.settle_cycles; ++pass) {
      seed();
      evaluate(cg_, cg_.control_nodes, active, state);
      if (next && !all_shifting(cg_, nv)) {
        evaluate(cg_, plan_.rest, active, state);
        continue;
      }
      evaluate(cg_, cg_.shift_nodes, active, state);
      if (cycle.sample_outputs) {
        evaluate(cg_, plan_.extra[samples.size()], active, state);
      }
    }
    for (int f = 0; f < active.size; ++f) {
      state.fault_present[active.faults[f].net_index] = 0;
    }
    if (cycle.sample_outputs) {
      const std::vector<uint32_t>& nets = plan_.nets[samples.size()];
      std::vector<uint64_t> words;
      words.reserve(nets.size());
      for (uint32_t net : nets) {
        words.push_back(nv[net]);
      }
      samples.push_back(std::move(words));
    }
    for (uint32_t net : plan_.held) {
      state.prev_values[net] = nv[net];
    }
    state.settled = true;
  }
}

}  // namespace faultflow
