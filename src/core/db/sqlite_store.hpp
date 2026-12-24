#pragma once

#include <cstdint>
#include <map>
#include <string>
#include <vector>

#include "fault/effect/compact_fault.hpp"
#include "ir/compiled_graph/compiled_graph.hpp"
#include "ir/normalized_graph/normalized_graph.hpp"

namespace faultflow::db {

constexpr int kSchemaUserVersion = 10;

struct CoverageSummary {
  int64_t total_raw_faults = 0;
  int64_t denominator = 0;
  int64_t detected = 0;
  int64_t undetected = 0;
  int64_t redundant = 0;
  int64_t collapsed = 0;
  int64_t excluded_blackbox = 0;
  int64_t excluded_clock = 0;
  int64_t excluded_reset = 0;
  int64_t excluded_scan = 0;
  int64_t excluded_scan_internal = 0;
  int64_t excluded_scan_chain = 0;
  int64_t possible = 0;  // the X engine's possibly detected faults
  // NaN when the denominator is zero (Policy 3: never a number then); the run
  // row stores NULL and Python sees None.
  double coverage_percent = 0.0;
};

struct AtpgRunStats {
  std::string terminal_reason;
  int rounds = 0;
  int sat = 0;
  int unsat = 0;
  int timeout = 0;
  int unknown = 0;
  int rejected_candidates = 0;
  int generated_vectors = 0;
  int accepted_vectors = 0;
};

struct FaultRecord {
  int64_t id = 0;
  int64_t campaign_id = 0;
  uint32_t compiled_net_index = 0;
  FaultType type = FaultType::SA0;
  FaultStatus status = FaultStatus::UNDETECTED;
  FaultExclusion exclusion = FaultExclusion::NONE;
  uint32_t collapsed_into = UINT32_MAX;
  bool protocol_unresolved = false;
};

void init_database(const std::string& db_path);

int64_t fault_count(const std::string& db_path, int64_t campaign_id);

int64_t start_run(const std::string& db_path, int64_t campaign_id,
                  const std::string& vector_source, int64_t vector_count,
                  const std::string& initial_ff_state = "all_zero");

// `patterns` is the sampled (capture) frame. `launch_patterns`, when non-empty,
// is the parallel launch frame for transition vectors (must match `patterns`
// length); empty leaves launch_pattern='' (single-frame stuck-at).
void write_vectors(const std::string& db_path, int64_t campaign_id,
                   int64_t run_id, const std::string& source,
                   const std::vector<std::string>& patterns,
                   const std::vector<std::string>& launch_patterns = {});

void append_vectors(const std::string& db_path, int64_t campaign_id,
                    int64_t run_id, const std::string& source,
                    const std::vector<std::string>& patterns,
                    int64_t start_index,
                    const std::vector<std::string>& launch_patterns = {});

void write_faults(const std::string& db_path, int64_t campaign_id,
                  int64_t run_id, const NormalizedGraph& ng,
                  const CompiledSimGraph& cg,
                  const std::vector<CompactFault>& faults);

void insert_faults_if_empty(const std::string& db_path, int64_t campaign_id,
                            const NormalizedGraph& ng,
                            const CompiledSimGraph& cg,
                            const std::vector<CompactFault>& faults);

FaultRecord load_fault(const std::string& db_path, int64_t fault_id);

// Batch variant of load_fault: one connection + chunked "id IN (...)" queries
// instead of a fresh connection per id. Returns a map keyed by fault id; ids
// absent from the DB are simply absent from the map (callers decide how to
// treat a miss). Decoding matches load_fault column-for-column.
std::map<int64_t, FaultRecord> load_faults(
    const std::string& db_path, const std::vector<int64_t>& fault_ids);

void mark_fault_detected(const std::string& db_path, int64_t campaign_id,
                         int64_t run_id, int64_t fault_id,
                         int64_t vector_index);

// Batched form of mark_fault_detected: opens the DB and verifies the schema
// once, then marks every fault in one transaction (reusing two prepared
// statements). Row-for-row identical to calling mark_fault_detected per id,
// but avoids a DB open + commit per fault when one vector detects many faults.
void mark_faults_detected(const std::string& db_path, int64_t campaign_id,
                          int64_t run_id, int64_t vector_index,
                          const std::vector<int64_t>& fault_ids);

// The X engine's possible detections: each still-undetected fault in
// `fault_ids` becomes 'possible' (one transaction). A detected or redundant
// fault is left as it is; a later definite detection upgrades a possible one.
void mark_faults_possible(const std::string& db_path,
                          const std::vector<int64_t>& fault_ids);

void mark_fault_redundant(const std::string& db_path, int64_t fault_id,
                          const std::string& redundancy_model_id);

void mark_fault_protocol_unresolved(const std::string& db_path,
                                    int64_t fault_id);

// A fault SAT finds no test for through the scan-compression decompressor
// (every scan cell loaded from its seed) but does without it -- a genuine
// test exists, none is a load the decompressor can make -- reaches here
// instead of mark_fault_redundant. Leaves `status` untouched (same guard as
// mark_fault_protocol_unresolved: does not overwrite a detected fault) -- this
// is NOT an exclusion, the fault stays in the coverage denominator, same
// character as protocol_unresolved.
void mark_fault_compression_unresolved(const std::string& db_path,
                                       int64_t fault_id);

// A fault whose EVERY candidate_rejections entry (this campaign) is reason
// "compaction_indistinguishable" -- every witness SAT found detects it
// through the real, uncompacted scan-out ports, but its diff aliases to zero
// at every compacted output bit, every cycle, so no witness is
// distinguishable through the real (compacted) tester -- reaches here
// instead of mark_fault_redundant when SAT eventually reports UNSAT purely
// as an artifact of blocking every compaction-rejected witness. Leaves
// `status` untouched (same guard as mark_fault_protocol_unresolved /
// mark_fault_compression_unresolved: does not overwrite a detected fault) --
// this fires only at candidate-generation time, strictly before a fault is
// ever committed detected, never as a post-hoc audit of an already-detected
// fault. Not an exclusion -- the fault stays in the coverage denominator,
// same character as protocol_unresolved/compression_unresolved.
void mark_fault_compaction_unresolved(const std::string& db_path,
                                      int64_t fault_id);

// A scan fault that is UNSAT in the scan ATPG view (blackbox outputs tied to
// 0 and inputs unobserved: what the scan protocol sees) but SAT once the
// blackbox's outputs are free and its inputs observed: a test exists only if
// the blackbox could be driven or observed, which no scan test can do, so it
// is untestable because of the blackbox (Tessent's AU.BB), not redundant.
// Reaches here instead of mark_fault_redundant from the round loop's UNSAT
// branch. Leaves `status` untouched (same guard
// as mark_fault_protocol_unresolved: does not overwrite a detected fault) --
// not an exclusion, the fault stays in the coverage denominator.
void mark_fault_blackbox_unresolved(const std::string& db_path,
                                    int64_t fault_id);

// A scan fault that is UNSAT in the scan ATPG view (the [scan] hold inputs,
// and the non-scan flops they keep in reset, tied: what the scan protocol
// sees) but SAT once those are free and the non-scan flops' inputs observed:
// a test exists only if the holds were lifted, so it is untestable because of
// them (Tessent's AU.PC), not redundant. Same guard and same character as
// mark_fault_blackbox_unresolved.
void mark_fault_hold_unresolved(const std::string& db_path, int64_t fault_id);

void invalidate_stale_redundant(const std::string& db_path,
                                int64_t campaign_id,
                                const std::string& redundancy_model_id);

void update_run_vector_count(const std::string& db_path, int64_t run_id,
                             int64_t vector_count);

// coverage_percent credits each possibly detected fault (status 'possible')
// with possible_credit (0..1) of a detection; [fault_model] possible_credit's
// default is 50%. A two-valued campaign has none, so the credit changes nothing.
CoverageSummary summarize(const std::string& db_path, int64_t campaign_id,
                          double possible_credit = 0.5);

void complete_run(const std::string& db_path, int64_t run_id,
                  double coverage_percent);

void complete_run_with_atpg(const std::string& db_path, int64_t run_id,
                            double coverage_percent, const AtpgRunStats& stats);

}  // namespace faultflow::db
