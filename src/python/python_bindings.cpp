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
}

// Cấu trúc sử dụng trong Python:
// import routing_engine
// # Khởi tạo GeocodingDB với đường dẫn tới file dữ liệu


