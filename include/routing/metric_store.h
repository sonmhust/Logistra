#pragma once
#include "routing/cch_metric.h"
#include <atomic>
#include <cstdint>
#include <memory>
#include <shared_mutex>
#include <string>
#include <vector>

// Kênh khoảng cách vật lý song song với CCHMetric (tính lười theo các cung được truy vấn từ mid_u/mid_d + lat/lon).
// Đơn vị: decimeters (0.1 m) để vừa uint32_t (~429,000 km) với độ chính xác 0.1m.
struct CCHDistanceChannel {
    uint64_t version = 0;
    std::vector<uint32_t> dist_u_dm;
    std::vector<uint32_t> dist_d_dm;
};

// Snapshot bất biến của metric CCH (P3.1).
// Sau khi publish() vào MetricStore, không bao giờ bị sửa đổi.
struct MetricSnapshot {
    uint64_t version = 0;
    int64_t  created_unix_ms = 0;
    std::string source = "base"; // "base" | "override" | "weather"
    std::shared_ptr<const CCHMetric> metric;
    uint64_t topology_id = 0;
    double customize_ms = 0.0;

    mutable std::shared_mutex dist_mtx;
    mutable std::shared_ptr<CCHDistanceChannel> dist_channel;
};

// MetricStore: Hoán đổi snapshot nguyên tử, 0 mutex trên đường truy vấn nóng (C++17).
class MetricStore {
public:
    MetricStore() = default;

    std::shared_ptr<const MetricSnapshot> acquire() const {
        return std::atomic_load(&cur_);
    }

    void publish(std::shared_ptr<const MetricSnapshot> snap) {
        std::atomic_store(&cur_, std::move(snap));
    }

private:
    std::shared_ptr<const MetricSnapshot> cur_;
};
