#pragma once

#include <nlohmann/json.hpp>

#include <cstdint>
#include <string>
#include <vector>

#include "ir/compiled_graph/compiled_graph.hpp"
#include "ir/normalized_graph/normalized_graph.hpp"
#include "sim/state/test_vector.hpp"

namespace faultflow::test {

struct Design {
  NormalizedGraph ng;
  CompiledSimGraph cg;
};

// `x`: for the X engine, an x bit an unknown.
Design design_of(const nlohmann::json& netlist, bool x = false);

// One cell of a Yosys JSON netlist: pin inputs[i] on net in[i], `output` driving `out`.
nlohmann::json netlist_cell(const std::string& type,
                            const std::vector<std::string>& inputs,
                            const std::string& output, const std::vector<int>& in,
                            int out);

// `cells` gates on `inputs` inputs, cycling through every combinational cell of the
// Sky130 map, each input an earlier net (a recent one mostly, so the logic is deep and
// reconverges), the same net on two pins at times, or a constant; one net in six is an
// output port.
//
// With `flops`, as many flops too, of every kind (plain, set, reset, data enable, scan,
// scan with reset), their data from anywhere in the design: inputs clk (Yosys net 2), se
// (3, every scan flop's enable) and rst_n (4), every fourth flop clocked by a clock gate
// with a random enable, every tenth set or reset by logic, and the scan flops in chains of
// up to eight, each ending at an output so0, so1, ...
//
// `x`: for the X engine, its constants 0, 1 or unknown.
Design random_design(uint32_t seed, int inputs, int cells, int flops = 0, bool x = false);

std::vector<TestVector> random_vectors(const CompiledSimGraph& cg, int count,
                                       uint32_t seed);

}  // namespace faultflow::test
