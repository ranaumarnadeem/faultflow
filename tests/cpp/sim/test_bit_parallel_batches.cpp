// Full 63-lane batches through every BitParallelSim grade, against GoldenRefSim.
//
// The other cross-checks grade one fault at a time; these fill whole batches,
// run graphs of different sizes and kinds back to back (big, small, big), and
// run several threads at once, so per-call or per-thread scratch reused across
// calls cannot leak a value from one call into the next.
#include <catch2/catch_test_macros.hpp>

#include <algorithm>
#include <atomic>
#include <random>
#include <string>
#include <thread>
#include <vector>

#include "fault/effect/fault_batch.hpp"
#include "fault/enumerator/fault_enumerator.hpp"
#include "helpers/test_helpers.hpp"
#include "sim/engine/bit_parallel_sim.hpp"
#include "sim/golden_ref/golden_ref_sim.hpp"

using namespace faultflow;

namespace {

// Combinational fixtures (no flop, no clock gate) and stateful ones.
const std::vector<std::string> kStateless = {"tiny_reconverge.json", "tiny_and2.json",
                                             "tiny_reconverge.json"};
// Scan muxes, an enable flop (D held from the previous cycle's enable), set and
// reset, a scan flop with reset, a clock gate.
const std::vector<std::string> kStateful = {
    "tiny_scan_chain.json", "tiny_dff.json",    "tiny_icg.json",
    "tiny_clock_reset.json", "tiny_edfxtp.json", "tiny_dffsr.json",
    "tiny_sdfrtp.json",      "tiny_scan_chain.json"};

std::vector<int> pi_yids(const CompiledSimGraph& cg) {
  std::vector<int> ids;
  for (int net : cg.pi_nets) {
    ids.push_back(cg.compiled_to_yosys[static_cast<size_t>(net)]);
  }
  std::sort(ids.begin(), ids.end());
  ids.erase(std::unique(ids.begin(), ids.end()), ids.end());
  return ids;
}

std::vector<CompactFault> active(const std::vector<CompactFault>& faults) {
  std::vector<CompactFault> out;
  for (const CompactFault& f : faults) {
    if (f.exclusion == FaultExclusion::NONE) {
      out.push_back(f);
    }
  }
  return out;
}

// Up to 63 faults from `begin`, each on its own lane 1..63.
FaultBatch batch_of(const std::vector<CompactFault>& faults, size_t begin) {
  FaultBatch batch;
  const size_t end = std::min(begin + 63, faults.size());
  for (size_t i = begin; i < end; ++i) {
    CompactFault f = faults[i];
    f.bit = static_cast<uint8_t>(i - begin + 1);
    f.sa_mask = 1ULL << f.bit;
    batch.faults[i - begin] = f;
    batch.mask |= f.sa_mask;
  }
  batch.size = static_cast<int>(end - begin);
  return batch;
}

// Every input combination for up to 6 inputs, else 64 seeded random vectors.
std::vector<TestVector> vectors_for(const CompiledSimGraph& cg, uint32_t seed) {
  const std::vector<int> ids = pi_yids(cg);
  if (ids.size() <= 6) {
    return test::generate_complete_input_space(ids).vectors;
  }
  std::mt19937 rng(seed);
  std::vector<TestVector> out(64);
  for (TestVector& v : out) {
    for (int id : ids) {
      v.inputs[id] = (rng() & 1U) != 0;
    }
  }
  return out;
}

// A multi-cycle vector: random inputs each cycle, the clock net(s) included, a
// fault-inactive first cycle, one settle cycle, one unsampled cycle, and a
// preset flop state.
TestVector sequence_for(const CompiledSimGraph& cg, uint32_t seed) {
  std::mt19937 rng(seed);
  const std::vector<int> ids = pi_yids(cg);
  TestVector vec;
  for (int c = 0; c < 9; ++c) {
    TestCycle cycle;
    for (int id : ids) {
      cycle.inputs[id] = (rng() & 1U) != 0;
    }
    cycle.fault_active = c != 0;
    cycle.settle_cycles = c == 4 ? 1 : 0;
    cycle.sample_outputs = c != 6;
    vec.cycles.push_back(std::move(cycle));
  }
  for (uint32_t i = 0; i < cg.ff_nodes.size(); ++i) {
    vec.initial_ff_state[i] = (i % 2) == 1;
  }
  return vec;
}

// Mismatches of the batched stuck-at grade (simulate_batch) against golden.
size_t stuck_at_mismatches(const CompiledSimGraph& cg, const NormalizedGraph& ng,
                           const std::vector<TestVector>& vectors) {
  const std::vector<CompactFault> faults = active(enumerate_faults(ng, cg));
  GoldenRefSim golden;
  BitParallelSim sim;
  size_t mismatches = 0;
  for (const TestVector& vec : vectors) {
    const bool sequential = vec.is_sequential();
    const auto ff_comb = sequential ? std::map<int, bool>{} : golden.simulate_fault_free(cg, vec);
    const auto ff_seq = sequential ? golden.simulate_sequence_fault_free(cg, vec)
                                   : std::vector<std::map<int, bool>>{};
    for (size_t begin = 0; begin < faults.size(); begin += 63) {
      const FaultBatch batch = batch_of(faults, begin);
      const uint64_t mask = sim.simulate_batch(cg, vec, batch);
      for (int i = 0; i < batch.size; ++i) {
        const CompactFault& f = batch.faults[i];
        const bool want =
            sequential ? golden.is_sequence_detected(
                             cg, ff_seq, golden.simulate_sequence_with_fault(cg, vec, f))
                       : golden.is_detected(cg, ff_comb,
                                            golden.simulate_with_fault(cg, vec, f));
        if (((mask & f.sa_mask) != 0) != want) {
          ++mismatches;
        }
      }
    }
  }
  return mismatches;
}

// Mismatches of the batched transition grade (simulate_transition_batch)
// against golden, over every pair of the given vectors.
size_t transition_mismatches(const CompiledSimGraph& cg, const NormalizedGraph& ng,
                             const std::vector<TestVector>& vectors) {
  const std::vector<CompactFault> faults = active(enumerate_transition_faults(ng, cg));
  GoldenRefSim golden;
  BitParallelSim sim;
  size_t mismatches = 0;
  for (const TestVector& v1 : vectors) {
    for (const TestVector& v2 : vectors) {
      for (size_t begin = 0; begin < faults.size(); begin += 63) {
        const FaultBatch batch = batch_of(faults, begin);
        const uint64_t mask = sim.simulate_transition_batch(cg, v1, v2, batch);
        for (int i = 0; i < batch.size; ++i) {
          const CompactFault& f = batch.faults[i];
          if (((mask & f.sa_mask) != 0) != golden.simulate_transition_fault(cg, v1, v2, f)) {
            ++mismatches;
          }
        }
      }
    }
  }
  return mismatches;
}

// The sample paths agree with each other and with simulate_batch: a lane is
// detected iff it differs from lane 0 at an observable net in some sample.
size_t sample_mismatches(const CompiledSimGraph& cg, const NormalizedGraph& ng,
                         const TestVector& vec) {
  const std::vector<CompactFault> faults = active(enumerate_faults(ng, cg));
  std::vector<uint32_t> observed;
  for (int obs : cg.observable) {
    observed.push_back(static_cast<uint32_t>(obs));
  }
  BitParallelSim sim;
  size_t mismatches = 0;
  for (size_t begin = 0; begin < faults.size(); begin += 63) {
    const FaultBatch batch = batch_of(faults, begin);
    const uint64_t mask = sim.simulate_batch(cg, vec, batch);
    const auto all = sim.simulate_batch_samples(cg, vec, batch);
    const auto some = sim.simulate_batch_samples(cg, vec, batch, observed);
    if (all.size() != some.size()) {
      ++mismatches;
      continue;
    }
    uint64_t from_samples = 0;
    for (size_t t = 0; t < some.size(); ++t) {
      if (all[t].size() != static_cast<size_t>(cg.net_count)) {
        ++mismatches;
      }
      for (size_t i = 0; i < observed.size(); ++i) {
        const uint64_t word = some[t][i];
        if (word != all[t][observed[i]]) {
          ++mismatches;
        }
        from_samples |= word ^ ((word & 1ULL) ? ~0ULL : 0ULL);
      }
    }
    if ((from_samples & batch.mask) != mask) {
      ++mismatches;
    }
  }
  return mismatches;
}

// A multi-cycle vector whose first `inactive` cycles have every fault off (as a
// scan protocol's setup, preamble and load), some of them sampled.
TestVector inactive_prefix_sequence(const CompiledSimGraph& cg, uint32_t seed,
                                    int inactive) {
  TestVector vec = sequence_for(cg, seed);
  std::mt19937 rng(seed + 1000);
  const std::vector<int> ids = pi_yids(cg);
  std::vector<TestCycle> head;
  for (int c = 0; c < inactive; ++c) {
    TestCycle cycle;
    for (int id : ids) {
      cycle.inputs[id] = (rng() & 1U) != 0;
    }
    cycle.fault_active = false;
    cycle.sample_outputs = c % 3 == 1;
    cycle.settle_cycles = c == 2 ? 1 : 0;
    head.push_back(std::move(cycle));
  }
  vec.cycles.insert(vec.cycles.begin(), head.begin(), head.end());
  return vec;
}

// Mismatches of the shared-prefix grade (fault_free_prefix once, then
// simulate_batch_samples_after per batch) against the full run per batch, on the
// observable nets plus each batch's own fault nets.
size_t prefix_mismatches(const CompiledSimGraph& cg, const NormalizedGraph& ng,
                         const TestVector& vec) {
  const std::vector<CompactFault> faults = active(enumerate_faults(ng, cg));
  BitParallelSim sim;
  const BitParallelSim::FaultFreePrefix prefix = sim.fault_free_prefix(cg, vec);
  size_t mismatches = 0;
  for (size_t begin = 0; begin < faults.size(); begin += 63) {
    const FaultBatch batch = batch_of(faults, begin);
    std::vector<uint32_t> nets;
    for (int obs : cg.observable) {
      nets.push_back(static_cast<uint32_t>(obs));
    }
    for (int i = 0; i < batch.size; ++i) {
      nets.push_back(batch.faults[i].net_index);
    }
    if (sim.simulate_batch_samples_after(cg, vec, prefix, batch, nets) !=
        sim.simulate_batch_samples(cg, vec, batch, nets)) {
      ++mismatches;
    }
  }
  return mismatches;
}

}  // namespace

