// The process-wide graph cache: one build per file version and settings, and the graph
// of a file's earlier version freed when a newer one is built.

#include <catch2/catch_test_macros.hpp>

#include <chrono>
#include <filesystem>
#include <string>

#include "helpers/test_helpers.hpp"
#include "ir/compiled_graph/graph_cache.hpp"

using namespace faultflow;

TEST_CASE("Graph cache frees the graph of a file's earlier version", "[graph_cache]") {
  namespace fs = std::filesystem;
  const fs::path copy =
      fs::temp_directory_path() / ("faultflow_graph_cache_" +
                                   std::to_string(std::chrono::steady_clock::now()
                                                      .time_since_epoch()
                                                      .count()) +
                                   ".json");
  fs::copy_file(test::fixture_path("tiny_seq_observe.json"), copy,
                fs::copy_options::overwrite_existing);
  const std::string path = copy.string();
  const std::string cells = test::cell_map_path();
  clear_graph_cache();

  const CachedGraph& first = load_cached_graph(path, cells, "fail");
  const int net_count = first.cg.net_count;
  load_cached_graph(path, cells, "blackbox");
  load_cached_graph(path, cells, "fail");
  CHECK(graph_cache_stats().builds == 2);
  CHECK(graph_cache_stats().hits == 1);
  CHECK(graph_cache_stats().evictions == 0);

  // A newer version of the file: built again, the earlier one under the same
  // settings freed; the other policy's entry stays until it is asked for.
  fs::last_write_time(copy, fs::last_write_time(copy) + std::chrono::seconds(10));
  CHECK(load_cached_graph(path, cells, "fail").cg.net_count == net_count);
  CHECK(graph_cache_stats().builds == 3);
  CHECK(graph_cache_stats().evictions == 1);
  load_cached_graph(path, cells, "blackbox");
  CHECK(graph_cache_stats().builds == 4);
  CHECK(graph_cache_stats().evictions == 2);
  load_cached_graph(path, cells, "fail");
  CHECK(graph_cache_stats().hits == 2);

  clear_graph_cache();
  fs::remove(copy);
}
