// first_detections_x's cone-only grade against the X engine that evaluates the whole design
// (the same function on a graph without gate_depth), and the scalar X reference.
#include <catch2/catch_test_macros.hpp>

#include <algorithm>
#include <random>
#include <set>
#include <vector>

#include "fault/enumerator/fault_enumerator.hpp"
#include "helpers/random_design.hpp"
#include "helpers/test_helpers.hpp"
#include "sim/xsim/golden_ref_sim_x.hpp"
#include "sim/xsim/pattern_grade_x.hpp"

using namespace faultflow;
using test::random_vectors;

namespace {

std::set<int> some_inputs(const CompiledSimGraph& cg, uint32_t seed, unsigned one_in) {
  std::mt19937 rng(seed);
  std::set<int> out;
  for (int net : cg.pi_nets) {
    if (rng() % one_in == 0) {
      out.insert(cg.compiled_to_yosys[static_cast<size_t>(net)]);
    }
  }
  return out;
}

std::vector<CompactFault> active(const test::Design& d) {
  std::vector<CompactFault> out;
  for (const CompactFault& f : enumerate_faults(d.ng, d.cg)) {
    if (f.exclusion == FaultExclusion::NONE) {
      out.push_back(f);
    }
  }
  return out;
}

size_t count(const std::vector<uint32_t>& first) {
  return first.size() -
         static_cast<size_t>(std::count(first.begin(), first.end(), kNotDetected));
}

}  // namespace

TEST_CASE("X cone grading matches the whole-design X engine", "[pattern_grade_x]") {
  size_t possible = 0;
  for (uint32_t seed = 1; seed <= 12; ++seed) {
    INFO("seed " << seed);
    const test::Design d = test::random_design(seed, 24, 400, 0, true);
    REQUIRE_FALSE(d.cg.gate_depth.empty());
    CompiledSimGraph whole = d.cg;
    whole.gate_depth.clear();
    const auto faults = active(d);
    const auto capture = random_vectors(d.cg, 100, seed);
    const auto launch = random_vectors(d.cg, 100, seed + 100);
    const std::set<int> unknown = some_inputs(d.cg, seed, 6);
    const auto check = [&](const std::vector<TestVector>& launches,
                           const std::set<int>& x) {
      const XFirstDetections want = first_detections_x(whole, faults, capture, launches, x, 1);
      const XFirstDetections got = first_detections_x(d.cg, faults, capture, launches, x, 1);
      CHECK(got.definite == want.definite);
      CHECK(got.possible == want.possible);
      CHECK(count(want.definite) > 100);
      possible += count(want.possible);
    };
    check({}, {});
    check({}, unknown);
    check(launch, {});
    check(launch, unknown);
    for (size_t v = 0; v < 12; ++v) {
      const auto want = first_detections_x(whole, faults, {capture[v]}, {}, unknown, 1);
      const auto got = first_detections_x(d.cg, faults, {capture[v]}, {}, unknown, 1);
      CHECK(got.definite == want.definite);
      CHECK(got.possible == want.possible);
    }
    std::vector<CompactFault> many;
    while (many.size() < 10000) {
      many.insert(many.end(), faults.begin(), faults.end());
    }
    const auto serial = first_detections_x(d.cg, many, capture, {}, unknown, 1);
    const auto threaded = first_detections_x(d.cg, many, capture, {}, unknown, 4);
    CHECK(threaded.definite == serial.definite);
    CHECK(threaded.possible == serial.possible);
  }
  CHECK(possible > 1000);
}

TEST_CASE("X cone grading matches the scalar X reference", "[pattern_grade_x]") {
  const GoldenRefSimX reference;
  for (uint32_t seed = 21; seed <= 24; ++seed) {
    INFO("seed " << seed);
    const test::Design d = test::random_design(seed, 8, 110, 0, true);
    const std::set<int> unknown = some_inputs(d.cg, seed, 4);
    const auto vectors = random_vectors(d.cg, 6, seed);
    const auto faults = active(d);
    XRunOptions options;
    options.unknown_inputs = {unknown};
    size_t wrong = 0;
    for (const TestVector& vec : vectors) {
      const auto first = first_detections_x(d.cg, faults, {vec}, {}, unknown, 1);
      const auto good = reference.simulate_sequence(d.cg, vec, nullptr, options);
      for (size_t i = 0; i < faults.size(); ++i) {
        const XDetection want = classify_detection(
            d.cg, good, reference.simulate_sequence(d.cg, vec, &faults[i], options));
        const XDetection got = first.definite[i] != kNotDetected   ? XDetection::DEFINITE
                               : first.possible[i] != kNotDetected ? XDetection::POSSIBLE
                                                                   : XDetection::NONE;
        wrong += got != want;
      }
    }
    CHECK(wrong == 0);
  }
}

TEST_CASE("With nothing unknown the X grade is the two-valued one", "[pattern_grade_x]") {
  const test::Design d = test::random_design(31, 24, 400);
  const auto faults = active(d);
  const auto capture = random_vectors(d.cg, 130, 1);
  const auto launch = random_vectors(d.cg, 130, 2);
  const auto sa = first_detections_x(d.cg, faults, capture, {}, {}, 1);
  CHECK(sa.definite == first_detections(d.cg, faults, capture, {}, 1));
  CHECK(count(sa.possible) == 0);
  const auto tf = first_detections_x(d.cg, faults, capture, launch, {}, 1);
  CHECK(tf.definite == first_detections(d.cg, faults, capture, launch, 1));
  CHECK(count(tf.possible) == 0);
}

TEST_CASE("X grading keeps the unknown inputs unknown in every cycle of a sequence",
          "[pattern_grade_x]") {
  // A sequential vector is graded on the whole-design X engine; its unknown inputs
  // are unknown in each of its cycles, as the scalar reference reads them.
  const GoldenRefSimX reference;
  size_t definite = 0;
  for (uint32_t seed = 41; seed <= 44; ++seed) {
    INFO("seed " << seed);
    const test::Design d = test::random_design(seed, 10, 90, 6, true);
    std::set<int> unknown = some_inputs(d.cg, seed, 3);
    for (int clock_or_control : {2, 3, 4}) {  // clk, se, rst_n: leave them known
      unknown.erase(clock_or_control);
    }
    REQUIRE_FALSE(unknown.empty());
    const auto rows = random_vectors(d.cg, 18, seed);
    std::vector<TestVector> sequences;
    for (size_t s = 0; s + 3 <= rows.size(); s += 3) {
      TestVector sequence;
      for (size_t c = 0; c < 3; ++c) {
        TestCycle cycle;
        cycle.inputs = rows[s + c].inputs;
        sequence.cycles.push_back(cycle);
      }
      sequences.push_back(sequence);
    }
    const auto faults = active(d);
    XRunOptions options;
    options.unknown_inputs.assign(3, unknown);
    size_t wrong = 0;
    for (const TestVector& sequence : sequences) {
      const auto first = first_detections_x(d.cg, faults, {sequence}, {}, unknown, 1);
      const auto good = reference.simulate_sequence(d.cg, sequence, nullptr, options);
      for (size_t i = 0; i < faults.size(); ++i) {
        const XDetection want = classify_detection(
            d.cg, good, reference.simulate_sequence(d.cg, sequence, &faults[i], options));
        const XDetection got = first.definite[i] != kNotDetected   ? XDetection::DEFINITE
                               : first.possible[i] != kNotDetected ? XDetection::POSSIBLE
                                                                   : XDetection::NONE;
        wrong += got != want;
        definite += want == XDetection::DEFINITE;
      }
    }
    CHECK(wrong == 0);
  }
  CHECK(definite > 0);
}
