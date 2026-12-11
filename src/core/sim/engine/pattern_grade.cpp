#include "sim/engine/pattern_grade.hpp"

#include <algorithm>
#include <stdexcept>

#include "common/threads.hpp"
#include "fault/effect/fault_batch.hpp"
#include "sim/engine/bit_parallel_sim.hpp"
#include "sim/gate_eval.hpp"

namespace faultflow {
namespace {

// The least a thread is started for: below this a thread costs more than it saves.
constexpr size_t kFaultsPerThread = 2048;

uint64_t eval_node(const SimNode& n, const std::vector<uint64_t>& in) {
  if (n.type == GateType::CONST0) {
    return 0ULL;
  }
  if (n.type == GateType::CONST1) {
    return ~0ULL;
  }
  return eval_gate(n.type, in);
}

// in[k] = word(net on slot k); an unused slot reads 0.
template <typename WordOf>
void gather(const SimNode& n, std::vector<uint64_t>& in, WordOf&& word) {
  const uint32_t slots[6] = {n.in0, n.in1, n.in2, n.in3, n.in4, n.in5};
  for (size_t k = 0; k < 6; ++k) {
    in[k] = slots[k] == UNUSED_INPUT ? 0ULL : word(slots[k]);
  }
}

// Every net of the fault-free design under up to 64 vectors, vector p on bit p.
std::vector<uint64_t> good_words(const CompiledSimGraph& cg, const TestVector* vectors,
                                 size_t count) {
  std::vector<uint64_t> good(static_cast<size_t>(cg.net_count), 0ULL);
  for (size_t p = 0; p < count; ++p) {
    auto it = vectors[p].inputs.begin();
    const auto end = vectors[p].inputs.end();
    for (int net : cg.pi_nets_by_yosys) {
      const int yid = cg.compiled_to_yosys[static_cast<size_t>(net)];
      while (it != end && it->first < yid) {
        ++it;
      }
      if (it != end && it->first == yid && it->second) {
        good[static_cast<size_t>(net)] |= 1ULL << p;
      }
    }
  }
  std::vector<uint64_t> in(6);
  for (const SimNode& n : cg.nodes) {
    if (n.type != GateType::INPUT) {
      gather(n, in, [&](uint32_t net) { return good[net]; });
      good[n.out] = eval_node(n, in);
    }
  }
  return good;
}

// Up to 64 vectors on the fault-free design, shared by every thread grading them.
struct GoodMachine {
  const CompiledSimGraph& cg;
  uint64_t valid;                // the bits that hold a vector
  std::vector<uint64_t> values;  // the (capture) vectors
  std::vector<uint64_t> launch;  // the launch vectors, empty for stuck-at faults
  std::vector<uint8_t> observed;

  GoodMachine(const CompiledSimGraph& graph, const TestVector* capture,
              const TestVector* launches, size_t count)
      : cg(graph),
        valid(count == 64 ? ~0ULL : (1ULL << count) - 1),
        values(good_words(graph, capture, count)),
        observed(static_cast<size_t>(graph.net_count), 0) {
    if (launches != nullptr) {
      launch = good_words(graph, launches, count);
    }
    for (int net : cg.observable) {
      observed[static_cast<size_t>(net)] = 1;
    }
  }
};

// One thread's working arrays, kept between calls. An entry holds only while its stamp
// is the current one, so nothing is cleared per fault or per word.
struct Scratch {
  std::vector<uint64_t> faulty;        // by net
  std::vector<uint32_t> faulty_stamp;  // by net
  std::vector<uint32_t> queued_stamp;  // by node
  std::vector<uint64_t> seen;          // by net: flip_seen
  std::vector<uint32_t> seen_stamp;    // by net
  std::vector<std::vector<uint32_t>> queue;  // nodes to evaluate, by gate_depth
  std::vector<uint64_t> in = std::vector<uint64_t>(6);
  uint32_t flip = 0;  // the current flip's stamp
  uint32_t word = 0;  // the current good machine's

