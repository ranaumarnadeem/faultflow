#include <catch2/catch_approx.hpp>
#include <catch2/catch_test_macros.hpp>

#include <chrono>
#include <iomanip>
#include <sstream>
#include <string>
#include <vector>

#include "common/errors.hpp"
#include "helpers/test_helpers.hpp"
#include "ir/normalized_graph/cell_map.hpp"
#include "ir/normalized_graph/normalized_graph.hpp"

using namespace faultflow;

TEST_CASE("CellMap pattern-matches sky130 drive-strength variants", "[normalized_graph]") {
  const CellMap map = CellMap::load(test::cell_map_path());
  REQUIRE(lookup_gate_type(map, "sky130_fd_sc_hd__inv_1") == GateType::INV);
  REQUIRE(lookup_gate_type(map, "sky130_fd_sc_hd__and2_4") == GateType::AND2);
  REQUIRE(lookup_gate_type(map, "sky130_fd_sc_hd__nand3_2") == GateType::NAND3);
  REQUIRE(lookup_gate_type(map, "sky130_fd_sc_hd__clkbuf_8") == GateType::BUF);
  REQUIRE(lookup_gate_type(map, "sky130_fd_sc_hd__buf_4") == GateType::BUF);
}

TEST_CASE("lookup_gate_type Sky130", "[normalized_graph]") {
  const CellMap map = CellMap::load(test::cell_map_path());
  REQUIRE(lookup_gate_type(map, "sky130_fd_sc_hd__inv_1") == GateType::INV);
  REQUIRE(lookup_gate_type(map, "sky130_fd_sc_hd__clkbuf_1") == GateType::BUF);
  REQUIRE(lookup_gate_type(map, "sky130_fd_sc_hd__o21ai_1") == GateType::O21AI);
}

TEST_CASE("CellMap delay metadata round-trips but is not authoritative",
          "[normalized_graph][timing]") {
  const CellMap map = CellMap::load(test::cell_map_path());

  // Cells that carry a `delay` field expose it (reporting-only metadata).
  const auto inv_delay = map.delay_for("sky130_fd_sc_hd__inv_1");
  REQUIRE(inv_delay.has_value());
  REQUIRE(inv_delay.value() == Catch::Approx(0.036));
  REQUIRE(map.delay_for("sky130_fd_sc_hd__nand2_1").has_value());

  // Cells without a delay field, and unknown cells, report nullopt.
  REQUIRE_FALSE(map.delay_for("sky130_fd_sc_hd__buf_1").has_value());
  REQUIRE_FALSE(map.delay_for("not_a_real_cell").has_value());

  // The delay field NEVER changes logic semantics: gate type is unaffected.
  REQUIRE(lookup_gate_type(map, "sky130_fd_sc_hd__inv_1") == GateType::INV);
  REQUIRE(lookup_gate_type(map, "sky130_fd_sc_hd__nand2_1") == GateType::NAND2);
  const auto inv = map.lookup("sky130_fd_sc_hd__inv_1");
  REQUIRE(inv.has_value());
  REQUIRE(inv->gate_type == GateType::INV);
  REQUIRE(inv->inputs == std::vector<std::string>{"A"});
}

TEST_CASE("NormalizedGraph c17 levelization", "[normalized_graph]") {
  const NormalizedGraph ng =
      test::load_normalized_benchmark("iscas85/synth_sky130/c17.json");
  REQUIRE(ng.PIs.size() == 5);
  REQUIRE(ng.POs.size() == 2);
  int max_level = -1;
  for (const auto& [id, node] : ng.nodes) {
    (void)id;
    if (node.gate_type != GateType::INPUT) {
      max_level = std::max(max_level, node.level);
    }
  }
  REQUIRE(max_level >= 1);
}

