#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

#include "geocoding_db.h"
#include "graph.h"
#include "serializer.h"
#include "snap_tree.h"
#include "address_parser.h"
#include "routing.h"   // also declares snapNearestCached
#include "routing/cch_endpoints.h"
#include "routing/cch_batch.h"
#include "routing/cch_matrix.h"
#include "routing/polyline.h"
#include "routing/weather_grid.h"
#include "vrp/types.h"
#include "vrp/alns_solver.h"

namespace py = pybind11;

//khởi tạo module tên routing_engine 
PYBIND11_MODULE(routing_engine, m) {
    m.doc() = "Routing Engine Python Bindings";
    
    //đăng kí lớp SearchResult của C++ vào module m với tên gọi trong python là SearchResult
    py::class_<SearchResult>(m, "SearchResult")
    //binding các thuộc tính của lớp này vào module m với cài đặt cho phép đọc
        .def_readonly("name", &SearchResult::name)  
        .def_readonly("type", &SearchResult::type)
        .def_readonly("lat", &SearchResult::lat)
        .def_readonly("lon", &SearchResult::lon)
        .def_readonly("score", &SearchResult::score);

    // GeocodingDB
    py::class_<GeocodingDB>(m, "GeocodingDB")
        .def(py::init<const std::string&>())    //truyền vào đường dẫn đến file database.sqlite để khởi tạo đối tượng
        .def("search_poi", &GeocodingDB::searchPOI,   //tìm kiếm POI
             py::arg("query_norm"),
             py::arg("user_lat") = std::nullopt,
             py::arg("user_lon") = std::nullopt,
             py::arg("limit") = 10) //truyền tham số cho hàm searchPOI 
        .def("interpolate_address", &GeocodingDB::interpolateAddress,
             py::arg("street_norm"),
             py::arg("house_number"),
             py::arg("interp_type") = "all");

    // AddressQuery
    py::class_<AddressQuery>(m, "AddressQuery")
        .def_readonly("house_number", &AddressQuery::house_number)
        .def_readonly("house_suffix", &AddressQuery::house_suffix)
        .def_readonly("street", &AddressQuery::street)
        .def_readonly("ward", &AddressQuery::ward)
        .def_readonly("district", &AddressQuery::district)
        .def_readonly("city", &AddressQuery::city)
        .def_readonly("is_coord", &AddressQuery::is_coord)
        .def_readonly("coord_lat", &AddressQuery::coord_lat)
        .def_readonly("coord_lon", &AddressQuery::coord_lon);

    m.def("parse_address_query", &parseAddressQuery, "Parse Vietnamese address");

    // Graph
    py::class_<CHGraphQuery>(m, "CHGraphQuery")
        .def(py::init<>())
        .def("get_lat", [](const CHGraphQuery& g, uint32_t u) { return g.lat.size() > u ? g.lat[u] : -1.0; })
        .def("get_lon", [](const CHGraphQuery& g, uint32_t u) { return g.lon.size() > u ? g.lon[u] : -1.0; });

    m.def("load_graph_query", &loadGraphQuery, "Load SoA v2 graph");
    m.def("load_graph_coordinates", &loadGraphCoordinates, "Load only coordinates of SoA graph");

    // SnapTree
    py::class_<SnapTree>(m, "SnapTree")
        .def(py::init<>()); //khởi tạo ko tham số  ,ko có hàm vì dùng để truyền object để truyền vào hàm khác

    //class chứa kết quả trả về , ko cần hàm khởi tạo
    py::class_<SnapResult>(m, "SnapResult")
        .def_readonly("valid", &SnapResult::valid)
        .def_readonly("edge_u", &SnapResult::edge_u)
        .def_readonly("edge_v", &SnapResult::edge_v)
        .def_readonly("t", &SnapResult::t)
        .def_readonly("proj_lat", &SnapResult::proj_lat)
        .def_readonly("proj_lon", &SnapResult::proj_lon)
        .def_readonly("dist_m", &SnapResult::dist_m);

    m.def("load_snap_tree", &loadSnapTree, "Load STR-Tree from binary file");

    m.def("snap_nearest", [](const SnapTree& tree, const CHGraph& graph, double lat, double lon) {
        return snapNearest(tree, graph, lat, lon);
    }, "Snap GPS point to nearest CHGraph edge");

    m.def("snap_nearest", [](const SnapTree& tree, const CHGraphQuery& graph, double lat, double lon) {
        return snapNearestQuery(tree, graph, lat, lon);
    }, "Snap GPS point to nearest CHGraphQuery edge");

    // Cached version: LRU 64 entry, key = GPS rounded to ~1.1m.
    // Cache hit skips STR-Tree BFS (~2ms). Use this instead of snap_nearest in production.
    m.def("snap_nearest_cached", [](const SnapTree& tree, const CHGraphQuery& graph, double lat, double lon) {
        return snapNearestCached(tree, graph, lat, lon);
    }, "Snap GPS point to nearest edge, with LRU cache (64 entries, ~1.1m key precision)");

    py::class_<SnapCacheStats>(m, "SnapCacheStats")
        .def_readonly("hits", &SnapCacheStats::hits)
        .def_readonly("misses", &SnapCacheStats::misses);

    m.def("get_snap_cache_stats", &getSnapCacheStats, "Get thread-safe ShardedSnapCache hit/miss stats");

    // Đăng ký class RouteResult để lưu kết quả tìm đường
    py::class_<RouteResult>(m, "RouteResult")
        .def_readonly("valid", &RouteResult::valid)           // cờ kiểm tra tìm thấy đường hay không
        .def_readonly("distance_m", &RouteResult::distance_m) // tổng khoảng cách đường đi (mét)
        .def_readonly("time_s", &RouteResult::time_s)         // tổng thời gian đi (giây)
        .def_readonly("path_coords", &RouteResult::path_coords) // danh sách tọa độ các điểm trên đường đi
        .def_readonly("path_nodes", &RouteResult::path_nodes);  // danh sách node ID trên đường đi

    // Đăng ký hàm find_shortest_path_ch để gọi thuật toán Bi-directional Dijkstra trên đồ thị CH
    m.def("find_shortest_path_ch", &findShortestPathCH, "Find shortest path on CH graph",
          py::arg("graph"),
          py::arg("source"),
          py::arg("target"),
          py::arg("transport_mode") = 0x01); // Mặc định MODE_CAR = 0x01

    // P1.4: Đăng ký hàm find_shortest_path_ch_endpoints (2 đầu mút + cùng cạnh)
    m.def("find_shortest_path_ch_endpoints", &findShortestPathCHEndpoints, "Find shortest path between 2 snap endpoints",
          py::arg("graph"),
          py::arg("snap_from"),
          py::arg("snap_to"),
          py::arg("transport_mode") = 0x01);

    // ─── P3: CCH Engine Context & Dynamic Metric Store ─────────────────────────
    py::class_<CCHEngineContext, std::shared_ptr<CCHEngineContext>>(m, "CCHEngineContext")
        .def(py::init<>())
        .def_readonly("center_lat", &CCHEngineContext::center_lat)
        .def_readonly("center_lon", &CCHEngineContext::center_lon)
        .def_readonly("min_lat", &CCHEngineContext::min_lat)
        .def_readonly("max_lat", &CCHEngineContext::max_lat)
        .def_readonly("min_lon", &CCHEngineContext::min_lon)
        .def_readonly("max_lon", &CCHEngineContext::max_lon)
        .def("is_within_bounds", &CCHEngineContext::isWithinBounds,
             py::arg("lat"), py::arg("lon"), py::arg("margin_deg") = 0.05)
        .def("metric_version", [](const CCHEngineContext& ctx) {
            auto s = ctx.store.acquire();
            return s ? s->version : 0ULL;
        })
        .def("metric_source", [](const CCHEngineContext& ctx) {
            auto s = ctx.store.acquire();
            return s ? s->source : std::string("none");
        })
        .def("metric_created_unix_ms", [](const CCHEngineContext& ctx) {
            auto s = ctx.store.acquire();
            return s ? s->created_unix_ms : 0LL;
        })
        .def_readonly("largest_scc_nodes", &CCHEngineContext::largest_scc_nodes)
        .def("num_nodes", [](const CCHEngineContext& ctx) {
            return ctx.topo ? ctx.topo->num_nodes : 0u;
        });

    py::class_<CCHRouteResult>(m, "CCHRouteResult")
        .def_readonly("valid", &CCHRouteResult::valid)
        .def_readonly("distance_m", &CCHRouteResult::distance_m)
        .def_readonly("time_s", &CCHRouteResult::time_s)
        .def_readonly("metric_version", &CCHRouteResult::metric_version)
        .def_readonly("path_coords", &CCHRouteResult::path_coords)
        .def_readonly("path_nodes", &CCHRouteResult::path_nodes);

    m.def("load_cch_context", &loadCCHContext, "Load CCH topology and metric into CCHEngineContext",
          py::arg("ctx"), py::arg("topo_path"), py::arg("metric_path"),
          py::call_guard<py::gil_scoped_release>());

    m.def("snap_nearest_cch_cached", &snapNearestCCHCached,
          "Snap GPS point to nearest edge using CCHEngineContext coordinates + sharded cache (GIL released)",
          py::arg("tree"), py::arg("ctx"), py::arg("lat"), py::arg("lon"),
          py::call_guard<py::gil_scoped_release>());

    m.def("find_shortest_path_cch_endpoints", &findShortestPathCCHEndpoints,
          "Find shortest path between 2 snap endpoints using CCH + atomic MetricStore (GIL released)",
          py::arg("ctx"), py::arg("snap_from"), py::arg("snap_to"),
          py::arg("use_base_metric") = false,
          py::call_guard<py::gil_scoped_release>());

    m.def("encode_polyline", &encodePolyline, "Encode (lat, lon) coordinates to polyline5");
    m.def("decode_polyline", &decodePolyline, "Decode polyline5 to (lat, lon) coordinates");

    py::class_<BatchRouteReq>(m, "BatchRouteReq")
        .def(py::init<>())
        .def_readwrite("lat_a", &BatchRouteReq::lat_a)
        .def_readwrite("lon_a", &BatchRouteReq::lon_a)
        .def_readwrite("lat_b", &BatchRouteReq::lat_b)
        .def_readwrite("lon_b", &BatchRouteReq::lon_b)
        .def_readwrite("mode", &BatchRouteReq::mode)
        .def_readwrite("include_polyline", &BatchRouteReq::include_polyline)
        .def_readwrite("include_coords", &BatchRouteReq::include_coords)
        .def_readwrite("use_base_metric", &BatchRouteReq::use_base_metric);

    py::class_<BatchRouteItemResult>(m, "BatchRouteItemResult")
        .def_readonly("valid", &BatchRouteItemResult::valid)
        .def_readonly("error_code", &BatchRouteItemResult::error_code)
        .def_readonly("distance_m", &BatchRouteItemResult::distance_m)
        .def_readonly("time_s", &BatchRouteItemResult::time_s)
        .def_readonly("metric_version", &BatchRouteItemResult::metric_version)
        .def_readonly("polyline", &BatchRouteItemResult::polyline)
        .def_readonly("path_coords", &BatchRouteItemResult::path_coords)
        .def_readonly("snap_from_lat", &BatchRouteItemResult::snap_from_lat)
        .def_readonly("snap_from_lon", &BatchRouteItemResult::snap_from_lon)
        .def_readonly("snap_from_dist_m", &BatchRouteItemResult::snap_from_dist_m)
        .def_readonly("snap_from_t", &BatchRouteItemResult::snap_from_t)
        .def_readonly("snap_to_lat", &BatchRouteItemResult::snap_to_lat)
        .def_readonly("snap_to_lon", &BatchRouteItemResult::snap_to_lon)
        .def_readonly("snap_to_dist_m", &BatchRouteItemResult::snap_to_dist_m)
        .def_readonly("snap_to_t", &BatchRouteItemResult::snap_to_t);

    // P4.2: Parse Python list khi còn GIL, nhả GIL khi chạy song song C++ thread pool
    m.def("route_batch_cch",
          [](const CCHEngineContext& ctx, const SnapTree& tree,
             const py::list& py_reqs, uint32_t num_threads, double max_snap_dist_m) {
              std::vector<BatchRouteReq> reqs;
              reqs.reserve(py_reqs.size());
              for (const auto& obj : py_reqs) {
                  reqs.push_back(obj.cast<BatchRouteReq>());
              }
              std::vector<BatchRouteItemResult> out;
              {
                  py::gil_scoped_release release;
                  out = routeBatchCCH(ctx, tree, reqs, num_threads, max_snap_dist_m);
              }
              return out;
          },
          "Execute a batch of CCH routing queries in parallel with GIL released",
          py::arg("ctx"), py::arg("tree"), py::arg("reqs"),
          py::arg("num_threads") = 2, py::arg("max_snap_dist_m") = 5000.0);

    // ─── P5: Spatial Weather Grid ─────────────────────────────────────────────
    py::class_<WeatherCellBBox>(m, "WeatherCellBBox")
        .def_readonly("cell_id", &WeatherCellBBox::cell_id)
        .def_readonly("min_lat", &WeatherCellBBox::min_lat)
        .def_readonly("min_lon", &WeatherCellBBox::min_lon)
        .def_readonly("max_lat", &WeatherCellBBox::max_lat)
        .def_readonly("max_lon", &WeatherCellBBox::max_lon)
        .def_readonly("center_lat", &WeatherCellBBox::center_lat)
        .def_readonly("center_lon", &WeatherCellBBox::center_lon);

    py::class_<WeatherGrid>(m, "WeatherGrid")
        .def_static("build", &WeatherGrid::build,
                    py::arg("min_lat"), py::arg("max_lat"),
                    py::arg("min_lon"), py::arg("max_lon"),
                    py::arg("cell_deg") = 0.1)
        .def("num_cells", &WeatherGrid::numCells)
        .def("get_cell_id", &WeatherGrid::getCellId)
        .def("get_cell_bbox", &WeatherGrid::getCellBBox);

    m.def("apply_weather_grid_overrides",
          [](CCHEngineContext& ctx, const WeatherGrid& grid,
             const py::dict& py_cell_mult, const std::string& source,
             uint32_t num_threads) {
              uint32_t n_cells = grid.numCells();
              std::vector<double> cell_mult(n_cells, 1.0);
              for (auto item : py_cell_mult) {
                  long cid = py::cast<long>(item.first);
                  double val = py::cast<double>(item.second);
                  if (cid >= 0 && static_cast<uint32_t>(cid) < n_cells) {
                      cell_mult[static_cast<uint32_t>(cid)] = val;
                  }
              }
              py::gil_scoped_release release;
              return applyWeatherGridOverrides(ctx, grid, cell_mult, source, num_threads);
          },
          "Apply WeatherGrid cell speed multipliers to CCH road weights and publish atomic MetricSnapshot",
          py::arg("ctx"), py::arg("grid"), py::arg("cell_speed_mult"),
          py::arg("source") = "weather", py::arg("num_threads") = 0);

    // ─── Phase 6.1-A: Dual-Channel CCH Matrix & Incremental Expansion ─────────
    py::class_<MatrixStopInput>(m, "MatrixStopInput")
        .def(py::init<>())
        .def(py::init([](double lat, double lon) {
            MatrixStopInput s; s.lat = lat; s.lon = lon; return s;
        }), py::arg("lat"), py::arg("lon"))
        .def_readwrite("lat", &MatrixStopInput::lat)
        .def_readwrite("lon", &MatrixStopInput::lon);

    py::class_<MatrixSnapMeta>(m, "MatrixSnapMeta")
        .def(py::init<>())
        .def_readonly("valid", &MatrixSnapMeta::valid)
        .def_readonly("error_code", &MatrixSnapMeta::error_code)
        .def_readonly("proj_lat", &MatrixSnapMeta::proj_lat)
        .def_readonly("proj_lon", &MatrixSnapMeta::proj_lon)
        .def_readonly("snap_dist_m", &MatrixSnapMeta::snap_dist_m)
        .def_readonly("edge_u", &MatrixSnapMeta::edge_u)
        .def_readonly("edge_v", &MatrixSnapMeta::edge_v)
        .def_readonly("t", &MatrixSnapMeta::t);

    py::class_<CCHMatrixResult>(m, "CCHMatrixResult")
        .def(py::init<>())
        .def_readwrite("n", &CCHMatrixResult::n)
        .def_readwrite("metric_version", &CCHMatrixResult::metric_version)
        .def_readwrite("valid", &CCHMatrixResult::valid)
        .def_readwrite("recomputed_full", &CCHMatrixResult::recomputed_full)
        .def_readwrite("stops", &CCHMatrixResult::stops)
        .def_readwrite("time_s", &CCHMatrixResult::time_s)
        .def_readwrite("dist_m", &CCHMatrixResult::dist_m)
        .def_readwrite("reachable", &CCHMatrixResult::reachable)
        .def_readwrite("compute_ms", &CCHMatrixResult::compute_ms);

    m.def("compute_cch_matrix",
          [](const CCHEngineContext& ctx, const SnapTree& tree,
             const py::list& py_stops, uint32_t num_threads,
             double max_snap_dist_m, bool use_base_metric) {
              std::vector<MatrixStopInput> stops;
              stops.reserve(py_stops.size());
              for (const auto& obj : py_stops) {
                  if (py::isinstance<MatrixStopInput>(obj)) {
                      stops.push_back(obj.cast<MatrixStopInput>());
                  } else {
                      auto tup = obj.cast<std::pair<double, double>>();
                      stops.push_back(MatrixStopInput{tup.first, tup.second});
                  }
              }
              py::gil_scoped_release release;
              return computeCCHMatrix(ctx, tree, stops, num_threads, max_snap_dist_m, use_base_metric);
          },
          "Compute N x N dual-channel (time_s, dist_m) CCH matrix (GIL released)",
          py::arg("ctx"), py::arg("tree"), py::arg("stops"),
          py::arg("num_threads") = 4, py::arg("max_snap_dist_m") = 5000.0,
          py::arg("use_base_metric") = false);

    m.def("expand_cch_matrix",
          [](const CCHEngineContext& ctx, const SnapTree& tree,
             const CCHMatrixResult& prev_matrix, const py::list& py_new_stops,
             uint32_t num_threads, double max_snap_dist_m, bool use_base_metric) {
              std::vector<MatrixStopInput> new_stops;
              new_stops.reserve(py_new_stops.size());
              for (const auto& obj : py_new_stops) {
                  if (py::isinstance<MatrixStopInput>(obj)) {
                      new_stops.push_back(obj.cast<MatrixStopInput>());
                  } else {
                      auto tup = obj.cast<std::pair<double, double>>();
                      new_stops.push_back(MatrixStopInput{tup.first, tup.second});
                  }
              }
              py::gil_scoped_release release;
              return expandCCHMatrix(ctx, tree, prev_matrix, new_stops, num_threads, max_snap_dist_m, use_base_metric);
          },
          "Incrementally expand CCH matrix from N x N to (N+m) x (N+m) without recomputing old block (GIL released)",
          py::arg("ctx"), py::arg("tree"), py::arg("prev_matrix"), py::arg("new_stops"),
          py::arg("num_threads") = 4, py::arg("max_snap_dist_m") = 5000.0,
          py::arg("use_base_metric") = false);

    // ─── Phase 6.1-B: Hybrid PDPTW Solver Core ───────────────────────────────
    py::class_<vrp::VrpOrder>(m, "VrpOrder")
        .def(py::init<>())
        .def_readwrite("order_idx", &vrp::VrpOrder::order_idx)
        .def_readwrite("order_id", &vrp::VrpOrder::order_id)
        .def_readwrite("pickup_matrix_idx", &vrp::VrpOrder::pickup_matrix_idx)
        .def_readwrite("delivery_matrix_idx", &vrp::VrpOrder::delivery_matrix_idx)
        .def_readwrite("load", &vrp::VrpOrder::load)
        .def_readwrite("pickup_tw_start_s", &vrp::VrpOrder::pickup_tw_start_s)
        .def_readwrite("pickup_tw_end_s", &vrp::VrpOrder::pickup_tw_end_s)
        .def_readwrite("delivery_tw_start_s", &vrp::VrpOrder::delivery_tw_start_s)
        .def_readwrite("delivery_tw_end_s", &vrp::VrpOrder::delivery_tw_end_s)
        .def_readwrite("service_pickup_s", &vrp::VrpOrder::service_pickup_s)
        .def_readwrite("service_delivery_s", &vrp::VrpOrder::service_delivery_s)
        .def_readwrite("required_features_mask", &vrp::VrpOrder::required_features_mask)
        .def_readwrite("priority", &vrp::VrpOrder::priority)
        .def_readwrite("penalty_unserved", &vrp::VrpOrder::penalty_unserved)
        .def_readwrite("must_go", &vrp::VrpOrder::must_go)
        .def_readwrite("pinned_vehicle_idx", &vrp::VrpOrder::pinned_vehicle_idx);

    py::class_<vrp::VrpVehicle>(m, "VrpVehicle")
        .def(py::init<>())
        .def_readwrite("vehicle_idx", &vrp::VrpVehicle::vehicle_idx)
        .def_readwrite("vehicle_id", &vrp::VrpVehicle::vehicle_id)
        .def_readwrite("type_id", &vrp::VrpVehicle::type_id)
        .def_readwrite("type_group_id", &vrp::VrpVehicle::type_group_id)
        .def_readwrite("depot_matrix_idx", &vrp::VrpVehicle::depot_matrix_idx)
        .def_readwrite("cap", &vrp::VrpVehicle::cap)
        .def_readwrite("features_mask", &vrp::VrpVehicle::features_mask)
        .def_readwrite("shift_start_s", &vrp::VrpVehicle::shift_start_s)
        .def_readwrite("shift_end_s", &vrp::VrpVehicle::shift_end_s)
        .def_readwrite("fixed_cost", &vrp::VrpVehicle::fixed_cost)
        .def_readwrite("cost_per_km", &vrp::VrpVehicle::cost_per_km)
        .def_readwrite("cost_per_hour", &vrp::VrpVehicle::cost_per_hour)
        .def_readwrite("max_distance_km", &vrp::VrpVehicle::max_distance_km);

    py::class_<vrp::RouteStop>(m, "VrpRouteStop")
        .def(py::init<>())
        .def_readwrite("order_idx", &vrp::RouteStop::order_idx)
        .def_readwrite("matrix_idx", &vrp::RouteStop::matrix_idx)
        .def_readwrite("is_pickup", &vrp::RouteStop::is_pickup)
        .def_readwrite("is_depot", &vrp::RouteStop::is_depot)
        .def_readwrite("frozen", &vrp::RouteStop::frozen)
        .def_readonly("arrival_s", &vrp::RouteStop::arrival_s)
        .def_readonly("departure_s", &vrp::RouteStop::departure_s)
        .def_readonly("wait_s", &vrp::RouteStop::wait_s)
        .def_readonly("late_s", &vrp::RouteStop::late_s)
        .def_readonly("load_after", &vrp::RouteStop::load_after);

    py::class_<vrp::VehicleRoute>(m, "VrpVehicleRoute")
        .def(py::init<>())
        .def_readwrite("vehicle_idx", &vrp::VehicleRoute::vehicle_idx)
        .def_readwrite("stops", &vrp::VehicleRoute::stops)
        .def_readwrite("frozen_prefix_len", &vrp::VehicleRoute::frozen_prefix_len)
        .def_readonly("total_time_s", &vrp::VehicleRoute::total_time_s)
        .def_readonly("total_dist_m", &vrp::VehicleRoute::total_dist_m)
        .def_readonly("total_late_s", &vrp::VehicleRoute::total_late_s)
        .def_readonly("route_cost", &vrp::VehicleRoute::route_cost)
        .def_readonly("feasible", &vrp::VehicleRoute::feasible);

    py::class_<vrp::UnassignedOrderInfo>(m, "VrpUnassignedInfo")
        .def_readonly("order_idx", &vrp::UnassignedOrderInfo::order_idx)
        .def_readonly("order_id", &vrp::UnassignedOrderInfo::order_id)
        .def("reason_code", [](const vrp::UnassignedOrderInfo& u) {
            return std::string(vrp::unservedReasonToStr(u.reason));
        })
        .def_readonly("detail", &vrp::UnassignedOrderInfo::detail);

    py::class_<vrp::SolverConfig>(m, "VrpSolverConfig")
        .def(py::init<>())
        .def_readwrite("late_penalty_per_min", &vrp::SolverConfig::late_penalty_per_min)
        .def_readwrite("max_late_s", &vrp::SolverConfig::max_late_s)
        .def_readwrite("stability_penalty_per_change", &vrp::SolverConfig::stability_penalty_per_change)
        .def_readwrite("max_changes_per_vehicle", &vrp::SolverConfig::max_changes_per_vehicle)
        .def_readwrite("dh_alpha_long_term", &vrp::SolverConfig::dh_alpha_long_term)
        .def_readwrite("freeze_horizon_s", &vrp::SolverConfig::freeze_horizon_s)
        .def_readwrite("current_time_s", &vrp::SolverConfig::current_time_s)
        .def_readwrite("alns_max_iterations", &vrp::SolverConfig::alns_max_iterations)
        .def_readwrite("time_limit_s", &vrp::SolverConfig::time_limit_s)
        .def_readwrite("lahc_len", &vrp::SolverConfig::lahc_len)
        .def_readwrite("random_seed", &vrp::SolverConfig::random_seed)
        .def_readwrite("num_starts", &vrp::SolverConfig::num_starts)
        .def_readwrite("enable_symmetry_breaking", &vrp::SolverConfig::enable_symmetry_breaking)
        .def_readwrite("enable_alns", &vrp::SolverConfig::enable_alns)
        .def_readwrite("enable_local_search", &vrp::SolverConfig::enable_local_search)
        .def_readwrite("enable_ages", &vrp::SolverConfig::enable_ages);

    py::class_<vrp::VrpSolution>(m, "VrpSolution")
        .def_readonly("routes", &vrp::VrpSolution::routes)
        .def_readonly("unassigned", &vrp::VrpSolution::unassigned)
        .def_readonly("total_cost", &vrp::VrpSolution::total_cost)
        .def_readonly("fixed_cost_sum", &vrp::VrpSolution::fixed_cost_sum)
        .def_readonly("travel_cost_sum", &vrp::VrpSolution::travel_cost_sum)
        .def_readonly("late_penalty_sum", &vrp::VrpSolution::late_penalty_sum)
        .def_readonly("unserved_penalty_sum", &vrp::VrpSolution::unserved_penalty_sum)
        .def_readonly("solve_ms", &vrp::VrpSolution::solve_ms)
        .def_readonly("alns_iterations_done", &vrp::VrpSolution::alns_iterations_done)
        .def_readonly("valid", &vrp::VrpSolution::valid);

    m.def("solve_pdptw_hybrid",
          [](const std::vector<vrp::VrpVehicle>& vehicles,
             const std::vector<vrp::VrpOrder>& orders,
             const CCHMatrixResult& mat_res,
             const vrp::SolverConfig& cfg,
             const std::optional<std::vector<vrp::VehicleRoute>>& initial_routes) {
              vrp::VrpMatrixView mv{
                  mat_res.n,
                  mat_res.time_s.data(),
                  mat_res.dist_m.data(),
                  mat_res.reachable.data()
              };
              py::gil_scoped_release release;
              const std::vector<vrp::VehicleRoute>* init_ptr = initial_routes ? &(*initial_routes) : nullptr;
              return vrp::solvePdptwHybrid(vehicles, orders, mv, cfg, init_ptr);
          },
          "Solve PDPTW using C++ Hybrid k-Regret + ALNS + PD-LS M1-M4 + AGES + LAHC (GIL released)",
          py::arg("vehicles"), py::arg("orders"), py::arg("matrix"), py::arg("config"),
          py::arg("initial_routes") = std::nullopt);

    m.def("solve_pdptw_hybrid_raw",
          [](const std::vector<vrp::VrpVehicle>& vehicles,
             const std::vector<vrp::VrpOrder>& orders,
             size_t n,
             const std::vector<double>& time_s,
             const std::vector<double>& dist_m,
             const std::vector<uint8_t>& reachable,
             const vrp::SolverConfig& cfg) {
              vrp::VrpMatrixView mv{n, time_s.data(), dist_m.data(), reachable.data()};
              py::gil_scoped_release release;
              return vrp::solvePdptwHybrid(vehicles, orders, mv, cfg, nullptr);
          },
          "Solve PDPTW from raw matrix vectors (GIL released)",
          py::arg("vehicles"), py::arg("orders"), py::arg("n"),
          py::arg("time_s"), py::arg("dist_m"), py::arg("reachable"), py::arg("config"));

    m.def("insert_orders_fast",
          [](const std::vector<vrp::VrpVehicle>& vehicles,
             const std::vector<vrp::VrpOrder>& orders,
             const CCHMatrixResult& mat_res,
             const vrp::SolverConfig& cfg,
             const std::vector<vrp::VehicleRoute>& current_routes,
             const std::vector<int32_t>& new_order_indices) {
              vrp::VrpMatrixView mv{
                  mat_res.n,
                  mat_res.time_s.data(),
                  mat_res.dist_m.data(),
                  mat_res.reachable.data()
              };
              py::gil_scoped_release release;
              return vrp::insertOrdersFast(vehicles, orders, mv, cfg, current_routes, new_order_indices);
          },
          "Fast insert new orders into existing routes (GIL released)",
          py::arg("vehicles"), py::arg("orders"), py::arg("matrix"),
          py::arg("config"), py::arg("current_routes"), py::arg("new_order_indices"));
}

// Cấu trúc sử dụng trong Python:
// import routing_engine
// # Khởi tạo GeocodingDB với đường dẫn tới file dữ liệu