TEST_CASE("Batches continued from the shared fault-free prefix match full runs",
          "[bit_parallel][batches][prefix]") {
  for (const std::string& name : kStateful) {
    const NormalizedGraph ng = test::load_normalized(name);
    const CompiledSimGraph cg = test::load_compiled(name);
    for (int inactive : {0, 1, 5}) {
      INFO(name << " inactive " << inactive);
      const TestVector vec = inactive_prefix_sequence(cg, 61, inactive);
      REQUIRE(prefix_mismatches(cg, ng, vec) == 0);
      // The prefix ends at the first fault-active cycle: the sequence's own
      // fault-inactive first cycle joins the inserted ones.
      BitParallelSim sim;
      REQUIRE(sim.fault_free_prefix(cg, vec).cycles ==
              static_cast<size_t>(inactive) + 1);
    }
  }
  // A vector without cycles has no prefix: the batch runs whole.
  for (const std::string& name : kStateless) {
    const NormalizedGraph ng = test::load_normalized(name);
    const CompiledSimGraph cg = test::load_compiled(name);
    INFO(name);
    const TestVector vec = vectors_for(cg, 62).front();
    BitParallelSim sim;
    REQUIRE(sim.fault_free_prefix(cg, vec).cycles == 0);
    REQUIRE(prefix_mismatches(cg, ng, vec) == 0);
  }
}

