#pragma once
#include "routing/cch_endpoints.h"
#include "snap_tree.h"
#include <cstdint>
#include <string>
#include <utility>
#include <vector>

struct BatchRouteReq {
    double lat_a = 0.0;
    double lon_a = 0.0;
    double lat_b = 0.0;
    double lon_b = 0.0;
    uint8_t mode = MODE_CAR;
    bool include_polyline = true;
    bool include_coords = false;
    bool use_base_metric = false; // P5.4: true để lấy tuyến khô (base) so sánh với tuyến mưa
};

struct BatchRouteItemResult {
    bool valid = false;
    std::string error_code = "ok"; // "ok" | "out_of_bounds" | "snap_too_far" | "no_path" | "engine_not_ready"
    double distance_m = 0.0;
    double time_s = 0.0;
    uint64_t metric_version = 0;
    std::string polyline;
    std::vector<std::pair<double, double>> path_coords;
    double snap_from_lat = 0.0, snap_from_lon = 0.0, snap_from_dist_m = 0.0, snap_from_t = 0.0;
    double snap_to_lat = 0.0,   snap_to_lon = 0.0,   snap_to_dist_m = 0.0,   snap_to_t = 0.0;
};

// Xử lý song song một lô truy vấn trên C++ (dùng sau khi đã nhả Python GIL).
// Tích hợp: Singleflight (gộp request trùng), sắp xếp theo ô nguồn (cache locality),
// kiểm tra 2 lớp (Bounding Box + max_snap_dist_m), lỗi độc lập theo từng phần tử.
std::vector<BatchRouteItemResult> routeBatchCCH(
    const CCHEngineContext& ctx,
    const SnapTree& tree,
    const std::vector<BatchRouteReq>& reqs,
    uint32_t num_threads = 2,
    double max_snap_dist_m = 5000.0);
