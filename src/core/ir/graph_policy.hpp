#pragma once

#include <stdexcept>
#include <string>

namespace faultflow {

// How a netlist's graph is built, from the policy string every graph-loading
// entry point takes: the unsupported-cell policy ("fail" or "blackbox"),
// followed by "+x" for an X-mode graph (the X engine's: x/z bits unknown;
// latches, loops and tristate buses once supported), and in front of that "+io"
// for tester drivers on the inout pads (tester_inout.hpp; X mode only). A plain
// policy builds exactly the two-valued graph it always did.
struct GraphPolicy {
  std::string unsupported = "fail";
  bool x_mode = false;
  bool tester_inouts = false;
};

inline bool policy_ends_with(const std::string& policy, const std::string& suffix) {
  return policy.size() >= suffix.size() &&
         policy.compare(policy.size() - suffix.size(), suffix.size(), suffix) == 0;
}

inline GraphPolicy parse_graph_policy(const std::string& policy) {
  static const std::string kX = "+x";
  static const std::string kIo = "+io";
  GraphPolicy out;
  if (policy_ends_with(policy, kX)) {
    out.unsupported = policy.substr(0, policy.size() - kX.size());
    out.x_mode = true;
    if (policy_ends_with(out.unsupported, kIo)) {
      out.unsupported.resize(out.unsupported.size() - kIo.size());
      out.tester_inouts = true;
    }
  } else {
    out.unsupported = policy;
    if (policy_ends_with(policy, kIo)) {
      throw std::invalid_argument("graph policy " + policy +
                                  ": tester drivers on inouts (+io) need the X engine (+x)");
    }
  }
  return out;
}

}  // namespace faultflow
