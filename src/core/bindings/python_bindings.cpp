#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

#include <algorithm>
#include <map>
#include <set>
#include <stdexcept>
#include <string>
#include <vector>

#include "atpg/compaction.hpp"
#include "atpg/cone.hpp"
#include "atpg/progressive_atpg.hpp"
#include "atpg/sat_atpg.hpp"
#include "common/types.hpp"
#include "db/sqlite_store.hpp"
#include "fault/collapser/fault_collapser.hpp"
#include "fault/enumerator/fault_enumerator.hpp"
#include "ir/compiled_graph/compiled_graph.hpp"
#include "ir/compiled_graph/graph_cache.hpp"
#include "ir/normalized_graph/cell_map.hpp"
#include "ir/normalized_graph/normalized_graph.hpp"
#include "ir/parsed_graph/parsed_graph.hpp"
#include "sim/engine/pattern_grade.hpp"
#include "sim/engine/sequence_grade.hpp"
#include "sim/gate_eval.hpp"
#include "sim/golden_ref/golden_ref_sim.hpp"
#include "sim/state/test_vector.hpp"
#include "sim/xsim/golden_ref_sim_x.hpp"
#include "sim/xsim/pattern_grade_x.hpp"
#include "sim/xsim/sequence_grade_x.hpp"
#include "sim/xsim/sequence_mot_x.hpp"
#include "scan/scan_pattern_sim.hpp"

namespace py = pybind11;

