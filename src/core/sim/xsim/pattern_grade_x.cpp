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

}  // namespace faultflow
