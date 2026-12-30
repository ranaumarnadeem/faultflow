#pragma once

#include <cstdint>
#include <map>
#include <set>
#include <string>
#include <tuple>
#include <utility>
#include <vector>

#include "atpg/sat_atpg.hpp"
#include "ir/compiled_graph/compiled_graph.hpp"
#include "ir/parsed_graph/parsed_graph.hpp"

namespace faultflow::atpg {

struct ProgressiveDetection {
  int64_t fault_id = 0;
  int64_t vector_index = 0;

  // Value equality so tests can assert the parallel grading result is
  // bit-identical to the serial one (same detections in the same order).
  bool operator==(const ProgressiveDetection& other) const {
    return fault_id == other.fault_id && vector_index == other.vector_index;
  }
};

// simulate_incremental_x's: a definite detection, or (possible) the first vector
// that only possibly detects a still-undetected fault.
struct XProgressiveDetection {
  int64_t fault_id = 0;
  int64_t vector_index = 0;
  bool possible = false;
};

struct SolveFaultResult {
  std::string result;
  std::map<std::string, bool> vector;
  // Scan compression, SAT: the free seed bits the solve chose.
  std::vector<bool> seed;
};

// A launch/capture pattern pair for combinational (broadside) transition ATPG.
using VectorPair =
    std::pair<std::map<std::string, bool>, std::map<std::string, bool>>;

struct SolveTransitionResult {
  std::string result;  // SAT | UNSAT | TIMEOUT | UNKNOWN
  std::map<std::string, bool> launch;
  std::map<std::string, bool> capture;
  // Scan compression, SAT: the free seed bits the solve chose.
  std::vector<bool> seed;
};

struct SimulationInstrumentation {
  int64_t load_graph_calls = 0;
};

void reset_simulation_instrumentation();
SimulationInstrumentation simulation_instrumentation();

std::vector<std::map<std::string, bool>> generate_random_vectors(
    const std::vector<std::string>& input_order, int count, uint64_t seed);

// Random launch/capture pairs for combinational transition fault simulation.
std::vector<VectorPair> generate_random_vector_pairs(
    const std::vector<std::string>& input_order, int count, uint64_t seed);

void ensure_faults_enumerated(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t campaign_id, bool include_clock_faults,
    bool include_reset_faults, bool collapsing,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances = {},
    const std::set<std::string>& clock_sites = {},
    const std::set<std::string>& reset_sites = {});

// Scan compression: PI name -> the decompressor seed bits whose XOR it loads
// (SatSolveOptions::seeded_inputs, resolved by name; a name that is not a PI of
// the view is refused).
using SeedRows = std::map<std::string, std::vector<int>>;
// The seed's straight-line program (SatSolveOptions::seed_defs): row j defines
// seed variable seed_width + j as the XOR of earlier ones.
using SeedDefs = std::vector<std::vector<int>>;
// PI name -> the value every test applies to it (SatSolveOptions::held_inputs;
// a name that is not a PI of the view is refused).
using HeldInputs = std::map<std::string, bool>;

// `net_index_override`, when >= 0, replaces the fault record's stored compiled
// net index: it solves the same fault on another view of the same netlist,
// whose compiled indices differ (the blackbox-transparent twin of a scan ATPG
// view).
// The same parameter does the same on the scan LOC/LOS solvers below, and so do
// `seed_width` / `seeded_inputs` (each scan cell's PPI loaded from a
// `seed_width`-bit seed; the launch frame for LOC/LOS), `seed_defs` and
// `held_inputs` (a scan test's resets, held inactive).
SolveFaultResult solve_fault_for_db(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t fault_id,
    const std::vector<std::string>& blocked_patterns, int conflict_limit,
    int sat_timeout_seconds, const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances = {},
    bool cone_restrict = true, bool incremental = false,
    int64_t net_index_override = -1,
    int seed_width = 0, const SeedRows& seeded_inputs = {},
    const SeedDefs& seed_defs = {}, const HeldInputs& held_inputs = {});

// The per-fault CNF of a campaign fault -- stuck-at, or broadside transition
// when `transition` -- written to `dimacs_path` as the solver builds it for
// ATPG (the full launch frame, so every input variable is constrained), then
// solved: `result` is the verdict on that CNF, `cnf` its variable map. Any
// fault of the campaign, whatever its status or exclusion.
struct FaultCnfResult {
  std::string result;  // SAT | UNSAT | TIMEOUT | UNKNOWN
  CnfExport cnf;
};

FaultCnfResult export_fault_cnf(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t fault_id,
    const std::string& dimacs_path, bool transition, int sat_timeout_seconds,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances = {},
    bool cone_restrict = true);

bool verify_fault_vector(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t fault_id,
    const std::map<std::string, bool>& vector,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances = {});

// verify_fault_vector on the X engine (an X-mode graph, flops and latches
// powered up unknown): 2 when the vector detects the fault definitely, 1 when
// only possibly, 0 when not at all.
int verify_fault_vector_x(const std::string& json_path, const std::string& cell_map_path,
                          const std::string& db_path, int64_t fault_id,
                          const std::map<std::string, bool>& vector,
                          const std::string& unsupported_policy,
                          const std::vector<std::string>& blackbox_instances = {});

// `sim_threads` parallelizes fault grading: <= 0 means auto (hardware
// concurrency), 1 is serial, N uses N threads. The result is bit-identical for
// any thread count (DB writes + merge happen serially after join).
std::vector<ProgressiveDetection> simulate_incremental(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t campaign_id, int64_t run_id,
    const std::vector<std::map<std::string, bool>>& new_vectors,
    const std::vector<std::string>& input_order,
    const std::vector<int64_t>& fault_ids, int64_t vector_start_index,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances = {},
    int sim_threads = 1);

// simulate_incremental on the X engine (an X-mode graph, flops and latches
// powered up unknown). A definite detection marks a fault detected and drops
// it; a possible one marks a still-undetected fault 'possible' and keeps it a
// target, so a later vector may still detect it definitely.
std::vector<XProgressiveDetection> simulate_incremental_x(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t campaign_id, int64_t run_id,
    const std::vector<std::map<std::string, bool>>& new_vectors,
    const std::vector<std::string>& input_order,
    const std::vector<int64_t>& fault_ids, int64_t vector_start_index,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances = {},
    int sim_threads = 1);

std::vector<int64_t> simulate_tentative_detections(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, const std::map<std::string, bool>& vector,
    const std::vector<std::string>& input_order,
    const std::vector<int64_t>& fault_ids,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances = {});

// ---- Transition model (combinational broadside two-pattern) ----------------
// Separate entry points so the stuck-at path stays byte-identical. Enumeration
// is shared: STR/STF reuse the SA0/SA1 fault rows (the model is a campaign-level
// property, not stored per fault).

SolveTransitionResult solve_transition_fault_for_db(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t fault_id,
    const std::vector<std::string>& blocked_patterns, int conflict_limit,
    int sat_timeout_seconds, const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances = {},
    bool cone_restrict = true, int64_t net_index_override = -1);

bool verify_transition_fault_vector(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t fault_id,
    const std::map<std::string, bool>& launch,
    const std::map<std::string, bool>& capture,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances = {});

// verify_transition_fault_vector on the X engine (an X-mode graph, flops and
// latches powered up unknown): 2 when the pair detects the transition
// definitely, 1 when only possibly, 0 when not (an unknown launch: 0).
// `capture_unknown`: inputs unknown in the capture frame (a scan LOC view's
// pseudo-inputs whose launch-frame next state is X), their `capture` value
// ignored.
int verify_transition_fault_vector_x(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t fault_id,
    const std::map<std::string, bool>& launch,
    const std::map<std::string, bool>& capture,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances = {},
    const std::vector<std::string>& capture_unknown = {});

std::vector<ProgressiveDetection> simulate_transition_incremental(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t campaign_id, int64_t run_id,
    const std::vector<VectorPair>& new_pairs,
    const std::vector<std::string>& input_order,
    const std::vector<int64_t>& fault_ids, int64_t vector_start_index,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances = {},
    int sim_threads = 1);

// simulate_transition_incremental on the X engine, as simulate_incremental_x
// is simulate_incremental's: a definite detection marks a fault detected and
// drops it, a possible one marks a still-undetected fault 'possible' and keeps
// it a target.
std::vector<XProgressiveDetection> simulate_transition_incremental_x(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t campaign_id, int64_t run_id,
    const std::vector<VectorPair>& new_pairs,
    const std::vector<std::string>& input_order,
    const std::vector<int64_t>& fault_ids, int64_t vector_start_index,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances = {},
    int sim_threads = 1);

std::vector<int64_t> simulate_transition_tentative_detections(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, const std::map<std::string, bool>& launch,
    const std::map<std::string, bool>& capture,
    const std::vector<std::string>& input_order,
    const std::vector<int64_t>& fault_ids,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances = {});

// Tentative simulation using pre-loaded fault records (no DB round-trips).
// Each entry in `preloaded` is (fault_id, compiled_net_index, type: 0=SA0/1=SA1).
// Records already known to be excluded/collapsed are excluded by the caller
// (_active_fault_rows filters them); this function runs sim on all provided records.
std::vector<int64_t> simulate_tentative_from_preloaded(
    const std::string& json_path, const std::string& cell_map_path,
    const std::vector<std::tuple<int64_t, uint32_t, uint8_t>>& preloaded,
    const std::map<std::string, bool>& vector,
    const std::vector<std::string>& input_order,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances = {},
    int sim_threads = 1);

std::vector<int64_t> simulate_transition_tentative_from_preloaded(
    const std::string& json_path, const std::string& cell_map_path,
    const std::vector<std::tuple<int64_t, uint32_t, uint8_t>>& preloaded,
    const std::map<std::string, bool>& launch,
    const std::map<std::string, bool>& capture,
    const std::vector<std::string>& input_order,
    const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances = {},
    int sim_threads = 1);

// Real (non-pseudo-PI) top-level input PIs that must be held constant across
// the launch/capture frames of a single scan two-frame transition test --
// shared by both the LOC (build_scan_loc_view, this file) and LOS
// (solve_scan_los_transition_fault_for_db, this file) views, since a held
// input is held for the exact same physical reason (a tester cannot change a
// non-scan-driven input's value between the launch and capture edges of one
// at-speed capture window) regardless of which scan protocol drives capture.
// Exposed (not file-local) so its per-bit handling of a multi-bit port is
// directly unit-testable.
//
// `__bbfree_*` inputs are not held: they stand for blackbox outputs in the
// blackbox-transparent twin of a scan ATPG view (faultflow/scan/atpg_view.py),
// and a memory's output can change between the launch and capture edges.
// Nor are `__nsfree_*` inputs, which stand for held inputs and non-scan flop
// outputs in the view's hold twin: that twin asks whether a test exists with
// them free, which includes changing between the two edges.
constexpr char kBlackboxFreePortPrefix[] = "__bbfree_";
constexpr char kNonscanFreePortPrefix[] = "__nsfree_";
std::vector<uint32_t> held_real_pis(const ParsedGraph& parsed,
                                    const CompiledSimGraph& cg);

// ---- Transition model (scan launch-on-capture) -----------------------------
// SAT on the reduced scan ATPG view: the LOC couples (capture PPI == launch PPO)
// and held real PIs are derived from the view's `__ppi_<inst>` / `__ppo_<inst>`
// port pairs, so the binding signature matches the broadside solver. The reduced
// view is combinational (FFs already lowered to pseudo-ports), so the
// combinational-only guard passes. Reduced-view verification reuses
// verify_transition_fault_vector; full-protocol grading runs through the
// two-capture scan-protocol sim on the generic netlist.
SolveTransitionResult solve_scan_transition_fault_for_db(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t fault_id,
    const std::vector<std::string>& blocked_patterns, int conflict_limit,
    int sat_timeout_seconds, const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances = {},
    bool cone_restrict = true, int64_t net_index_override = -1,
    int seed_width = 0, const SeedRows& seeded_inputs = {},
    const SeedDefs& seed_defs = {}, const HeldInputs& held_inputs = {});

// ---- Transition model (scan launch-on-shift) -------------------------------
// LOS couples (capture PPI == launch predecessor PPI) and chain-head PPIs (free
// scan-in bits) come from the Python chain order, so they are passed in as
// `__ppi_*` PORT-NAME lists: `couple_ports[i] = (capture_ppi, predecessor_ppi)`
// and `head_ppi_ports`. Held real PIs = all non-`__ppi_` inputs (derived here).
// Under compression a head's scan-in bit comes from the decompressor too:
// `seeded_heads` loads the named head PPIs of the capture frame from the seed.
// With capture sets, `select_nets` maps a capture PPI port to the Yosys net that
// is 1 while its flop's set is selected (LosSelect); empty: every flop shifts.
SolveTransitionResult solve_scan_los_transition_fault_for_db(
    const std::string& json_path, const std::string& cell_map_path,
    const std::string& db_path, int64_t fault_id,
    const std::vector<std::pair<std::string, std::string>>& couple_ports,
    const std::vector<std::string>& head_ppi_ports,
    const std::vector<std::string>& blocked_patterns, int conflict_limit,
    int sat_timeout_seconds, const std::string& unsupported_policy,
    const std::vector<std::string>& blackbox_instances = {},
    bool cone_restrict = true, int64_t net_index_override = -1,
    int seed_width = 0, const SeedRows& seeded_inputs = {},
    const SeedRows& seeded_heads = {}, const SeedDefs& seed_defs = {},
    const std::map<std::string, int64_t>& select_nets = {},
    const HeldInputs& held_inputs = {});

}  // namespace faultflow::atpg
