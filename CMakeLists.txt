#cmake có tác dụng gom các file .cpp riêng lẻ để tự động hướng dẫn compiler build ra file thực thi tùy hệ điều hành
#với CMakeList.txt :
#(nếu tạo file thực thi -> 1 trong các file phải là file main hoặc có chứa hàm main)
#Nếu tạo thư viện -> cmake gom file tạo thành 1 thư viện động, cung cấp hàm
cmake_minimum_required(VERSION 3.10)
project(RoutingEngine)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

# 1. Find ZLIB
find_package(ZLIB REQUIRED)

# 3. Find SQLite3 (required for geocoding database)
# Trên Linux/Docker: libsqlite3-dev cung cấp SQLite::SQLite3 chuẩn
# Trên Windows (vcpkg): cài unofficial-sqlite3 thủ công nếu cần
find_package(SQLite3 REQUIRED)
set(SQLITE3_LIB SQLite::SQLite3)

# 4. Find Pybind11 (prefer local vendored copy for fast offline Docker builds)
if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/third_party/pybind11/CMakeLists.txt")
  add_subdirectory(third_party/pybind11)
else()
  include(FetchContent)
  FetchContent_Declare(
    pybind11
    URL https://github.com/pybind/pybind11/archive/refs/tags/v2.13.5.zip
    TLS_VERIFY OFF
  )
  FetchContent_MakeAvailable(pybind11)
endif()





# routing_engine — Python extension module (pybind11)

pybind11_add_module(routing_engine
    src/python/python_bindings.cpp
    src/mmap_util.cpp
    src/geocoding_db.cpp
    src/graph.cpp
    src/serializer.cpp
    src/snap_tree.cpp
    src/address_parser.cpp
    src/routing.cpp
    src/routing/dijkstra_backend.cpp
    src/routing/cch_order.cpp
    src/routing/cch_topology.cpp
    src/routing/cch_customizer.cpp
    src/routing/cch_backend.cpp
    src/routing/cch_serializer.cpp
    src/routing/cch_endpoints.cpp
    src/routing/metric_manager.cpp
    src/routing/polyline.cpp
    src/routing/cch_batch.cpp
    src/routing/cch_matrix.cpp
    src/routing/weather_grid.cpp
    src/vrp/evaluator.cpp
    src/vrp/regret_insert.cpp
    src/vrp/alns_solver.cpp
)
target_include_directories(routing_engine PRIVATE include)
target_link_libraries(routing_engine PRIVATE
    ZLIB::ZLIB
    ${SQLITE3_LIB}
)

# 5. Unit Tests target (P1 - chỉ build khi có thư mục tests/)
if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/tests/cpp/test_unit.cpp")
    add_executable(test_unit tests/cpp/test_unit.cpp)
    target_include_directories(test_unit PRIVATE include)
endif()

# 6. Unit Tests cho CCH Dual-Channel Matrix (Phase 6.1-A)
if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/tests/cpp/test_cch_matrix.cpp")
    find_package(Threads REQUIRED)
    add_executable(test_cch_matrix
        tests/cpp/test_cch_matrix.cpp
        src/mmap_util.cpp
        src/routing/cch_matrix.cpp
        src/routing/cch_endpoints.cpp
        src/routing/cch_backend.cpp
        src/routing/cch_customizer.cpp
        src/routing/cch_topology.cpp
        src/routing/cch_order.cpp
        src/routing/cch_serializer.cpp
        src/routing/weather_grid.cpp
        src/snap_tree.cpp
        src/graph.cpp
        src/serializer.cpp
    )
    target_include_directories(test_cch_matrix PRIVATE include)
    target_link_libraries(test_cch_matrix PRIVATE ZLIB::ZLIB Threads::Threads)
endif()

# 7. Unit Tests & Oracle Teacher cho Phase 6.1-B PDPTW Solver
if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/tests/cpp/test_vrp_solver.cpp")
    add_executable(test_vrp_solver
        tests/cpp/test_vrp_solver.cpp
        src/vrp/evaluator.cpp
        src/vrp/regret_insert.cpp
        src/vrp/alns_solver.cpp
    )
    target_include_directories(test_vrp_solver PRIVATE include)
endif()

# 8. Unit Tests cho Phase 7 Per-(Cell, RoadClass) CCH Customization
if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/tests/cpp/test_phase7_arc_class.cpp")
    find_package(Threads REQUIRED)
    add_executable(test_phase7_arc_class
        tests/cpp/test_phase7_arc_class.cpp
        src/mmap_util.cpp
        src/routing/cch_endpoints.cpp
        src/routing/cch_backend.cpp
        src/routing/cch_customizer.cpp
        src/routing/cch_topology.cpp
        src/routing/cch_order.cpp
        src/routing/cch_serializer.cpp
        src/routing/dijkstra_backend.cpp
        src/routing/weather_grid.cpp
        src/snap_tree.cpp
        src/graph.cpp
    )
    target_include_directories(test_phase7_arc_class PRIVATE include)
    target_link_libraries(test_phase7_arc_class PRIVATE Threads::Threads)
    target_compile_options(test_phase7_arc_class PRIVATE $<$<CXX_COMPILER_ID:MSVC>:/UNDEBUG> $<$<NOT:$<CXX_COMPILER_ID:MSVC>>:-UNDEBUG>)