namespace faultflow {
namespace {

std::vector<TestVector> convert_vectors(
    const ParsedGraph& parsed,
    const std::vector<std::map<std::string, bool>>& raw_vectors) {
  std::vector<TestVector> out;
  out.reserve(raw_vectors.size());
  for (const auto& raw : raw_vectors) {
    TestVector tv;
    for (const auto& [name, value] : raw) {
      tv.inputs[parsed.net_id_by_name(name)] = value;
    }
    out.push_back(std::move(tv));
  }
  return out;
}

std::vector<TestVector> convert_vectors_strict(
    const ParsedGraph& parsed,
    const std::vector<std::map<std::string, bool>>& raw_vectors,
    const std::vector<std::string>& input_order) {
  std::vector<TestVector> out;
  out.reserve(raw_vectors.size());
  for (size_t vi = 0; vi < raw_vectors.size(); ++vi) {
    const auto& raw = raw_vectors[vi];
    TestVector tv;
    for (const auto& input : input_order) {
      const auto it = raw.find(input);
      if (it == raw.end()) {
        throw std::runtime_error("vector " + std::to_string(vi + 1) +
                                 ": missing PI " + input);
      }
      tv.inputs[parsed.net_id_by_name(input)] = it->second;
    }
    out.push_back(std::move(tv));
  }
  return out;
}

std::vector<TestVector> convert_sequence_vectors_strict(
    const ParsedGraph& parsed,
    const std::vector<std::vector<std::map<std::string, bool>>>& raw_sequences,
    const std::vector<std::string>& input_order) {
  std::vector<TestVector> out;
  out.reserve(raw_sequences.size());
  for (size_t vi = 0; vi < raw_sequences.size(); ++vi) {
    if (raw_sequences[vi].empty()) {
      throw std::runtime_error("sequence " + std::to_string(vi + 1) +
                               ": empty cycle sequence");
    }
    TestVector tv;
    for (size_t ci = 0; ci < raw_sequences[vi].size(); ++ci) {
      const auto& raw = raw_sequences[vi][ci];
      TestCycle cycle;
      cycle.sample_outputs = ci + 1 == raw_sequences[vi].size();
      for (const auto& input : input_order) {
        const auto it = raw.find(input);
        if (it == raw.end()) {
          throw std::runtime_error("sequence " + std::to_string(vi + 1) +
                                   " cycle " + std::to_string(ci + 1) +
                                   ": missing PI " + input);
        }
        cycle.inputs[parsed.net_id_by_name(input)] = it->second;
      }
      tv.cycles.push_back(std::move(cycle));
    }
    out.push_back(std::move(tv));
  }
  return out;
}

std::vector<std::string> vector_patterns(
    const std::vector<std::map<std::string, bool>>& raw_vectors,
    const std::vector<std::string>& input_order) {
  std::vector<std::string> patterns;
  patterns.reserve(raw_vectors.size());
  for (const auto& raw : raw_vectors) {
    std::string p;
    p.reserve(input_order.size());
    for (const auto& input : input_order) {
      const auto it = raw.find(input);
      p += (it != raw.end() && it->second) ? '1' : '0';
    }
    patterns.push_back(std::move(p));
  }
  return patterns;
}

py::dict summary_to_dict(const db::CoverageSummary& s) {
  py::dict d;
  d["total_raw_faults"] = s.total_raw_faults;
  d["denominator"] = s.denominator;
  d["detected"] = s.detected;
  d["undetected"] = s.undetected;
  d["redundant"] = s.redundant;
  d["collapsed"] = s.collapsed;
  d["excluded_blackbox"] = s.excluded_blackbox;
  d["excluded_clock"] = s.excluded_clock;
  d["excluded_reset"] = s.excluded_reset;
  d["excluded_scan"] = s.excluded_scan;
  d["excluded_scan_internal"] = s.excluded_scan_internal;
  d["excluded_scan_chain"] = s.excluded_scan_chain;
  d["possible"] = s.possible;
  if (s.denominator == 0) {
    d["coverage_percent"] = py::none();
  } else {
    d["coverage_percent"] = s.coverage_percent;
  }
  return d;
}

}  // namespace

py::dict simulate_to_db(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t campaign_id,
    const std::vector<std::map<std::string, bool>>& raw_vectors,
    const std::vector<std::string>& input_order, const std::string& vector_source,
    bool include_clock_faults, bool include_reset_faults, bool collapsing,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances) {
  const CachedGraph& graph = load_cached_graph(
      json_path, cell_map_path, unsupported_policy, blackbox_instances);
  const ParsedGraph& parsed = graph.parsed;
  const NormalizedGraph& ng = graph.ng;
  const CompiledSimGraph& cg = graph.cg;

  EnumeratorOptions options;
  options.include_clock_faults = include_clock_faults;
  options.include_reset_faults = include_reset_faults;
  std::vector<CompactFault> faults = enumerate_faults(ng, cg, options);
  if (collapsing) {
    faults = collapse_primitive_faults(ng, cg, std::move(faults));
  }

  const std::vector<TestVector> vectors = convert_vectors(parsed, raw_vectors);
  std::vector<size_t> active;
  std::vector<CompactFault> graded;
  for (size_t i = 0; i < faults.size(); ++i) {
    faults[i].status = FaultStatus::UNDETECTED;
    if (faults[i].exclusion == FaultExclusion::NONE &&
        faults[i].collapsed_into == UINT32_MAX) {
      active.push_back(i);
      graded.push_back(faults[i]);
    }
  }
  const std::vector<uint32_t> first = first_detections(cg, graded, vectors, {}, 1);
  for (size_t i = 0; i < active.size(); ++i) {
    if (first[i] != kNotDetected) {
      faults[active[i]].status = FaultStatus::DETECTED;
      faults[active[i]].detected_by_vector = first[i] + 1;
    }
  }

  db::init_database(db_path);
  const int64_t run_id = db::start_run(
      db_path, campaign_id, vector_source, static_cast<int64_t>(vectors.size()));
  db::write_vectors(db_path, campaign_id, run_id, vector_source,
                    vector_patterns(raw_vectors, input_order));
  db::write_faults(db_path, campaign_id, run_id, ng, cg, faults);
  const db::CoverageSummary summary = db::summarize(db_path, campaign_id);
  db::complete_run(db_path, run_id, summary.coverage_percent);
  py::dict result = summary_to_dict(summary);
  result["run_id"] = run_id;
  return result;
}

std::vector<std::map<std::string, bool>> fault_free_outputs(
    const std::string& json_path, const std::string& cell_map_path,
    const std::vector<std::map<std::string, bool>>& raw_vectors,
    const std::vector<std::string>& input_order,
    const std::vector<std::string>& output_order,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances) {
  const CachedGraph& graph = load_cached_graph(
      json_path, cell_map_path, unsupported_policy, blackbox_instances);
  const ParsedGraph& parsed = graph.parsed;
  const CompiledSimGraph& cg = graph.cg;
  const std::vector<TestVector> vectors =
      convert_vectors_strict(parsed, raw_vectors, input_order);

  GoldenRefSim ref;
  std::vector<std::map<std::string, bool>> out;
  out.reserve(vectors.size());
  for (const TestVector& vector : vectors) {
    const std::map<int, bool> values = ref.simulate_fault_free(cg, vector);
    std::map<std::string, bool> sample;
    for (const auto& output : output_order) {
      const int yid = parsed.net_id_by_name(output);
      const auto it = values.find(yid);
      if (it == values.end()) {
        throw std::runtime_error("output not simulated: " + output);
      }
      sample[output] = it->second;
    }
    out.push_back(std::move(sample));
  }
  return out;
}

std::vector<std::map<std::string, bool>> fault_free_sequence_outputs(
    const std::string& json_path, const std::string& cell_map_path,
    const std::vector<std::vector<std::map<std::string, bool>>>& raw_sequences,
    const std::vector<std::string>& input_order,
    const std::vector<std::string>& output_order,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances) {
  const CachedGraph& graph = load_cached_graph(
      json_path, cell_map_path, unsupported_policy, blackbox_instances);
  const ParsedGraph& parsed = graph.parsed;
  const CompiledSimGraph& cg = graph.cg;
  const std::vector<TestVector> vectors =
      convert_sequence_vectors_strict(parsed, raw_sequences, input_order);

  // Resolve output names to Yosys net IDs once, then use snapshot_sampled so
  // each simulation cycle only snapshots the needed nets (not all ~300K nets).
  std::vector<int> sample_yids;
  sample_yids.reserve(output_order.size());
  for (const auto& output : output_order) {
    sample_yids.push_back(parsed.net_id_by_name(output));
  }

  GoldenRefSim ref;
  std::vector<std::map<std::string, bool>> out;
  out.reserve(vectors.size());
  for (const TestVector& vector : vectors) {
    const auto samples =
        ref.simulate_sequence_fault_free(cg, vector, sample_yids);
    if (samples.empty()) {
      throw std::runtime_error("sequence produced no sampled outputs");
    }
    const std::map<int, bool>& values = samples.back();
    std::map<std::string, bool> sample;
    for (size_t i = 0; i < output_order.size(); ++i) {
      const auto it = values.find(sample_yids[i]);
      if (it == values.end()) {
        throw std::runtime_error("output not simulated: " + output_order[i]);
      }
      sample[output_order[i]] = it->second;
    }
    out.push_back(std::move(sample));
  }
  return out;
}

std::vector<std::map<std::string, bool>> atpg_random_vectors(
    const std::vector<std::string>& input_order, int count, uint64_t seed) {
  return atpg::generate_random_vectors(input_order, count, seed);
}

void ensure_faults_enumerated_py(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t campaign_id, bool include_clock_faults,
    bool include_reset_faults, bool collapsing,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances,
    const std::set<std::string>& clock_sites,
    const std::set<std::string>& reset_sites) {
  atpg::ensure_faults_enumerated(json_path, cell_map_path, db_path, campaign_id,
                                 include_clock_faults, include_reset_faults,
                                 collapsing, unsupported_policy,
                                 blackbox_instances, clock_sites, reset_sites);
}

py::dict solve_fault_atpg(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t fault_id,
    const std::vector<std::string>& blocked_patterns, int conflict_limit,
    int sat_timeout_seconds, const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances,
    bool cone_restrict = true, bool incremental = false,
    int64_t net_index_override = -1, int seed_width = 0,
    const atpg::SeedRows& seeded_inputs = {},
    const atpg::SeedDefs& seed_defs = {},
    const atpg::HeldInputs& held_inputs = {}) {
  const atpg::SolveFaultResult result = atpg::solve_fault_for_db(
      json_path, cell_map_path, db_path, fault_id, blocked_patterns,
      conflict_limit, sat_timeout_seconds, unsupported_policy,
      blackbox_instances, cone_restrict, incremental, net_index_override,
      seed_width, seeded_inputs, seed_defs, held_inputs);
  py::dict out;
  out["result"] = result.result;
  out["vector"] = result.vector;
  out["seed"] = result.seed;
  return out;
}

bool verify_fault_candidate(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t fault_id,
    const std::map<std::string, bool>& vector,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances) {
  return atpg::verify_fault_vector(json_path, cell_map_path, db_path, fault_id,
                                   vector, unsupported_policy,
                                   blackbox_instances);
}

py::list simulate_incremental_py(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t campaign_id, int64_t run_id,
    const std::vector<std::map<std::string, bool>>& new_vectors,
    const std::vector<std::string>& input_order,
    const std::vector<int64_t>& fault_ids, int64_t vector_start_index,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances,
    int sim_threads = 1) {
  // Release the GIL only around the pure-C++ grading (which fans out across
  // sim_threads native threads, none of which touch Python); reacquire it before
  // building the Python result list below.
  std::vector<atpg::ProgressiveDetection> detections;
  {
    py::gil_scoped_release release;
    detections = atpg::simulate_incremental(
        json_path, cell_map_path, db_path, campaign_id, run_id, new_vectors,
        input_order, fault_ids, vector_start_index, unsupported_policy,
        blackbox_instances, sim_threads);
  }
  py::list out;
  for (const auto& det : detections) {
    py::dict row;
    row["fault_id"] = det.fault_id;
    row["vector_index"] = det.vector_index;
    out.append(row);
  }
  return out;
}

py::list simulate_tentative_py(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path,
    const std::map<std::string, bool>& vector,
    const std::vector<std::string>& input_order,
    const std::vector<int64_t>& fault_ids,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances) {
  const std::vector<int64_t> detected = atpg::simulate_tentative_detections(
      json_path, cell_map_path, db_path, vector, input_order, fault_ids,
      unsupported_policy, blackbox_instances);
  py::list out;
  for (int64_t fault_id : detected) {
    out.append(fault_id);
  }
  return out;
}

// ---- Transition model bindings (combinational broadside two-pattern) -------

std::vector<atpg::VectorPair> atpg_random_vector_pairs(
    const std::vector<std::string>& input_order, int count, uint64_t seed) {
  return atpg::generate_random_vector_pairs(input_order, count, seed);
}

py::dict solve_transition_fault_atpg(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t fault_id,
    const std::vector<std::string>& blocked_patterns, int conflict_limit,
    int sat_timeout_seconds, const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances,
    bool cone_restrict = true, int64_t net_index_override = -1) {
  const atpg::SolveTransitionResult result =
      atpg::solve_transition_fault_for_db(
          json_path, cell_map_path, db_path, fault_id, blocked_patterns,
          conflict_limit, sat_timeout_seconds, unsupported_policy,
          blackbox_instances, cone_restrict, net_index_override);
  py::dict out;
  out["result"] = result.result;
  out["launch"] = result.launch;
  out["capture"] = result.capture;
  return out;
}

py::dict export_fault_cnf(const std::string& json_path,
                          const std::string& cell_map_path,
                          const std::string& db_path, int64_t fault_id,
                          const std::string& dimacs_path, bool transition,
                          int sat_timeout_seconds,
                          const std::string& unsupported_policy,
                          const std::vector<std::string>& blackbox_instances,
                          bool cone_restrict) {
  const atpg::FaultCnfResult result = atpg::export_fault_cnf(
      json_path, cell_map_path, db_path, fault_id, dimacs_path, transition,
      sat_timeout_seconds, unsupported_policy, blackbox_instances,
      cone_restrict);
  py::dict out;
  out["result"] = result.result;
  out["inputs"] = result.cnf.inputs;
  out["launch_inputs"] = result.cnf.launch_inputs;
  out["fault_var"] = result.cnf.fault_var;
  out["diff_vars"] = result.cnf.diff_vars;
  out["structurally_unsat"] = result.cnf.structurally_unsat;
  return out;
}

py::dict solve_scan_transition_fault_atpg(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t fault_id,
    const std::vector<std::string>& blocked_patterns, int conflict_limit,
    int sat_timeout_seconds, const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances,
    bool cone_restrict = true, int64_t net_index_override = -1,
    int seed_width = 0, const atpg::SeedRows& seeded_inputs = {},
    const atpg::SeedDefs& seed_defs = {},
    const atpg::HeldInputs& held_inputs = {}) {
  const atpg::SolveTransitionResult result =
      atpg::solve_scan_transition_fault_for_db(
          json_path, cell_map_path, db_path, fault_id, blocked_patterns,
          conflict_limit, sat_timeout_seconds, unsupported_policy,
          blackbox_instances, cone_restrict, net_index_override, seed_width,
          seeded_inputs, seed_defs, held_inputs);
  py::dict out;
  out["result"] = result.result;
  out["launch"] = result.launch;
  out["capture"] = result.capture;
  out["seed"] = result.seed;
  return out;
}

py::dict solve_scan_los_transition_fault_atpg(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t fault_id,
    const std::vector<std::pair<std::string, std::string>>& couple_ports,
    const std::vector<std::string>& head_ppi_ports,
    const std::vector<std::string>& blocked_patterns, int conflict_limit,
    int sat_timeout_seconds, const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances,
    bool cone_restrict = true, int64_t net_index_override = -1,
    int seed_width = 0, const atpg::SeedRows& seeded_inputs = {},
    const atpg::SeedRows& seeded_heads = {},
    const atpg::SeedDefs& seed_defs = {},
    const std::map<std::string, int64_t>& select_nets = {},
    const atpg::HeldInputs& held_inputs = {}) {
  const atpg::SolveTransitionResult result =
      atpg::solve_scan_los_transition_fault_for_db(
          json_path, cell_map_path, db_path, fault_id, couple_ports,
          head_ppi_ports, blocked_patterns, conflict_limit, sat_timeout_seconds,
          unsupported_policy, blackbox_instances, cone_restrict,
          net_index_override, seed_width, seeded_inputs, seeded_heads,
          seed_defs, select_nets, held_inputs);
  py::dict out;
  out["result"] = result.result;
  out["launch"] = result.launch;
  out["capture"] = result.capture;
  out["seed"] = result.seed;
  return out;
}

bool verify_transition_candidate(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t fault_id,
    const std::map<std::string, bool>& launch,
    const std::map<std::string, bool>& capture,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances) {
  return atpg::verify_transition_fault_vector(json_path, cell_map_path, db_path,
                                              fault_id, launch, capture,
                                              unsupported_policy,
                                              blackbox_instances);
}

py::list simulate_transition_incremental_py(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t campaign_id, int64_t run_id,
    const std::vector<atpg::VectorPair>& new_pairs,
    const std::vector<std::string>& input_order,
    const std::vector<int64_t>& fault_ids, int64_t vector_start_index,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances, int sim_threads = 1) {
  // Release the GIL only around the pure-C++ grading; reacquire before building
  // the Python list (see simulate_incremental_py for the rationale).
  std::vector<atpg::ProgressiveDetection> detections;
  {
    py::gil_scoped_release release;
    detections = atpg::simulate_transition_incremental(
        json_path, cell_map_path, db_path, campaign_id, run_id, new_pairs,
        input_order, fault_ids, vector_start_index, unsupported_policy,
        blackbox_instances, sim_threads);
  }
  py::list out;
  for (const auto& det : detections) {
    py::dict row;
    row["fault_id"] = det.fault_id;
    row["vector_index"] = det.vector_index;
    out.append(row);
  }
  return out;
}

py::list simulate_tentative_preloaded_py(
    const std::string& json_path, const std::string& cell_map_path,
    const py::list& preloaded,
    const std::map<std::string, bool>& vector,
    const std::vector<std::string>& input_order,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances, int sim_threads = 1) {
  std::vector<std::tuple<int64_t, uint32_t, uint8_t>> records;
  records.reserve(static_cast<size_t>(py::len(preloaded)));
  for (auto item : preloaded) {
    auto t = py::cast<py::tuple>(item);
    records.emplace_back(
        py::cast<int64_t>(t[0]),
        static_cast<uint32_t>(py::cast<int>(t[1])),
        static_cast<uint8_t>(py::cast<int>(t[2])));
  }
  std::vector<int64_t> detected;
  {
    py::gil_scoped_release release;
    detected = atpg::simulate_tentative_from_preloaded(
        json_path, cell_map_path, records, vector, input_order,
        unsupported_policy, blackbox_instances, sim_threads);
  }
  py::list out;
  for (int64_t id : detected) out.append(id);
  return out;
}

py::list simulate_transition_tentative_preloaded_py(
    const std::string& json_path, const std::string& cell_map_path,
    const py::list& preloaded,
    const std::map<std::string, bool>& launch,
    const std::map<std::string, bool>& capture,
    const std::vector<std::string>& input_order,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances, int sim_threads = 1) {
  std::vector<std::tuple<int64_t, uint32_t, uint8_t>> records;
  records.reserve(static_cast<size_t>(py::len(preloaded)));
  for (auto item : preloaded) {
    auto t = py::cast<py::tuple>(item);
    records.emplace_back(
        py::cast<int64_t>(t[0]),
        static_cast<uint32_t>(py::cast<int>(t[1])),
        static_cast<uint8_t>(py::cast<int>(t[2])));
  }
  std::vector<int64_t> detected;
  {
    py::gil_scoped_release release;
    detected = atpg::simulate_transition_tentative_from_preloaded(
        json_path, cell_map_path, records, launch, capture, input_order,
        unsupported_policy, blackbox_instances, sim_threads);
  }
  py::list out;
  for (int64_t id : detected) out.append(id);
  return out;
}

py::list simulate_transition_tentative_py(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, const std::map<std::string, bool>& launch,
    const std::map<std::string, bool>& capture,
    const std::vector<std::string>& input_order,
    const std::vector<int64_t>& fault_ids,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances) {
  const std::vector<int64_t> detected =
      atpg::simulate_transition_tentative_detections(
          json_path, cell_map_path, db_path, launch, capture, input_order,
          fault_ids, unsupported_policy, blackbox_instances);
  py::list out;
  for (int64_t fault_id : detected) {
    out.append(fault_id);
  }
  return out;
}

py::list compaction_detections_py(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path,
    const std::map<std::string, bool>& vector,
    const std::vector<std::string>& input_order,
    const std::vector<int64_t>& fault_ids,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances) {
  const std::vector<int64_t> detected = atpg::detect_with_vector_unfiltered(
      json_path, cell_map_path, db_path, vector, input_order, fault_ids,
      unsupported_policy, blackbox_instances);
  py::list out;
  for (int64_t fault_id : detected) {
    out.append(fault_id);
  }
  return out;
}

py::list compaction_pair_detections_py(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, const std::map<std::string, bool>& launch,
    const std::map<std::string, bool>& capture,
    const std::vector<std::string>& input_order,
    const std::vector<int64_t>& fault_ids,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances) {
  const std::vector<int64_t> detected = atpg::detect_with_pair_unfiltered(
      json_path, cell_map_path, db_path, launch, capture, input_order, fault_ids,
      unsupported_policy, blackbox_instances);
  py::list out;
  for (int64_t fault_id : detected) {
    out.append(fault_id);
  }
  return out;
}

std::vector<atpg::FaultTarget> targets_from_triples(
    const std::vector<std::tuple<int64_t, uint32_t, uint8_t>>& targets) {
  std::vector<atpg::FaultTarget> out;
  out.reserve(targets.size());
  for (const auto& [fault_id, net_index, type_code] : targets) {
    out.push_back({fault_id, net_index, static_cast<FaultType>(type_code)});
  }
  return out;
}

// Preloaded-target counterpart to compaction_detections_py: no DB access at
// all -- `targets` (fault_id, net_index, type_code) is resolved ONCE by the
// caller (mirrors simulate_scan_protocol_faults_py's own (net_index, type)
// pair convention) and reused across many calls, so a caller looping over
// many vectors against the same or shrinking fault set (e.g. reverse-order
// compaction) never re-opens the database per vector.
py::list compaction_detections_preloaded_py(
    const std::string& json_path, const std::string& cell_map_path,
    const std::map<std::string, bool>& vector,
    const std::vector<std::string>& input_order,
    const std::vector<std::tuple<int64_t, uint32_t, uint8_t>>& targets,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances) {
  const std::vector<int64_t> detected = atpg::detect_with_vector(
      json_path, cell_map_path, vector, input_order,
      targets_from_triples(targets), unsupported_policy, blackbox_instances);
  py::list out;
  for (int64_t fault_id : detected) {
    out.append(fault_id);
  }
  return out;
}

// Per pattern, the positions in input_order of the inputs it needs to detect its targets
// (atpg::needed_inputs). No DB access.
std::vector<std::vector<uint32_t>> compaction_needed_inputs_py(
    const std::string& json_path, const std::string& cell_map_path,
    const std::vector<std::string>& patterns, const std::vector<std::string>& input_order,
    const std::vector<std::vector<std::tuple<int64_t, uint32_t, uint8_t>>>& targets,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances, int threads,
    const std::optional<std::map<std::string, std::string>>& capture_from) {
  std::vector<std::vector<atpg::FaultTarget>> per_pattern;
  per_pattern.reserve(targets.size());
  for (const auto& triples : targets) {
    per_pattern.push_back(targets_from_triples(triples));
  }
  py::gil_scoped_release release;
  return atpg::needed_inputs(json_path, cell_map_path, patterns, input_order, per_pattern,
                             unsupported_policy, blackbox_instances, threads,
                             capture_from);
}

py::list compaction_pair_detections_preloaded_py(
    const std::string& json_path, const std::string& cell_map_path,
    const std::map<std::string, bool>& launch,
    const std::map<std::string, bool>& capture,
    const std::vector<std::string>& input_order,
    const std::vector<std::tuple<int64_t, uint32_t, uint8_t>>& targets,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances) {
  const std::vector<int64_t> detected = atpg::detect_with_pair(
      json_path, cell_map_path, launch, capture, input_order,
      targets_from_triples(targets), unsupported_policy, blackbox_instances);
  py::list out;
  for (int64_t fault_id : detected) {
    out.append(fault_id);
  }
  return out;
}

void invalidate_stale_redundant_py(const std::string& db_path,
                                   int64_t campaign_id,
                                   const std::string& redundancy_model_id) {
  db::invalidate_stale_redundant(db_path, campaign_id, redundancy_model_id);
}

void append_vectors_py(const std::string& db_path, int64_t campaign_id,
                       int64_t run_id, const std::string& source,
                       const std::vector<std::string>& patterns,
                       int64_t start_index,
                       const std::vector<std::string>& launch_patterns) {
  db::append_vectors(db_path, campaign_id, run_id, source, patterns,
                     start_index, launch_patterns);
}

void mark_fault_redundant_py(const std::string& db_path, int64_t fault_id,
                             const std::string& redundancy_model_id) {
  db::mark_fault_redundant(db_path, fault_id, redundancy_model_id);
}

void mark_fault_protocol_unresolved_py(const std::string& db_path,
                                       int64_t fault_id) {
  db::mark_fault_protocol_unresolved(db_path, fault_id);
}

void mark_fault_compression_unresolved_py(const std::string& db_path,
                                          int64_t fault_id) {
  db::mark_fault_compression_unresolved(db_path, fault_id);
}

void mark_fault_compaction_unresolved_py(const std::string& db_path,
                                         int64_t fault_id) {
  db::mark_fault_compaction_unresolved(db_path, fault_id);
}

void mark_fault_blackbox_unresolved_py(const std::string& db_path,
                                       int64_t fault_id) {
  db::mark_fault_blackbox_unresolved(db_path, fault_id);
}

void mark_fault_hold_unresolved_py(const std::string& db_path,
                                   int64_t fault_id) {
  db::mark_fault_hold_unresolved(db_path, fault_id);
}

void complete_run_with_atpg_py(const std::string& db_path, int64_t run_id,
                               double coverage_percent,
                               const std::string& terminal_reason, int rounds,
                               int sat, int unsat, int timeout, int unknown,
                               int rejected, int generated, int accepted) {
  db::AtpgRunStats stats;
  stats.terminal_reason = terminal_reason;
  stats.rounds = rounds;
  stats.sat = sat;
  stats.unsat = unsat;
  stats.timeout = timeout;
  stats.unknown = unknown;
  stats.rejected_candidates = rejected;
  stats.generated_vectors = generated;
  stats.accepted_vectors = accepted;
  db::complete_run_with_atpg(db_path, run_id, coverage_percent, stats);
}

void update_run_vector_count_py(const std::string& db_path, int64_t run_id,
                              int64_t vector_count) {
  db::update_run_vector_count(db_path, run_id, vector_count);
}

// A test setup program as Python passes it: per cycle, (inputs, pulsed clocks).
using SetupCyclePy =
    std::pair<std::map<std::string, bool>, std::vector<std::string>>;

std::vector<scan::SetupCycle> setup_cycles_of(
    const std::vector<SetupCyclePy>& cycles) {
  std::vector<scan::SetupCycle> out;
  out.reserve(cycles.size());
  for (const auto& [inputs, pulse] : cycles) {
    out.push_back(scan::SetupCycle{inputs, pulse});
  }
  return out;
}

// simulate_scan_pattern / simulate_scan_pattern_bit_parallel: one protocol,
// replayed fault-free on the scalar oracle or on the bit-parallel engine.
template <bool kBitParallel>
py::dict simulate_scan_pattern_on(
    const std::string& json_path, const std::string& cell_map_path,
    const std::vector<std::string>& clock_ports,
    const std::vector<bool>& clock_off_states,
    const std::string& scan_enable_port,
    const std::vector<std::string>& scan_input_ports,
    const std::vector<std::string>& scan_output_ports,
    const std::vector<std::string>& functional_output_ports,
    int max_chain_length,
    const std::map<int, std::vector<bool>>& load_seqs,
    const std::map<std::string, bool>& capture_pi_values,
    const std::string& unsupported_policy, bool loc_two_capture,
    bool los_two_capture,
    const std::map<int, bool>& los_launch_scan_in,
    const std::vector<std::string>& active_clock_ports,
    const std::vector<std::string>& blackbox_instances = {},
    int preamble_cycles = 0,
    const std::map<std::string, bool>& shift_pi_values = {},
    const std::vector<SetupCyclePy>& setup_cycles = {},
    const std::vector<std::string>& functional_scan_inputs = {}) {
  scan::ScanPatternRequest request;
  request.functional_scan_inputs = functional_scan_inputs;
  request.clock_ports = clock_ports;
  request.clock_off_states = clock_off_states;
  request.scan_enable_port = scan_enable_port;
  request.scan_input_ports = scan_input_ports;
  request.scan_output_ports = scan_output_ports;
  request.functional_output_ports = functional_output_ports;
  request.max_chain_length = max_chain_length;
  request.load_seqs = load_seqs;
  request.capture_pi_values = capture_pi_values;
  request.loc_two_capture = loc_two_capture;
  request.los_two_capture = los_two_capture;
  request.los_launch_scan_in = los_launch_scan_in;
  request.active_clock_ports = active_clock_ports;
  request.preamble_cycles = preamble_cycles;
  request.setup_cycles = setup_cycles_of(setup_cycles);
  request.shift_pi_values = shift_pi_values;
  const scan::ScanPatternResult result =
      kBitParallel ? scan::simulate_scan_pattern_bit_parallel(
                         json_path, cell_map_path, request, unsupported_policy,
                         blackbox_instances)
                   : scan::simulate_scan_pattern(json_path, cell_map_path, request,
                                                 unsupported_policy,
                                                 blackbox_instances);
  py::dict out;
  out["real_po_values"] = result.real_po_values;
  py::dict unload;
  for (const auto& [chain_id, bits] : result.unload_seqs) {
    unload[py::int_(chain_id)] = bits;
  }
  out["unload_seqs"] = unload;
  return out;
}

py::dict simulate_scan_protocol_faults_py(
    const std::string& json_path, const std::string& cell_map_path,
    const std::vector<std::string>& clock_ports,
    const std::vector<bool>& clock_off_states,
    const std::string& scan_enable_port,
    const std::vector<std::string>& scan_input_ports,
    const std::vector<std::string>& scan_output_ports,
    const std::vector<std::string>& functional_output_ports,
    int max_chain_length,
    const std::map<int, std::vector<bool>>& load_seqs,
    const std::map<std::string, bool>& capture_pi_values,
    const std::vector<std::pair<uint32_t, uint8_t>>& faults,
    const std::string& unsupported_policy, bool loc_two_capture,
    bool los_two_capture, const std::map<int, bool>& los_launch_scan_in,
    const std::vector<std::string>& active_clock_ports, int sim_threads = 1,
    bool capture_diffs = false,
    const std::vector<std::string>& blackbox_instances = {},
    const std::map<int, std::vector<bool>>& unload_mask = {},
    int preamble_cycles = 0,
    const std::map<std::string, bool>& shift_pi_values = {},
    const std::vector<SetupCyclePy>& setup_cycles = {},
    const std::vector<std::string>& functional_scan_inputs = {},
    bool stuck_at = false, bool fault_free_unload = false) {
  scan::ScanProtocolFaultRequest request;
  request.stuck_at = stuck_at;
  request.fault_free_unload = fault_free_unload;
  request.pattern.functional_scan_inputs = functional_scan_inputs;
  request.capture_diffs = capture_diffs;
  request.unload_mask = unload_mask;
  request.pattern.clock_ports = clock_ports;
  request.pattern.clock_off_states = clock_off_states;
  request.pattern.scan_enable_port = scan_enable_port;
  request.pattern.scan_input_ports = scan_input_ports;
  request.pattern.scan_output_ports = scan_output_ports;
  request.pattern.functional_output_ports = functional_output_ports;
  request.pattern.max_chain_length = max_chain_length;
  request.pattern.load_seqs = load_seqs;
  request.pattern.capture_pi_values = capture_pi_values;
  request.pattern.loc_two_capture = loc_two_capture;
  request.pattern.los_two_capture = los_two_capture;
  request.pattern.los_launch_scan_in = los_launch_scan_in;
  request.pattern.active_clock_ports = active_clock_ports;
  request.pattern.preamble_cycles = preamble_cycles;
  request.pattern.setup_cycles = setup_cycles_of(setup_cycles);
  request.pattern.shift_pi_values = shift_pi_values;
  request.faults.reserve(faults.size());
  for (const auto& [net_index, fault_type] : faults) {
    scan::ScanProtocolFaultSpec spec;
    spec.compiled_net_index = net_index;
    spec.fault_type = fault_type;
    request.faults.push_back(spec);
  }
  // Release the GIL only around the pure-C++ grading; reacquire before building
  // the Python result below.
  scan::ScanProtocolFaultSimResult result;
  {
    py::gil_scoped_release release;
    result = scan::simulate_scan_protocol_faults(json_path, cell_map_path,
                                                 request, unsupported_policy,
                                                 sim_threads, blackbox_instances);
  }
  py::dict out;
  out["golden_real_po_values"] = result.golden.real_po_values;
  py::dict golden_unload;
  for (const auto& [chain_id, bits] : result.golden.unload_seqs) {
    golden_unload[py::int_(chain_id)] = bits;
  }
  out["golden_unload_seqs"] = golden_unload;
  py::list batches;
  for (const auto& batch : result.batches) {
    py::dict batch_dict;
    batch_dict["batch_index"] = batch.batch_index;
    py::list lanes;
    for (const auto& lane : batch.lanes) {
      py::dict lane_dict;
      lane_dict["fault_index"] = lane.fault_index;
      lane_dict["outcome"] =
          lane.outcome == scan::ScanProtocolFaultOutcome::PASS
              ? "pass"
              : "no_capture_or_unload_effect";
      py::dict diff_unload;
      for (const auto& [chain_id, bits] : lane.diff_unload_seqs) {
        diff_unload[py::int_(chain_id)] = bits;
      }
      lane_dict["diff_unload_seqs"] = diff_unload;
      lane_dict["po_differs"] = lane.po_differs;
      lane_dict["diff_outputs"] = lane.diff_outputs;
      lanes.append(lane_dict);
    }
    batch_dict["lanes"] = lanes;
    batches.append(batch_dict);
  }
  out["batches"] = batches;
  return out;
}

// ---- The X engine's scan protocol (scan::simulate_scan_*_x) ----

// A Logic as Python reads it: True / False, None for X.
py::object logic_to_py(Logic v) {
  return is_known(v) ? py::object(py::bool_(v == Logic::ONE)) : py::object(py::none());
}

py::dict scan_logic_unload(const std::map<int, std::vector<Logic>>& seqs) {
  py::dict out;
  for (const auto& [chain_id, bits] : seqs) {
    py::list row;
    for (Logic bit : bits) {
      row.append(logic_to_py(bit));
    }
    out[py::int_(chain_id)] = row;
  }
  return out;
}

py::dict scan_logic_outputs(const std::map<std::string, Logic>& values) {
  py::dict out;
  for (const auto& [port, value] : values) {
    out[py::str(port)] = logic_to_py(value);
  }
  return out;
}

const char* x_detection_name(XDetection d) {
  return d == XDetection::DEFINITE ? "definite"
         : d == XDetection::POSSIBLE ? "possible"
                                     : "none";
}

scan::ScanPatternRequest scan_request_x(
    const std::vector<std::string>& clock_ports,
    const std::vector<bool>& clock_off_states, const std::string& scan_enable_port,
    const std::vector<std::string>& scan_input_ports,
    const std::vector<std::string>& scan_output_ports,
    const std::vector<std::string>& functional_output_ports, int max_chain_length,
    const std::map<int, std::vector<bool>>& load_seqs,
    const std::map<std::string, bool>& capture_pi_values,
    const std::vector<std::string>& active_clock_ports, int preamble_cycles,
    const std::map<std::string, bool>& shift_pi_values,
    const std::vector<SetupCyclePy>& setup_cycles, bool loc_two_capture,
    bool los_two_capture, const std::map<int, bool>& los_launch_scan_in,
    const std::vector<std::string>& functional_scan_inputs) {
  scan::ScanPatternRequest request;
  request.functional_scan_inputs = functional_scan_inputs;
  request.loc_two_capture = loc_two_capture;
  request.los_two_capture = los_two_capture;
  request.los_launch_scan_in = los_launch_scan_in;
  request.clock_ports = clock_ports;
  request.clock_off_states = clock_off_states;
  request.scan_enable_port = scan_enable_port;
  request.scan_input_ports = scan_input_ports;
  request.scan_output_ports = scan_output_ports;
  request.functional_output_ports = functional_output_ports;
  request.max_chain_length = max_chain_length;
  request.load_seqs = load_seqs;
  request.capture_pi_values = capture_pi_values;
  request.active_clock_ports = active_clock_ports;
  request.preamble_cycles = preamble_cycles;
  request.shift_pi_values = shift_pi_values;
  request.setup_cycles = setup_cycles_of(setup_cycles);
  return request;
}

// simulate_scan_pattern on the X engine: every value True / False / None (X).
py::dict simulate_scan_pattern_x_py(
    const std::string& json_path, const std::string& cell_map_path,
    const std::vector<std::string>& clock_ports,
    const std::vector<bool>& clock_off_states, const std::string& scan_enable_port,
    const std::vector<std::string>& scan_input_ports,
    const std::vector<std::string>& scan_output_ports,
    const std::vector<std::string>& functional_output_ports, int max_chain_length,
    const std::map<int, std::vector<bool>>& load_seqs,
    const std::map<std::string, bool>& capture_pi_values,
    const std::string& unsupported_policy,
    const std::vector<std::string>& active_clock_ports,
    const std::vector<std::string>& blackbox_instances, int preamble_cycles,
    const std::map<std::string, bool>& shift_pi_values,
    const std::vector<SetupCyclePy>& setup_cycles, const std::vector<int>& unknown_nets,
    bool loc_two_capture, bool los_two_capture,
    const std::map<int, bool>& los_launch_scan_in,
    const std::vector<std::string>& functional_scan_inputs) {
  const scan::ScanPatternRequest request = scan_request_x(
      clock_ports, clock_off_states, scan_enable_port, scan_input_ports,
      scan_output_ports, functional_output_ports, max_chain_length, load_seqs,
      capture_pi_values, active_clock_ports, preamble_cycles, shift_pi_values,
      setup_cycles, loc_two_capture, los_two_capture, los_launch_scan_in,
      functional_scan_inputs);
  scan::ScanPatternResultX result;
  {
    py::gil_scoped_release release;
    result = scan::simulate_scan_pattern_x(json_path, cell_map_path, request,
                                           unsupported_policy, blackbox_instances,
                                           unknown_nets);
  }
  py::dict out;
  out["real_po_values"] = scan_logic_outputs(result.real_po_values);
  out["unload_seqs"] = scan_logic_unload(result.unload_seqs);
  return out;
}

// simulate_scan_protocol_faults on the X engine. Each lane: "outcome" and
// "po_outcome" ("definite" / "possible" / "none"), and with capture_diffs its
// "diff_unload_seqs" (definite differences) and "faulty_unknown_seqs". With
// reference, every fault is graded by the scalar oracle and a lane carries its
// outcome alone.
py::dict simulate_scan_protocol_faults_x_py(
    const std::string& json_path, const std::string& cell_map_path,
    const std::vector<std::string>& clock_ports,
    const std::vector<bool>& clock_off_states, const std::string& scan_enable_port,
    const std::vector<std::string>& scan_input_ports,
    const std::vector<std::string>& scan_output_ports,
    const std::vector<std::string>& functional_output_ports, int max_chain_length,
    const std::map<int, std::vector<bool>>& load_seqs,
    const std::map<std::string, bool>& capture_pi_values,
    const std::vector<std::pair<uint32_t, uint8_t>>& faults,
    const std::string& unsupported_policy,
    const std::vector<std::string>& active_clock_ports, int sim_threads,
    bool capture_diffs, const std::vector<std::string>& blackbox_instances,
    const std::map<int, std::vector<bool>>& unload_mask, int preamble_cycles,
    const std::map<std::string, bool>& shift_pi_values,
    const std::vector<SetupCyclePy>& setup_cycles, const std::vector<int>& unknown_nets,
    bool reference, bool loc_two_capture, bool los_two_capture,
    const std::map<int, bool>& los_launch_scan_in,
    const std::vector<std::string>& functional_scan_inputs) {
  scan::ScanProtocolFaultRequest request;
  request.pattern = scan_request_x(
      clock_ports, clock_off_states, scan_enable_port, scan_input_ports,
      scan_output_ports, functional_output_ports, max_chain_length, load_seqs,
      capture_pi_values, active_clock_ports, preamble_cycles, shift_pi_values,
      setup_cycles, loc_two_capture, los_two_capture, los_launch_scan_in,
      functional_scan_inputs);
  request.capture_diffs = capture_diffs;
  request.unload_mask = unload_mask;
  for (const auto& [net_index, fault_type] : faults) {
    scan::ScanProtocolFaultSpec spec;
    spec.compiled_net_index = net_index;
    spec.fault_type = fault_type;
    request.faults.push_back(spec);
  }
  py::list lanes;
  if (reference) {
    std::vector<XDetection> outcomes;
    {
      py::gil_scoped_release release;
      outcomes = scan::simulate_scan_protocol_faults_x_reference(
          json_path, cell_map_path, request, unsupported_policy, blackbox_instances,
          unknown_nets);
    }
    for (size_t i = 0; i < outcomes.size(); ++i) {
      py::dict lane;
      lane["fault_index"] = i;
      lane["outcome"] = x_detection_name(outcomes[i]);
      lanes.append(lane);
    }
    py::dict out;
    out["lanes"] = lanes;
    return out;
  }
  scan::ScanProtocolFaultSimResultX result;
  {
    py::gil_scoped_release release;
    result = scan::simulate_scan_protocol_faults_x(json_path, cell_map_path, request,
                                                   unsupported_policy, sim_threads,
                                                   blackbox_instances, unknown_nets);
  }
  for (const auto& lane : result.lanes) {
    py::dict row;
    row["fault_index"] = lane.fault_index;
    row["outcome"] = x_detection_name(lane.outcome);
    row["po_outcome"] = x_detection_name(lane.po_outcome);
    py::dict diff;
    for (const auto& [chain_id, bits] : lane.diff_unload_seqs) {
      diff[py::int_(chain_id)] = bits;
    }
    row["diff_unload_seqs"] = diff;
    py::dict unknown;
    for (const auto& [chain_id, bits] : lane.faulty_unknown_seqs) {
      unknown[py::int_(chain_id)] = bits;
    }
    row["faulty_unknown_seqs"] = unknown;
    lanes.append(row);
  }
  py::dict out;
  out["golden_real_po_values"] = scan_logic_outputs(result.golden.real_po_values);
  out["golden_unload_seqs"] = scan_logic_unload(result.golden.unload_seqs);
  out["lanes"] = lanes;
  return out;
}

// fault_free_outputs on the X engine (GoldenRefSimX, one cycle from power-up):
// each output True / False, None for X.
py::list fault_free_outputs_x_py(const std::string& json_path,
                                 const std::string& cell_map_path,
                                 const std::vector<std::map<std::string, bool>>& raw_vectors,
                                 const std::vector<std::string>& input_order,
                                 const std::vector<std::string>& output_order,
                                 const std::string& unsupported_policy,
                                 const std::vector<std::string>& blackbox_instances,
                                 const std::vector<std::string>& unknown_inputs) {
  const CachedGraph& graph = load_cached_graph(json_path, cell_map_path,
                                               unsupported_policy, blackbox_instances);
  const std::vector<TestVector> vectors =
      convert_vectors_strict(graph.parsed, raw_vectors, input_order);
  std::vector<int> yids;
  yids.reserve(output_order.size());
  for (const auto& output : output_order) {
    yids.push_back(graph.parsed.net_id_by_name(output));
  }
  // `unknown_inputs` unknown, whatever their value in a vector.
  XRunOptions options;
  if (!unknown_inputs.empty()) {
    std::set<int> unknown;
    for (const std::string& name : unknown_inputs) {
      unknown.insert(graph.parsed.net_id_by_name(name));
    }
    options.unknown_inputs = {std::move(unknown)};
  }
  GoldenRefSimX sim;
  py::list out;
  for (const TestVector& vector : vectors) {
    const std::vector<XSnapshot> samples =
        sim.simulate_sequence(graph.cg, vector, nullptr, options, &yids);
    if (samples.size() != 1) {
      throw std::runtime_error("fault_free_outputs_x: one sample per vector expected");
    }
    py::dict sample;
    for (size_t i = 0; i < output_order.size(); ++i) {
      const auto it = samples[0].find(yids[i]);
      if (it == samples[0].end()) {
        throw std::runtime_error("output not simulated: " + output_order[i]);
      }
      sample[py::str(output_order[i])] = logic_to_py(it->second);
    }
    out.append(sample);
  }
  return out;
}

// fault_free_sequence_outputs on the X engine (GoldenRefSimX): each sequence from
// power-up, its last sample's outputs True / False, None for X. Every flop and
// latch powers up 0 as in the two-valued one (initial_unknown: X), so with no
// unknown in the netlist the outputs are the two-valued ones.
py::list fault_free_sequence_outputs_x_py(
    const std::string& json_path, const std::string& cell_map_path,
    const std::vector<std::vector<std::map<std::string, bool>>>& raw_sequences,
    const std::vector<std::string>& input_order,
    const std::vector<std::string>& output_order, const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances, bool initial_unknown) {
  const CachedGraph& graph = load_cached_graph(json_path, cell_map_path,
                                               unsupported_policy, blackbox_instances);
  const std::vector<TestVector> vectors =
      convert_sequence_vectors_strict(graph.parsed, raw_sequences, input_order);
  std::vector<int> yids;
  yids.reserve(output_order.size());
  for (const auto& output : output_order) {
    yids.push_back(graph.parsed.net_id_by_name(output));
  }
  XRunOptions options;
  options.initial_state = initial_unknown ? Logic::X : Logic::ZERO;
  GoldenRefSimX sim;
  py::list out;
  for (const TestVector& vector : vectors) {
    const std::vector<XSnapshot> samples =
        sim.simulate_sequence(graph.cg, vector, nullptr, options, &yids);
    if (samples.empty()) {
      throw std::runtime_error("sequence produced no sampled outputs");
    }
    py::dict sample;
    for (size_t i = 0; i < output_order.size(); ++i) {
      const auto it = samples.back().find(yids[i]);
      if (it == samples.back().end()) {
        throw std::runtime_error("output not simulated: " + output_order[i]);
      }
      sample[py::str(output_order[i])] = logic_to_py(it->second);
    }
    out.append(sample);
  }
  return out;
}

// The fault-free capture frame of a launch/capture pair on the X engine
// (GoldenRefSimX on transition_pair, every flop and latch powered up X, the
// capture's `capture_unknown` inputs unknown): each output True / False, None for
// X -- the good machine detect_with_pair_x grades against, a latch keeping its
// launch-frame value where the capture closes it.
py::dict fault_free_pair_outputs_x_py(const std::string& json_path,
                                      const std::string& cell_map_path,
                                      const std::map<std::string, bool>& launch,
                                      const std::map<std::string, bool>& capture,
                                      const std::vector<std::string>& input_order,
                                      const std::vector<std::string>& output_order,
                                      const std::string& unsupported_policy,
                                      const std::vector<std::string>& blackbox_instances,
                                      const std::vector<std::string>& capture_unknown) {
  const CachedGraph& graph = load_cached_graph(json_path, cell_map_path,
                                               unsupported_policy, blackbox_instances);
  const std::vector<TestVector> frames =
      convert_vectors_strict(graph.parsed, {launch, capture}, input_order);
  std::vector<int> yids;
  yids.reserve(output_order.size());
  for (const auto& output : output_order) {
    yids.push_back(graph.parsed.net_id_by_name(output));
  }
  XRunOptions options;
  options.initial_state = Logic::X;
  if (!capture_unknown.empty()) {
    std::set<int> unknown;
    for (const std::string& name : capture_unknown) {
      unknown.insert(graph.parsed.net_id_by_name(name));
    }
    options.unknown_inputs = {{}, std::move(unknown)};
  }
  GoldenRefSimX sim;
  const std::vector<XSnapshot> samples = sim.simulate_sequence(
      graph.cg, transition_pair(frames[0], frames[1]), nullptr, options, &yids);
  if (samples.size() != 2) {
    throw std::runtime_error("fault_free_pair_outputs_x: two samples expected");
  }
  py::dict out;
  for (size_t i = 0; i < output_order.size(); ++i) {
    const auto it = samples[1].find(yids[i]);
    if (it == samples[1].end()) {
      throw std::runtime_error("output not simulated: " + output_order[i]);
    }
    out[py::str(output_order[i])] = logic_to_py(it->second);
  }
  return out;
}

// Stuck-at grading over one multi-cycle input sequence, observing only
// observe_outputs at the sampled cycles (grade_sequence_faults). faults are
// (compiled net index, 0 = SA0 / 1 = SA1). Returns {"golden": the fault-free
// observed values per sampled cycle, "first_sample": per fault, the first
// sampled cycle that differs, or -1}.
py::dict simulate_sequence_faults_py(
    const std::string& json_path, const std::string& cell_map_path,
    const std::vector<std::string>& input_order,
    const std::vector<std::vector<bool>>& cycles, const std::vector<bool>& sample,
    const std::vector<std::string>& observe_outputs,
    const std::vector<std::pair<uint32_t, uint8_t>>& faults,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances, int sim_threads,
    bool reference, bool initial_ff_value, const std::vector<bool>& fault_active) {
  SequenceGradeRequest request;
  request.input_order = input_order;
  request.cycles = cycles;
  request.sample = sample;
  request.observe_outputs = observe_outputs;
  request.initial_ff_value = initial_ff_value;
  request.fault_active = fault_active;
  request.faults.reserve(faults.size());
  for (const auto& [net_index, fault_type] : faults) {
    request.faults.push_back(SequenceFaultSpec{net_index, fault_type});
  }
  SequenceGradeResult result;
  {
    py::gil_scoped_release release;
    result = grade_sequence_faults(json_path, cell_map_path, request,
                                   unsupported_policy, blackbox_instances,
                                   sim_threads, reference);
  }
  py::dict out;
  out["golden"] = result.golden;
  out["first_sample"] = result.first_sample;
  return out;
}

// The values of the compiled nets `nets` in every cycle, for a waveform
// (trace_sequence): one bytes object per cycle, a byte a net -- bit 0 the good
// machine, bit 1 the faulty one, from flops all 0; the next two from flops all 1, and
// so on for `power_ups` states. A cycle `sample` doesn't flag gives an empty one.
// `fault`: one (compiled net index, 0 = SA0 / 1 = SA1), or none.
py::list trace_sequence_py(const std::string& json_path,
                           const std::string& cell_map_path,
                           const std::vector<std::string>& input_order,
                           const std::vector<std::vector<bool>>& cycles,
                           const std::vector<uint32_t>& nets,
                           const std::vector<std::pair<uint32_t, uint8_t>>& fault,
                           const std::vector<bool>& fault_active,
                           const std::string& unsupported_policy,
                           const std::vector<std::string>& blackbox_instances,
                           int power_ups, const std::vector<bool>& sample) {
  SequenceGradeRequest request;
  request.input_order = input_order;
  request.cycles = cycles;
  request.fault_active = fault_active;
  request.sample = sample;
  for (const auto& [net_index, fault_type] : fault) {
    request.faults.push_back(SequenceFaultSpec{net_index, fault_type});
  }
  std::vector<std::vector<uint8_t>> rows;
  {
    py::gil_scoped_release release;
    rows = trace_sequence(json_path, cell_map_path, request, nets, unsupported_policy,
                          blackbox_instances, power_ups);
  }
  py::list out;
  for (const std::vector<uint8_t>& row : rows) {
    out.append(py::bytes(reinterpret_cast<const char*>(row.data()), row.size()));
  }
  return out;
}

// A sequence grade's good values per sample: 0, 1 or None for X.
py::list sequence_golden_py(const std::vector<std::vector<Logic>>& rows) {
  py::list golden;
  for (const auto& row : rows) {
    py::list values;
    for (Logic v : row) {
      if (is_known(v)) {
        values.append(v == Logic::ONE ? 1 : 0);
      } else {
        values.append(py::none());
      }
    }
    golden.append(values);
  }
  return golden;
}

// simulate_sequence_faults with unknown values (grade_sequence_faults_x): flops
// and clock-gate latches X before cycle 0 unless initial_unknown is false, and
// inputs X where `unknown[cycle][input]` says. Returns {"golden": per sampled
// cycle the good machine's observed values, 0, 1 or None for X; "first_definite"
// and "first_possible": per fault, the first sampled cycle with a 0 against a 1,
// or with the good machine known and the faulty one X, or -1}.
py::dict simulate_sequence_faults_x_py(
    const std::string& json_path, const std::string& cell_map_path,
    const std::vector<std::string>& input_order,
    const std::vector<std::vector<bool>>& cycles, const std::vector<bool>& sample,
    const std::vector<std::string>& observe_outputs,
    const std::vector<std::pair<uint32_t, uint8_t>>& faults,
    const std::vector<std::vector<bool>>& unknown, bool initial_unknown,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances, int sim_threads,
    bool reference, bool initial_ff_value, const std::vector<bool>& fault_active,
    const std::vector<int>& unknown_nets) {
  XSequenceGradeRequest request;
  request.base.input_order = input_order;
  request.base.cycles = cycles;
  request.base.sample = sample;
  request.base.observe_outputs = observe_outputs;
  request.base.initial_ff_value = initial_ff_value;
  request.base.fault_active = fault_active;
  for (const auto& [net_index, fault_type] : faults) {
    request.base.faults.push_back(SequenceFaultSpec{net_index, fault_type});
  }
  request.unknown = unknown;
  request.unknown_nets = unknown_nets;
  request.initial_unknown = initial_unknown;
  XSequenceGradeResult result;
  {
    py::gil_scoped_release release;
    result = grade_sequence_faults_x(json_path, cell_map_path, request,
                                     unsupported_policy, blackbox_instances,
                                     sim_threads, reference);
  }
  py::dict out;
  out["golden"] = sequence_golden_py(result.golden);
  out["first_definite"] = result.first_definite;
  out["first_possible"] = result.first_possible;
  return out;
}

// Multiple-observation-time detection (grade_sequence_faults_mot_x): the
// sequence as simulate_sequence_faults_x takes it, `compare[sample][output]`
// the bits compared (empty: all). Returns {"golden": as simulate_sequence_faults_x's;
// "outcome": per fault "detected" (every completion of the unknowns differs at
// some compared bit), "escapes" or "undecided" (a budget ran out, or a loop or a
// bus); "detected_by": the sample by which every completion has differed, or -1;
// "witness": with witness, per escaping fault a power-up value per flop (-1: not
// unknown), else empty}.
py::dict simulate_sequence_faults_mot_x_py(
    const std::string& json_path, const std::string& cell_map_path,
    const std::vector<std::string>& input_order,
    const std::vector<std::vector<bool>>& cycles, const std::vector<bool>& sample,
    const std::vector<std::string>& observe_outputs,
    const std::vector<std::vector<bool>>& compare,
    const std::vector<std::pair<uint32_t, uint8_t>>& faults,
    const std::vector<std::vector<bool>>& unknown, bool initial_unknown,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances, int sim_threads,
    double seconds_per_fault, int64_t max_variables, bool witness,
    bool initial_ff_value, const std::vector<bool>& fault_active,
    const std::vector<int>& unknown_nets) {
  XMotRequest request;
  SequenceGradeRequest& base = request.sequence.base;
  base.input_order = input_order;
  base.cycles = cycles;
  base.sample = sample;
  base.observe_outputs = observe_outputs;
  base.initial_ff_value = initial_ff_value;
  base.fault_active = fault_active;
  for (const auto& [net_index, fault_type] : faults) {
    base.faults.push_back(SequenceFaultSpec{net_index, fault_type});
  }
  request.sequence.unknown = unknown;
  request.sequence.unknown_nets = unknown_nets;
  request.sequence.initial_unknown = initial_unknown;
  request.compare = compare;
  request.seconds_per_fault = seconds_per_fault;
  request.max_variables = max_variables;
  request.witness = witness;
  XMotResult result;
  {
    py::gil_scoped_release release;
    result = grade_sequence_faults_mot_x(json_path, cell_map_path, request,
                                         unsupported_policy, blackbox_instances,
                                         sim_threads);
  }
  py::list outcome;
  for (MotOutcome o : result.outcome) {
    outcome.append(o == MotOutcome::DETECTED  ? "detected"
                   : o == MotOutcome::ESCAPES ? "escapes"
                                              : "undecided");
  }
  py::dict out;
  out["golden"] = sequence_golden_py(result.golden);
  out["outcome"] = outcome;
  out["detected_by"] = result.detected_by;
  out["witness"] = result.witness;
  return out;
}

// The cells unsupported_cells = blackbox left out of the netlist's model
// (NormalizedGraph::unknown_cells), sorted.
std::vector<std::string> unknown_cell_instances_py(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances) {
  const CachedGraph& graph = load_cached_graph(
      json_path, cell_map_path, unsupported_policy, blackbox_instances);
  return {graph.ng.unknown_cells.begin(), graph.ng.unknown_cells.end()};
}

// The tester drivers of an X-mode graph built with the "+io" option: per inout pad bit
// a tristate buffer drives, (label, value input name, enable input name) -- the names
// the sequence simulators take as inputs (ir/tester_inout.hpp).
py::list tester_inouts_py(const std::string& json_path, const std::string& cell_map_path,
                          const std::string& unsupported_policy,
                          const std::vector<std::string>& blackbox_instances) {
  const CachedGraph& graph = load_cached_graph(
      json_path, cell_map_path, unsupported_policy, blackbox_instances);
  py::list out;
  for (const TesterInout& tester : graph.ng.tester_inouts) {
    out.append(py::make_tuple(tester.label, tester.label + kTesterValueSuffix,
                              tester.label + kTesterEnableSuffix));
  }
  return out;
}

py::list list_site_keys_py(const std::string& json_path,
                           const std::string& cell_map_path,
                           const std::string& unsupported_policy,
                           const std::vector<std::string>& blackbox_instances) {
  const CachedGraph& graph = load_cached_graph(
      json_path, cell_map_path, unsupported_policy, blackbox_instances);
  const CompiledSimGraph& cg = graph.cg;
  py::list out;
  for (uint32_t cidx = 0; cidx < static_cast<uint32_t>(cg.net_count); ++cidx) {
    py::dict row;
    row["compiled_net_index"] = cidx;
    row["yosys_net_id"] = cg.compiled_to_yosys[cidx];
    row["site_key"] = canonical_site_key(cg, cidx);
    if (cidx < cg.net_sites.size() &&
        cg.net_sites[cidx].kind == SiteKind::BRANCH) {
      row["kind"] = "branch";
      row["consumer_instance"] = cg.net_sites[cidx].consumer_instance;
      row["input_pin"] = cg.net_sites[cidx].input_pin;
    } else {
      row["kind"] = "stem";
    }
    out.append(row);
  }
  return out;
}

// Returns {fault_id: cone_support_size} for a batch of stuck-at sites. The
// support size is the number of nets in the fault's structural cone -- its
// transitive fan-out plus the fan-in feeding that fan-out. This approximates the
// per-fault SAT problem size (the cone-restricted CNF allocates good-machine
// variables over in_support and faulty-machine variables over in_outcone, and
// in_support contains in_outcone), so ordering faults by ascending support size
// runs the cheapest SAT calls first.
//
// The size is purely STRUCTURAL and so is independent of the test mode and
// observation set: only which observables a cone happens to reach depends on the
// mode, not the cone's size (see extract_fault_cone -- in_support/in_outcone are
// built without consulting the observable). The metric is therefore the same for
// FUNCTIONAL, INTEST and EXTEST, and no mode argument is needed.
//
// `net_indices[i]` is the CompiledNetIndex of fault `fault_ids[i]` -- the same
// COALESCE(atpg_compiled_net_index, compiled_net_index) the solver loads.
py::dict compute_fault_cone_sizes(
    const std::string& json_path, const std::string& cell_map_path,
    const std::vector<int64_t>& fault_ids,
    const std::vector<int64_t>& net_indices,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances) {
  if (fault_ids.size() != net_indices.size()) {
    throw std::invalid_argument(
        "compute_fault_cone_sizes: fault_ids and net_indices length mismatch");
  }
  const CachedGraph& graph = load_cached_graph(
      json_path, cell_map_path, unsupported_policy, blackbox_instances);
  const CompiledSimGraph& cg = graph.cg;

  // Build the driver index ONCE for the whole batch; extract_fault_cone is then
  // O(cone) per fault instead of rebuilding the O(net_count) index each time.
  const std::vector<int> driver = atpg::build_driver_index(cg);
  // Support size does not depend on the observation set, so pass an empty flag
  // (reached_observables is left empty and ignored).
  const std::vector<char> kNoObservable;

  py::dict out;
  for (size_t i = 0; i < fault_ids.size(); ++i) {
    const int64_t net = net_indices[i];
    int support = 0;
    if (net >= 0 && net < cg.net_count) {
      const atpg::FaultCone cone = atpg::extract_fault_cone(
          cg, static_cast<uint32_t>(net), driver, kNoObservable);
      support = static_cast<int>(
          std::count(cone.in_support.begin(), cone.in_support.end(), 1));
    }
    out[py::int_(fault_ids[i])] = support;
  }
  return out;
}

// Per-fault structural classification for the undetected-fault reason report:
//   {fault_id: {"reaches_observable": bool, "reachable_from_pi": bool}}.
// A fault that is not reachable_from_pi is structurally UNCONTROLLABLE. Mirrors
// compute_fault_cone_sizes' graph loading; net_indices[i] is fault_ids[i]'s
// CompiledNetIndex. Controllable points are real PIs + pseudo-PIs (blackbox /
// scan pseudo-inputs); observables are cg.observable (POs + TPs).
py::dict compute_fault_structural_reasons(
    const std::string& json_path, const std::string& cell_map_path,
    const std::vector<int64_t>& fault_ids,
    const std::vector<int64_t>& net_indices,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances,
    const std::vector<int64_t>& reconvergent_yosys_ids) {
  if (fault_ids.size() != net_indices.size()) {
    throw std::invalid_argument(
        "compute_fault_structural_reasons: fault_ids and net_indices length "
        "mismatch");
  }
  const CachedGraph& graph = load_cached_graph(
      json_path, cell_map_path, unsupported_policy, blackbox_instances);
  const CompiledSimGraph& cg = graph.cg;
  const std::vector<int> driver = atpg::build_driver_index(cg);

  const size_t n = static_cast<size_t>(cg.net_count);
  std::vector<char> observable(n, 0);
  for (int o : cg.observable) {
    if (o >= 0 && o < cg.net_count) observable[static_cast<size_t>(o)] = 1;
  }
  std::vector<char> controllable(n, 0);
  for (int p : cg.pi_nets) {
    if (p >= 0 && p < cg.net_count) controllable[static_cast<size_t>(p)] = 1;
  }
  for (int p : cg.pseudo_pi_nets) {
    if (p >= 0 && p < cg.net_count) controllable[static_cast<size_t>(p)] = 1;
  }

  // Optional reconvergent-stem set (Yosys IDs -> compiled flag) for the
  // bottleneck_net join. Empty => bottleneck not computed.
  const bool have_reconv = !reconvergent_yosys_ids.empty();
  std::vector<char> reconvergent(n, 0);
  for (int64_t yid : reconvergent_yosys_ids) {
    const auto it = cg.yosys_to_compiled.find(static_cast<int>(yid));
    if (it != cg.yosys_to_compiled.end()) {
      const int cidx = it->second;
      if (cidx >= 0 && cidx < cg.net_count) {
        reconvergent[static_cast<size_t>(cidx)] = 1;
      }
    }
  }

  py::dict out;
  for (size_t i = 0; i < fault_ids.size(); ++i) {
    const int64_t net = net_indices[i];
    py::dict d;
    if (net >= 0 && net < cg.net_count) {
      const atpg::FaultStructuralReason r = atpg::structural_reason(
          cg, static_cast<uint32_t>(net), driver, observable, controllable);
      d["reaches_observable"] = r.reaches_observable;
      d["reachable_from_pi"] = r.reachable_from_pi;
      if (have_reconv) {
        const int b = atpg::nearest_reconvergent_stem(
            cg, static_cast<uint32_t>(net), driver, reconvergent);
        d["bottleneck_yosys_id"] =
            (b >= 0) ? cg.compiled_to_yosys[static_cast<size_t>(b)] : -1;
      }
    } else {
      // Unknown net index: don't assert any structural reason.
      d["reaches_observable"] = true;
      d["reachable_from_pi"] = true;
      if (have_reconv) d["bottleneck_yosys_id"] = -1;
    }
    out[py::int_(fault_ids[i])] = d;
  }
  return out;
}

// atpg::combinational_reach from Yosys net IDs, answered in Yosys IDs:
//   {"observable": sorted IDs of the observed nets the walk reaches,
//    "flop_inputs": [(flop output net ID, pin), ...]}
// where pin names the flop input slot the walk arrived at: data, clock,
// clear, enable, preset, scan_in or scan_enable.
py::dict combinational_reach_py(const std::string& json_path,
                                const std::string& cell_map_path,
                                const std::vector<int>& source_nets,
                                const std::string& unsupported_policy,
                                const std::vector<std::string>& blackbox_instances) {
  static const char* const kFlopPins[] = {"data",   "clock",   "clear",
                                          "preset", "scan_in", "scan_enable"};
  const CachedGraph& graph = load_cached_graph(
      json_path, cell_map_path, unsupported_policy, blackbox_instances);
  const CompiledSimGraph& cg = graph.cg;
  std::vector<uint32_t> sources;
  sources.reserve(source_nets.size());
  for (int yid : source_nets) {
    const auto it = cg.yosys_to_compiled.find(yid);
    if (it == cg.yosys_to_compiled.end()) {
      throw std::invalid_argument("combinational_reach: net " +
                                  std::to_string(yid) + " is not in the netlist");
    }
    sources.push_back(static_cast<uint32_t>(it->second));
  }
  const atpg::CombinationalReach reach = atpg::combinational_reach(cg, sources);
  std::vector<char> reached(static_cast<size_t>(cg.net_count), 0);
  for (uint32_t net : reach.nets) {
    reached[net] = 1;
  }
  std::vector<int> observable;
  for (int cidx : cg.observable) {
    if (reached[static_cast<size_t>(cidx)]) {
      observable.push_back(cg.compiled_to_yosys[static_cast<size_t>(cidx)]);
    }
  }
  std::sort(observable.begin(), observable.end());
  py::list flop_inputs;
  for (const auto& [node, slot] : reach.flop_inputs) {
    const SimNode& ff = cg.nodes[node];
    // Slot 2 carries a clear or an enable, never both (GraphCompiler).
    const bool enable = slot == 2 && cg.ff_configs[ff.ff_cfg].has_enable;
    flop_inputs.append(py::make_tuple(cg.compiled_to_yosys[ff.out],
                                      enable ? "enable" : kFlopPins[slot]));
  }
  py::dict out;
  out["observable"] = observable;
  out["flop_inputs"] = flop_inputs;
  return out;
}

// --- The X engine's counterparts ([simulation] engine = x, an X-mode graph:
// the policy string ends in "+x"). Each powers flops and latches up unknown and
// tells a definite detection (a 0 against a 1) from a possible one (the good
// output known, the faulty one unknown).

// compaction_detections_preloaded on the X engine: {"definite": [...],
// "possible": [...]} fault ids.
py::dict compaction_detections_preloaded_x_py(
    const std::string& json_path, const std::string& cell_map_path,
    const std::map<std::string, bool>& vector,
    const std::vector<std::string>& input_order,
    const std::vector<std::tuple<int64_t, uint32_t, uint8_t>>& targets,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances) {
  const atpg::XDetections d = atpg::detect_with_vector_x(
      json_path, cell_map_path, vector, input_order, targets_from_triples(targets),
      unsupported_policy, blackbox_instances);
  py::dict out;
  out["definite"] = d.definite;
  out["possible"] = d.possible;
  return out;
}

// compaction_pair_detections_preloaded on the X engine: {"definite": [...],
// "possible": [...]} fault ids.
py::dict compaction_pair_detections_preloaded_x_py(
    const std::string& json_path, const std::string& cell_map_path,
    const std::map<std::string, bool>& launch,
    const std::map<std::string, bool>& capture,
    const std::vector<std::string>& input_order,
    const std::vector<std::tuple<int64_t, uint32_t, uint8_t>>& targets,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances,
    const std::vector<std::string>& capture_unknown) {
  const atpg::XDetections d = atpg::detect_with_pair_x(
      json_path, cell_map_path, launch, capture, input_order,
      targets_from_triples(targets), unsupported_policy, blackbox_instances,
      capture_unknown);
  py::dict out;
  out["definite"] = d.definite;
  out["possible"] = d.possible;
  return out;
}

// simulate_transition_incremental on the X engine: rows {fault_id,
// vector_index, possible}.
py::list simulate_transition_incremental_x_py(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t campaign_id, int64_t run_id,
    const std::vector<atpg::VectorPair>& new_pairs,
    const std::vector<std::string>& input_order,
    const std::vector<int64_t>& fault_ids, int64_t vector_start_index,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances, int sim_threads) {
  std::vector<atpg::XProgressiveDetection> detections;
  {
    py::gil_scoped_release release;
    detections = atpg::simulate_transition_incremental_x(
        json_path, cell_map_path, db_path, campaign_id, run_id, new_pairs,
        input_order, fault_ids, vector_start_index, unsupported_policy,
        blackbox_instances, sim_threads);
  }
  py::list out;
  for (const auto& det : detections) {
    py::dict row;
    row["fault_id"] = det.fault_id;
    row["vector_index"] = det.vector_index;
    row["possible"] = det.possible;
    out.append(row);
  }
  return out;
}

// simulate_incremental on the X engine: rows {fault_id, vector_index, possible}.
py::list simulate_incremental_x_py(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t campaign_id, int64_t run_id,
    const std::vector<std::map<std::string, bool>>& new_vectors,
    const std::vector<std::string>& input_order,
    const std::vector<int64_t>& fault_ids, int64_t vector_start_index,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances, int sim_threads) {
  std::vector<atpg::XProgressiveDetection> detections;
  {
    py::gil_scoped_release release;
    detections = atpg::simulate_incremental_x(
        json_path, cell_map_path, db_path, campaign_id, run_id, new_vectors,
        input_order, fault_ids, vector_start_index, unsupported_policy,
        blackbox_instances, sim_threads);
  }
  py::list out;
  for (const auto& det : detections) {
    py::dict row;
    row["fault_id"] = det.fault_id;
    row["vector_index"] = det.vector_index;
    row["possible"] = det.possible;
    out.append(row);
  }
  return out;
}

// simulate_to_db on the X engine. A definite detection drops a fault; a
// possible one marks it 'possible' and keeps it graded by the later vectors,
// which may still detect it definitely. coverage_percent credits each possible
// fault with possible_credit (0..1) of a detection.
py::dict simulate_to_db_x(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t campaign_id,
    const std::vector<std::map<std::string, bool>>& raw_vectors,
    const std::vector<std::string>& input_order, const std::string& vector_source,
    bool include_clock_faults, bool include_reset_faults, bool collapsing,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances, double possible_credit) {
  const CachedGraph& graph = load_cached_graph(
      json_path, cell_map_path, unsupported_policy, blackbox_instances);
  const ParsedGraph& parsed = graph.parsed;
  const NormalizedGraph& ng = graph.ng;
  const CompiledSimGraph& cg = graph.cg;

  EnumeratorOptions options;
  options.include_clock_faults = include_clock_faults;
  options.include_reset_faults = include_reset_faults;
  std::vector<CompactFault> faults = enumerate_faults(ng, cg, options);
  if (collapsing) {
    faults = collapse_primitive_faults(ng, cg, std::move(faults));
  }

  const std::vector<TestVector> vectors = convert_vectors(parsed, raw_vectors);
  std::vector<size_t> active;
  std::vector<CompactFault> graded;
  for (size_t i = 0; i < faults.size(); ++i) {
    faults[i].status = FaultStatus::UNDETECTED;
    if (faults[i].exclusion == FaultExclusion::NONE &&
        faults[i].collapsed_into == UINT32_MAX) {
      active.push_back(i);
      graded.push_back(faults[i]);
    }
  }
  const XFirstDetections first = first_detections_x(cg, graded, vectors, {}, {}, 1);
  for (size_t i = 0; i < active.size(); ++i) {
    if (first.definite[i] != kNotDetected) {
      faults[active[i]].status = FaultStatus::DETECTED;
      faults[active[i]].detected_by_vector = first.definite[i] + 1;
    } else if (first.possible[i] != kNotDetected) {
      faults[active[i]].status = FaultStatus::POSSIBLE;
    }
  }

  db::init_database(db_path);
  const int64_t run_id = db::start_run(
      db_path, campaign_id, vector_source, static_cast<int64_t>(vectors.size()));
  db::write_vectors(db_path, campaign_id, run_id, vector_source,
                    vector_patterns(raw_vectors, input_order));
  db::write_faults(db_path, campaign_id, run_id, ng, cg, faults);
  const db::CoverageSummary summary =
      db::summarize(db_path, campaign_id, possible_credit);
  db::complete_run(db_path, run_id, summary.coverage_percent);
  py::dict result = summary_to_dict(summary);
  result["run_id"] = run_id;
  return result;
}

}  // namespace faultflow