TEST_CASE("NormalizedGraph levelization is linear-time on deep chains",
          "[normalized_graph][perf]") {
  // A straight chain of N inverters has logic depth N, which is the worst case
  // for an iterate-until-fixpoint leveler: it needs N full-graph sweeps, giving
  // O(N^2 * log N) work that spins for many seconds on a few-thousand-node chain.
  // A single-pass topological leveler is O(N). Build the chain and require both
  // correctness (deepest level == N) and that levelization stays well under a
  // wall-clock bound a quadratic leveler cannot meet.
  // Nodes are created in cell-iteration order (ParsedGraph stores cells in a
  // std::map, i.e. ALPHABETICAL instance-name order) and keyed by that sequential
  // id, so the leveler sweeps nodes in alphabetical-name order. Zero-pad the names
  // so alphabetical == numeric, then wire cell g000000 as the DEEPEST node and
  // g<N-1> as the shallowest: creation/sweep order is now the exact reverse of
  // dataflow order — the worst case for an iterate-to-fixpoint leveler, needing N
  // full sweeps => O(N^2). Yosys net/cell names on a real flattened netlist are
  // likewise non-topological, which is why genericfir hit this and a naively
  // in-order chain does not.
  const int kChain = 6000;
  const int kPI = kChain + 1;  // primary input net (read by the last-created cell)
  std::ostringstream os;
  os << R"({"modules":{"chain":{"attributes":{"top":")"
     << "00000000000000000000000000000001"
     << R"("},"ports":{"pi":{"direction":"input","bits":[)" << kPI
     << R"(]},"po":{"direction":"output","bits":[1]}},"cells":{)";
  for (int i = 0; i < kChain; ++i) {
    if (i > 0) {
      os << ',';
    }
    // cell i reads net (i+2), writes net (i+1): dataflow is g<N-1> -> ... -> g0,
    // so g0 (first in sweep order) is the deepest node (level N).
    std::ostringstream name;
    name << "g" << std::setfill('0') << std::setw(6) << i;
    os << '"' << name.str()
       << R"(":{"type":"sky130_fd_sc_hd__inv_1","connections":{"A":[)" << (i + 2)
       << R"(],"Y":[)" << (i + 1) << R"(]}})";
  }
  os << R"(},"netnames":{}}}})";

  const ParsedGraph pg = ParsedGraph::from_json_string(os.str());
  const CellMap map = CellMap::load(test::cell_map_path());

  const auto t0 = std::chrono::steady_clock::now();
  const NormalizedGraph ng = NormalizedGraph::from_parsed(pg, map, "fail");
  const double secs =
      std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();

  int max_level = 0;
  for (const auto& [id, node] : ng.nodes) {
    (void)id;
    if (node.gate_type != GateType::INPUT) {
      max_level = std::max(max_level, node.level);
    }
  }
  // Correctness: the last inverter in an N-long chain sits at level N.
  REQUIRE(max_level == kChain);
  // Performance: a single-pass topological leveler finishes in milliseconds; the
  // old iterate-to-fixpoint leveler takes ~20s on this worst-case 6000-deep chain.
  CAPTURE(secs);
  REQUIRE(secs < 3.0);
}

TEST_CASE("Unsupported cell policy fail", "[normalized_graph]") {
  const CellMap yaml = CellMap::load(test::cell_map_path());
  const std::string json = R"({
    "modules": {
      "m": {
        "attributes": {"top": "00000000000000000000000000000001"},
        "ports": {"A": {"direction": "input", "bits": [2]}, "Y": {"direction": "output", "bits": [3]}},
        "cells": {"u0": {"type": "TBUFX1", "connections": {"A": [2], "EN": [3], "Y": [4]}}},
        "netnames": {}
      }
    }
  })";
  const ParsedGraph pg = ParsedGraph::from_json_string(json);
  REQUIRE_THROWS_AS(NormalizedGraph::from_parsed(pg, yaml, "fail"),
                    UnsupportedCellError);
}

TEST_CASE("Blackbox policy tags X and HI/LO output pins (Sky130 shapes)",
          "[normalized_graph]") {
  // Policy 1: output nets of blackboxed cells get NO fault sites and are
  // excluded from the denominator. Half of Sky130 HD (non-inverting gates:
  // and/or/buf/mux/a21o/...) names its output pin "X", and conb drives HI/LO.
  // The blackbox tagging path used a stale pin whitelist (Y/YS/YC/Q) that
  // missed all of these, silently leaving their output nets in the
  // denominator. The tagging must agree with the direction-aware
  // is_output_pin fallback used by instance blackboxing.
  const CellMap map = CellMap::load(test::cell_map_path());
  const std::string json = R"({
    "modules": {
      "m": {
        "attributes": {"top": "00000000000000000000000000000001"},
        "ports": {
          "a": {"direction": "input", "bits": [2]},
          "y1": {"direction": "output", "bits": [3]},
          "y2": {"direction": "output", "bits": [4]},
          "y3": {"direction": "output", "bits": [5]}
        },
        "cells": {
          "u_bufx": {"type": "TOTALLY_UNKNOWN_BUF",
                     "connections": {"A": [2], "X": [3]}},
          "u_conb": {"type": "TOTALLY_UNKNOWN_CONB",
                     "connections": {"HI": [4], "LO": [5]}}
        },
        "netnames": {}
      }
    }
  })";
  const ParsedGraph pg = ParsedGraph::from_json_string(json);
  const NormalizedGraph ng = NormalizedGraph::from_parsed(pg, map, "blackbox");
  REQUIRE(ng.blackboxed.count(3) == 1);
  REQUIRE(ng.nets.at(3).is_blackboxed);
  REQUIRE(ng.blackboxed.count(4) == 1);
  REQUIRE(ng.nets.at(4).is_blackboxed);
  REQUIRE(ng.blackboxed.count(5) == 1);
  REQUIRE(ng.nets.at(5).is_blackboxed);
}

