// SequenceReplay against BitParallelSim, which evaluates the whole design in every pass:
// the same word for every net asked for, at every sampled cycle, in every lane.
#include <catch2/catch_test_macros.hpp>

#include <algorithm>
#include <random>
#include <vector>

#include "fault/enumerator/fault_enumerator.hpp"
#include "helpers/random_design.hpp"
#include "helpers/test_helpers.hpp"
#include "sim/engine/bit_parallel_sim.hpp"
#include "sim/engine/sequence_replay.hpp"

using namespace faultflow;

namespace {

constexpr int kClk = 2;
constexpr int kSe = 3;
constexpr int kRstN = 4;

// Random inputs every cycle; on a random_design, what a tester does instead: the clock
// pulsed in every second cycle, and scan enable high but for a few captures, the reset
// rarely active.
TestVector sequence(const CompiledSimGraph& cg, uint32_t seed, int cycles, bool tester) {
  std::mt19937 rng(seed);
  TestVector vec;
  for (int c = 0; c < cycles; ++c) {
    TestCycle cycle;
    for (int net : cg.pi_nets) {
      cycle.inputs[cg.compiled_to_yosys[static_cast<size_t>(net)]] = (rng() & 1U) != 0;
    }
    if (tester) {
      const int shift = c / 2;
      cycle.inputs[kClk] = c % 2 == 1;
      cycle.inputs[kSe] = shift % 9 != 4 && shift % 9 != 5;
      cycle.inputs[kRstN] = rng() % 16 != 0;
    }
    cycle.fault_active = c >= cycles / 3;
    cycle.sample_outputs = rng() % 4 != 0;
    cycle.settle_cycles = rng() % 8 == 0 ? 1 : 0;
    vec.cycles.push_back(std::move(cycle));
  }
  for (uint32_t i = 0; i < cg.ff_nodes.size(); ++i) {
    vec.initial_ff_state[i] = (rng() & 1U) != 0;
  }
  return vec;
}

FaultBatch batch_of(const std::vector<CompactFault>& faults, size_t begin) {
  FaultBatch batch;
  batch.size = static_cast<int>(std::min<size_t>(63, faults.size() - begin));
  for (int i = 0; i < batch.size; ++i) {
    CompactFault f = faults[begin + static_cast<size_t>(i)];
    f.bit = static_cast<uint8_t>(i + 1);
    f.sa_mask = 1ULL << f.bit;
    batch.faults[i] = f;
    batch.mask |= f.sa_mask;
  }
  return batch;
}

// Every fault of the design, and none, on `vec`, reading `per_sample` random nets at each
// sampled cycle.
size_t mismatches(const NormalizedGraph& ng, const CompiledSimGraph& cg,
                  const TestVector& vec, uint32_t seed, int per_sample) {
  std::mt19937 rng(seed);
  std::vector<std::vector<uint32_t>> nets;
  for (const TestCycle& cycle : vec.cycles) {
    if (cycle.sample_outputs) {
      nets.emplace_back();
      for (int i = 0; i < per_sample; ++i) {
        nets.back().push_back(static_cast<uint32_t>(rng() % static_cast<uint32_t>(cg.net_count)));
      }
    }
  }
  const SequenceReplay replay(cg, vec, nets);
  const BitParallelSim whole;
  const std::vector<CompactFault> faults = enumerate_faults(ng, cg);
  size_t wrong = 0;
  const auto compare = [&](const FaultBatch& batch) {
    const auto want = whole.simulate_batch_samples(cg, vec, batch);
    const auto got = replay.run(batch);
    REQUIRE(got.size() == want.size());
    for (size_t t = 0; t < want.size(); ++t) {
      REQUIRE(got[t].size() == nets[t].size());
      for (size_t i = 0; i < nets[t].size(); ++i) {
        wrong += got[t][i] != want[t][nets[t][i]];
      }
    }
  };
  compare(FaultBatch{});
  for (size_t begin = 0; begin < faults.size(); begin += 63) {
    compare(batch_of(faults, begin));
  }
  return wrong;
}

}  // namespace

