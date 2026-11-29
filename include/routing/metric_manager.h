#pragma once
#include "routing/cch_topology.h"
#include "routing/cch_metric.h"
#include "routing/metric_store.h"
#include <atomic>
#include <condition_variable>
#include <cstdint>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

struct OrigEdgeInfo {
    uint32_t arc_id = CCH_NO_ARC;
    uint32_t base_w_ds = W_INF;
    float mid_lat = 0.0f;
    float mid_lon = 0.0f;
    bool is_upward = true;
};

struct MetricOverride {
    uint64_t id = 0;
    bool has_bbox = false;
    double min_lat = 0.0, min_lon = 0.0, max_lat = 0.0, max_lon = 0.0;
    std::vector<uint32_t> edge_indices; // chỉ số trong orig_edges_
    double speed_mult = 1.0;            // VD: 0.5 -> thời gian x2
    bool closed = false;                // true -> W_INF
    int64_t expires_unix_ms = 0;        // 0 = không hết hạn
    std::string reason;
};

struct MetricManagerStatus {
    uint64_t current_version = 0;
    int64_t  last_created_unix_ms = 0;
    std::string last_source = "base";
    size_t   active_overrides = 0;
    double   last_customize_ms = 0.0;
    double   last_rebuild_ms = 0.0;
    uint64_t rebuild_count = 0;
    uint64_t rebuild_failures = 0;
};

// MetricManager (P3.2):
// Quản lý các lớp trọng số động và chạy rebuild() ở 1 luồng nền riêng biệt.
// Tích hợp Batching, Debounce Window, Coalescing (dirty flag), Cooldown và TTL expiration.
class MetricManager {
public:
    MetricManager(std::shared_ptr<const CCHTopology> topo,
                  std::vector<OrigEdgeInfo> orig_edges,
                  MetricStore& store,
                  uint32_t num_threads = 0,
                  int64_t debounce_ms = 1000,
                  int64_t min_interval_ms = 5000);

    ~MetricManager();

    MetricManager(const MetricManager&) = delete;
    MetricManager& operator=(const MetricManager&) = delete;

    void start();
    void stop();

    // Thêm 1 override và đánh dấu cần rebuild (qua debounce + cooldown)
    uint64_t addOverride(MetricOverride ov);

    // Nạp 1 batch nhiều overrides cùng lúc -> chỉ rebuild đúng 1 lần
    std::vector<uint64_t> addBatchOverrides(std::vector<MetricOverride> batch);

    // Gỡ override theo ID
    bool removeOverride(uint64_t id);

    // Ép rebuild đồng bộ ngay lập tức (hoặc đánh dấu cho worker chạy ngay)
    void rebuildNow(const std::string& source = "override");

    MetricManagerStatus getStatus() const;

private:
    std::shared_ptr<const CCHTopology> topo_;
    std::vector<OrigEdgeInfo> orig_edges_;
    MetricStore& store_;
    uint32_t num_threads_;
    int64_t debounce_ms_;
    int64_t min_interval_ms_;

    mutable std::mutex mtx_;
    std::condition_variable cv_;
    std::vector<MetricOverride> overrides_;
    uint64_t next_override_id_ = 1;
    uint64_t next_version_ = 1;

    bool running_ = false;
    bool dirty_ = false;
    bool force_immediate_ = false;
    std::string pending_source_ = "override";
    int64_t first_dirty_ms_ = 0;
    int64_t last_rebuild_end_ms_ = 0;

    // Thống kê
    double last_customize_ms_ = 0.0;
    double last_rebuild_ms_ = 0.0;
    uint64_t rebuild_count_ = 0;
    uint64_t rebuild_failures_ = 0;

    std::thread worker_;

    void workerLoop();
    void executeRebuildLocked(std::vector<MetricOverride> snapshot_overrides, const std::string& source);
    static int64_t nowMs();
};
