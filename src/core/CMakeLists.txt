add_library(
  faultflow_core
  sim/gate_eval.cpp
  atpg/cnf_encoder.cpp
  atpg/compaction.cpp
  atpg/cone.cpp
  atpg/fault_solver.cpp
  atpg/progressive_atpg.cpp
  atpg/sat_atpg.cpp
  ir/parsed_graph/parsed_graph.cpp
  ir/normalized_graph/normalized_graph.cpp
  ir/normalized_graph/cell_map.cpp
  ir/compiled_graph/graph_compiler.cpp
  ir/compiled_graph/graph_cache.cpp
  fault/enumerator/fault_enumerator.cpp
  fault/collapser/fault_collapser.cpp
  fault/batch/batch_manager.cpp
  db/sqlite_store.cpp
  scan/scan_chain.cpp
  scan/scan_pattern_sim.cpp
  sim/golden_ref/golden_ref_sim.cpp
  sim/engine/bit_parallel_sim.cpp
  sim/engine/pattern_grade.cpp
  sim/engine/sequence_grade.cpp
  sim/engine/sequence_replay.cpp
  sim/state/test_vector.cpp
  sim/xsim/logic.cpp
  sim/xsim/pattern_grade_x.cpp
  sim/xsim/golden_ref_sim_x.cpp
  sim/xsim/dual.cpp
  sim/xsim/bit_parallel_sim_x.cpp
  sim/xsim/sequence_grade_x.cpp
  sim/xsim/sequence_mot_x.cpp
)

target_include_directories(faultflow_core PUBLIC ${CMAKE_CURRENT_SOURCE_DIR})

set_target_properties(faultflow_core PROPERTIES POSITION_INDEPENDENT_CODE ON)

# CaDiCaL (native SAT ATPG solver). It ships no CMake config, so locate the library
# and header explicitly and fail early with a clear message instead of a cryptic link
# error. See docs/getting_started/installation.md for how to install it.
find_library(CADICAL_LIBRARY NAMES cadical)
find_path(CADICAL_INCLUDE_DIR NAMES cadical.hpp)
if(NOT CADICAL_LIBRARY OR NOT CADICAL_INCLUDE_DIR)
  message(FATAL_ERROR
    "CaDiCaL not found (CADICAL_LIBRARY=${CADICAL_LIBRARY}, "
    "CADICAL_INCLUDE_DIR=${CADICAL_INCLUDE_DIR}). Install libcadical and cadical.hpp; "
    "see docs/getting_started/installation.md.")
endif()

target_link_libraries(
  faultflow_core PUBLIC nlohmann_json::nlohmann_json SQLiteCpp ${CADICAL_LIBRARY}
                        Threads::Threads
)
target_include_directories(faultflow_core PUBLIC ${CADICAL_INCLUDE_DIR})

target_compile_options(faultflow_core PRIVATE -Wall -Wextra)

pybind11_add_module(_faultflow_core bindings/python_bindings.cpp)
target_link_libraries(_faultflow_core PRIVATE faultflow_core)
