#pragma once
#include "routing/backend.h"
#include "routing/cch_topology.h"
#include "routing/cch_metric.h"
#include <memory>

// CchBackend: Tìm đường bằng Elimination Tree Query (Heap-free, 5 bước — Section 8.3, 1402.0402v5).
// Thread-safe nhờ sử dụng thread_local workspace với cleanup O(depth) theo vết đường đi trên cây khử.
class CchBackend final : public IRoutingBackend {
public:
    CchBackend() = default;
    CchBackend(std::shared_ptr<const CCHTopology> topo,
               std::shared_ptr<const CCHMetric> metric)
        : topo_(std::move(topo)), metric_(std::move(metric)) {}

    void setTopologyAndMetric(std::shared_ptr<const CCHTopology> topo,
                              std::shared_ptr<const CCHMetric> metric) {
        topo_ = std::move(topo);
        metric_ = std::move(metric);
    }

    void setMetric(std::shared_ptr<const CCHMetric> metric) {
        metric_ = std::move(metric);
    }

    const char* name() const override { return "CchBackend"; }

    uint32_t dist_nodes(uint32_t source, uint32_t target, uint8_t mode = MODE_CAR) override;
    BackendRouteResult route_nodes(uint32_t source, uint32_t target, uint8_t mode = MODE_CAR) override;

private:
    std::shared_ptr<const CCHTopology> topo_;
    std::shared_ptr<const CCHMetric> metric_;

    BackendRouteResult queryInternal(uint32_t source, uint32_t target, bool need_path) const;
};
