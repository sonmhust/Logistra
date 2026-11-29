#pragma once
#include "graph.h"
#include <cstdint>
#include <vector>

// Kết quả tìm đường chuẩn ở tầng lõi đồ thị (tính bằng deciseconds)
struct BackendRouteResult {
    bool valid = false;
    uint32_t dist_ds = W_INF;
    uint64_t metric_version = 0;
    std::vector<uint32_t> path_nodes;
};

// Interface chung cho các thuật toán tìm đường (Dijkstra Oracle, CCH, v.v.)
class IRoutingBackend {
public:
    virtual ~IRoutingBackend() = default;

    // Tên backend phục vụ log / kiểm thử vi sai
    virtual const char* name() const = 0;

    // Chỉ tính khoảng cách ngắn nhất (deciseconds). Trả về W_INF nếu không có đường.
    virtual uint32_t dist_nodes(uint32_t source, uint32_t target, uint8_t mode = MODE_CAR) = 0;

    // Tính cả khoảng cách và danh sách node trên đường đi ngắn nhất.
    virtual BackendRouteResult route_nodes(uint32_t source, uint32_t target, uint8_t mode = MODE_CAR) = 0;
};