endif()

if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/tests/cpp/test_phase7_generalized_cost.cpp")
    find_package(Threads REQUIRED)
    add_executable(test_phase7_generalized_cost
        tests/cpp/test_phase7_generalized_cost.cpp
        src/mmap_util.cpp
        src/routing/cch_endpoints.cpp
        src/routing/cch_backend.cpp
        src/routing/cch_customizer.cpp
        src/routing/cch_topology.cpp
        src/routing/cch_order.cpp
        src/routing/cch_serializer.cpp
        src/routing/cch_matrix.cpp
        src/routing/dijkstra_backend.cpp
        src/routing/weather_grid.cpp
        src/snap_tree.cpp
        src/graph.cpp
        src/vrp/evaluator.cpp
        src/vrp/regret_insert.cpp
        src/vrp/alns_solver.cpp
    )
    target_include_directories(test_phase7_generalized_cost PRIVATE include)
    target_link_libraries(test_phase7_generalized_cost PRIVATE Threads::Threads)
endif()

# 9. Phase 7.5: Unit Tests cho MappedFile, cch_topo.bin v2 Layout & RCU Eviction + CLI Repack
if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/tests/cpp/test_mmap_and_layout.cpp")
    find_package(Threads REQUIRED)
    add_executable(test_mmap_and_layout
        tests/cpp/test_mmap_and_layout.cpp
        src/mmap_util.cpp
        src/routing/cch_endpoints.cpp
        src/routing/cch_backend.cpp
        src/routing/cch_customizer.cpp
        src/routing/cch_topology.cpp
        src/routing/cch_order.cpp
        src/routing/cch_serializer.cpp
        src/routing/cch_matrix.cpp
        src/routing/cch_batch.cpp
        src/routing/polyline.cpp
        src/routing/weather_grid.cpp
        src/snap_tree.cpp
        src/graph.cpp
    )
    target_include_directories(test_mmap_and_layout PRIVATE include)
    target_link_libraries(test_mmap_and_layout PRIVATE Threads::Threads)
    target_compile_options(test_mmap_and_layout PRIVATE $<$<CXX_COMPILER_ID:MSVC>:/UNDEBUG> $<$<NOT:$<CXX_COMPILER_ID:MSVC>>:-UNDEBUG>)
endif()

if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/tests/cpp/test_shared_metric_mmap.cpp")
    find_package(Threads REQUIRED)
    add_executable(test_shared_metric_mmap
        tests/cpp/test_shared_metric_mmap.cpp
        src/mmap_util.cpp
        src/routing/cch_endpoints.cpp
        src/routing/cch_backend.cpp
        src/routing/cch_customizer.cpp
        src/routing/cch_topology.cpp
        src/routing/cch_order.cpp
        src/routing/cch_serializer.cpp
        src/routing/cch_matrix.cpp
        src/routing/cch_batch.cpp
        src/routing/polyline.cpp
        src/routing/weather_grid.cpp
        src/snap_tree.cpp
        src/graph.cpp
    )
    target_include_directories(test_shared_metric_mmap PRIVATE include)
    target_link_libraries(test_shared_metric_mmap PRIVATE Threads::Threads)
endif()

if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/tests/cpp/test_scc_and_extreme.cpp")
    find_package(Threads REQUIRED)
    add_executable(test_scc_and_extreme
        tests/cpp/test_scc_and_extreme.cpp
        src/mmap_util.cpp
        src/routing/cch_endpoints.cpp
        src/routing/cch_backend.cpp
        src/routing/cch_customizer.cpp
        src/routing/cch_topology.cpp
        src/routing/cch_order.cpp
        src/routing/cch_serializer.cpp
        src/routing/cch_matrix.cpp
        src/routing/cch_batch.cpp
        src/routing/metric_manager.cpp
        src/routing/polyline.cpp
        src/routing/weather_grid.cpp
        src/snap_tree.cpp
        src/graph.cpp
    )
    target_include_directories(test_scc_and_extreme PRIVATE include)
    target_link_libraries(test_scc_and_extreme PRIVATE Threads::Threads)
    target_compile_options(test_scc_and_extreme PRIVATE $<$<CXX_COMPILER_ID:MSVC>:/UNDEBUG> $<$<NOT:$<CXX_COMPILER_ID:MSVC>>:-UNDEBUG>)
endif()

if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/tools/repack_cch_topo_v2.cpp")
    add_executable(repack_cch_topo_v2
        tools/repack_cch_topo_v2.cpp
        src/mmap_util.cpp
        src/routing/cch_topology.cpp
        src/routing/cch_customizer.cpp
        src/routing/cch_serializer.cpp
        src/graph.cpp
    )
    target_include_directories(repack_cch_topo_v2 PRIVATE include)
endif()
