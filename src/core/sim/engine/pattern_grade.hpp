#pragma once

#include <cstdint>
#include <vector>

#include "fault/effect/compact_fault.hpp"
#include "ir/compiled_graph/compiled_graph.hpp"
#include "sim/state/test_vector.hpp"

namespace faultflow {

constexpr uint32_t kNotDetected = UINT32_MAX;

// The least a thread is started for: below this a thread costs more than it saves.
constexpr size_t kFaultsPerThread = 2048;

// For each fault, the index of the first vector of `capture` that detects it, or
// kNotDetected. With `launch` (empty, or one vector per capture) the faults are
// transition faults, each launch/capture pair a two-frame test.
//
// A graph with CompiledSimGraph::gate_depth is graded 64 vectors a word, following each
// fault only through the gates its difference reaches; any other one 63 faults a word by
// BitParallelSim, which evaluates the whole design per word. Both give the same result,
// and so does any `sim_threads` (0: one per hardware thread).
std::vector<uint32_t> first_detections(const CompiledSimGraph& cg,
                                       const std::vector<CompactFault>& faults,
                                       const std::vector<TestVector>& capture,
                                       const std::vector<TestVector>& launch,
                                       int sim_threads);

}  // namespace faultflow
