// SequenceReplayX against BitParallelSimX, which evaluates the whole design in every pass.
#include <catch2/catch_test_macros.hpp>

#include <filesystem>
#include <random>
#include <set>
#include <string>
#include <vector>

#include "fault/enumerator/fault_enumerator.hpp"
#include "helpers/random_design.hpp"
#include "helpers/test_helpers.hpp"
#include "ir/compiled_graph/graph_cache.hpp"
#include "sim/xsim/bit_parallel_sim_x.hpp"

using namespace faultflow;

namespace {

struct Case {
  TestVector vec;
  XRunOptions options;
  std::vector<std::vector<uint32_t>> nets;
};

// test_sequence_replay's sequences, with flops powered up X or known, inputs unknown now and
// then, and four random nets read at each sampled cycle.
Case random_case(const CompiledSimGraph& cg, uint32_t seed, int cycles, bool tester) {
  std::mt19937 rng(seed);
  Case out;
  for (int c = 0; c < cycles; ++c) {
    TestCycle cycle;
    std::set<int> unknown;
    for (int net : cg.pi_nets) {
      const int yid = cg.compiled_to_yosys[static_cast<size_t>(net)];
      cycle.inputs[yid] = (rng() & 1U) != 0;
      if (rng() % 12 == 0 && (!tester || yid > 4)) {
        unknown.insert(yid);
      }
    }
    if (tester) {
      const int shift = c / 2;
      cycle.inputs[2] = c % 2 == 1;
      cycle.inputs[3] = shift % 9 != 4 && shift % 9 != 5;
      cycle.inputs[4] = rng() % 16 != 0;
    }
    cycle.fault_active = c >= cycles / 3;
    cycle.sample_outputs = rng() % 4 != 0;
    cycle.settle_cycles = rng() % 8 == 0 ? 1 : 0;
    if (cycle.sample_outputs) {
      out.nets.emplace_back();
      for (int i = 0; i < 4; ++i) {
        out.nets.back().push_back(rng() % static_cast<uint32_t>(cg.net_count));
      }
    }
    out.vec.cycles.push_back(std::move(cycle));
    out.options.unknown_inputs.push_back(std::move(unknown));
  }
  out.options.initial_state = seed % 3 == 0 ? Logic::ZERO : Logic::X;
  for (uint32_t i = 0; i < cg.ff_nodes.size(); i += 2) {
    out.vec.initial_ff_state[i] = (rng() & 1U) != 0;
  }
  return out;
}

size_t mismatches(const NormalizedGraph& ng, const CompiledSimGraph& cg, const Case& c) {
  const SequenceReplayX replay(cg, c.vec, c.options, c.nets);
  const BitParallelSimX whole;
  size_t wrong = 0;
  const auto compare = [&](const FaultBatch& batch) {
    const auto want = whole.simulate_batch_samples(cg, c.vec, batch, c.options);
    const auto got = replay.run(batch);
    REQUIRE(got.size() == want.size());
    for (size_t t = 0; t < want.size(); ++t) {
      for (size_t i = 0; i < c.nets[t].size(); ++i) {
        const Dual w = want[t][c.nets[t][i]];
        wrong += got[t][i].h != w.h || got[t][i].l != w.l;
      }
    }
  };
  compare(FaultBatch{});
  const std::vector<CompactFault> faults = enumerate_faults(ng, cg);
  for (size_t begin = 0; begin < faults.size(); begin += kBatchSize) {
    FaultBatch batch;
    for (size_t i = begin; i < faults.size() && batch.size < kBatchSize; ++i) {
      CompactFault f = faults[i];
      f.bit = static_cast<uint8_t>(batch.size + 1);
      f.sa_mask = 1ULL << f.bit;
      batch.faults[batch.size++] = f;
      batch.mask |= f.sa_mask;
    }
    compare(batch);
  }
  return wrong;
}

}  // namespace

TEST_CASE("SequenceReplayX matches the whole-design X engine on random scan designs",
          "[sequence_replay_x]") {
  for (uint32_t seed = 1; seed <= 8; ++seed) {
    INFO("seed " << seed);
    const test::Design d = test::random_design(seed, 12, 300, 60, true);
    REQUIRE(d.cg.ordered);
    CHECK(mismatches(d.ng, d.cg, random_case(d.cg, seed, 50, true)) == 0);
    CHECK(mismatches(d.ng, d.cg, random_case(d.cg, seed, 16, false)) == 0);
  }
}

TEST_CASE("SequenceReplayX matches the X engine on latches, buses and loops",
          "[sequence_replay_x]") {
  size_t latches = 0;
  size_t buses = 0;
  size_t loops = 0;
  for (const auto& entry : std::filesystem::directory_iterator(FAULTFLOW_FIXTURE_DIR)) {
    const std::string name = entry.path().filename().string();
    if (name.rfind("tiny_", 0) != 0 || entry.path().extension() != ".json") {
      continue;
    }
    const CachedGraph* graph = nullptr;
    try {
      graph = &load_cached_graph(entry.path().string(), test::cell_map_path(), "fail+x");
    } catch (const std::exception&) {
      continue;  // another library's, or a fixture of something refused
    }
    INFO(name);
    latches += graph->cg.latch_configs.empty() ? 0 : 1;
    loops += graph->cg.ordered ? 0 : 1;
    for (const SimNode& n : graph->cg.nodes) {
      buses += n.type == GateType::BUS_RES ? 1 : 0;
    }
    for (uint32_t seed = 1; seed <= 6; ++seed) {
      CHECK(mismatches(graph->ng, graph->cg, random_case(graph->cg, seed, 24, false)) == 0);
    }
  }
  CHECK(latches > 0);
  CHECK(buses > 0);
  CHECK(loops > 0);
}