TEST_CASE("NormalizedGraph rejects unknown cells by default", "[normalized_graph]") {
  const ParsedGraph pg = test::load_parsed("tiny_unknown.json");
  const CellMap yaml = CellMap::load(test::cell_map_path());
  REQUIRE_THROWS_AS(NormalizedGraph::from_parsed(pg, yaml, "fail"),
                    UnsupportedCellError);
}

TEST_CASE("NormalizedGraph blackbox policy tags unknown outputs", "[normalized_graph]") {
  const ParsedGraph pg = test::load_parsed("tiny_blackbox.json");
  const CellMap yaml = CellMap::load(test::cell_map_path());
  const NormalizedGraph ng = NormalizedGraph::from_parsed(pg, yaml, "blackbox");
  REQUIRE(ng.blackboxed.count(3) == 1);
  REQUIRE(ng.nets.at(3).is_blackboxed);
}

// ---------------------------------------------------------------------------
// Phase 9 — instance blackboxing + boundary observation
// Fixture tiny_blackbox_boundary.json:
//   a(2),b(3),c(4) PIs ; y(7) PO
//   g_up: and2_1 A=a,B=b -> up(5)      (upstream cone -> blackbox INPUT)
//   u_bb: inv_1  A=up    -> bbout(6)   (instance blackboxed by name)
//   g_dn: xor2_1 A=bbout,B=c -> y(7)   (downstream cone -> real PO)
// ---------------------------------------------------------------------------

TEST_CASE("Phase9 instance blackbox skips elaboration", "[normalized_graph][blackbox9]") {
  const ParsedGraph pg = test::load_parsed("tiny_blackbox_boundary.json");
  const CellMap map = CellMap::load(test::cell_map_path());
  const NormalizedGraph ng =
      NormalizedGraph::from_parsed(pg, map, "fail", {"u_bb"});
  // 9-N01: no node elaborated for the blackboxed instance.
  for (const auto& [id, node] : ng.nodes) {
    (void)id;
    REQUIRE(node.instance != "u_bb");
  }
  // 9-N04: bookkeeping + the surrounding gates still elaborated.
  REQUIRE(ng.blackbox_instances.count("u_bb") == 1);
  bool saw_up_gate = false;
  bool saw_dn_gate = false;
  for (const auto& [id, node] : ng.nodes) {
    (void)id;
    if (node.instance == "g_up") saw_up_gate = true;
    if (node.instance == "g_dn") saw_dn_gate = true;
  }
  REQUIRE(saw_up_gate);
  REQUIRE(saw_dn_gate);
}

