#include "sim/xsim/pattern_grade_x.hpp"

#include <algorithm>
#include <array>
#include <stdexcept>

#include "common/threads.hpp"
#include "fault/effect/fault_batch.hpp"
#include "sim/xsim/bit_parallel_sim_x.hpp"
#include "sim/xsim/dual.hpp"

namespace faultflow {
namespace {

struct Hits {
  uint64_t definite = 0ULL;
  uint64_t possible = 0ULL;
};

// Where a net known in the fault-free design has the opposite value, and where it is
// unknown, with a fault: what an observed net shows.
struct Difference {
  uint64_t flipped = 0ULL;
  uint64_t unknown = 0ULL;
  bool any() const { return (flipped | unknown) != 0ULL; }
};

Difference difference(Dual good, Dual faulty, uint64_t valid) {
  const uint64_t known = dual_known_lanes(good) & valid;
  const uint64_t faulty_x = faulty.h & faulty.l;
  return {known & ~faulty_x & (good.h ^ faulty.h), known & faulty_x};
}

// `good` with `d` applied.
Dual with(Dual good, const Difference& d) {
  const Dual turned{(good.h & ~d.flipped) | (good.l & d.flipped),
                    (good.l & ~d.flipped) | (good.h & d.flipped)};
  return {turned.h | d.unknown, turned.l | d.unknown};
}

Dual eval_node(const SimNode& n, const std::array<Dual, 6>& in) {
  switch (n.type) {
    case GateType::CONST0:
      return dual_known(0ULL);
    case GateType::CONST1:
      return dual_known(~0ULL);
    case GateType::CONSTX:
      return dual_x();
    default: {
      static const std::vector<const DualGate*> gates = [] {
        std::vector<const DualGate*> table;
        for (size_t t = 0; t <= static_cast<size_t>(GateType::BUS_RES); ++t) {
          table.push_back(dual_gate(static_cast<GateType>(t)));
        }
        return table;
      }();
      const DualGate* gate = gates[static_cast<size_t>(n.type)];
      if (gate == nullptr) {
        throw std::runtime_error("first_detections_x: no combinational function");
      }
      return eval_dual_gate(*gate, in);
    }
  }
}

template <typename ValueOf>
std::array<Dual, 6> gather(const SimNode& n, ValueOf&& value) {
  const uint32_t slots[6] = {n.in0, n.in1, n.in2, n.in3, n.in4, n.in5};
  std::array<Dual, 6> in;
  for (size_t k = 0; k < 6; ++k) {
    in[k] = slots[k] == UNUSED_INPUT ? dual_known(0ULL) : value(slots[k]);
  }
  return in;
}

// Every net of the fault-free design under up to 64 vectors, vector p on lane p.
std::vector<Dual> good_values(const CompiledSimGraph& cg, const TestVector* vectors,
                              size_t count, const std::set<int>& unknown) {
  std::vector<Dual> good(static_cast<size_t>(cg.net_count), dual_known(0ULL));
  for (int net : cg.pi_nets) {
    const int yid = cg.compiled_to_yosys[static_cast<size_t>(net)];
    uint64_t word = 0ULL;
    for (size_t p = 0; p < count; ++p) {
      const auto it = vectors[p].inputs.find(yid);
      if (it != vectors[p].inputs.end() && it->second) {
        word |= 1ULL << p;
      }
    }
    good[static_cast<size_t>(net)] = unknown.count(yid) ? dual_x() : dual_known(word);
  }
  for (const SimNode& n : cg.nodes) {
    if (n.type != GateType::INPUT) {
      good[n.out] = eval_node(n, gather(n, [&](uint32_t net) { return good[net]; }));
    }
  }
  return good;
}

// Up to 64 vectors on the fault-free design, shared by every thread grading them.
struct GoodMachine {
  const CompiledSimGraph& cg;
  uint64_t valid;
  std::vector<Dual> values;
  std::vector<Dual> launch;  // empty for stuck-at faults
  std::vector<uint8_t> observed;

