#pragma once
#include "routing/cch_topology.h"
#include "routing/cch_metric.h"
#include "routing/metric_store.h"
#include "snap_tree.h"
#include "routing.h"
#include <memory>
#include <string>
#include <vector>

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
    uint64_t topology_id = 1;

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

// Snap có cache dùng ShardedSnapCache trên tọa độ của CCHEngineContext
SnapResult snapNearestCCHCached(const SnapTree& tree,
                                const CCHEngineContext& ctx,
                                double lat, double lon);

// Tìm đường giữa 2 điểm snap (xét 2 đầu mút + offset + trường hợp cùng cạnh) trên CCH
CCHRouteResult findShortestPathCCHEndpoints(const CCHEngineContext& ctx,
                                            const SnapResult& snap_from,
                                            const SnapResult& snap_to);
