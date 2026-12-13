#include "helpers/random_design.hpp"

#include <algorithm>
#include <fstream>
#include <random>
#include <utility>

#include "helpers/test_helpers.hpp"
#include "ir/normalized_graph/cell_map.hpp"
#include "ir/parsed_graph/parsed_graph.hpp"

namespace faultflow::test {

using nlohmann::json;

Design design_of(const json& netlist, bool x) {
  Design d;
  d.ng = NormalizedGraph::from_parsed(ParsedGraph::from_json(netlist, x),
                                      CellMap::load(cell_map_path()), "fail", {}, x);
  d.cg = GraphCompiler::compile(d.ng);
  return d;
}

json netlist_cell(const std::string& type, const std::vector<std::string>& inputs,
                  const std::string& output, const std::vector<int>& in, int out) {
  json directions = {{output, "output"}};
  json connections = {{output, {out}}};
  for (size_t i = 0; i < inputs.size(); ++i) {
    directions[inputs[i]] = "input";
    connections[inputs[i]] = json::array({in[i]});
  }
  return {{"type", type},
          {"parameters", json::object()},
          {"attributes", json::object()},
          {"port_directions", directions},
          {"connections", connections}};
}

Design random_design(uint32_t seed, int inputs, int cells, int flops, bool x) {
  std::ifstream in(cell_map_path());
  const json map = json::parse(in);
  std::vector<std::pair<std::string, json>> gates;
  for (const auto& [pattern, entry] : map.items()) {
    if (entry.value("node_type", "") == "GATE" && !entry.value("unsupported", false)) {
      std::string type = pattern;
      const size_t star = type.find('*');
      if (star != std::string::npos) {
        type.replace(star, 1, "1");
      }
      gates.emplace_back(type, entry);
    }
  }
  std::mt19937 rng(seed);
  const auto below = [&](size_t n) { return static_cast<int>(rng() % n); };
  json module = {{"attributes", {{"top", "1"}}},
                 {"ports", json::object()},
                 {"cells", json::object()},
                 {"netnames", json::object()}};
  const auto port = [&](const std::string& name, const char* direction, int net) {
    module["ports"][name] = {{"direction", direction}, {"bits", {net}}};
  };
  int last_net = 1;
  if (flops > 0) {
    port("clk", "input", ++last_net);
    port("se", "input", ++last_net);
    port("rst_n", "input", ++last_net);
  }
  // Nets logic may read: the inputs, the flops' outputs, then each gate's.
  std::vector<int> nets;
  for (int i = 0; i < inputs; ++i) {
    nets.push_back(++last_net);
    port("i" + std::to_string(i), "input", last_net);
  }
  const int first_flop = last_net + 1;
  for (int f = 0; f < flops; ++f) {
    nets.push_back(++last_net);
  }
  const auto output = [&](int net) {
    if (below(6) == 0) {
      port("o" + std::to_string(net), "output", net);
    }
  };
  for (int c = 0; c < cells; ++c) {
    const auto& [type, entry] = gates[static_cast<size_t>(c) % gates.size()];
    const size_t recent = std::min<size_t>(nets.size(), 40 + static_cast<size_t>(flops));
    json connections = json::object();
    json directions = json::object();
    json last;
    for (const auto& pin : entry.at("inputs")) {
      json bit = nets[nets.size() - 1 - static_cast<size_t>(below(recent))];
      if (below(8) == 0 && !last.is_null()) {
        bit = last;
      } else if (below(40) == 0) {
        const char* constants[] = {"0", "1", "x"};
        bit = constants[below(x ? 3 : 2)];
      }
      last = bit;
      connections[pin.get<std::string>()] = json::array({bit});
      directions[pin.get<std::string>()] = "input";
    }
    for (const auto& [logical, name] : entry.at("outputs").items()) {
      (void)logical;
      const std::string pin = name.get<std::string>();
      nets.push_back(++last_net);
      connections[pin] = json::array({last_net});
      directions[pin] = "output";
      output(last_net);
    }
    module["cells"]["u" + std::to_string(c)] = {{"type", type},
                                                {"parameters", json::object()},
                                                {"attributes", json::object()},
                                                {"port_directions", directions},
                                                {"connections", connections}};
  }
  const auto any = [&] { return nets[static_cast<size_t>(below(nets.size()))]; };
  const std::string hd = "sky130_fd_sc_hd__";
  int chain = 0;
  int in_chain = 0;
  int scan_in = 0;
  for (int f = 0; f < flops; ++f) {
    const std::string name = "f" + std::to_string(f);
    const int q = first_flop + f;
    int clock = 2;
    if (f % 4 == 3) {
      clock = ++last_net;
      module["cells"]["g" + name] = netlist_cell(hd + "dlclkp_1", {"CLK", "GATE"}, "GCLK",
                                                 {2, any()}, clock);
    }
    const int reset = f % 10 == 9 ? any() : 4;
    const auto scan = [&] {
      if (in_chain == 0) {
        scan_in = ++last_net;
        port("si" + std::to_string(chain), "input", scan_in);
      }
      const int from = scan_in;
      scan_in = q;
      if (++in_chain == 8) {
        port("so" + std::to_string(chain++), "output", q);
        in_chain = 0;
      }
      return from;
    };
    json& cell = module["cells"][name];
    switch (f % 8) {
      case 0:
        cell = netlist_cell(hd + "dfxtp_1", {"CLK", "D"}, "Q", {clock, any()}, q);
        break;
      case 1:
        cell = netlist_cell(hd + "dfrtp_1", {"CLK", "D", "RESET_B"}, "Q",
                            {clock, any(), reset}, q);
        break;
      case 2:
        cell = netlist_cell(hd + "dfstp_1", {"CLK", "D", "SET_B"}, "Q",
                            {clock, any(), reset}, q);
        break;
      case 3:
        cell = netlist_cell(hd + "edfxtp_1", {"CLK", "D", "DE"}, "Q",
                            {clock, any(), any()}, q);
        break;
      case 4:
      case 5:
        cell = netlist_cell(hd + "sdfrtp_1", {"CLK", "D", "SCD", "SCE", "RESET_B"}, "Q",
                            {clock, any(), scan(), 3, reset}, q);
        break;
      default:
        cell = netlist_cell(hd + "sdfxtp_1", {"CLK", "D", "SCD", "SCE"}, "Q",
                            {clock, any(), scan(), 3}, q);
    }
  }
  if (in_chain > 0) {
    port("so" + std::to_string(chain), "output", scan_in);
  }
  return design_of({{"modules", {{"top", module}}}}, x);
}

std::vector<TestVector> random_vectors(const CompiledSimGraph& cg, int count,
                                       uint32_t seed) {
  std::mt19937 rng(seed);
  std::vector<TestVector> out(static_cast<size_t>(count));
  for (TestVector& v : out) {
    for (int net : cg.pi_nets) {
      v.inputs[cg.compiled_to_yosys[static_cast<size_t>(net)]] = (rng() & 1U) != 0;
    }
  }
  return out;
}

}  // namespace faultflow::test