  // All 64 lanes, the nets' values left to the caller.
  explicit GoodMachine(const CompiledSimGraph& graph)
      : cg(graph),
        valid(~0ULL),
        values(static_cast<size_t>(graph.net_count), dual_known(0ULL)),
        observed(static_cast<size_t>(graph.net_count), 0) {
    for (int net : cg.observable) {
      observed[static_cast<size_t>(net)] = 1;
    }
  }

  GoodMachine(const CompiledSimGraph& graph, const TestVector* capture,
              const TestVector* launches, size_t count, const std::set<int>& unknown)
      : cg(graph),
        valid(count == 64 ? ~0ULL : (1ULL << count) - 1),
        values(good_values(graph, capture, count, unknown)),
        observed(static_cast<size_t>(graph.net_count), 0) {
    if (launches != nullptr) {
      launch = good_values(graph, launches, count, {});
    }
    for (int net : cg.observable) {
      observed[static_cast<size_t>(net)] = 1;
    }
  }
};

// One thread's working arrays, kept between calls; an entry holds only while its stamp is
// the current one.
struct Scratch {
  std::vector<Dual> faulty;            // by net
  std::vector<uint32_t> faulty_stamp;  // by net
  std::vector<uint32_t> queued_stamp;  // by node
  std::vector<Hits> seen[2];           // by net: the net flipped, the net unknown
  std::vector<uint32_t> seen_stamp[2];
  std::vector<std::vector<uint32_t>> queue;  // nodes to evaluate, by gate_depth
  uint32_t change = 0;
  uint32_t word = 0;

  void start(const CompiledSimGraph& cg) {
    const size_t nets = std::max(static_cast<size_t>(cg.net_count), faulty.size());
    faulty.resize(nets);
    faulty_stamp.resize(nets, 0);
    queued_stamp.resize(std::max(cg.nodes.size(), queued_stamp.size()), 0);
    for (int kind : {0, 1}) {
      seen[kind].resize(nets);
      seen_stamp[kind].resize(nets, 0);
    }
    if (++word == 0) {
      for (int kind : {0, 1}) {
        std::fill(seen_stamp[kind].begin(), seen_stamp[kind].end(), 0);
      }
      word = 1;
    }
  }