  void start(const CompiledSimGraph& cg) {
    const size_t nets = static_cast<size_t>(cg.net_count);
    if (faulty.size() < nets || queued_stamp.size() < cg.nodes.size()) {
      faulty.resize(std::max(nets, faulty.size()));
      faulty_stamp.resize(faulty.size(), 0);
      seen.resize(faulty.size());
      seen_stamp.resize(faulty.size(), 0);
      queued_stamp.resize(std::max(cg.nodes.size(), queued_stamp.size()), 0);
    }
    if (++word == 0) {
      std::fill(seen_stamp.begin(), seen_stamp.end(), 0);
      word = 1;
    }
  }

  void next_flip() {
    if (++flip == 0) {
      std::fill(faulty_stamp.begin(), faulty_stamp.end(), 0);
      std::fill(queued_stamp.begin(), queued_stamp.end(), 0);
      flip = 1;
    }
  }
};

// The vectors in which `net` at the opposite value shows at an observed net: the flip
// followed gate by gate, in depth order, until no net differs.
uint64_t flip_seen(const GoodMachine& good, uint32_t net, Scratch& s) {
  if (s.seen_stamp[net] == s.word) {
    return s.seen[net];
  }
  const CompiledSimGraph& cg = good.cg;
  s.next_flip();
  uint64_t seen = 0ULL;
  size_t depth = cg.gate_depth.size();
  size_t deepest = 0;
  const auto change = [&](uint32_t changed, uint64_t value, uint64_t difference) {
    s.faulty[changed] = value;
    s.faulty_stamp[changed] = s.flip;
    if (good.observed[changed]) {
      seen |= difference;
    }
    for (uint32_t i = cg.fanout_offsets[changed]; i < cg.fanout_offsets[changed + 1]; ++i) {
      const uint32_t node =
          static_cast<uint32_t>(cg.driver_index[cg.fanout_targets[i]]);
      if (s.queued_stamp[node] == s.flip) {
        continue;
      }
      s.queued_stamp[node] = s.flip;
      const size_t d = cg.gate_depth[node];
      if (d >= s.queue.size()) {
        s.queue.resize(d + 1);
      }
      s.queue[d].push_back(node);
      depth = std::min(depth, d);
      deepest = std::max(deepest, d);
    }
  };
  change(net, good.values[net] ^ good.valid, good.valid);
  for (size_t d = depth; d <= deepest && d < s.queue.size(); ++d) {
    // A gate only queues deeper ones, so this list is complete (and by index, since
    // queueing one may move the lists).
    for (size_t i = 0; i < s.queue[d].size() && seen != good.valid; ++i) {
      const SimNode& n = cg.nodes[s.queue[d][i]];
      gather(n, s.in, [&](uint32_t in) {
        return s.faulty_stamp[in] == s.flip ? s.faulty[in] : good.values[in];
      });
      const uint64_t value = eval_node(n, s.in);
      const uint64_t difference = (value ^ good.values[n.out]) & good.valid;
      if (difference != 0ULL) {
        change(n.out, value, difference);
      }
    }
    s.queue[d].clear();
  }
  s.seen_stamp[net] = s.word;
  s.seen[net] = seen;
  return seen;
}

// The vectors that detect the fault. Where the fault net is at the opposite value (and,
// for a transition fault, was at the stuck one in the launch frame) the fault flips it.
// While a net is read by one gate and not observed, the flip has that one way on, and
// the gate's other inputs can't depend on it: it goes on exactly where the gate's output
// flips too. So every fault of a fanout-free region comes down to a flip of the region's
// last net, followed once for all of them.
uint64_t detecting(const GoodMachine& good, const CompactFault& fault, Scratch& s) {
  const CompiledSimGraph& cg = good.cg;
  uint32_t net = fault.net_index;
  const bool sa0 = fault.type == FaultType::SA0;
  uint64_t flips = (sa0 ? good.values[net] : ~good.values[net]) & good.valid;
  if (!good.launch.empty()) {
    flips &= sa0 ? ~good.launch[net] : good.launch[net];
  }
  while (flips != 0ULL && !good.observed[net]) {
    const uint32_t first = cg.fanout_offsets[net];
    const uint32_t end = cg.fanout_offsets[net + 1];
    if (end == first) {
      return 0ULL;
    }
    if (end - first > 1) {
      break;
    }
    const SimNode& n =
        cg.nodes[static_cast<size_t>(cg.driver_index[cg.fanout_targets[first]])];
    gather(n, s.in, [&](uint32_t in) {
      return in == net ? ~good.values[in] : good.values[in];
    });
    flips &= eval_node(n, s.in) ^ good.values[n.out];
    net = n.out;
  }
  return flips == 0ULL ? 0ULL : flips & flip_seen(good, net, s);
}

// A range of `active` (indices into `faults`) per thread; each thread works on its own.
template <typename Fn>
void in_ranges(size_t count, size_t unit, size_t least, int sim_threads, Fn&& fn) {
  const size_t threads = std::max<size_t>(
      1, std::min(static_cast<size_t>(effective_sim_threads(sim_threads)), count / least));
  const size_t units = (count + unit - 1) / unit;
  parallel_ranges(static_cast<int>(threads), static_cast<int>(threads), [&](int t) {
    const size_t i = static_cast<size_t>(t);
    fn(units * i / threads * unit, std::min(count, units * (i + 1) / threads * unit));
  });
}

}  // namespace

std::vector<uint32_t> first_detections(const CompiledSimGraph& cg,
                                       const std::vector<CompactFault>& faults,
                                       const std::vector<TestVector>& capture,
                                       const std::vector<TestVector>& launch,
                                       int sim_threads) {
  if (!launch.empty() && launch.size() != capture.size()) {
    throw std::invalid_argument("first_detections: one launch vector per capture vector");
  }
  const bool cone = !cg.gate_depth.empty() &&
                    std::none_of(capture.begin(), capture.end(),
                                 [](const TestVector& v) { return v.is_sequential(); });
  std::vector<uint32_t> first(faults.size(), kNotDetected);
  std::vector<uint32_t> active(faults.size());
  for (size_t i = 0; i < active.size(); ++i) {
    active[i] = static_cast<uint32_t>(i);
  }
  const size_t step = cone ? 64 : 1;
  for (size_t v = 0; v < capture.size() && !active.empty(); v += step) {
    const TestVector* launch_at = launch.empty() ? nullptr : &launch[v];
    if (cone) {
      const GoodMachine good(cg, &capture[v], launch_at,
                             std::min<size_t>(64, capture.size() - v));
      in_ranges(active.size(), 1, kFaultsPerThread, sim_threads,
                [&](size_t begin, size_t end) {
                  thread_local Scratch scratch;
                  Scratch& s = scratch;
                  s.start(cg);
                  for (size_t i = begin; i < end; ++i) {
                    const uint64_t hits = detecting(good, faults[active[i]], s);
                    if (hits != 0ULL) {
                      first[active[i]] = static_cast<uint32_t>(
                          v + static_cast<size_t>(__builtin_ctzll(hits)));
                    }
                  }
                });
    } else {
      in_ranges(active.size(), kBatchSize, kBatchSize, sim_threads,
                [&](size_t begin, size_t end) {
                  const BitParallelSim sim;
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
                    const uint64_t hits =
                        launch_at == nullptr
                            ? sim.simulate_batch(cg, capture[v], batch)
                            : sim.simulate_transition_batch(cg, *launch_at, capture[v], batch);
                    for (int k = 0; k < batch.size; ++k) {
                      if (hits & batch.faults[k].sa_mask) {
                        first[active[b + static_cast<size_t>(k)]] = static_cast<uint32_t>(v);
                      }
                    }
                  }
                });
    }
    active.erase(std::remove_if(active.begin(), active.end(),
                                [&](uint32_t i) { return first[i] != kNotDetected; }),
                 active.end());
  }
  return first;
}

}  // namespace faultflow
