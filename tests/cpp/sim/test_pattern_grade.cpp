// first_detections' cone-only grade against the engines it must equal: GoldenRefSim on
// small graphs, BitParallelSim (the same function on a graph without gate_depth) on
// random netlists of every combinational cell in the map.
#include <catch2/catch_test_macros.hpp>

#include <nlohmann/json.hpp>

#include <set>
#include <string>
#include <vector>

#include "fault/enumerator/fault_enumerator.hpp"
#include "helpers/random_design.hpp"
#include "helpers/test_helpers.hpp"
#include "sim/engine/pattern_grade.hpp"
#include "sim/golden_ref/golden_ref_sim.hpp"

using namespace faultflow;
using nlohmann::json;
using test::Design;
using test::design_of;
using test::random_design;
using test::random_vectors;

namespace {

std::vector<CompactFault> active(const std::vector<CompactFault>& faults) {
  std::vector<CompactFault> out;
  for (const CompactFault& f : faults) {
    if (f.exclusion == FaultExclusion::NONE) {
      out.push_back(f);
    }
  }
  return out;
}

// The first detecting vector of each fault by the scalar reference.
std::vector<uint32_t> golden_first(const CompiledSimGraph& cg,
                                   const std::vector<CompactFault>& faults,
                                   const std::vector<TestVector>& capture,
                                   const std::vector<TestVector>& launch) {
  GoldenRefSim golden;
  std::vector<uint32_t> first(faults.size(), kNotDetected);
  for (size_t f = 0; f < faults.size(); ++f) {
    for (size_t v = 0; v < capture.size() && first[f] == kNotDetected; ++v) {
      const bool hit =
          launch.empty()
              ? golden.is_detected(cg, golden.simulate_fault_free(cg, capture[v]),
                                   golden.simulate_with_fault(cg, capture[v], faults[f]))
              : golden.simulate_transition_fault(cg, launch[v], capture[v], faults[f]);
      if (hit) {
        first[f] = static_cast<uint32_t>(v);
      }
    }
  }
  return first;
}

}  // namespace

TEST_CASE("Cone grading matches the scalar reference on the combinational fixtures",
          "[pattern_grade]") {
  for (const char* name :
       {"tiny_reconverge.json", "tiny_and2.json", "tiny_const.json",
        "tiny_mux4_gate.json", "tiny_po_fanout.json", "tiny_chain.json",
        "tiny_bus_pi.json", "tiny_scan_view_loc.json"}) {
    INFO(name);
    const NormalizedGraph ng = test::load_normalized(name);
    const CompiledSimGraph cg = GraphCompiler::compile(ng);
    REQUIRE_FALSE(cg.gate_depth.empty());
    const std::vector<TestVector> capture = random_vectors(cg, 70, 1);
    const std::vector<TestVector> launch = random_vectors(cg, 70, 2);
    const auto sa = active(enumerate_faults(ng, cg));
    CHECK(first_detections(cg, sa, capture, {}, 1) == golden_first(cg, sa, capture, {}));
    const auto tf = active(enumerate_transition_faults(ng, cg));
    CHECK(first_detections(cg, tf, capture, launch, 1) ==
          golden_first(cg, tf, capture, launch));
  }
}

TEST_CASE("Cone grading matches the whole-design engine on random netlists",
          "[pattern_grade]") {
  for (uint32_t seed = 1; seed <= 12; ++seed) {
    INFO("seed " << seed);
    const Design d = random_design(seed, 24, 400);
    REQUIRE_FALSE(d.cg.gate_depth.empty());
    CompiledSimGraph whole = d.cg;
    whole.gate_depth.clear();
    const std::vector<TestVector> capture = random_vectors(d.cg, 150, seed);
    const std::vector<TestVector> launch = random_vectors(d.cg, 150, seed + 100);
    const auto faults = active(enumerate_faults(d.ng, d.cg));
    const auto sa = first_detections(whole, faults, capture, {}, 1);
    const auto tf = first_detections(whole, faults, capture, launch, 1);
    // Detected early, late and never: the comparison below means something.
    CHECK(std::set<uint32_t>(sa.begin(), sa.end()).size() > 10);
    CHECK(first_detections(d.cg, faults, capture, {}, 1) == sa);
    CHECK(first_detections(d.cg, faults, capture, launch, 1) == tf);
    // Enough faults for several threads (each takes 2048 at least).
    std::vector<CompactFault> many;
    while (many.size() < 10000) {
      many.insert(many.end(), faults.begin(), faults.end());
    }
    const auto serial = first_detections(d.cg, many, capture, launch, 1);
    CHECK(first_detections(d.cg, many, capture, launch, 4) == serial);
    CHECK(first_detections(whole, faults, capture, launch, 4) == tf);
    // One pattern at a time, as ATPG grades: every detection, not only the first.
    for (size_t v = 0; v < 20; ++v) {
      CHECK(first_detections(d.cg, faults, {capture[v]}, {}, 1) ==
            first_detections(whole, faults, {capture[v]}, {}, 1));
      CHECK(first_detections(d.cg, faults, {capture[v]}, {launch[v]}, 1) ==
            first_detections(whole, faults, {capture[v]}, {launch[v]}, 1));
    }
  }
}