  void next_change() {
    if (++change == 0) {
      std::fill(faulty_stamp.begin(), faulty_stamp.end(), 0);
      std::fill(queued_stamp.begin(), queued_stamp.end(), 0);
      change = 1;
    }
  }
};

// The vectors in which `net` flipped, or unknown (`kind` 1), wherever it is known shows at an
// observed net: followed gate by gate, in depth order, until no net differs -- in any way:
// a net known only with the fault counts where its paths meet others again.
Hits change_seen(const GoodMachine& good, uint32_t net, int kind, Scratch& s) {
  if (s.seen_stamp[kind][net] == s.word) {
    return s.seen[kind][net];
  }
  const CompiledSimGraph& cg = good.cg;
  s.next_change();
  Hits hits;
  size_t depth = cg.gate_depth.size();
  size_t deepest = 0;
  const auto change = [&](uint32_t changed, Dual value) {
    s.faulty[changed] = value;
    s.faulty_stamp[changed] = s.change;
    if (good.observed[changed]) {
      const Difference d = difference(good.values[changed], value, good.valid);
      hits.definite |= d.flipped;
      hits.possible |= d.unknown;
    }
    for (uint32_t i = cg.fanout_offsets[changed]; i < cg.fanout_offsets[changed + 1]; ++i) {
      const uint32_t node =
          static_cast<uint32_t>(cg.driver_index[cg.fanout_targets[i]]);
      if (s.queued_stamp[node] == s.change) {
        continue;
      }
      s.queued_stamp[node] = s.change;
      const size_t d_node = cg.gate_depth[node];
      if (d_node >= s.queue.size()) {
        s.queue.resize(d_node + 1);
      }
      s.queue[d_node].push_back(node);
      depth = std::min(depth, d_node);
      deepest = std::max(deepest, d_node);
    }
  };
  const uint64_t known = dual_known_lanes(good.values[net]) & good.valid;
  change(net, with(good.values[net],
                   kind == 0 ? Difference{known, 0ULL} : Difference{0ULL, known}));
  // All there is to find: an unknown net never gives a definite detection.
  const auto done = [&] { return (kind == 0 ? hits.definite : hits.possible) == known; };
  for (size_t d = depth; d <= deepest && d < s.queue.size(); ++d) {
    for (size_t i = 0; i < s.queue[d].size() && !done(); ++i) {
      const SimNode& n = cg.nodes[s.queue[d][i]];
      const Dual value = eval_node(n, gather(n, [&](uint32_t in) {
                                     return s.faulty_stamp[in] == s.change
                                                ? s.faulty[in]
                                                : good.values[in];
                                   }));
      const Dual was = good.values[n.out];
      if ((value.h ^ was.h) != 0ULL || (value.l ^ was.l) != 0ULL) {
        change(n.out, value);
      }
    }
    s.queue[d].clear();
  }
  hits.possible &= ~hits.definite;
  s.seen_stamp[kind][net] = s.word;
  s.seen[kind][net] = hits;
  return hits;
}

// The vectors that detect the fault: pattern_grade.cpp's `detecting`, with a net on the
// fanout-free path turning unknown too. A vector in which the path reaches a net that is X
// without the fault is done: the fault then at most makes that one net known, so every gate
// after it gives what it gave or something known in place of an X, and an output that was X
// earns no credit.
Hits detecting(const GoodMachine& good, const CompactFault& fault, Scratch& s) {
  const CompiledSimGraph& cg = good.cg;
  uint32_t net = fault.net_index;
  const bool sa0 = fault.type == FaultType::SA0;
  const auto is = [](Dual v, bool one) { return one ? v.h & ~v.l : v.l & ~v.h; };
  Difference d;
  d.flipped = is(good.values[net], sa0) & good.valid;
  if (!good.launch.empty()) {
    d.flipped &= is(good.launch[net], !sa0);
  }
  while (d.any() && !good.observed[net]) {
    const uint32_t first = cg.fanout_offsets[net];
    const uint32_t end = cg.fanout_offsets[net + 1];
    if (end == first) {
      return {};
    }
    if (end - first > 1) {
      break;
    }
    const SimNode& n =
        cg.nodes[static_cast<size_t>(cg.driver_index[cg.fanout_targets[first]])];
    const Dual value = eval_node(n, gather(n, [&](uint32_t in) {
                                   return in == net ? with(good.values[in], d)
                                                    : good.values[in];
                                 }));
    d = difference(good.values[n.out], value, good.valid);
    net = n.out;
  }
  Hits hits;
  if (d.flipped != 0ULL) {
    const Hits seen = change_seen(good, net, 0, s);
    hits = {seen.definite & d.flipped, seen.possible & d.flipped};
  }
  if (d.unknown != 0ULL) {
    hits.possible |= change_seen(good, net, 1, s).possible & d.unknown;
  }
  return hits;
}

uint32_t lowest(uint64_t word) { return static_cast<uint32_t>(__builtin_ctzll(word)); }

// The gates (indices in cg.nodes, in its order) that drive the nets set in `matters` or
// feed one that does; `matters` ends up with every net they read.
std::vector<uint32_t> feeding_gates(const CompiledSimGraph& cg,
                                    std::vector<uint8_t>& matters) {
  std::vector<uint32_t> gates;
  for (size_t i = cg.nodes.size(); i-- > 0;) {
    const SimNode& n = cg.nodes[i];
    if (n.type == GateType::INPUT || !matters[n.out]) {
      continue;
    }
    gates.push_back(static_cast<uint32_t>(i));
    for (uint32_t in : {n.in0, n.in1, n.in2, n.in3, n.in4, n.in5}) {
      if (in != UNUSED_INPUT) {
        matters[in] = 1;
      }
    }
  }
  std::reverse(gates.begin(), gates.end());
  return gates;
}

// The gates that decide whether the faults are detected: those their effects can reach, and
// every gate that feeds one of those. `matters`: the nets they drive and read.
std::vector<uint32_t> deciding_gates(const CompiledSimGraph& cg,
                                     const std::vector<CompactFault>& faults,
                                     std::vector<uint8_t>& matters) {
  matters.assign(static_cast<size_t>(cg.net_count), 0);
  std::vector<uint32_t> reached;
  const auto reach = [&](uint32_t net) {
    if (!matters[net]) {
      matters[net] = 1;
      reached.push_back(net);
    }
  };
  for (const CompactFault& fault : faults) {
    reach(fault.net_index);
  }
  for (size_t i = 0; i < reached.size(); ++i) {
    const uint32_t net = reached[i];
    for (uint32_t k = cg.fanout_offsets[net]; k < cg.fanout_offsets[net + 1]; ++k) {
      reach(cg.nodes[static_cast<size_t>(cg.driver_index[cg.fanout_targets[k]])].out);
    }
  }
  return feeding_gates(cg, matters);
}

void evaluate(const CompiledSimGraph& cg, const std::vector<uint32_t>& gates,
              std::vector<Dual>& values) {
  for (uint32_t g : gates) {
    const SimNode& n = cg.nodes[g];
    values[n.out] = eval_node(n, gather(n, [&](uint32_t net) { return values[net]; }));
  }
}

}  // namespace

XFirstDetections first_detections_x(const CompiledSimGraph& cg,
                                    const std::vector<CompactFault>& faults,
                                    const std::vector<TestVector>& capture,
                                    const std::vector<TestVector>& launch,
                                    const std::set<int>& unknown, int sim_threads) {
  if (!launch.empty() && launch.size() != capture.size()) {
    throw std::invalid_argument(
        "first_detections_x: one launch vector per capture vector");
  }
  for (const CompactFault& fault : faults) {
    require_net(cg, fault.net_index);
  }
  const bool cone = !cg.gate_depth.empty() &&
                    std::none_of(capture.begin(), capture.end(),
                                 [](const TestVector& v) { return v.is_sequential(); });
  // The whole-design engine's options for one capture vector: `unknown` X in each of
  // its cycles (a sequence's every one), or, after a launch, in the capture frame.
  const auto options_for = [&](const TestVector& vec) {
    XRunOptions options;
    options.initial_state = Logic::X;
    if (!unknown.empty()) {
      if (!launch.empty()) {
        options.unknown_inputs.emplace_back();
        options.unknown_inputs.push_back(unknown);
      } else {
        options.unknown_inputs.assign(std::max<size_t>(1, vec.cycles.size()), unknown);
      }
    }
    return options;
  };
  XFirstDetections out;
  out.definite.assign(faults.size(), kNotDetected);
  out.possible.assign(faults.size(), kNotDetected);
  std::vector<uint32_t> active(faults.size());
  for (size_t i = 0; i < active.size(); ++i) {
    active[i] = static_cast<uint32_t>(i);
  }
  // Fault i's detections in the vectors from v on, one per bit.
  const auto record = [&](uint32_t i, size_t v, uint64_t definite, uint64_t possible) {
    if (definite != 0ULL) {
      out.definite[i] = static_cast<uint32_t>(v) + lowest(definite);
      possible &= (definite & -definite) - 1;  // those before it
    }
    if (possible != 0ULL && out.possible[i] == kNotDetected) {
      out.possible[i] = static_cast<uint32_t>(v) + lowest(possible);
    }
  };
  const size_t step = cone ? 64 : 1;
  for (size_t v = 0; v < capture.size() && !active.empty(); v += step) {
    const TestVector* launch_at = launch.empty() ? nullptr : &launch[v];
    if (cone) {
      const GoodMachine good(cg, &capture[v], launch_at,
                             std::min<size_t>(64, capture.size() - v), unknown);
      parallel_slices(active.size(), 1, kFaultsPerThread, sim_threads,
                      [&](size_t begin, size_t end) {
                        thread_local Scratch scratch;
                        Scratch& s = scratch;
                        s.start(cg);
                        for (size_t i = begin; i < end; ++i) {
                          const Hits hits = detecting(good, faults[active[i]], s);
                          record(active[i], v, hits.definite, hits.possible);
                        }
                      });
    } else {
      const XRunOptions options = options_for(capture[v]);
      parallel_slices(
          active.size(), kBatchSize, kBatchSize, sim_threads, [&](size_t begin, size_t end) {
            const BitParallelSimX sim;
            for (size_t b = begin; b < end; b += kBatchSize) {
              FaultBatch batch;
              batch.size = static_cast<int>(std::min<size_t>(kBatchSize, end - b));
              for (int k = 0; k < batch.size; ++k) {
                CompactFault lane = faults[active[b + static_cast<size_t>(k)]];
                lane.bit = static_cast<uint8_t>(k + 1);
                lane.sa_mask = 1ULL << lane.bit;
                batch.faults[k] = lane;
                batch.mask |= lane.sa_mask;
              }
              const XBatchDetection hits =
                  launch_at == nullptr
                      ? sim.detect_batch(cg, capture[v], batch, options)
                      : sim.detect_transition_batch(cg, *launch_at, capture[v], batch,
                                                    options);
              for (int k = 0; k < batch.size; ++k) {
                const uint64_t lane = batch.faults[k].sa_mask;
                record(active[b + static_cast<size_t>(k)], v, (hits.definite & lane) != 0,
                       (hits.possible & lane) != 0);
              }
            }
          });
    }
    active.erase(
        std::remove_if(active.begin(), active.end(),
                       [&](uint32_t i) { return out.definite[i] != kNotDetected; }),
        active.end());
  }
  return out;
}

namespace {

// needed_inputs, or, with `sources`, needed_launch_inputs.
std::vector<uint32_t> needed(const CompiledSimGraph& cg,
                             const std::vector<CompactFault>& faults,
                             const TestVector& vector, const std::vector<int>& inputs,
                             const std::vector<CaptureSource>* sources) {
  const size_t count = inputs.size();
  std::vector<uint32_t> found;
  const auto all = [&] {
    found.resize(count);
    for (size_t i = 0; i < count; ++i) {
      found[i] = static_cast<uint32_t>(i);
    }
    return found;
  };
  if (cg.gate_depth.empty() || vector.is_sequential()) {
    return all();
  }
  std::vector<uint8_t> matters;
  const std::vector<uint32_t> gates = deciding_gates(cg, faults, matters);
  const auto net_of = [&](int yid) {  // UNUSED_INPUT where nothing reads it
    const auto net = cg.yosys_to_compiled.find(yid);
    return net == cg.yosys_to_compiled.end() ? UNUSED_INPUT
                                             : static_cast<uint32_t>(net->second);
  };
  // The launch frame: the capture inputs that take a value from it, and the gates that
  // decide those values and the faulty nets' own.
  std::vector<std::pair<uint32_t, uint32_t>> taken;  // capture input, launch net
  std::vector<uint32_t> launch_gates;
  if (sources != nullptr) {
    std::vector<uint8_t> launch_matters(static_cast<size_t>(cg.net_count), 0);
    for (const CompactFault& fault : faults) {
      launch_matters[fault.net_index] = 1;
    }
    for (const CaptureSource& source : *sources) {
      const uint32_t input = net_of(source.input);
      if (input == UNUSED_INPUT || !matters[input]) {
        continue;
      }
      const uint32_t net = net_of(source.net);
      if (net == UNUSED_INPUT) {
        return all();
      }
      taken.emplace_back(input, net);
      launch_matters[net] = 1;
    }
    launch_gates = feeding_gates(cg, launch_matters);
  }
  std::vector<uint32_t> nets(count, UNUSED_INPUT);  // left so where nothing reads one
  std::vector<Dual> value(count);
  for (size_t i = 0; i < count; ++i) {
    nets[i] = net_of(inputs[i]);
    const auto it = vector.inputs.find(inputs[i]);
    value[i] = dual_known(it != vector.inputs.end() && it->second ? ~0ULL : 0ULL);
  }
  GoodMachine good(cg);
  if (sources != nullptr) {
    good.launch.assign(static_cast<size_t>(cg.net_count), dual_known(0ULL));
  }
  thread_local Scratch s;
  // The lanes that detect every fault with input i unknown in the lanes unknown(i).
  const auto detecting_lanes = [&](auto&& unknown) {
    for (size_t i = 0; i < count; ++i) {
      if (nets[i] != UNUSED_INPUT) {
        const uint64_t x = unknown(i);
        good.values[nets[i]] = {value[i].h | x, value[i].l | x};
      }
    }
    if (sources != nullptr) {
      for (uint32_t net : nets) {
        if (net != UNUSED_INPUT) {
          good.launch[net] = good.values[net];
        }
      }
      evaluate(cg, launch_gates, good.launch);
      for (const auto& [input, net] : taken) {
        good.values[input] = good.launch[net];
      }
    }
    evaluate(cg, gates, good.values);
    s.start(cg);
    uint64_t lanes = ~0ULL;
    for (size_t f = 0; f < faults.size() && lanes != 0ULL; ++f) {
      lanes &= detecting(good, faults[f], s).definite;
    }
    return lanes;
  };
  if (detecting_lanes([](size_t) { return 0ULL; }) != ~0ULL) {
    return all();
  }
  // Inputs before `from` are settled: needed, or unknown from here on. An input more
  // unknown never adds a definite detection, so of the runs of inputs that start at
  // `from`, the ones that can be unknown are the shortest: 64 lengths are tried a pass.
  std::vector<uint8_t> free(count, 0);
  for (size_t from = 0; from < count;) {
    size_t good_end = from;       // inputs [from, good_end) can be unknown
    size_t bad_end = count + 1;   // [from, bad_end) can't, or is past the last input
    while (bad_end - good_end > 1) {
      const size_t span = bad_end - good_end - 1;
      const size_t tried = std::min<size_t>(64, span);
      // Lane k tries end good_end + (k + 1) * span / tried; the lanes past `tried` repeat
      // the last.
      const auto end_of = [&](size_t lane) {
        return good_end + (std::min(lane, tried - 1) + 1) * span / tried;
      };
      std::vector<uint64_t> x(count, 0ULL);
      size_t lane = 0;
      for (size_t i = 0; i < count; ++i) {
        if (i < from) {
          x[i] = free[i] ? ~0ULL : 0ULL;
          continue;
        }
        while (lane < 64 && end_of(lane) <= i) {
          ++lane;
        }
        x[i] = lane == 64 ? 0ULL : ~0ULL << lane;
      }
      const uint64_t lanes = detecting_lanes([&](size_t i) { return x[i]; });
      const size_t fine = lanes == ~0ULL ? 64 : lowest(~lanes);
      const size_t start = good_end;
      if (fine < 64) {
        bad_end = end_of(fine);
      }
      if (fine > 0) {
        good_end = start + (std::min(fine - 1, tried - 1) + 1) * span / tried;
      }
    }
    std::fill(free.begin() + static_cast<std::ptrdiff_t>(from),
              free.begin() + static_cast<std::ptrdiff_t>(good_end), 1);
    if (good_end < count) {
      found.push_back(static_cast<uint32_t>(good_end));
    }
    from = good_end + 1;
  }
  return found;
}

}  // namespace

std::vector<uint32_t> needed_inputs(const CompiledSimGraph& cg,
                                    const std::vector<CompactFault>& faults,
                                    const TestVector& vector,
                                    const std::vector<int>& inputs) {
  return needed(cg, faults, vector, inputs, nullptr);
}

std::vector<uint32_t> needed_launch_inputs(const CompiledSimGraph& cg,
                                           const std::vector<CompactFault>& faults,
                                           const TestVector& launch,
                                           const std::vector<int>& inputs,
                                           const std::vector<CaptureSource>& sources) {
  return needed(cg, faults, launch, inputs, &sources);
}

}  // namespace faultflow
