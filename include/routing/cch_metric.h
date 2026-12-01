#pragma once
#include "routing/cch_topology.h"
#include "graph.h"
#include <cstdint>
#include <vector>

// Metric đã được customize cho CCHTopology (tách hoàn toàn khỏi topology bất biến).
// Hỗ trợ đồ thị có hướng: mu (x->y), md (y->x) với x < y (Section 7.5, 1402.0402v5).
struct CCHMetric {
    uint64_t version = 1;
    uint32_t num_arcs = 0;

    std::vector<uint32_t> mu;    // upward weight   (rank x -> rank y, x < y)
    std::vector<uint32_t> md;    // downward weight (rank y -> rank x, x < y)
    std::vector<uint32_t> mid_u; // đỉnh trung gian cho mu (CCH_NO_NODE nếu là cạnh gốc)
    std::vector<uint32_t> mid_d; // đỉnh trung gian cho md (CCH_NO_NODE nếu là cạnh gốc)

    // Cờ cho Perfect Witness Search (Section 7.3 & 7.5):
    // Nếu false, cung có thể bị tỉa khỏi search space của Elimination Tree / Dijkstra
    std::vector<uint8_t> keep_u;
    std::vector<uint8_t> keep_d;
    bool pruned = false;

    void initEmpty(uint32_t m, bool alloc_keep = true) {
        num_arcs = m;
        mu.assign(m, W_INF);
        md.assign(m, W_INF);
        mid_u.assign(m, CCH_NO_NODE);
        mid_d.assign(m, CCH_NO_NODE);
        if (alloc_keep) {
            keep_u.assign(m, 1);
            keep_d.assign(m, 1);
        } else {
            keep_u.clear();
            keep_d.clear();
        }
        pruned = false;
    }
};

// Nạp trọng số gốc vào CCHMetric (chưa customize):
// directed_edges[i] = (old_u, old_v), weights_ds[i] = weight_ds
void loadRespectingMetric(
    const CCHTopology& topo,
    const std::vector<OrigToCCHArc>& edge_map,
    const std::vector<uint32_t>& weights_ds,
    CCHMetric& metric);

// Basic Customization (Section 7.1 & 7.5) sử dụng cơ chế Hybrid lưu trữ tam giác dưới:
// - level[x] < level_threshold: đọc từ pre_triangles[]
// - level[x] >= level_threshold: giao N_d(x) ∩ N_d(y) on-the-fly
void customizeBasic(const CCHTopology& topo, CCHMetric& metric);

// Tạo trước (và cache) lịch trình theo DAG level trên CCHTopology bất biến.
void ensureCCHLevelSchedule(const CCHTopology& topo);

// Phiên bản song song theo từng DAG level (Section 7.4, 1402.0402v5):
// Các cung cùng level[x] hoàn toàn độc lập, không cần lock hay atomic.
// num_threads = 0 -> tự động dùng hardware_concurrency().
void customizeBasicParallel(const CCHTopology& topo, CCHMetric& metric, uint32_t num_threads = 0);

// Perfect Customization (Section 7.2 & 7.5) + tùy chọn tỉa cung thừa (Perfect Witness Search, Section 7.3)
// Yêu cầu metric đã chạy customizeBasic() trước đó.
void customizePerfect(const CCHTopology& topo, CCHMetric& metric, bool prune_redundant_arcs = true);

// Giải nén một đoạn đường (u_rank -> v_rank) thành chuỗi rank IDs (dùng stack tường minh, không đệ quy sâu).
// Nếu đường đi nối tiếp, chỉ push các đỉnh sau u_rank vào out_rank_path.
void unpackCCHSegment(
    const CCHTopology& topo,
    const CCHMetric& metric,
    uint32_t u_rank,
    uint32_t v_rank,
    std::vector<uint32_t>& out_rank_path);
