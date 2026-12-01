#pragma once
#include "routing/cch_topology.h"
#include "routing/cch_metric.h"
#include "routing/metric_store.h"
#include "routing/weather_grid.h"
#include "snap_tree.h"
#include "routing.h"
#include <memory>
#include <string>
#include <vector>

// Trạng thái cache cho WeatherGrid (định nghĩa trong cch_endpoints.cpp)
struct WeatherCacheState;

// Ngữ cảnh đầy đủ của CCH Engine phục vụ API & MetricStore động
struct CCHEngineContext {
    std::shared_ptr<CCHTopology> topo;
    std::vector<double> lat; // Tọa độ theo old_id (khớp với SnapTree)
    std::vector<double> lon; // Tọa độ theo old_id (khớp với SnapTree)
    double center_lat = 0.0;
    double center_lon = 0.0;
    double min_lat = 0.0, max_lat = 0.0;
    double min_lon = 0.0, max_lon = 0.0;
    MetricStore store;
    std::shared_ptr<const MetricSnapshot> base_snapshot; // Snapshot nền (khô) cho so sánh (P5.4)
    std::vector<uint8_t> in_largest_scc; // Bitmask theo old_id: 1 nếu đỉnh thuộc Largest SCC của MODE_CAR
    uint32_t largest_scc_nodes = 0;
    uint64_t topology_id = 1;
    mutable std::shared_ptr<WeatherCacheState> weather_cache;

    // Lớp 1 kiểm tra vùng bản đồ phục vụ (Dynamic Bounding Box)
    bool isWithinBounds(double q_lat, double q_lon, double margin_deg = 0.05) const {
        if (!topo || topo->num_nodes == 0) return false;
        return q_lat >= (min_lat - margin_deg) && q_lat <= (max_lat + margin_deg) &&
               q_lon >= (min_lon - margin_deg) && q_lon <= (max_lon + margin_deg);
    }
};

// Kết quả trả về kèm metric_version để truy vết (P3.4)
struct CCHRouteResult {
    bool valid = false;
    double distance_m = 0.0;
    double time_s = 0.0;
    uint64_t metric_version = 0;
    std::vector<std::pair<double, double>> path_coords;
    std::vector<uint32_t> path_nodes;
};

// Nạp cch_topo.bin + cch_metric.bin vào CCHEngineContext và publish snapshot đầu tiên
bool loadCCHContext(CCHEngineContext& ctx,
                    const std::string& topo_path,
                    const std::string& metric_path);

// Tính Largest Strongly Connected Component (Iterative Tarjan) cho các cạnh MODE_CAR (< W_INF).
// Trả về số đỉnh trong Largest SCC và ghi bitmask theo old_id vào out_in_largest_scc.
uint32_t computeLargestSCC(const CCHTopology& topo,
                           const CCHMetric& metric,
                           std::vector<uint8_t>& out_in_largest_scc);

// Lưu / nạp scc_mask.bin để tránh chạy lại Tarjan mỗi lần khởi động API
bool saveSCCMask(const std::string& mask_path, uint32_t num_nodes,
                 uint32_t largest_scc_nodes, const std::vector<uint8_t>& mask);
bool loadSCCMask(const std::string& mask_path, uint32_t expected_num_nodes,
                 uint32_t& out_largest_scc_nodes, std::vector<uint8_t>& out_mask);

// Xóa cache snap CCH (hữu ích khi reload context hoặc chạy unit test)
void clearCCHSnapCache();

// Snap có cache dùng ShardedSnapCache trên tọa độ của CCHEngineContext
SnapResult snapNearestCCHCached(const SnapTree& tree,
                                const CCHEngineContext& ctx,
                                double lat, double lon);

// Tìm đường giữa 2 điểm snap (xét 2 đầu mút + offset + trường hợp cùng cạnh) trên CCH
CCHRouteResult findShortestPathCCHEndpoints(const CCHEngineContext& ctx,
                                            const SnapResult& snap_from,
                                            const SnapResult& snap_to,
                                            bool use_base_metric = false);

// Cập nhật trọng số cạnh đường thực tế theo từng ô WeatherGrid và customize lại CCHMetric nguyên tử (RCU).
// Giá trị <= 0.0 -> đóng đường (W_INF); còn lại clamp [0.2, 1.5]. Nếu mọi ô đều 1.0 -> khôi phục nhanh từ base_snapshot.
uint64_t applyWeatherGridOverrides(CCHEngineContext& ctx,
                                   const WeatherGrid& grid,
                                   const std::vector<double>& cell_speed_mult,
                                   const std::string& source = "weather",
                                   uint32_t num_threads = 4);
