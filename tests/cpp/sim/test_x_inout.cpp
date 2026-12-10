// X2a of the boundary-scan fixes: an inout pad a tristate buffer drives gets a tester
// driver in an X-mode graph built with the "+io" option -- a value and an enable the
// tester sets, one more driver into the pad's bus resolver. The chip drives, the tester
// drives, both agree or fight (X), or neither does (floating, X). The pad is still
// observed. Without the option nothing changes.
//
// tiny_pad: pad (inout) = ebufn(d, oe_n); y = pad & c; v[0] = ebufn(d, oe_n),
// v[1] = ebufn(c, oe_n), w = v[0] & v[1]; p_in (inout) driven by nothing, q = p_in & d.
#include <catch2/catch_test_macros.hpp>

#include <algorithm>
#include <random>
#include <set>
#include <string>
#include <vector>

#include "common/errors.hpp"
#include "fault/enumerator/fault_enumerator.hpp"
#include "helpers/test_helpers.hpp"
#include "ir/compiled_graph/graph_cache.hpp"
#include "ir/graph_policy.hpp"
#include "ir/tester_inout.hpp"
#include "sim/xsim/bit_parallel_sim_x.hpp"
#include "sim/xsim/golden_ref_sim_x.hpp"

using namespace faultflow;

namespace {

const std::string& fixture() {
  static const std::string path = test::fixture_path("tiny_pad.json");
  return path;
}

const char* const kIo = "fail+io+x";

using Inputs = std::vector<std::pair<std::string, bool>>;

Logic pad_value(const Inputs& in, const std::string& out) {
  const CachedGraph& g = load_cached_graph(fixture(), test::cell_map_path(), kIo);
  TestVector vec;
  for (const auto& [pin, value] : in) {
    vec.inputs[g.parsed.net_id_by_name(pin)] = value;
  }
  const auto samples = GoldenRefSimX{}.simulate_sequence(g.cg, vec, nullptr, {});
  return samples.at(0).at(g.parsed.net_id_by_name(out));
}

Inputs drive(bool d, bool oe_n, bool tester_on, bool tester_value) {
  return {{"d", d},
          {"oe_n", oe_n},
          {"c", true},
          {"pad.tester_value", tester_value},
          {"pad.tester_enable", tester_on}};
}

Logic lane(const Dual& d, int i) {
  const bool h = ((d.h >> i) & 1ULL) != 0;
  const bool l = ((d.l >> i) & 1ULL) != 0;
  if (h && l) {
    return Logic::X;
  }
  return h ? Logic::ONE : (l ? Logic::ZERO : Logic::Z);
}

}  // namespace

TEST_CASE("The +io policy parses, and needs the X engine", "[xmode][inout]") {
  const GraphPolicy io = parse_graph_policy("blackbox+io+x");
  CHECK(io.x_mode);
  CHECK(io.tester_inouts);
  CHECK(io.unsupported == "blackbox");
  const GraphPolicy plain = parse_graph_policy("fail+x");
  CHECK(plain.x_mode);
  CHECK_FALSE(plain.tester_inouts);
  CHECK_FALSE(parse_graph_policy("fail").tester_inouts);
  CHECK_THROWS(parse_graph_policy("fail+io"));
}

TEST_CASE("Every inout bit a tristate buffer drives gets a tester driver", "[xmode][inout]") {
  const CachedGraph& g = load_cached_graph(fixture(), test::cell_map_path(), kIo);
  std::set<std::string> labels;
  for (const TesterInout& t : g.ng.tester_inouts) {
    labels.insert(t.label);
    CHECK(g.ng.nets.at(t.value_net).is_pi);
    CHECK(g.ng.nets.at(t.enable_net).is_pi);
    CHECK(g.ng.nets.at(t.pad_net).is_po);  // still observed
    CHECK(g.parsed.net_id_by_name(t.label + kTesterValueSuffix) == t.value_net);
    CHECK(g.parsed.net_id_by_name(t.label + kTesterEnableSuffix) == t.enable_net);
  }
  CHECK(labels == std::set<std::string>{"pad", "v[0]", "v[1]"});  // not p_in
  CHECK_THROWS(g.parsed.net_id_by_name("p_in.tester_value"));
}

TEST_CASE("Without +io the graph has no tester driver", "[xmode][inout]") {
  const CachedGraph& g = load_cached_graph(fixture(), test::cell_map_path(), "fail+x");
  CHECK(g.ng.tester_inouts.empty());
  CHECK_THROWS(g.parsed.net_id_by_name("pad.tester_value"));
  // An inout a tristate buffer drives is observed; one nothing drives is an input.
  CHECK(g.ng.POs.count(g.parsed.net_id_by_name("pad")) == 1);
  CHECK(g.ng.PIs.count(g.parsed.net_id_by_name("p_in")) == 1);
  // A two-valued graph still refuses a tristate buffer.
  CHECK_THROWS_AS(load_cached_graph(fixture(), test::cell_map_path(), "fail"),
                  UnsupportedCellError);
}