TEST_CASE("Full stuck-at batches match golden on graphs run back to back",
          "[bit_parallel][batches]") {
  for (const std::string& name : kStateless) {
    const NormalizedGraph ng = test::load_normalized(name);
    const CompiledSimGraph cg = test::load_compiled(name);
    INFO(name);
    REQUIRE(stuck_at_mismatches(cg, ng, vectors_for(cg, 11)) == 0);
  }
  for (const std::string& name : kStateful) {
    const NormalizedGraph ng = test::load_normalized(name);
    const CompiledSimGraph cg = test::load_compiled(name);
    INFO(name);
    REQUIRE(stuck_at_mismatches(cg, ng, vectors_for(cg, 12)) == 0);
    REQUIRE(stuck_at_mismatches(cg, ng, {sequence_for(cg, 13), sequence_for(cg, 14)}) == 0);
  }
}

TEST_CASE("Full transition batches match golden on graphs run back to back",
          "[bit_parallel][batches][transition]") {
  for (const std::string& name : kStateless) {
    const NormalizedGraph ng = test::load_normalized(name);
    const CompiledSimGraph cg = test::load_compiled(name);
    INFO(name);
    REQUIRE(transition_mismatches(cg, ng, vectors_for(cg, 21)) == 0);
  }
  for (const std::string& name : kStateful) {
    const NormalizedGraph ng = test::load_normalized(name);
    const CompiledSimGraph cg = test::load_compiled(name);
    std::vector<TestVector> vectors = vectors_for(cg, 22);
    vectors.resize(std::min<size_t>(vectors.size(), 16));
    INFO(name);
    REQUIRE(transition_mismatches(cg, ng, vectors) == 0);
  }
}

