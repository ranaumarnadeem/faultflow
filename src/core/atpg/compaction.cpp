#include "atpg/compaction.hpp"

#include <atomic>
#include <limits>
#include <stdexcept>

#include "common/threads.hpp"
#include "db/sqlite_store.hpp"
#include "fault/effect/compact_fault.hpp"
#include "ir/compiled_graph/graph_cache.hpp"
#include "ir/parsed_graph/parsed_graph.hpp"
#include "sim/engine/pattern_grade.hpp"
#include "sim/state/test_vector.hpp"
#include "sim/xsim/pattern_grade_x.hpp"

namespace faultflow::atpg {
namespace {

TestVector build_vector(const ParsedGraph& parsed,
                        const std::map<std::string, bool>& values,
                        const std::vector<std::string>& input_order) {
  TestVector vec;
  for (const auto& name : input_order) {
    const auto it = values.find(name);
    // Unassigned PI = don't-care = 0, the value the applied test actually drives.
    // ATPG leaves PIs unobserved by the target fault unassigned (e.g. a core's irq
    // bus), and the compaction X-extraction probes by dropping PIs; both rely on
    // missing == 0 (matching the dense-cube fill and the stored pattern), so treat
    // it as 0 rather than aborting the whole campaign with "missing PI in vector".
    vec.inputs[parsed.net_id_by_name(name)] =
        (it != values.end()) ? it->second : false;
  }
  return vec;
}

std::vector<CompactFault> faults_of(const std::vector<FaultTarget>& targets) {
  std::vector<CompactFault> faults(targets.size());
  for (size_t i = 0; i < targets.size(); ++i) {
    faults[i].net_index = targets[i].net_index;
    faults[i].type = targets[i].type;
  }
  return faults;
}

// The ids of the targets one vector (or launch/capture pair) detects, in their order.
std::vector<int64_t> detected_targets(const CompiledSimGraph& cg,
                                      const std::vector<FaultTarget>& targets,
                                      const TestVector& capture,
                                      const std::vector<TestVector>& launch) {
  const std::vector<uint32_t> first =
      first_detections(cg, faults_of(targets), {capture}, launch, 1);
  std::vector<int64_t> detected;
  for (size_t i = 0; i < targets.size(); ++i) {
    if (first[i] != kNotDetected) {
      detected.push_back(targets[i].fault_id);
    }
  }
  return detected;
}

// detected_targets on the X engine, the inputs `unknown` X in the (capture) vector.
XDetections detected_targets_x(const CompiledSimGraph& cg,
                               const std::vector<FaultTarget>& targets,
                               const TestVector& capture,
                               const std::vector<TestVector>& launch,
                               const std::set<int>& unknown) {
  const XFirstDetections first =
      first_detections_x(cg, faults_of(targets), {capture}, launch, unknown, 1);
  XDetections out;
  for (size_t i = 0; i < targets.size(); ++i) {
    if (first.definite[i] != kNotDetected) {
      out.definite.push_back(targets[i].fault_id);
    } else if (first.possible[i] != kNotDetected) {
      out.possible.push_back(targets[i].fault_id);
    }
  }
  return out;
}

std::vector<FaultTarget> targets_from_records(
    const std::vector<int64_t>& fault_ids,
    const std::map<int64_t, db::FaultRecord>& records) {
  std::vector<FaultTarget> targets;
  targets.reserve(fault_ids.size());
  for (int64_t fault_id : fault_ids) {
    const auto it = records.find(fault_id);
    if (it == records.end()) {
      throw std::runtime_error("fault not found: " + std::to_string(fault_id));
    }
    const db::FaultRecord& rec = it->second;
    // Status-agnostic on purpose: only skip faults that are not real simulation
    // targets (excluded or collapsed). The shared hot-path loader additionally
    // skips status != UNDETECTED, which would drop every detected fault here.
    if (rec.exclusion != FaultExclusion::NONE ||
        rec.collapsed_into != std::numeric_limits<uint32_t>::max()) {
      continue;
    }
    targets.push_back({fault_id, rec.compiled_net_index, rec.type});
  }
  return targets;
}

}  // namespace

std::vector<int64_t> detect_with_vector(
    const std::string& json_path, const std::string& cell_map_path,
    const std::map<std::string, bool>& vector,
    const std::vector<std::string>& input_order,
    const std::vector<FaultTarget>& targets,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances) {
  if (targets.empty()) {
    return {};
  }
  const CachedGraph& ctx =
      load_cached_graph(json_path, cell_map_path, unsupported_policy,
                        blackbox_instances);
  return detected_targets(ctx.cg, targets, build_vector(ctx.parsed, vector, input_order),
                          {});
}

XDetections detect_with_vector_x(const std::string& json_path,
                                 const std::string& cell_map_path,
                                 const std::map<std::string, bool>& vector,
                                 const std::vector<std::string>& input_order,
                                 const std::vector<FaultTarget>& targets,
                                 const std::string& unsupported_policy,
                                 const std::vector<std::string>& blackbox_instances) {
  if (targets.empty()) {
    return {};
  }
  const CachedGraph& ctx =
      load_cached_graph(json_path, cell_map_path, unsupported_policy, blackbox_instances);
  return detected_targets_x(ctx.cg, targets, build_vector(ctx.parsed, vector, input_order),
                            {}, {});
}

std::vector<std::vector<uint32_t>> needed_inputs(
    const std::string& json_path, const std::string& cell_map_path,
    const std::vector<std::string>& patterns, const std::vector<std::string>& input_order,
    const std::vector<std::vector<FaultTarget>>& targets,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances, int threads,
    const std::optional<std::map<std::string, std::string>>& capture_from) {
  if (targets.size() != patterns.size()) {
    throw std::invalid_argument("needed_inputs: one target list per pattern");
  }
  for (const std::string& pattern : patterns) {
    if (pattern.size() != input_order.size()) {
      throw std::invalid_argument("needed_inputs: a pattern doesn't fit the inputs");
    }
  }
  std::vector<std::vector<uint32_t>> needed(patterns.size());
  if (patterns.empty()) {
    return needed;
  }
  const CachedGraph& ctx =
      load_cached_graph(json_path, cell_map_path, unsupported_policy, blackbox_instances);
  std::vector<int> inputs;
  inputs.reserve(input_order.size());
  for (const std::string& name : input_order) {
    inputs.push_back(ctx.parsed.net_id_by_name(name));
  }
  std::vector<CaptureSource> sources;
  if (capture_from) {
    for (const auto& [input, net] : *capture_from) {
      sources.push_back({ctx.parsed.net_id_by_name(input), ctx.parsed.net_id_by_name(net)});
    }
  }
  // Vectors differ widely in cost, so each thread takes the next one left.
  std::atomic<size_t> next{0};
  const int workers = effective_sim_threads(threads);
  parallel_ranges(workers, workers, [&](int) {
    for (size_t v = next++; v < patterns.size(); v = next++) {
      TestVector vector;
      for (size_t i = 0; i < inputs.size(); ++i) {
        vector.inputs[inputs[i]] = patterns[v][i] == '1';
      }
      const std::vector<CompactFault> faults = faults_of(targets[v]);
      needed[v] = capture_from
                      ? needed_launch_inputs(ctx.cg, faults, vector, inputs, sources)
                      : faultflow::needed_inputs(ctx.cg, faults, vector, inputs);
    }
  });
  return needed;
}

std::vector<int64_t> detect_with_pair(
    const std::string& json_path, const std::string& cell_map_path,
    const std::map<std::string, bool>& launch,
    const std::map<std::string, bool>& capture,
    const std::vector<std::string>& input_order,
    const std::vector<FaultTarget>& targets,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances) {
  if (targets.empty()) {
    return {};
  }
  const CachedGraph& ctx =
      load_cached_graph(json_path, cell_map_path, unsupported_policy,
                        blackbox_instances);
  return detected_targets(ctx.cg, targets, build_vector(ctx.parsed, capture, input_order),
                          {build_vector(ctx.parsed, launch, input_order)});
}

XDetections detect_with_pair_x(const std::string& json_path,
                               const std::string& cell_map_path,
                               const std::map<std::string, bool>& launch,
                               const std::map<std::string, bool>& capture,
                               const std::vector<std::string>& input_order,
                               const std::vector<FaultTarget>& targets,
                               const std::string& unsupported_policy,
                               const std::vector<std::string>& blackbox_instances,
                               const std::vector<std::string>& capture_unknown) {
  if (targets.empty()) {
    return {};
  }
  const CachedGraph& ctx =
      load_cached_graph(json_path, cell_map_path, unsupported_policy, blackbox_instances);
  std::set<int> unknown;
  for (const std::string& name : capture_unknown) {
    unknown.insert(ctx.parsed.net_id_by_name(name));
  }
  return detected_targets_x(ctx.cg, targets, build_vector(ctx.parsed, capture, input_order),
                            {build_vector(ctx.parsed, launch, input_order)}, unknown);
}

std::vector<int64_t> detect_with_vector_unfiltered(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, const std::map<std::string, bool>& vector,
    const std::vector<std::string>& input_order,
    const std::vector<int64_t>& fault_ids,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances) {
  if (fault_ids.empty()) {
    return {};
  }
  // One batched query (matches db::load_faults usage in progressive_atpg.cpp).
  // A single call is fine here; a caller looping over many vectors against
  // the same (or shrinking) fault set should preload targets once and call
  // detect_with_vector directly instead (see FaultTarget's docstring).
  return detect_with_vector(
      json_path, cell_map_path, vector, input_order,
      targets_from_records(fault_ids, db::load_faults(db_path, fault_ids)),
      unsupported_policy, blackbox_instances);
}

std::vector<int64_t> detect_with_pair_unfiltered(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, const std::map<std::string, bool>& launch,
    const std::map<std::string, bool>& capture,
    const std::vector<std::string>& input_order,
    const std::vector<int64_t>& fault_ids,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances) {
  if (fault_ids.empty()) {
    return {};
  }
  return detect_with_pair(
      json_path, cell_map_path, launch, capture, input_order,
      targets_from_records(fault_ids, db::load_faults(db_path, fault_ids)),
      unsupported_policy, blackbox_instances);
}

}  // namespace faultflow::atpg
