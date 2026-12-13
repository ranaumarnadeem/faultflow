#pragma once

#include <string>

namespace faultflow {

// A tester driver on an inout pad (the "+io" graph option, graph_policy.hpp): an
// X-mode graph gives each inout port bit a tristate buffer drives one more driver
// into its bus, the tester's -- a value and an enable, both primary inputs, named
// "<label>.tester_value" and "<label>.tester_enable". The label is the port's name,
// or "port[i]" for bit i of a bus (bit 0 the port's first bit). The pad stays an
// observed output, and the tester's nets have no fault sites.
inline constexpr char kTesterValueSuffix[] = ".tester_value";
inline constexpr char kTesterEnableSuffix[] = ".tester_enable";

struct TesterInout {
  std::string label;
  int pad_net = 0;     // the pad's net (Yosys id)
  int value_net = 0;   // the tester's value input
  int enable_net = 0;  // the tester's drive enable input (1: the tester drives)
};

}  // namespace faultflow