PYBIND11_MODULE(_faultflow_core, m) {
  m.doc() = "faultflow C++ data-plane bindings";
#ifdef __OPTIMIZE__
  m.attr("optimized") = true;
#else
  m.attr("optimized") = false;
#endif
  m.def("simulate_to_db", &faultflow::simulate_to_db, py::arg("json_path"),
        py::arg("cell_map_path"), py::arg("db_path"), py::arg("campaign_id"),
        py::arg("vectors"), py::arg("input_order"), py::arg("vector_source"),
        py::arg("include_clock_faults") = false,
        py::arg("include_reset_faults") = false, py::arg("collapsing") = false,
        py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{});
  m.def(
      "eval_gate",
      [](const std::string& gate_type, const std::vector<bool>& inputs) {
        return faultflow::eval_gate_scalar(
            faultflow::gate_type_from_name(gate_type), inputs);
      },
      py::arg("gate_type"), py::arg("inputs"),
      "One gate's output, by its cell-map gate_type name (gate_eval.cpp).");
  m.def("gate_type_names", &faultflow::gate_type_names,
        "Every gate_type name a cell map may give, sorted.");
  m.def("fault_free_outputs", &faultflow::fault_free_outputs, py::arg("json_path"),
        py::arg("cell_map_path"), py::arg("vectors"), py::arg("input_order"),
        py::arg("output_order"), py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{});
  m.def("fault_free_sequence_outputs", &faultflow::fault_free_sequence_outputs,
        py::arg("json_path"), py::arg("cell_map_path"), py::arg("sequences"),
        py::arg("input_order"), py::arg("output_order"),
        py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{});
  m.def("atpg_random_vectors", &faultflow::atpg_random_vectors,
        py::arg("input_order"), py::arg("count"), py::arg("seed"));
  m.def("ensure_faults_enumerated", &faultflow::ensure_faults_enumerated_py,
        py::arg("json_path"), py::arg("cell_map_path"), py::arg("db_path"),
        py::arg("campaign_id"), py::arg("include_clock_faults") = false,
        py::arg("include_reset_faults") = false, py::arg("collapsing") = false,
        py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("clock_sites") = std::set<std::string>{},
        py::arg("reset_sites") = std::set<std::string>{});
  m.def("solve_fault_atpg", &faultflow::solve_fault_atpg, py::arg("json_path"),
        py::arg("cell_map_path"), py::arg("db_path"), py::arg("fault_id"),
        py::arg("blocked_patterns"), py::arg("conflict_limit") = 100000,
        py::arg("sat_timeout_seconds") = 10,
        py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("cone_restrict") = true,
        py::arg("incremental") = false, py::arg("net_index_override") = -1,
        py::arg("seed_width") = 0,
        py::arg("seeded_inputs") = faultflow::atpg::SeedRows{},
        py::arg("seed_defs") = faultflow::atpg::SeedDefs{},
        py::arg("held_inputs") = faultflow::atpg::HeldInputs{});
  m.def("verify_fault_candidate", &faultflow::verify_fault_candidate,
        py::arg("json_path"), py::arg("cell_map_path"), py::arg("db_path"),
        py::arg("fault_id"), py::arg("vector"),
        py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{});
  m.def("simulate_incremental", &faultflow::simulate_incremental_py,
        py::arg("json_path"), py::arg("cell_map_path"), py::arg("db_path"),
        py::arg("campaign_id"), py::arg("run_id"), py::arg("new_vectors"),
        py::arg("input_order"), py::arg("fault_ids"),
        py::arg("vector_start_index"), py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("sim_threads") = 1);
  m.def("simulate_tentative", &faultflow::simulate_tentative_py,
        py::arg("json_path"), py::arg("cell_map_path"), py::arg("db_path"),
        py::arg("vector"), py::arg("input_order"), py::arg("fault_ids"),
        py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{});
  m.def("simulate_tentative_preloaded", &faultflow::simulate_tentative_preloaded_py,
        py::arg("json_path"), py::arg("cell_map_path"), py::arg("preloaded"),
        py::arg("vector"), py::arg("input_order"),
        py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("sim_threads") = 1);
  m.def("simulate_transition_tentative_preloaded",
        &faultflow::simulate_transition_tentative_preloaded_py,
        py::arg("json_path"), py::arg("cell_map_path"), py::arg("preloaded"),
        py::arg("launch"), py::arg("capture"), py::arg("input_order"),
        py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("sim_threads") = 1);
  // Transition model (combinational broadside two-pattern) entry points.
  m.def("atpg_random_vector_pairs", &faultflow::atpg_random_vector_pairs,
        py::arg("input_order"), py::arg("count"), py::arg("seed"));
  m.def("export_fault_cnf", &faultflow::export_fault_cnf, py::arg("json_path"),
        py::arg("cell_map_path"), py::arg("db_path"), py::arg("fault_id"),
        py::arg("dimacs_path"), py::arg("transition") = false,
        py::arg("sat_timeout_seconds") = 10,
        py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("cone_restrict") = true);
  m.def("solve_transition_fault_atpg", &faultflow::solve_transition_fault_atpg,
        py::arg("json_path"), py::arg("cell_map_path"), py::arg("db_path"),
        py::arg("fault_id"), py::arg("blocked_patterns"),
        py::arg("conflict_limit") = 100000, py::arg("sat_timeout_seconds") = 10,
        py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("cone_restrict") = true, py::arg("net_index_override") = -1);
  m.def("solve_scan_transition_fault_atpg",
        &faultflow::solve_scan_transition_fault_atpg, py::arg("json_path"),
        py::arg("cell_map_path"), py::arg("db_path"), py::arg("fault_id"),
        py::arg("blocked_patterns"), py::arg("conflict_limit") = 100000,
        py::arg("sat_timeout_seconds") = 10,
        py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("cone_restrict") = true, py::arg("net_index_override") = -1,
        py::arg("seed_width") = 0,
        py::arg("seeded_inputs") = faultflow::atpg::SeedRows{},
        py::arg("seed_defs") = faultflow::atpg::SeedDefs{},
        py::arg("held_inputs") = faultflow::atpg::HeldInputs{});
  m.def("solve_scan_los_transition_fault_atpg",
        &faultflow::solve_scan_los_transition_fault_atpg, py::arg("json_path"),
        py::arg("cell_map_path"), py::arg("db_path"), py::arg("fault_id"),
        py::arg("couple_ports"), py::arg("head_ppi_ports"),
        py::arg("blocked_patterns"), py::arg("conflict_limit") = 100000,
        py::arg("sat_timeout_seconds") = 10,
        py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("cone_restrict") = true, py::arg("net_index_override") = -1,
        py::arg("seed_width") = 0,
        py::arg("seeded_inputs") = faultflow::atpg::SeedRows{},
        py::arg("seeded_heads") = faultflow::atpg::SeedRows{},
        py::arg("seed_defs") = faultflow::atpg::SeedDefs{},
        py::arg("select_nets") = std::map<std::string, int64_t>{},
        py::arg("held_inputs") = faultflow::atpg::HeldInputs{});
  m.def("verify_transition_candidate", &faultflow::verify_transition_candidate,
        py::arg("json_path"), py::arg("cell_map_path"), py::arg("db_path"),
        py::arg("fault_id"), py::arg("launch"), py::arg("capture"),
        py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{});
  m.def("simulate_transition_incremental",
        &faultflow::simulate_transition_incremental_py, py::arg("json_path"),
        py::arg("cell_map_path"), py::arg("db_path"), py::arg("campaign_id"),
        py::arg("run_id"), py::arg("new_pairs"), py::arg("input_order"),
        py::arg("fault_ids"), py::arg("vector_start_index"),
        py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("sim_threads") = 1);
  m.def("simulate_transition_tentative",
        &faultflow::simulate_transition_tentative_py, py::arg("json_path"),
        py::arg("cell_map_path"), py::arg("db_path"), py::arg("launch"),
        py::arg("capture"), py::arg("input_order"), py::arg("fault_ids"),
        py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{});
  m.def("compaction_detections", &faultflow::compaction_detections_py,
        py::arg("json_path"), py::arg("cell_map_path"), py::arg("db_path"),
        py::arg("vector"), py::arg("input_order"), py::arg("fault_ids"),
        py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{});
  m.def("compaction_pair_detections",
        &faultflow::compaction_pair_detections_py, py::arg("json_path"),
        py::arg("cell_map_path"), py::arg("db_path"), py::arg("launch"),
        py::arg("capture"), py::arg("input_order"), py::arg("fault_ids"),
        py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{});
  m.def("compaction_detections_preloaded",
        &faultflow::compaction_detections_preloaded_py, py::arg("json_path"),
        py::arg("cell_map_path"), py::arg("vector"), py::arg("input_order"),
        py::arg("targets"), py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{});
  m.def("compaction_needed_inputs", &faultflow::compaction_needed_inputs_py,
        py::arg("json_path"), py::arg("cell_map_path"), py::arg("patterns"),
        py::arg("input_order"), py::arg("targets"), py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{}, py::arg("threads") = 0,
        py::arg("capture_from") = py::none());
  m.def("compaction_detections_preloaded_x",
        &faultflow::compaction_detections_preloaded_x_py, py::arg("json_path"),
        py::arg("cell_map_path"), py::arg("vector"), py::arg("input_order"),
        py::arg("targets"), py::arg("unsupported_policy") = "fail+x",
        py::arg("blackbox_instances") = std::vector<std::string>{});
  m.def("simulate_incremental_x", &faultflow::simulate_incremental_x_py,
        py::arg("json_path"), py::arg("cell_map_path"), py::arg("db_path"),
        py::arg("campaign_id"), py::arg("run_id"), py::arg("new_vectors"),
        py::arg("input_order"), py::arg("fault_ids"),
        py::arg("vector_start_index"), py::arg("unsupported_policy") = "fail+x",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("sim_threads") = 1);
  m.def("compaction_pair_detections_preloaded_x",
        &faultflow::compaction_pair_detections_preloaded_x_py, py::arg("json_path"),
        py::arg("cell_map_path"), py::arg("launch"), py::arg("capture"),
        py::arg("input_order"), py::arg("targets"),
        py::arg("unsupported_policy") = "fail+x",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("capture_unknown") = std::vector<std::string>{});
  m.def("simulate_transition_incremental_x",
        &faultflow::simulate_transition_incremental_x_py, py::arg("json_path"),
        py::arg("cell_map_path"), py::arg("db_path"), py::arg("campaign_id"),
        py::arg("run_id"), py::arg("new_pairs"), py::arg("input_order"),
        py::arg("fault_ids"), py::arg("vector_start_index"),
        py::arg("unsupported_policy") = "fail+x",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("sim_threads") = 1);
  m.def("verify_transition_candidate_x",
        &faultflow::atpg::verify_transition_fault_vector_x, py::arg("json_path"),
        py::arg("cell_map_path"), py::arg("db_path"), py::arg("fault_id"),
        py::arg("launch"), py::arg("capture"),
        py::arg("unsupported_policy") = "fail+x",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("capture_unknown") = std::vector<std::string>{},
        "2 when the pair detects the transition definitely on the X engine, 1 "
        "when only possibly, 0 when not; capture_unknown: inputs unknown in the "
        "capture frame.");
  m.def("verify_fault_candidate_x", &faultflow::atpg::verify_fault_vector_x,
        py::arg("json_path"), py::arg("cell_map_path"), py::arg("db_path"),
        py::arg("fault_id"), py::arg("vector"),
        py::arg("unsupported_policy") = "fail+x",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        "2 when the vector detects the fault definitely on the X engine, 1 when "
        "only possibly, 0 when not.");
  m.def("simulate_to_db_x", &faultflow::simulate_to_db_x, py::arg("json_path"),
        py::arg("cell_map_path"), py::arg("db_path"), py::arg("campaign_id"),
        py::arg("vectors"), py::arg("input_order"), py::arg("vector_source"),
        py::arg("include_clock_faults") = false,
        py::arg("include_reset_faults") = false, py::arg("collapsing") = false,
        py::arg("unsupported_policy") = "fail+x",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("possible_credit") = 0.5);
  m.def("compaction_pair_detections_preloaded",
        &faultflow::compaction_pair_detections_preloaded_py,
        py::arg("json_path"), py::arg("cell_map_path"), py::arg("launch"),
        py::arg("capture"), py::arg("input_order"), py::arg("targets"),
        py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{});
  m.def("invalidate_stale_redundant", &faultflow::invalidate_stale_redundant_py,
        py::arg("db_path"), py::arg("campaign_id"),
        py::arg("redundancy_model_id"));
  m.def("append_vectors", &faultflow::append_vectors_py, py::arg("db_path"),
        py::arg("campaign_id"), py::arg("run_id"), py::arg("source"),
        py::arg("patterns"), py::arg("start_index"),
        py::arg("launch_patterns") = std::vector<std::string>{});
  m.def("mark_fault_redundant", &faultflow::mark_fault_redundant_py,
        py::arg("db_path"), py::arg("fault_id"), py::arg("redundancy_model_id"));
  m.def("mark_fault_protocol_unresolved",
        &faultflow::mark_fault_protocol_unresolved_py, py::arg("db_path"),
        py::arg("fault_id"));
  m.def("mark_fault_compression_unresolved",
        &faultflow::mark_fault_compression_unresolved_py, py::arg("db_path"),
        py::arg("fault_id"));
  m.def("mark_fault_compaction_unresolved",
        &faultflow::mark_fault_compaction_unresolved_py, py::arg("db_path"),
        py::arg("fault_id"));
  m.def("mark_fault_blackbox_unresolved",
        &faultflow::mark_fault_blackbox_unresolved_py, py::arg("db_path"),
        py::arg("fault_id"));
  m.def("mark_fault_hold_unresolved", &faultflow::mark_fault_hold_unresolved_py,
        py::arg("db_path"), py::arg("fault_id"));
  m.def("complete_run_with_atpg", &faultflow::complete_run_with_atpg_py,
        py::arg("db_path"), py::arg("run_id"), py::arg("coverage_percent"),
        py::arg("terminal_reason"), py::arg("rounds"), py::arg("sat"),
        py::arg("unsat"), py::arg("timeout"), py::arg("unknown"),
        py::arg("rejected"), py::arg("generated"), py::arg("accepted"));
  m.def("update_run_vector_count", &faultflow::update_run_vector_count_py,
        py::arg("db_path"), py::arg("run_id"), py::arg("vector_count"));
  for (const auto& [name, fn] :
       {std::pair{"simulate_scan_pattern",
                  &faultflow::simulate_scan_pattern_on<false>},
        std::pair{"simulate_scan_pattern_bit_parallel",
                  &faultflow::simulate_scan_pattern_on<true>}}) {
    m.def(name, fn, py::arg("json_path"), py::arg("cell_map_path"),
          py::arg("clock_ports"),
          py::arg("clock_off_states") = std::vector<bool>{},
          py::arg("scan_enable_port"), py::arg("scan_input_ports"),
          py::arg("scan_output_ports"), py::arg("functional_output_ports"),
          py::arg("max_chain_length"), py::arg("load_seqs"),
          py::arg("capture_pi_values"), py::arg("unsupported_policy") = "fail",
          py::arg("loc_two_capture") = false, py::arg("los_two_capture") = false,
          py::arg("los_launch_scan_in") = std::map<int, bool>{},
          py::arg("active_clock_ports") = std::vector<std::string>{},
          py::arg("blackbox_instances") = std::vector<std::string>{},
          py::arg("preamble_cycles") = 0,
          py::arg("shift_pi_values") = std::map<std::string, bool>{},
          py::arg("setup_cycles") = std::vector<faultflow::SetupCyclePy>{},
          py::arg("functional_scan_inputs") = std::vector<std::string>{});
  }
  m.def("simulate_scan_protocol_faults",
        &faultflow::simulate_scan_protocol_faults_py,
        py::arg("json_path"), py::arg("cell_map_path"),
        py::arg("clock_ports"),
        py::arg("clock_off_states") = std::vector<bool>{},
        py::arg("scan_enable_port"), py::arg("scan_input_ports"),
        py::arg("scan_output_ports"), py::arg("functional_output_ports"),
        py::arg("max_chain_length"), py::arg("load_seqs"),
        py::arg("capture_pi_values"), py::arg("faults"),
        py::arg("unsupported_policy") = "fail",
        py::arg("loc_two_capture") = false, py::arg("los_two_capture") = false,
        py::arg("los_launch_scan_in") = std::map<int, bool>{},
        py::arg("active_clock_ports") = std::vector<std::string>{},
        py::arg("sim_threads") = 1, py::arg("capture_diffs") = false,
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("unload_mask") = std::map<int, std::vector<bool>>{},
        py::arg("preamble_cycles") = 0,
        py::arg("shift_pi_values") = std::map<std::string, bool>{},
        py::arg("setup_cycles") = std::vector<faultflow::SetupCyclePy>{},
        py::arg("functional_scan_inputs") = std::vector<std::string>{},
        py::arg("stuck_at") = false, py::arg("fault_free_unload") = false);
  m.def("simulate_scan_pattern_x", &faultflow::simulate_scan_pattern_x_py,
        py::arg("json_path"), py::arg("cell_map_path"), py::arg("clock_ports"),
        py::arg("clock_off_states") = std::vector<bool>{},
        py::arg("scan_enable_port"), py::arg("scan_input_ports"),
        py::arg("scan_output_ports"), py::arg("functional_output_ports"),
        py::arg("max_chain_length"), py::arg("load_seqs"),
        py::arg("capture_pi_values"), py::arg("unsupported_policy") = "fail+x",
        py::arg("active_clock_ports") = std::vector<std::string>{},
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("preamble_cycles") = 0,
        py::arg("shift_pi_values") = std::map<std::string, bool>{},
        py::arg("setup_cycles") = std::vector<faultflow::SetupCyclePy>{},
        py::arg("unknown_nets") = std::vector<int>{},
        py::arg("loc_two_capture") = false, py::arg("los_two_capture") = false,
        py::arg("los_launch_scan_in") = std::map<int, bool>{},
        py::arg("functional_scan_inputs") = std::vector<std::string>{},
        "simulate_scan_pattern on the X engine: every flop powered up X, the "
        "unknown_nets (Yosys ids) X in every cycle; values True/False/None.");
  m.def("simulate_scan_protocol_faults_x",
        &faultflow::simulate_scan_protocol_faults_x_py, py::arg("json_path"),
        py::arg("cell_map_path"), py::arg("clock_ports"),
        py::arg("clock_off_states") = std::vector<bool>{},
        py::arg("scan_enable_port"), py::arg("scan_input_ports"),
        py::arg("scan_output_ports"), py::arg("functional_output_ports"),
        py::arg("max_chain_length"), py::arg("load_seqs"),
        py::arg("capture_pi_values"), py::arg("faults"),
        py::arg("unsupported_policy") = "fail+x",
        py::arg("active_clock_ports") = std::vector<std::string>{},
        py::arg("sim_threads") = 1, py::arg("capture_diffs") = false,
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("unload_mask") = std::map<int, std::vector<bool>>{},
        py::arg("preamble_cycles") = 0,
        py::arg("shift_pi_values") = std::map<std::string, bool>{},
        py::arg("setup_cycles") = std::vector<faultflow::SetupCyclePy>{},
        py::arg("unknown_nets") = std::vector<int>{}, py::arg("reference") = false,
        py::arg("loc_two_capture") = false, py::arg("los_two_capture") = false,
        py::arg("los_launch_scan_in") = std::map<int, bool>{},
        py::arg("functional_scan_inputs") = std::vector<std::string>{});
  m.def("scan_load_active_x", &faultflow::scan::scan_load_active_x, py::arg("json_path"),
        py::arg("cell_map_path"), py::arg("nets"),
        py::arg("unsupported_policy") = "fail+x",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::call_guard<py::gil_scoped_release>(),
        "Per compiled net: whether the X scan protocol runs a stuck-at on it in "
        "the load (off the scan path, in a graph holding a latch or a loop).");
  m.def("fault_free_outputs_x", &faultflow::fault_free_outputs_x_py,
        py::arg("json_path"), py::arg("cell_map_path"), py::arg("vectors"),
        py::arg("input_order"), py::arg("output_order"),
        py::arg("unsupported_policy") = "fail+x",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("unknown_inputs") = std::vector<std::string>{});
  m.def("fault_free_sequence_outputs_x", &faultflow::fault_free_sequence_outputs_x_py,
        py::arg("json_path"), py::arg("cell_map_path"), py::arg("sequences"),
        py::arg("input_order"), py::arg("output_order"),
        py::arg("unsupported_policy") = "fail+x",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("initial_unknown") = false);
  m.def("fault_free_pair_outputs_x", &faultflow::fault_free_pair_outputs_x_py,
        py::arg("json_path"), py::arg("cell_map_path"), py::arg("launch"),
        py::arg("capture"), py::arg("input_order"), py::arg("output_order"),
        py::arg("unsupported_policy") = "fail+x",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("capture_unknown") = std::vector<std::string>{});
  m.def("simulate_sequence_faults", &faultflow::simulate_sequence_faults_py,
        py::arg("json_path"), py::arg("cell_map_path"), py::arg("input_order"),
        py::arg("cycles"), py::arg("sample"), py::arg("observe_outputs"),
        py::arg("faults"), py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("sim_threads") = 1, py::arg("reference") = false,
        py::arg("initial_ff_value") = false,
        py::arg("fault_active") = std::vector<bool>{});
  m.def("trace_sequence", &faultflow::trace_sequence_py, py::arg("json_path"),
        py::arg("cell_map_path"), py::arg("input_order"), py::arg("cycles"),
        py::arg("nets"),
        py::arg("fault") = std::vector<std::pair<uint32_t, uint8_t>>{},
        py::arg("fault_active") = std::vector<bool>{},
        py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("power_ups") = 2, py::arg("sample") = std::vector<bool>{});
  m.def("simulate_sequence_faults_x", &faultflow::simulate_sequence_faults_x_py,
        py::arg("json_path"), py::arg("cell_map_path"), py::arg("input_order"),
        py::arg("cycles"), py::arg("sample"), py::arg("observe_outputs"),
        py::arg("faults"),
        py::arg("unknown") = std::vector<std::vector<bool>>{},
        py::arg("initial_unknown") = true, py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("sim_threads") = 1, py::arg("reference") = false,
        py::arg("initial_ff_value") = false,
        py::arg("fault_active") = std::vector<bool>{},
        py::arg("unknown_nets") = std::vector<int>{});
  m.def("simulate_sequence_faults_mot_x", &faultflow::simulate_sequence_faults_mot_x_py,
        py::arg("json_path"), py::arg("cell_map_path"), py::arg("input_order"),
        py::arg("cycles"), py::arg("sample"), py::arg("observe_outputs"),
        py::arg("compare"), py::arg("faults"),
        py::arg("unknown") = std::vector<std::vector<bool>>{},
        py::arg("initial_unknown") = true, py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("sim_threads") = 1, py::arg("seconds_per_fault") = 60.0,
        py::arg("max_variables") = int64_t{4000000}, py::arg("witness") = false,
        py::arg("initial_ff_value") = false,
        py::arg("fault_active") = std::vector<bool>{},
        py::arg("unknown_nets") = std::vector<int>{});
  m.def("unknown_cell_instances", &faultflow::unknown_cell_instances_py,
        py::arg("json_path"), py::arg("cell_map_path"),
        py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{});
  m.def("tester_inouts", &faultflow::tester_inouts_py, py::arg("json_path"),
        py::arg("cell_map_path"), py::arg("unsupported_policy") = "fail+io+x",
        py::arg("blackbox_instances") = std::vector<std::string>{});
  m.def("list_site_keys", &faultflow::list_site_keys_py, py::arg("json_path"),
        py::arg("cell_map_path"), py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{});
  m.def("compute_fault_cone_sizes", &faultflow::compute_fault_cone_sizes,
        py::arg("json_path"), py::arg("cell_map_path"), py::arg("fault_ids"),
        py::arg("net_indices"), py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{});
  m.def("compute_fault_structural_reasons",
        &faultflow::compute_fault_structural_reasons, py::arg("json_path"),
        py::arg("cell_map_path"), py::arg("fault_ids"), py::arg("net_indices"),
        py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{},
        py::arg("reconvergent_yosys_ids") = std::vector<int64_t>{});
  m.def("combinational_reach", &faultflow::combinational_reach_py,
        py::arg("json_path"), py::arg("cell_map_path"), py::arg("source_nets"),
        py::arg("unsupported_policy") = "fail",
        py::arg("blackbox_instances") = std::vector<std::string>{});
}
