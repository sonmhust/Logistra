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
        src/routing/cch_matrix.cpp
        src/routing/cch_endpoints.cpp
        src/routing/cch_backend.cpp
        src/routing/cch_customizer.cpp
        src/routing/cch_topology.cpp
        src/routing/cch_order.cpp
        src/routing/cch_serializer.cpp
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
endif()

if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/tests/cpp/test_phase7_generalized_cost.cpp")
    find_package(Threads REQUIRED)
    add_executable(test_phase7_generalized_cost
        tests/cpp/test_phase7_generalized_cost.cpp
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