TEST_CASE("Grading big and small designs in turn leaks nothing between them",
          "[pattern_grade]") {
  const Design big = random_design(21, 24, 400);
  const Design small = random_design(22, 5, 30);
  for (int round = 0; round < 3; ++round) {
    for (const Design* d : {&big, &small}) {
      CompiledSimGraph whole = d->cg;
      whole.gate_depth.clear();
      const auto vectors = random_vectors(d->cg, 64, static_cast<uint32_t>(round));
      const auto faults = active(enumerate_faults(d->ng, d->cg));
      CHECK(first_detections(d->cg, faults, vectors, {}, 1) ==
            first_detections(whole, faults, vectors, {}, 1));
    }
  }
}

TEST_CASE("A gate fed by an undriven net alone reads its branches in the same pass",
          "[pattern_grade]") {
  // Net 3 has no driver and feeds both pins of the AND: its stuck-at-1 reaches y.
  const Design d = design_of(
      {{"modules",
        {{"top",
          {{"attributes", {{"top", "1"}}},
           {"ports", {{"y", {{"direction", "output"}, {"bits", {4}}}}}},
           {"cells", {{"g", test::netlist_cell("sky130_fd_sc_hd__and2_1", {"A", "B"}, "X", {3, 3}, 4)}}},
           {"netnames", json::object()}}}}}});
  const std::vector<TestVector> vector(1);
  std::vector<CompactFault> faults(2);
  faults[0].net_index = static_cast<uint32_t>(d.cg.yosys_to_compiled.at(3));
  faults[1].net_index = static_cast<uint32_t>(d.cg.yosys_to_compiled.at(4));
  faults[0].type = faults[1].type = FaultType::SA1;
  const std::vector<uint32_t> want = {0, 0};
  REQUIRE_FALSE(d.cg.gate_depth.empty());
  CHECK(first_detections(d.cg, faults, vector, {}, 1) == want);
  CompiledSimGraph whole = d.cg;
  whole.gate_depth.clear();
  CHECK(first_detections(whole, faults, vector, {}, 1) == want);
}

TEST_CASE("A design with state or a loop has no gate depth", "[pattern_grade]") {
  CHECK(test::load_compiled("tiny_dff.json").gate_depth.empty());
  CHECK(test::load_compiled("tiny_icg_only.json").gate_depth.empty());
  // Two cross-coupled NANDs.
  const auto nand = [](int a, int b, int y) {
    return test::netlist_cell("sky130_fd_sc_hd__nand2_1", {"A", "B"}, "Y", {a, b}, y);
  };
  const Design loop = design_of(
      {{"modules",
        {{"top",
          {{"attributes", {{"top", "1"}}},
           {"ports",
            {{"s", {{"direction", "input"}, {"bits", {2}}}},
             {"r", {{"direction", "input"}, {"bits", {3}}}},
             {"q", {{"direction", "output"}, {"bits", {4}}}}}},
           {"cells", {{"u0", nand(2, 5, 4)}, {"u1", nand(3, 4, 5)}}},
           {"netnames", json::object()}}}}}},
      true);  // a two-valued graph refuses a loop
  CHECK(loop.cg.gate_depth.empty());
}

TEST_CASE("No vectors, or no faults, detect nothing", "[pattern_grade]") {
  const NormalizedGraph ng = test::load_normalized("tiny_and2.json");
  const CompiledSimGraph cg = GraphCompiler::compile(ng);
  const auto faults = active(enumerate_faults(ng, cg));
  CHECK(first_detections(cg, faults, {}, {}, 4) ==
        std::vector<uint32_t>(faults.size(), kNotDetected));
  CHECK(first_detections(cg, {}, random_vectors(cg, 2, 1), {}, 4).empty());
  CHECK_THROWS(first_detections(cg, faults, random_vectors(cg, 2, 1),
                                random_vectors(cg, 1, 1), 1));
}
