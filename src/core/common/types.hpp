#pragma once

#include <cstdint>
#include <limits>
#include <stdexcept>
#include <string>

namespace faultflow {

using YosysNetID = int;
using CompiledNetIndex = uint32_t;

inline constexpr YosysNetID CONST0_NET_ID = -1;
inline constexpr YosysNetID CONST1_NET_ID = -2;
// An x or z bit of the netlist, kept apart only by an X-mode parse (ParsedGraph
// keep_x): the X engine reads it as an unknown constant (GateType CONSTX). The
// two-valued path ties x and z to CONST0_NET_ID.
inline constexpr YosysNetID XZ_NET_ID = -3;

inline constexpr CompiledNetIndex UNUSED_INPUT =
    std::numeric_limits<CompiledNetIndex>::max();

enum class GateType {
  INV,
  BUF,
  AND2,
  AND2B,
  AND3,
  AND4,
  OR2,
  OR3,
  OR4,
  NAND2,
  NAND3,
  NAND4,
  NOR2,
  NOR3,
  NOR4,
  XOR2,
  XOR3,
  XNOR2,
  XNOR3,
  AOI21,
  AOI22,
  OAI21,
  OAI22,
  MUX2,
  MUX2_NI,
  A21O,
  A21OI,
  A21BO,
  A21BOI,
  A22O,
  A22OI,
  A211OI,
  A2111OI,
  A2111O,   // (in0&in1)|in2|in3|in4
  A221O,
  A221OI,
  A31O,
  A31OI,
  A32O,
  A32OI,
  A41OI,
  O21A,
  O21AI,
  O21BAI,
  O22A,
  O22AI,
  O211AI,
  O221AI,
  O31A,
  O31AI,
  O311A,
  O311AI,
  O32AI,
  O32A,     // (in0|in1|in2)&(in3|in4)
  NAND2B,
  NAND3B,
  NAND4B,
  NAND4BB,  // in0|in1|~in2|~in3 [A1_N,A2_N bubbled; B1,B2 normal]
  NOR2B,
  NOR3B,
  NOR4B,
  NOR4BB,  // ~in0 & ~in1 & in2 & in3 [A,B,C_N,D_N — last two pre-inverted]
  OR3B,
  OR4B,
  ADDF_S,
  ADDF_CO,
  ADDH_S,
  ADDH_CO,
  CONST0,
  CONST1,
  INPUT,
  DFF,
  // Sky130-specific compound gates not covered by existing primitives.
  A211O,    // (in0&in1)|in2|in3
  A222OI,   // ~((in0&in1)|(in2&in3)|(in4&in5))
  A2BB2OI,  // (in0|in1)&~(in2&in3)  [in0=A1_N, in1=A2_N — bubbled]
  A311O,    // (in0&in1&in2)|in3|in4
  A311OI,   // ~((in0&in1&in2)|in3|in4)
  A41O,     // (in0&in1&in2&in3)|in4
  AND3B,    // ~in0 & in1 & in2
  AND4B,    // ~in0 & in1 & in2 & in3
  MUX2I,    // ~((~in2&in0)|(in2&in1))  inverting MUX2
  MUX4,     // (in0&~in4&~in5)|(in1&in4&~in5)|(in2&~in4&in5)|(in3&in4&in5)
  O211A,    // (in0|in1)&in2&in3
  O21BA,    // (in0|in1)&~in2
  O221A,    // (in0|in1)&(in2|in3)&in4
  O2111A,   // (in0|in1)&in2&in3&in4
  O2111AI,  // ~((in0|in1)&in2&in3&in4)
  O2BB2AI,  // (in0&in1)|~(in2|in3)  [in0=A1_N, in1=A2_N — bubbled]
  O2BB2A,   // ~(in0&in1)&(in2|in3)  [in0=A1_N, in1=A2_N — bubbled]
  O41A,     // (in0|in1|in2|in3)&in4
  O41AI,    // ~((in0|in1|in2|in3)&in4)
  OR2B,     // in0 | ~in1                [A, B_N]
  OR4BB,    // in0 | in1 | ~in2 | ~in3   [A, B, C_N, D_N]
  AND4BB,   // ~in0 & ~in1 & in2 & in3   [A_N, B_N, C, D — first two bubbled]
  A2BB2O,   // (~in0 & ~in1) | (in2 & in3)  [A1_N, A2_N bubbled; B1, B2 normal]
  // Cells of the generated libraries' maps (faultflow/pdk/cell_map_gen.py).
  A222O,    // (in0&in1)|(in2&in3)|(in4&in5)       sky130 hs/ms/ls a222o
  O33AI,    // ~((in0|in1|in2)&(in3|in4|in5))      gf180mcu oai33
  O222AI,   // ~((in0|in1)&(in2|in3)&(in4|in5))    gf180mcu oai222
  // Integrated clock gates (node_type ICG in a cell map, not gate_type names):
  // in0 the clock, in1 the enable, in2 the test enable. Stateful: a latch L of
  // in1|in2, transparent while the clock is off, and the gated clock out of it --
  // see eval_icg. Stateless evaluation (CNF, eval_gate) is the latch transparent.
  ICG_POS,  // GCLK = CLK & L,  L transparent while CLK is low   (latch_posedge)
  ICG_NEG,  // GCLK = CLK | ~L, L transparent while CLK is high  (latch_negedge)
  // A clock gate in a scan ATPG view (its cell's kIcgEnableAttr): its output is
  // whether it lets its flops capture -- what their capture holds on.
  ICG_EN,        // in1 | in2: the root gate of its clock
  ICG_EN_CHAIN,  // in0 & (in1 | in2): in0 the enable of the gate before it
  // X engine only (an X-mode compile, never a two-valued graph): none has a
  // two-valued function, so eval_gate and the cell maps never see them.
  CONSTX,  // an x or z bit of the netlist: unknown
  // A level-sensitive latch (node_type LATCH): in0 D, in1 the enable, in2
  // clear, in3 preset (CompiledSimGraph::latch_configs[ff_cfg] has their
  // levels). Stateful: transparent while the enable is active, holding
  // otherwise, clear and preset forcing it; it powers up as a flop does.
  LATCH,
  // A tristate driver (node_type TBUF): in0 the data, in1 the enable, active high
  // (_P) or low (_N); TINV drives the data inverted. It drives Z while disabled,
  // onto a private net only a bus resolver reads.
  TBUF_P,
  TBUF_N,
  TINV_P,
  TINV_N,
  // A tristate bus: its drivers' private nets (up to six; BUS_MERGE combines six
  // into one for a wider bus). Z yields to a driven value, 0 against 1 is X;
  // BUS_RES drives the bus itself, X where no driver drives it (Z reads as X at
  // every cell input).
  BUS_MERGE,
  BUS_RES,
};

enum class NodeType { GATE, FF, LATCH, CONST, TBUF, ICG };

enum class TriggerType : uint8_t { POSEDGE = 0, NEGEDGE = 1 };

enum class Polarity : uint8_t { ACTIVE_HIGH = 0, ACTIVE_LOW = 1 };

struct FFControlConfig {
  int net = -1;
  Polarity polarity = Polarity::ACTIVE_HIGH;
  uint8_t value = 0;
  bool present = false;
};

struct FFConfig {
  TriggerType trigger = TriggerType::POSEDGE;
  // A latch (NodeType LATCH): clock_net is its enable, active at this level.
  Polarity latch_enable_level = Polarity::ACTIVE_HIGH;
  int clock_net = -1;
  int data_net = -1;
  int output_net = -1;
  int scan_in_net = -1;
  int scan_enable_net = -1;
  FFControlConfig clear;
  FFControlConfig preset;
  // Data-enable (sky130 edfxtp DE): synchronous D/hold mux, NOT an async
  // force like clear/preset. `.value` is unused. Mutually exclusive with
  // `clear` for the current cell set (no combined enable+reset cell exists);
  // GraphCompiler hard-fails if both are ever present on the same instance.
  FFControlConfig enable;
  Polarity scan_enable_polarity = Polarity::ACTIVE_HIGH;
  bool has_scan = false;
  uint8_t clear_preset_conflict_value = 0;
};

struct CompiledFFConfig {
  TriggerType trigger = TriggerType::POSEDGE;
  Polarity clear_polarity = Polarity::ACTIVE_HIGH;
  Polarity preset_polarity = Polarity::ACTIVE_HIGH;
  uint8_t clear_value = 0;
  uint8_t preset_value = 1;
  uint8_t clear_preset_conflict_value = 0;
  bool has_clear = false;
  bool has_preset = false;
  bool has_scan = false;
  bool has_enable = false;
  Polarity scan_enable_polarity = Polarity::ACTIVE_HIGH;
  Polarity enable_polarity = Polarity::ACTIVE_HIGH;
};

enum class FaultType : uint8_t { SA0 = 0, SA1 = 1 };

// A caller's 0 (SA0) or 1 (SA1); any other code is a bug, never graded as either.
inline FaultType fault_type_from_code(int64_t code) {
  if (code != 0 && code != 1) {
    throw std::invalid_argument("fault type code must be 0 (SA0) or 1 (SA1), not " +
                                std::to_string(code));
  }
  return code == 0 ? FaultType::SA0 : FaultType::SA1;
}

enum class FaultStatus : uint8_t {
  PENDING = 0,
  DETECTED = 1,
  UNDETECTED = 2,
  REDUNDANT = 3,
  // The X engine saw the faulty output unknown where the good one is known, and
  // never a definite difference: credited by [fault_model] possible_credit.
  POSSIBLE = 4,
};

enum class FaultExclusion : uint8_t {
  NONE = 0,
  CLOCK = 1,
  RESET = 2,
  BLACKBOX = 3,
  // Tagged by the Python side after enumeration (scan_chain, cross_domain, jtag,
  // wsp, ...): read back from the database only, never written by the core.
  OTHER = 4,
};

// STUCK_AT: single-frame SA0/SA1 (default, existing behaviour unchanged).
// TRANSITION: two-frame STR/STF — type=SA0 means slow-to-rise (capture-frame SA0),
//             type=SA1 means slow-to-fall (capture-frame SA1).
enum class FaultModel : uint8_t { STUCK_AT = 0, TRANSITION = 1 };

}  // namespace faultflow
