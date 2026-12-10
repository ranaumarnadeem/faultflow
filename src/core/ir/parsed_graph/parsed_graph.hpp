#pragma once

#include <map>
#include <set>
#include <string>
#include <vector>

#include <nlohmann/json.hpp>

namespace faultflow {

struct ParsedPort {
  std::string direction;
  std::vector<int> bits;
};

struct ParsedCell {
  std::string instance;
  std::string type;
  std::map<std::string, std::vector<int>> conns;
  std::map<std::string, std::string> attrs;
  // Yosys's own per-pin direction ("input"/"output"/"inout"), written for a
  // cell whose module is known -- including a blackbox such as a memory,
  // whose type is never in the cell map. Empty when Yosys didn't write it.
  std::map<std::string, std::string> port_directions;
};

struct ParsedNet {
  std::string name;
  std::vector<int> bits;
  bool hide = false;
};

struct ParsedModule {
  std::map<std::string, ParsedPort> ports;
  std::map<std::string, ParsedCell> cells;
  std::map<std::string, ParsedNet> netnames;
  std::map<std::string, std::string> attrs;
};

struct ParsedGraph {
  std::map<std::string, ParsedModule> modules;
  std::string top;
  std::set<std::string> lib_cells;
  // Names of nets the netlist doesn't have, added after normalization (a tester
  // driver's value and enable, tester_inout.hpp), resolved by net_id_by_name first.
  std::map<std::string, int> synthetic_nets;

  // keep_x: an X-mode parse, x and z bits become XZ_NET_ID instead of
  // CONST0_NET_ID (types.hpp).
  static ParsedGraph from_json(const nlohmann::json& j, bool keep_x = false);
  static ParsedGraph from_json_string(const std::string& s);
  static ParsedGraph from_file(const std::string& path, bool keep_x = false);

  const ParsedModule& top_module() const;

  // Resolve a port or netname in the top module to its Yosys net ID.
  // A bare name resolves to its first bit; "<port>[<i>]" resolves to that
  // specific bit of a multi-bit port (positionally, from the port's own
  // `bits` array -- not dependent on Yosys's `netnames` table).
  int net_id_by_name(const std::string& name) const;
};

}  // namespace faultflow
