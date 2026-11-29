#pragma once
#include "graph.h"
#include "snap_tree.h"
#include <vector>

// Kết quả trả về của thuật toán tìm đường
struct RouteResult {
    bool valid = false;                                 // True nếu tìm thấy đường
    double distance_m = 0.0;                            // Khoảng cách theo mét (tùy thuộc vào weight, hiện tại weight là time_s)
    double time_s = 0.0;                                // Thời gian di chuyển (giây)
    std::vector<std::pair<double, double>> path_coords; // Mảng tọa độ (lat, lon) để vẽ lên bản đồ
    std::vector<uint32_t> path_nodes;                   // Mảng ID của các node (tùy chọn)
};

// Hàm tìm đường ngắn nhất trên đồ thị CH (Bi-directional Dijkstra giữa 2 node)
// mode: Dùng mask TransportMode (VD: MODE_CAR, MODE_MOTORBIKE)
RouteResult findShortestPathCH(const CHGraphQuery& graph, uint32_t source, uint32_t target, uint8_t transport_mode);

// P1.4: Tìm đường chính xác giữa 2 điểm snap (xét 2 đầu mút u/v với offset và trường hợp cùng cạnh)
// Tránh lỗi sai lệch ETA và vòng vo của pick_node
RouteResult findShortestPathCHEndpoints(const CHGraphQuery& graph,
                                       const SnapResult& snap_from,
                                       const SnapResult& snap_to,
                                       uint8_t transport_mode);

// Snap-to-edge với LRU cache 64 entry.
// Drop-in replacement cho snapNearestQuery() — bỏ qua STR-Tree BFS nếu điểm GPS đã có trong cache.
// Key: tọa độ được round đến 5 chữ số thập phân (~1.1m precision).
SnapResult snapNearestCached(const SnapTree& tree, const CHGraphQuery& graph,
                              double lat, double lon);

// Thống kê hit/miss của ShardedSnapCache (P1.5)
struct SnapCacheStats {
    uint64_t hits = 0;
    uint64_t misses = 0;
};
SnapCacheStats getSnapCacheStats();