TEST_CASE("Phase9 instance blackbox output becomes controllable pseudo-PI",
          "[normalized_graph][blackbox9]") {
  const ParsedGraph pg = test::load_parsed("tiny_blackbox_boundary.json");
  const CellMap map = CellMap::load(test::cell_map_path());
  const NormalizedGraph ng =
      NormalizedGraph::from_parsed(pg, map, "fail", {"u_bb"});
  const int bbout = pg.net_id_by_name("bbout");  // 6
  // 9-N02: output net driven by an INPUT source node; controllable, not excluded.
  REQUIRE(ng.pseudo_inputs.count(bbout) == 1);
  REQUIRE(ng.nets.at(bbout).is_pseudo_input);
  REQUIRE(ng.nets.at(bbout).driver >= 0);
  REQUIRE_FALSE(ng.nets.at(bbout).is_blackboxed);
}

TEST_CASE("Phase9 instance blackbox input becomes observable TP",
          "[normalized_graph][blackbox9]") {
  const ParsedGraph pg = test::load_parsed("tiny_blackbox_boundary.json");
  const CellMap map = CellMap::load(test::cell_map_path());
  const NormalizedGraph ng =
      NormalizedGraph::from_parsed(pg, map, "fail", {"u_bb"});
  const int up = pg.net_id_by_name("up");  // 5
  // 9-N03
  REQUIRE(ng.TPs.count(up) == 1);
  REQUIRE(ng.nets.at(up).is_tp);
}

TEST_CASE("Phase9 unknown blackbox instance throws", "[normalized_graph][blackbox9]") {
  const ParsedGraph pg = test::load_parsed("tiny_blackbox_boundary.json");
  const CellMap map = CellMap::load(test::cell_map_path());
  // 9-N05
  REQUIRE_THROWS_AS(
      NormalizedGraph::from_parsed(pg, map, "fail", {"does_not_exist"}),
      ParseError);
}

// A blackboxed MEMORY: its type is never in the cell map, and its data output
// is named "dout", which the output-pin-name fallback does not recognize. Only
// Yosys's own port_directions says it is an output.
static ParsedGraph memory_blackbox_graph() {
  return ParsedGraph::from_json_string(R"({
    "modules": {"top_mem": {
      "attributes": {"top": "1"},
      "ports": {
        "a": {"direction": "input",  "bits": [2]},
        "b": {"direction": "input",  "bits": [3]},
        "y": {"direction": "output", "bits": [6]}
      },
      "cells": {
        "u_mem": {
          "type": "sram_like",
          "port_directions": {"din": "input", "dout": "output"},
          "connections": {"din": [2], "dout": [5]}
        },
        "g_dn": {
          "type": "sky130_fd_sc_hd__xor2_1",
          "port_directions": {"A": "input", "B": "input", "X": "output"},
          "connections": {"A": [5], "B": [3], "X": [6]}
        }
      },
      "netnames": {
        "a": {"bits": [2]}, "b": {"bits": [3]}, "dout": {"bits": [5]},
        "y": {"bits": [6]}
      }
    }}
  })");
}

TEST_CASE("Phase9 blackbox output named outside the pin-name guess uses Yosys "
          "port_directions",
          "[normalized_graph][blackbox9]") {
  const ParsedGraph pg = memory_blackbox_graph();
  const CellMap map = CellMap::load(test::cell_map_path());
  const NormalizedGraph ng =
      NormalizedGraph::from_parsed(pg, map, "fail", {"u_mem"});
  // The output is a driven, controllable pseudo-PI -- not an undriven net
  // (a free variable to SAT, 0 to the simulator) observed as a test point.
  REQUIRE(ng.pseudo_inputs.count(5) == 1);
  REQUIRE(ng.nets.at(5).driver >= 0);
  REQUIRE_FALSE(ng.nets.at(5).is_tp);
  // The input is the observable test point.
  REQUIRE(ng.nets.at(2).is_tp);
  REQUIRE(ng.pseudo_inputs.count(2) == 0);
}

