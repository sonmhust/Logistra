#pragma once
#include "routing/backend.h"
#include <cstdint>
#include <vector>

// Cạnh gốc có hướng dùng cho Dijkstra Oracle (không shortcut)
struct OracleEdge {
    uint32_t to;
    uint32_t weight_ds;
    uint8_t mode;
};

// DijkstraBackend: Thuật toán Dijkstra nguyên bản trên đồ thị gốc.
// Đóng vai trò "Teacher / Ground Truth Oracle" để chấm điểm CCH trong kiểm thử vi sai.
// KHÔNG dùng trên production.
class DijkstraBackend final : public IRoutingBackend {
public:
    DijkstraBackend() = default;

    // Khởi tạo trực tiếp từ danh sách cạnh gốc có hướng
    void build(uint32_t num_nodes,
               const std::vector<std::tuple<uint32_t, uint32_t, uint32_t, uint8_t>>& edges);

    // Khởi tạo từ CHGraph (chỉ lấy cạnh gốc, bỏ qua shortcut nếu có)
    void buildFromCHGraph(const CHGraph& graph);

    // Khởi tạo từ CHGraphQuery (chỉ lấy cạnh gốc có mid_node == NO_SHORTCUT)
    void buildFromCHGraphQuery(const CHGraphQuery& graph);

    // Cập nhật trọng số của một cạnh gốc (dùng khi test dynamic metric)
    void setEdgeWeight(uint32_t edge_id, uint32_t weight_ds);

    uint32_t numNodes() const { return num_nodes_; }
    uint32_t numEdges() const { return static_cast<uint32_t>(edges_.size()); }

    const char* name() const override { return "DijkstraOracle"; }

    uint32_t dist_nodes(uint32_t source, uint32_t target, uint8_t mode = MODE_CAR) override;
    BackendRouteResult route_nodes(uint32_t source, uint32_t target, uint8_t mode = MODE_CAR) override;

private:
    uint32_t num_nodes_ = 0;
    std::vector<uint32_t> offsets_; // CSR offsets (size = num_nodes_ + 1)
    std::vector<OracleEdge> edges_; // CSR edges
};
