#pragma once

#include <cstdint>
#include <vector>

#include "fault/effect/fault_batch.hpp"
#include "ir/compiled_graph/compiled_graph.hpp"
#include "sim/state/sim_state.hpp"
#include "sim/state/test_vector.hpp"

namespace faultflow {

// What a replay of `vec` evaluates on an ordered graph, reading nets[t] at the t-th sampled
// cycle.
struct ReplayPlan {
  ReplayPlan(const CompiledSimGraph& cg, const TestVector& vec,
             std::vector<std::vector<uint32_t>> nets);

  std::vector<std::vector<uint32_t>> nets;
  // extra[t]: the gates nets[t] depend on beyond control_nodes and shift_nodes.
  std::vector<std::vector<uint32_t>> extra;
  std::vector<uint32_t> rest;  // the gates not in control_nodes
  std::vector<uint32_t> held;  // the nets an edge reads as they were before it
  size_t first_active = 0;     // the first cycle with the fault active
};

// BitParallelSim::simulate_batch_samples for a vector of cycles, evaluating in each pass
// only the gates something reads -- most of a scan test's cycles shift, and a shifting
// design's logic isn't read. Before a clock edge that is what the flops' clocks, sets,
// resets and scan enables depend on; after it, what the next edge latches (while every
// scan flop shifts, its scan input alone) and the nets sampled.
//
// The leading cycles with no fault active run once, here; run() continues from them, and
// may be called from several threads at once.
class SequenceReplay {
 public:
  // nets[t]: the nets (compiled indices) to read at the t-th sampled cycle.
  SequenceReplay(const CompiledSimGraph& cg, const TestVector& vec,
                 std::vector<std::vector<uint32_t>> nets);

  // samples[t][i]: the word of nets[t][i].
  std::vector<std::vector<uint64_t>> run(const FaultBatch& batch) const;

 private:
  using Samples = std::vector<std::vector<uint64_t>>;

  void run_cycles(SimState& state, size_t begin, size_t end, const FaultBatch& batch,
                  Samples& samples) const;

  const CompiledSimGraph& cg_;
  const TestVector& vec_;
  ReplayPlan plan_;
  SimState state_;   // after the cycles before plan_.first_active
  Samples samples_;  // theirs
};

}  // namespace faultflow
