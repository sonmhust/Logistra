#pragma once
#include "routing/cch_order.h"
#include "graph.h"
#include <cstdint>
#include <vector>

static constexpr uint32_t CCH_NO_NODE = 0xFFFFFFFFu;
static constexpr uint32_t CCH_NO_ARC  = 0xFFFFFFFFu;

// Cặp arc ID chân thấp { (z, x), (z, y) } của một tam giác dưới (Section 6, 1402.0402v5)
struct LowerTriangle {
    uint32_t arc_zx;
    uint32_t arc_zy;
};

// Phần tử trong mảng kề hướng xuống N_d(y): z < y kèm arc_id của cung (z, y)
struct DownEntry {
    uint32_t tail;
    uint32_t arc_id;
};

// Ánh xạ cạnh gốc có hướng (old_u -> old_v) sang cung trong G^+_pi
struct OrigToCCHArc {
    uint32_t arc_id;
    bool is_upward; // true nếu rank(old_u) < rank(old_v) (nạp vào mu), false nếu ngược (nạp vào md)
};

// Cấu trúc Topo bất biến (metric-independent) của CCH theo 1402.0402v5.
// Toàn bộ vertex ID nội bộ đã được đánh số lại theo rank (0..n-1).
struct CCHTopology {
    uint32_t num_nodes = 0;
    uint32_t num_arcs  = 0;

    // Hoán vị ánh xạ giữa ID gốc và ID theo rank
    std::vector<uint32_t> order; // order[rank_id] = old_id
    std::vector<uint32_t> rank;  // rank[old_id]  = rank_id

    // Đồ thị hướng lên G^+_pi (CSR, các cung đi từ x sắp tăng dần theo y)
    std::vector<uint32_t> up_offsets; // size = num_nodes + 1
    std::vector<uint32_t> up_tail;    // size = num_arcs (x < y)
    std::vector<uint32_t> up_head;    // size = num_arcs

    // Mảng kề hướng xuống N_d(y) (CSR, các cung đi vào y sắp tăng dần theo tail z < y)
    std::vector<uint32_t> down_offsets; // size = num_nodes + 1
    std::vector<DownEntry> down_entries; // size = num_arcs

    // Cây khử (Elimination Tree T_{G,pi}): parent[v] = láng giềng hướng lên rank nhỏ nhất
    std::vector<uint32_t> parent; // CCH_NO_NODE nếu là gốc thành phần liên thông

    // Level trong DAG hướng lên (dùng cho Hybrid Triangle & Parallel Customization)
    std::vector<uint32_t> level;
    uint32_t max_level = 0;
    mutable std::vector<uint32_t> cached_level_offsets;
    mutable std::vector<uint32_t> cached_level_arcs;

    // ─── Cơ chế Hybrid lưu trữ tam giác dưới (Section 6, 1402.0402v5) ────────
    // - Nếu level[x] < level_threshold: precompute sẵn trong pre_triangles[] (tốc độ O(1)).
    // - Nếu level[x] >= level_threshold: tính on-the-fly bằng giao N_d(x) ∩ N_d(y) (tiết kiệm RAM).
    uint32_t level_threshold = 16;
    std::vector<uint32_t> pre_tri_offsets;   // size = num_arcs + 1
    std::vector<LowerTriangle> pre_triangles;

    // Tìm kiếm nhị phân cung (x, y) với x < y; trả về CCH_NO_ARC nếu không tồn tại
    uint32_t findArc(uint32_t x, uint32_t y) const;
};

// Xây dựng CCHTopology từ danh sách cạnh gốc và CCHOrder (dùng Contraction Graph, Section 5).
// level_threshold = 0: thuần on-the-fly; 16: hybrid mặc định; UINT32_MAX: precompute toàn bộ.
CCHTopology buildCCHTopology(
    uint32_t num_nodes,
    const std::vector<std::pair<uint32_t, uint32_t>>& undirected_edges,
    const CCHOrder& ord,
    uint32_t level_threshold = 16);

// Ánh xạ danh sách cạnh gốc có hướng (old_u, old_v) sang cung CCH
std::vector<OrigToCCHArc> mapOriginalEdgesToCCH(
    const CCHTopology& topo,
    const std::vector<std::pair<uint32_t, uint32_t>>& directed_edges);

// Kiểm tra tính chất cây khử: mọi láng giềng hướng lên của v phải là tổ tiên của v trên ET
bool validateEliminationTree(const CCHTopology& topo);
