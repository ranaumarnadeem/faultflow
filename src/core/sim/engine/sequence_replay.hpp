#pragma once

#include <cstdint>
#include <vector>

#include "fault/effect/fault_batch.hpp"
#include "ir/compiled_graph/compiled_graph.hpp"
#include "sim/state/sim_state.hpp"
#include "sim/state/test_vector.hpp"

namespace faultflow {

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
  std::vector<std::vector<uint32_t>> nets_;
  // extra_[t]: the gates nets_[t] depend on beyond control_nodes and shift_nodes.
  std::vector<std::vector<uint32_t>> extra_;
  std::vector<uint32_t> rest_;  // the gates not in control_nodes
  std::vector<uint32_t> held_;  // the nets an edge reads as they were before it
  size_t first_ = 0;            // the first cycle with the fault active
  SimState state_;              // after the cycles before it
  Samples samples_;             // theirs
};

}  // namespace faultflow
