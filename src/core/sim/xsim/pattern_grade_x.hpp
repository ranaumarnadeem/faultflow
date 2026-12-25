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

// The positions in `inputs` (Yosys net ids of primary inputs) whose value `vector` needs
// to definitely detect every one of `faults` (stuck-at): with any values on the others it
// still does. Every position when it doesn't as it is, or for a graph without
// CompiledSimGraph::gate_depth. Three-valued, so it may name an input a two-valued check
// of both its values would let go.
std::vector<uint32_t> needed_inputs(const CompiledSimGraph& cg,
                                    const std::vector<CompactFault>& faults,
                                    const TestVector& vector, const std::vector<int>& inputs);

// A capture-frame input and the net whose launch-frame value it takes (Yosys net ids): on
// a scan view launching on capture, a flop's pseudo-input and its pseudo-output.
struct CaptureSource {
  int input;
  int net;
};

// needed_inputs for transition faults: `launch` is the launch frame, and the capture frame
// follows from it, an input without a source holding its launch value. So an input can be
// needed for the capture's sake alone.
std::vector<uint32_t> needed_launch_inputs(const CompiledSimGraph& cg,
                                           const std::vector<CompactFault>& faults,
                                           const TestVector& launch,
                                           const std::vector<int>& inputs,
                                           const std::vector<CaptureSource>& sources);

}  // namespace faultflow
