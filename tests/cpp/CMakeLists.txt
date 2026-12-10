add_executable(
  faultflow_tests
  test_main.cpp
  sim/test_gate_eval.cpp
  sim/test_sky130_gate_eval.cpp
  sim/test_golden_ref.cpp
  sim/test_sequential_ff.cpp
  sim/test_icg.cpp
  sim/test_edge_sampling.cpp
  scan/test_scan_chain.cpp
  scan/test_scan_sequence.cpp
  scan/test_scan_protocol_reference.cpp
  scan/test_scan_protocol_x.cpp
  scan/test_scan_multiclock_stagger.cpp
  scan/test_scan_setup.cpp
  sim/test_bit_parallel.cpp
  sim/test_bit_parallel_batches.cpp
  sim/test_sequence_grade.cpp
  sim/test_blackbox_boundary.cpp
  ir/test_parsed_graph.cpp
  ir/test_normalized_graph.cpp
  ir/test_compiled_graph.cpp
  fault/test_enumerator.cpp
  fault/test_batch_manager.cpp
  fault/test_collapser.cpp
  fault/test_transition_faults.cpp
  db/test_sqlite_store.cpp
  atpg/test_cnf_export.cpp
  atpg/test_cnf_truth_tables.cpp
  atpg/test_cone_equivalence.cpp
  atpg/test_cone_ordering.cpp
  atpg/test_incremental_equivalence.cpp
  atpg/test_lazy_launch_equivalence.cpp
  atpg/test_miter_sat.cpp
  atpg/test_transition_atpg.cpp
  atpg/test_scan_transition_atpg.cpp
  atpg/test_scan_los_transition_atpg.cpp
  atpg/test_seeded_scan_atpg.cpp
  atpg/test_progressive_sim.cpp
  atpg/test_sat_timeout.cpp
  atpg/test_parallel_sim.cpp
  atpg/test_compaction.cpp
  atpg/test_blackbox_boundary_atpg.cpp
  fixtures/test_tiny_fixtures.cpp
  benchmarks/test_c17.cpp
  sim/test_golden_ref_tiny.cpp
  sim/test_logic_eval.cpp
  sim/test_golden_ref_x.cpp
  sim/test_dual_eval.cpp
  sim/test_bit_parallel_x.cpp
  sim/test_sequence_grade_x.cpp
  sim/test_x_mode.cpp
  sim/test_x_latch.cpp
  sim/test_x_loop.cpp
  sim/test_x_tristate.cpp
  sim/test_x_inout.cpp
  sim/test_x_transition.cpp
  sim/test_x_mot.cpp
  helpers/test_helpers.cpp
)

target_compile_definitions(
  faultflow_tests
  PRIVATE FAULTFLOW_FIXTURE_DIR="${CMAKE_SOURCE_DIR}/tests/cpp/fixtures"
          FAULTFLOW_SOURCE_DIR="${CMAKE_SOURCE_DIR}"
)

target_include_directories(
  faultflow_tests PRIVATE ${CMAKE_SOURCE_DIR}/src/core ${CMAKE_SOURCE_DIR}/tests/cpp
)

target_link_libraries(faultflow_tests PRIVATE faultflow_core Catch2::Catch2WithMain)

include(Catch)
catch_discover_tests(faultflow_tests)
