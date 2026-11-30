#pragma once

#include <array>
#include <cstdint>
#include <vector>

#include "fault/effect/fault_batch.hpp"
#include "fault/effect/compact_fault.hpp"
#include "ir/compiled_graph/compiled_graph.hpp"
#include "sim/state/sim_state.hpp"
#include "sim/state/test_vector.hpp"

namespace faultflow {

class BitParallelSim {
 public:
  void broadcast_inputs(SimState& state, const CompiledSimGraph& cg,
                        const TestVector& vec) const;

  void broadcast_cycle_inputs(SimState& state, const CompiledSimGraph& cg,
                              const TestCycle& cycle) const;

  void evaluate_combinational(SimState& state, const CompiledSimGraph& cg,
                              const FaultBatch& batch) const;

  void inject_faults(std::vector<uint64_t>& nv, const FaultBatch& batch,
                     uint32_t net_index) const;

  uint64_t check_observation(const SimState& state, const CompiledSimGraph& cg,
                             const FaultBatch& batch) const;

  bool simulate_single_fault(const CompiledSimGraph& cg, const TestVector& vec,
                             const CompactFault& fault) const;

  uint64_t simulate_batch(const CompiledSimGraph& cg, const TestVector& vec,
                          const FaultBatch& batch) const;

  std::vector<std::vector<uint64_t>> simulate_batch_samples(
      const CompiledSimGraph& cg, const TestVector& vec,
      const FaultBatch& batch) const;

  // simulate_batch_samples keeping only `nets` (compiled net indices) of each
  // sampled cycle: samples[t][i] is nets[i]'s word at the t-th sampled cycle.
  std::vector<std::vector<uint64_t>> simulate_batch_samples(
      const CompiledSimGraph& cg, const TestVector& vec, const FaultBatch& batch,
      const std::vector<uint32_t>& nets) const;

  // The leading cycles of `vec` in which no fault is active (fault_active false)
  // run the same for every batch: no lane differs from lane 0 there. A
  // FaultFreePrefix is that run done once -- the state after its `cycles`
  // cycles, and every net's word at each of its sampled cycles -- for any
  // number of batches to continue from. A vector without cycles has none.
  struct FaultFreePrefix {
    size_t cycles = 0;
    SimState state;
    std::vector<std::vector<uint64_t>> samples;  // full net words per sample
  };
  FaultFreePrefix fault_free_prefix(const CompiledSimGraph& cg,
                                    const TestVector& vec) const;

  // simulate_batch_samples(cg, vec, batch, nets), continuing from `prefix`
  // (made by fault_free_prefix for this graph and vector): the same samples.
  std::vector<std::vector<uint64_t>> simulate_batch_samples_after(
      const CompiledSimGraph& cg, const TestVector& vec, const FaultFreePrefix& prefix,
      const FaultBatch& batch, const std::vector<uint32_t>& nets) const;

  // simulate_batch's cycle loop, detecting only on `observe` (compiled net
  // indices) at sampled cycles. first_sample[lane] = index, among the sampled
  // cycles, of the first one at which the lane differs from lane 0 on any
  // observed net (-1: never). With early_exit the run stops once every lane in
  // batch.mask is detected, which changes neither result. When lane0 is given,
  // lane 0's observed values at each sampled cycle run are appended to it.
  // Returns the detected-lane mask.
  uint64_t simulate_batch_observed(const CompiledSimGraph& cg, const TestVector& vec,
                                   const FaultBatch& batch,
                                   const std::vector<uint32_t>& observe,
                                   std::array<int32_t, 64>& first_sample,
                                   bool early_exit = true,
                                   std::vector<std::vector<bool>>* lane0 = nullptr) const;

  void seed_ff_outputs(SimState& state, const CompiledSimGraph& cg,
                       const FaultBatch& batch) const;

  void update_ff_states(SimState& state, const CompiledSimGraph& cg) const;

  // Two-frame transition detection. Mirrors simulate_transition_fault (golden oracle).
  bool simulate_transition_single_fault(const CompiledSimGraph& cg, const TestVector& v1,
                                         const TestVector& v2,
                                         const CompactFault& fault) const;

  // Batched two-frame transition fault simulation over a launch/capture pair.
  // Returns the detected-lane mask (bit per lane, like simulate_batch): a lane
  // is detected iff the capture-frame stuck-at propagates to an observable AND
  // the good machine made the required transition at that lane's fault net.
  uint64_t simulate_transition_batch(const CompiledSimGraph& cg, const TestVector& v1,
                                     const TestVector& v2,
                                     const FaultBatch& batch) const;
};

}  // namespace faultflow
