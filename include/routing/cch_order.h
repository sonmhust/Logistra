#pragma once
#include <cstdint>
#include <utility>
#include <vector>

// Kết quả thứ tự co đỉnh độc lập trọng số (Metric-Independent Order - Section 4, 1402.0402v5)
// Theo bài báo: sau khi có thứ tự pi, ta đánh số lại vertex ID sao cho rank(v) == v
// (tức contraction order là hàm đồng nhất) để tăng tốc độ cache 2-3x.
struct CCHOrder {
    uint32_t num_nodes = 0;

    // order[new_id] = old_id  (new_id chính là rank trong [0, n-1])
    std::vector<uint32_t> order;

    // rank[old_id] = new_id
    std::vector<uint32_t> rank;
};

// Tính Nested Dissection order từ đồ thị vô hướng hóa + tọa độ (lat, lon).
// undirected_edges: danh sách cặp (u, v) bất kỳ (hàm tự loại trùng, tự bỏ self-loop và chuẩn hóa vô hướng).
CCHOrder computeNestedDissectionOrder(
    uint32_t num_nodes,
    const std::vector<std::pair<uint32_t, uint32_t>>& undirected_edges,
    const std::vector<double>& lat,
    const std::vector<double>& lon,
    uint32_t base_threshold = 32);

// Kiểm tra tính hợp lệ của một hoán vị CCHOrder (0..n-1)
bool validateCCHOrder(const CCHOrder& ord);