TEST_CASE("Blackbox policy excludes an unknown cell's output named outside the "
          "pin-name guess",
          "[normalized_graph]") {
  const ParsedGraph pg = memory_blackbox_graph();
  const CellMap map = CellMap::load(test::cell_map_path());
  const NormalizedGraph ng = NormalizedGraph::from_parsed(pg, map, "blackbox");
  REQUIRE(ng.nets.at(5).is_blackboxed);
  REQUIRE_FALSE(ng.nets.at(2).is_blackboxed);
}

TEST_CASE("Phase9 empty blackbox set leaves unsupported-cell path intact",
          "[normalized_graph][blackbox9]") {
  const ParsedGraph pg = test::load_parsed("tiny_blackbox.json");
  const CellMap map = CellMap::load(test::cell_map_path());
  // 9-N06: existing unknown-type blackbox path unchanged; no pseudo-PI / TP.
  const NormalizedGraph ng =
      NormalizedGraph::from_parsed(pg, map, "blackbox", {});
  REQUIRE(ng.blackboxed.count(3) == 1);
  REQUIRE(ng.nets.at(3).is_blackboxed);
  REQUIRE(ng.pseudo_inputs.empty());
  REQUIRE(ng.TPs.empty());
}

TEST_CASE("Deferred Sky130 latch and tbuf cells hard-fail while unsupported",
          "[normalized_graph]") {
  const CellMap yaml = CellMap::load(test::cell_map_path());
  REQUIRE_THROWS_AS(
      NormalizedGraph::from_parsed(test::load_parsed("tiny_latch.json"), yaml),
      UnsupportedCellError);
  REQUIRE_THROWS_AS(
      NormalizedGraph::from_parsed(test::load_parsed("tiny_tbuf.json"), yaml),
      UnsupportedCellError);
  REQUIRE_THROWS_AS(
      NormalizedGraph::from_parsed(test::load_parsed("tiny_tbuf.json"), yaml,
                                   "blackbox"),
      UnsupportedCellError);
}

TEST_CASE("NormalizedGraph keeps bus bits distinct", "[normalized_graph]") {
  const NormalizedGraph ng = test::load_normalized("tiny_bus_alias.json");
  REQUIRE(ng.PIs.count(2) == 1);
  REQUIRE(ng.PIs.count(3) == 1);
  REQUIRE(ng.POs.count(4) == 1);
  REQUIRE(ng.POs.count(5) == 1);
  REQUIRE(ng.nets.at(2).canonical_id == 2);
  REQUIRE(ng.nets.at(3).canonical_id == 3);
  REQUIRE(ng.alias_map.at(2) == std::vector<int>{2});
  REQUIRE(ng.alias_map.at(3) == std::vector<int>{3});
}

TEST_CASE("NormalizedGraph identifies clock and reset names", "[normalized_graph]") {
  const NormalizedGraph ng = test::load_normalized("tiny_clock_reset.json");
  REQUIRE(ng.clocks.count(2) == 1);
  REQUIRE(ng.resets.count(3) == 1);
  REQUIRE(ng.nets.at(2).is_clock);
  REQUIRE(ng.nets.at(3).is_reset);
}

TEST_CASE("A net inside the design is no clock or reset by its name",
          "[normalized_graph]") {
  // stall -> inv -> clk_en (4) -> and2 -> y: clk_en reaches no clock pin.
  const NormalizedGraph ng = test::load_normalized("tiny_clock_tree_data.json");
  REQUIRE_FALSE(ng.nets.at(4).is_clock);
  REQUIRE_FALSE(ng.nets.at(2).is_clock);

  // The same net named like a reset ("rst" is in both), or a port that is an output.
  ParsedGraph parsed = test::load_parsed("tiny_clock_tree_data.json");
  for (const char* name : {"first", "burst_len", "u_core.reset_done"}) {
    CAPTURE(name);
    ParsedModule& mod = parsed.modules.at(parsed.top);
    ParsedNet net;
    net.name = name;
    net.bits = {4};
    mod.netnames[name] = net;
    const NormalizedGraph named = 
        NormalizedGraph::from_parsed(parsed, CellMap::load(test::cell_map_path()));
    REQUIRE_FALSE(named.nets.at(4).is_reset);
    REQUIRE_FALSE(named.nets.at(4).is_clock);
  }
}