TEST_CASE("SequenceReplay matches the whole-design engine on the stateful fixtures",
          "[sequence_replay]") {
  for (const char* name :
       {"tiny_scan_chain.json", "tiny_scan_multichain.json", "tiny_dff.json",
        "tiny_dff_fanout.json", "tiny_icg.json", "tiny_icg_fanout.json",
        "tiny_icg_only.json", "tiny_clock_reset.json", "tiny_clock_tree_data.json",
        "tiny_edfxtp.json", "tiny_dffsr.json", "tiny_sdfrtp.json", "tiny_seq_observe.json",
        "tiny_reconverge.json"}) {
    INFO(name);
    const NormalizedGraph ng = test::load_normalized(name);
    const CompiledSimGraph cg = GraphCompiler::compile(ng);
    for (uint32_t seed = 1; seed <= 6; ++seed) {
      CHECK(mismatches(ng, cg, sequence(cg, seed, 24, false), seed, 3) == 0);
    }
  }
}

TEST_CASE("SequenceReplay matches the whole-design engine on random scan designs",
          "[sequence_replay]") {
  for (uint32_t seed = 1; seed <= 8; ++seed) {
    INFO("seed " << seed);
    const test::Design d = test::random_design(seed, 12, 300, 60);
    CHECK(mismatches(d.ng, d.cg, sequence(d.cg, seed, 60, true), seed, 4) == 0);
    CHECK(mismatches(d.ng, d.cg, sequence(d.cg, seed, 20, false), seed, 4) == 0);
  }
}

TEST_CASE("SequenceReplay evaluates little of the design while it shifts",
          "[sequence_replay]") {
  const test::Design d = test::random_design(3, 12, 600, 64);
  REQUIRE(d.cg.ordered);
  REQUIRE(d.cg.control_nodes.size() + d.cg.shift_nodes.size() < d.cg.nodes.size());
  // A loop has no order a part of it could be evaluated in: the whole design then.
  const auto nand = [](int a, int b, int y) {
    return test::netlist_cell("sky130_fd_sc_hd__nand2_1", {"A", "B"}, "Y", {a, b}, y);
  };
  const nlohmann::json ports = {{"s", {{"direction", "input"}, {"bits", {2}}}},
                                {"c", {{"direction", "input"}, {"bits", {3}}}},
                                {"q", {{"direction", "output"}, {"bits", {6}}}}};
  const nlohmann::json flop =
      test::netlist_cell("sky130_fd_sc_hd__dfxtp_1", {"CLK", "D"}, "Q", {3, 4}, 6);
  const test::Design loop = test::design_of(
      {{"modules",
        {{"top",
          {{"attributes", {{"top", "1"}}},
           {"ports", ports},
           {"cells", {{"u0", nand(2, 5, 4)}, {"u1", nand(6, 4, 5)}, {"f", flop}}},
           {"netnames", nlohmann::json::object()}}}}}});
  CHECK_FALSE(loop.cg.ordered);
  CHECK(mismatches(loop.ng, loop.cg, sequence(loop.cg, 1, 30, false), 1, 4) == 0);
}

TEST_CASE("SequenceReplay wants one net list per sampled cycle", "[sequence_replay]") {
  const CompiledSimGraph cg = test::load_compiled("tiny_dff.json");
  const TestVector vec = sequence(cg, 1, 5, false);
  CHECK_THROWS(SequenceReplay(cg, vec, {}));
  std::vector<std::vector<uint32_t>> nets(5, {static_cast<uint32_t>(cg.net_count)});
  nets.resize(static_cast<size_t>(std::count_if(
      vec.cycles.begin(), vec.cycles.end(),
      [](const TestCycle& c) { return c.sample_outputs; })));
  CHECK_THROWS(SequenceReplay(cg, vec, nets));
}
