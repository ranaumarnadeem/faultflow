#pragma once

#include <map>
#include <set>
#include <string>
#include <vector>

#include "common/types.hpp"
#include "ir/normalized_graph/cell_map.hpp"
#include "ir/parsed_graph/parsed_graph.hpp"
#include "ir/tester_inout.hpp"

namespace faultflow {

struct NormNet {
  int id = 0;
  int canonical_id = 0;
  std::vector<int> original_ids;
  std::vector<std::string> names;
  int driver = -1;
  std::vector<int> fanout;
  bool is_pi = false;
  bool is_po = false;
  bool is_tp = false;
  bool is_clock = false;
  bool is_reset = false;
  bool is_blackboxed = false;
  // Phase 9: blackbox output net modeled as a controllable pseudo-PI (driven by
  // an INPUT source node). Distinct from a real PI — not a module port.
  bool is_pseudo_input = false;
  // An X-mode graph's net of its own, no netlist wire: a tristate driver's
  // output into its bus resolver (it may be Z). It has no fault sites -- the
  // bus it drives has them.
  bool is_internal = false;
};

struct NormNode {
  int id = 0;
  std::string instance;
  NodeType type = NodeType::GATE;
  GateType gate_type = GateType::BUF;
  std::map<std::string, int> input_pins;
  // A gate's input pins in its cell-map entry's order: the compiler wires them to
  // in0, in1, ... in this order. Empty for a node the cell map didn't give (the
  // compiler then wires by pin name).
  std::vector<std::string> input_order;
  std::map<std::string, int> output_pins;
  int level = 0;
  FFConfig ff_config;
};

// Top-module attribute: space-separated Yosys ids of output bits no simulator
// or SAT miter may observe (see NormalizedGraph::unobserved). A scan ATPG view
// lists the capture points a blackbox output's unknown value reaches
// (faultflow/scan/x_mask.py).
inline constexpr char kUnobservedNetsAttr[] = "faultflow_unobserved_nets";
// A clock gate's cell attribute in a scan ATPG view (faultflow.scan.atpg_view):
// "root" or "chain" -- the gate evaluates to its enable (GateType ICG_EN /
// ICG_EN_CHAIN), which its flops' captures hold on, not to a clock.
inline constexpr char kIcgEnableAttr[] = "faultflow_icg_enable";
// A tie cell's attribute in a scan ATPG view (faultflow.scan.x_mask): its output is
// unknown -- a blackbox output's, or a frozen non-scan flop's -- and an X-mode
// graph reads it as such (GateType CONSTX). A two-valued graph refuses it.
inline constexpr char kUnknownTieAttr[] = "faultflow_unknown";

struct NormalizedGraph {
  std::map<int, NormNode> nodes;
  std::map<int, NormNet> nets;
  std::map<int, std::vector<int>> alias_map;
  std::map<int, std::vector<std::string>> name_map;
  std::set<int> PIs;
  std::set<int> POs;
  // Output bits that stay ports -- simulated, and in a scan LOC view still
  // carrying a flop's captured state to the next frame -- but that nothing
  // may observe: the top module's kUnobservedNetsAttr lists them.
  std::set<int> unobserved;
  std::set<int> TPs;
  std::set<int> clocks;
  std::set<int> resets;
  // Output nets of the cells unsupported_cells = blackbox left out (missing
  // from the cell map, or mapped "unsupported"): unknown values, so nothing
  // their value reaches is observed (GraphCompiler). unknown_cells names
  // those cells.
  std::set<int> blackboxed;
  std::set<std::string> unknown_cells;
  // Phase 9: blackbox output nets exposed as controllable pseudo-PIs, and the
  // set of instance names blackboxed by name (boundary test interface).
  std::set<int> pseudo_inputs;
  std::set<std::string> blackbox_instances;
  // Built for the X engine (graph_policy.hpp): x/z bits (XZ_NET_ID, from a
  // keep_x parse) are a CONSTX node.
  bool x_mode = false;
  // X mode with tester drivers ("+io"): each inout bit a tristate buffer drives and
  // the tester's value and enable inputs onto it (tester_inout.hpp).
  std::vector<TesterInout> tester_inouts;

  static NormalizedGraph from_parsed(
      const ParsedGraph& parsed, const CellMap& cell_map,
      const std::string& unsupported_policy = "fail",
      const std::set<std::string>& blackbox_instances = {}, bool x_mode = false,
      bool tester_inouts = false);
};

}  // namespace faultflow