TEST_CASE("A buffered reset is a reset net from its port to the flops",
          "[normalized_graph]") {
  const NormalizedGraph ng = test::load_normalized("tiny_reset_tree.json");
  // por (2) -> inv -> n1 (3) -> buf -> n2 (4) -> dfrtp RESET_B: no name says reset.
  for (int net : {2, 3, 4}) {
    CAPTURE(net);
    REQUIRE(ng.nets.at(net).is_reset);
  }
  // arm (6) -> inv -> n3 (7), read by a second flop's RESET_B and by the output's gate.
  REQUIRE(ng.nets.at(7).is_reset);
  // stop (9) -> buf -> n4 (10), read by RESET_B's inverter and as data: data.
  REQUIRE_FALSE(ng.nets.at(10).is_reset);
  REQUIRE_FALSE(ng.nets.at(9).is_reset);
}

TEST_CASE("A net a clock tree reads stays data if it is also read as data",
          "[normalized_graph]") {
  const NormalizedGraph ng = test::load_normalized("tiny_clock_tree_data.json");
  // A divider's Q (7) drives a clock buffer into u_ff2 (9), its own toggle inverter
  // and status logic.
  REQUIRE(ng.nets.at(9).is_clock);
  REQUIRE_FALSE(ng.nets.at(7).is_clock);
  // u_a's output (23) drives a clock buffer into u_ff6 (24) and an output port.
  REQUIRE(ng.nets.at(24).is_clock);
  REQUIRE_FALSE(ng.nets.at(23).is_clock);
}

TEST_CASE("A clock tree is followed through a net named like a clock and its fanout",
          "[normalized_graph]") {
  const NormalizedGraph ng = test::load_normalized("tiny_clock_tree_data.json");
  // ck3 -> clkbuf -> my_clk (13) -> clkbuf -> u_ff3.CLK (14).
  for (const int net : {14, 13, 12}) {
    REQUIRE(ng.nets.at(net).is_clock);
  }
  // ck4 reaches u_ff4 through a buffer and u_ff5 through an inverter and a buffer:
  // every reader on the tree, it is a clock net.
  for (const int net : {17, 19, 18, 16}) {
    REQUIRE(ng.nets.at(net).is_clock);
  }
}

TEST_CASE("A constant on a flop's clock or reset pin is no clock and no reset",
          "[normalized_graph]") {
  // Reset and set pins tied to 1 and to 0, clock pins tied to 0 and to 1, and flops
  // reading the same constants as data.
  const NormalizedGraph ng = test::load_normalized("tiny_tied_ff_pins.json");
  for (const int constant : {CONST0_NET_ID, CONST1_NET_ID}) {
    REQUIRE_FALSE(ng.nets.at(constant).is_clock);
    REQUIRE_FALSE(ng.nets.at(constant).is_reset);
    REQUIRE(ng.clocks.count(constant) == 0);
    REQUIRE(ng.resets.count(constant) == 0);
  }
  // A real clock and a real reset beside them stay tagged.
  REQUIRE(ng.nets.at(2).is_clock);
  REQUIRE(ng.nets.at(4).is_reset);
}

TEST_CASE("A clock tree's buffers and inverters carry clock nets back to the port",
          "[normalized_graph]") {
  // ck -> clkbuf (4) -> clkinv (5) -> u_ff.CLK; ck2 & en (8) -> u_ff2.CLK. No net
  // is named like a clock.
  const NormalizedGraph ng = test::load_normalized("tiny_clock_tree.json");
  for (const int net : {5, 4, 2, 8}) {
    REQUIRE(ng.nets.at(net).is_clock);
  }
  // An AND is no clock buffer: its inputs (the clock, the enable) stay data, as
  // the scan flow's held-gate tracing decides (faultflow.scan.clock_gates).
  for (const int net : {9, 7, 3}) {
    REQUIRE_FALSE(ng.nets.at(net).is_clock);
  }
}
