#pragma once

#include <cstdint>
#include <set>
#include <vector>

#include "fault/effect/compact_fault.hpp"
#include "ir/compiled_graph/compiled_graph.hpp"
#include "sim/engine/pattern_grade.hpp"
#include "sim/state/test_vector.hpp"

namespace faultflow {

// Per fault, vector indices or kNotDetected: the first definite detection, and the first
// possible one if it comes before that.
struct XFirstDetections {
  std::vector<uint32_t> definite;
  std::vector<uint32_t> possible;
};

// first_detections on the X engine: flops and latches powered up X, and the inputs `unknown`
// (Yosys net ids) X in every capture vector, in each cycle of a sequential one (with a
// launch, in the capture frame only). Definite and possible are BitParallelSimX's,
// which grades the graphs without CompiledSimGraph::gate_depth.
XFirstDetections first_detections_x(const CompiledSimGraph& cg,
                                    const std::vector<CompactFault>& faults,
                                    const std::vector<TestVector>& capture,
                                    const std::vector<TestVector>& launch,
                                    const std::set<int>& unknown, int sim_threads);

}  // namespace faultflow