TEST_CASE("Sample grades agree with each other and with the batch grade",
          "[bit_parallel][batches]") {
  for (const std::string& name : kStateful) {
    const NormalizedGraph ng = test::load_normalized(name);
    const CompiledSimGraph cg = test::load_compiled(name);
    INFO(name);
    REQUIRE(sample_mismatches(cg, ng, sequence_for(cg, 31)) == 0);
  }
  for (const std::string& name : kStateless) {
    const NormalizedGraph ng = test::load_normalized(name);
    const CompiledSimGraph cg = test::load_compiled(name);
    INFO(name);
    REQUIRE(sample_mismatches(cg, ng, vectors_for(cg, 32).front()) == 0);
  }
}

TEST_CASE("Batches graded on several threads at once match golden",
          "[bit_parallel][batches][threads]") {
  std::vector<std::string> names = kStateless;
  names.insert(names.end(), kStateful.begin(), kStateful.end());
  std::atomic<size_t> mismatches{0};
  std::vector<std::thread> threads;
  for (size_t t = 0; t < 4; ++t) {
    threads.emplace_back([&, t] {
      for (size_t k = 0; k < names.size(); ++k) {
        const std::string& name = names[(k + t) % names.size()];
        const NormalizedGraph ng = test::load_normalized(name);
        const CompiledSimGraph cg = test::load_compiled(name);
        std::vector<TestVector> vectors = vectors_for(cg, static_cast<uint32_t>(40 + t));
        vectors.resize(std::min<size_t>(vectors.size(), 8));
        mismatches += stuck_at_mismatches(cg, ng, vectors);
        mismatches += transition_mismatches(cg, ng, vectors);
        if (!cg.ff_nodes.empty()) {
          mismatches += stuck_at_mismatches(
              cg, ng, {sequence_for(cg, static_cast<uint32_t>(50 + t))});
        }
      }
    });
  }
  for (std::thread& th : threads) {
    th.join();
  }
  REQUIRE(mismatches.load() == 0);
}