TEST_CASE("The tester drives a pad the chip leaves floating", "[xmode][inout]") {
  // The chip drives (oe_n low), the tester off: the chip's value.
  CHECK(pad_value(drive(true, false, false, false), "y") == Logic::ONE);
  CHECK(pad_value(drive(false, false, false, true), "y") == Logic::ZERO);
  // The chip off, the tester on: the tester's value, read by the logic.
  CHECK(pad_value(drive(true, true, true, false), "y") == Logic::ZERO);
  CHECK(pad_value(drive(false, true, true, true), "y") == Logic::ONE);
  // Both drive: agreeing, the value; fighting, X.
  CHECK(pad_value(drive(true, false, true, true), "y") == Logic::ONE);
  CHECK(pad_value(drive(true, false, true, false), "y") == Logic::X);
  // Neither: floating, read as X.
  CHECK(pad_value(drive(true, true, false, true), "y") == Logic::X);
  // The pad net itself shows the same.
  CHECK(pad_value(drive(true, true, true, false), "pad") == Logic::ZERO);
}

TEST_CASE("Each bit of an inout bus has its own tester driver", "[xmode][inout]") {
  Inputs in{{"d", false}, {"oe_n", true}, {"c", true},
            {"pad.tester_value", false}, {"pad.tester_enable", false},
            {"v[0].tester_value", true}, {"v[0].tester_enable", true},
            {"v[1].tester_value", true}, {"v[1].tester_enable", false}};
  // v[0] driven to 1 by the tester, v[1] floating: w = 1 & X.
  CHECK(pad_value(in, "w") == Logic::X);
  in.back().second = true;  // v[1] driven to 1 as well
  CHECK(pad_value(in, "w") == Logic::ONE);
}

TEST_CASE("The tester's nets have no fault sites and change no other net's sites",
          "[xmode][inout]") {
  const CachedGraph& plain = load_cached_graph(fixture(), test::cell_map_path(), "fail+x");
  const CachedGraph& io = load_cached_graph(fixture(), test::cell_map_path(), kIo);
  const auto sites = [](const CachedGraph& g) {
    std::multiset<std::pair<int, int>> out;
    for (const CompactFault& f : enumerate_faults(g.ng, g.cg)) {
      out.insert({g.cg.compiled_to_yosys.at(f.net_index), static_cast<int>(f.type)});
    }
    return out;
  };
  CHECK(sites(plain) == sites(io));
  for (const TesterInout& t : io.ng.tester_inouts) {
    CHECK(io.ng.nets.at(t.value_net).is_internal);
    CHECK(io.ng.nets.at(t.enable_net).is_internal);
  }
}

TEST_CASE("The bit-parallel X engine equals the X reference on tester-driven pads",
          "[xsim][inout]") {
  std::mt19937 rng(91);
  const CachedGraph& g = load_cached_graph(fixture(), test::cell_map_path(), kIo);
  const std::vector<CompactFault> faults = enumerate_faults(g.ng, g.cg);
  for (size_t i = 0; i < faults.size(); i += kBatchSize) {
    FaultBatch batch;
    for (size_t j = i; j < std::min(faults.size(), i + kBatchSize); ++j) {
      CompactFault f = faults[j];
      f.exclusion = FaultExclusion::NONE;
      f.bit = static_cast<uint8_t>(batch.size + 1);
      f.sa_mask = 1ULL << f.bit;
      batch.faults[batch.size++] = f;
      batch.mask |= f.sa_mask;
    }
    for (int seq = 0; seq < 60; ++seq) {
      TestVector vec;
      XRunOptions options;
      for (int k = 0; k < 3; ++k) {
        TestCycle tc;
        for (int pi : g.cg.pi_nets) {
          tc.inputs[g.cg.compiled_to_yosys[pi]] = (rng() & 1) != 0;
        }
        tc.sample_outputs = true;
        vec.cycles.push_back(tc);
        std::set<int> unknown;
        for (int pi : g.cg.pi_nets) {
          if (rng() % 8 == 0) {
            unknown.insert(g.cg.compiled_to_yosys[pi]);
          }
        }
        options.unknown_inputs.push_back(unknown);
      }
      const auto got = BitParallelSimX{}.simulate_batch_samples(g.cg, vec, batch, options);
      for (int b = 0; b <= batch.size; ++b) {
        const CompactFault* fault = b == 0 ? nullptr : &batch.faults[b - 1];
        const auto want = GoldenRefSimX{}.simulate_sequence(g.cg, vec, fault, options);
        REQUIRE(want.size() == got.size());
        for (size_t s = 0; s < want.size(); ++s) {
          for (const auto& [yid, cidx] : g.cg.yosys_to_compiled) {
            REQUIRE(lane(got[s][static_cast<size_t>(cidx)], b) == want[s].at(yid));
          }
        }
      }
    }
  }
}
