#include "routing/metric_manager.h"
#include <algorithm>
#include <chrono>
#include <cmath>

int64_t MetricManager::nowMs() {
    return std::chrono::duration_cast<std::chrono::milliseconds>(
        std::chrono::steady_clock::now().time_since_epoch()).count();
}

static int64_t unixNowMs() {
    return std::chrono::duration_cast<std::chrono::milliseconds>(
        std::chrono::system_clock::now().time_since_epoch()).count();
}

MetricManager::MetricManager(
    std::shared_ptr<const CCHTopology> topo,
    std::vector<OrigEdgeInfo> orig_edges,
    MetricStore& store,
    uint32_t num_threads,
    int64_t debounce_ms,
    int64_t min_interval_ms)
    : topo_(std::move(topo)),
      orig_edges_(std::move(orig_edges)),
      store_(store),
      num_threads_(num_threads),
      debounce_ms_(debounce_ms),
      min_interval_ms_(min_interval_ms)
{}

MetricManager::~MetricManager() {
    stop();
}

void MetricManager::start() {
    std::lock_guard<std::mutex> lk(mtx_);
    if (running_) return;
    running_ = true;
    worker_ = std::thread(&MetricManager::workerLoop, this);
}

void MetricManager::stop() {
    {
        std::lock_guard<std::mutex> lk(mtx_);
        if (!running_) return;
        running_ = false;
    }
    cv_.notify_all();
    if (worker_.joinable()) {
        worker_.join();
    }
}

uint64_t MetricManager::addOverride(MetricOverride ov) {
    std::lock_guard<std::mutex> lk(mtx_);
    ov.id = next_override_id_++;
    uint64_t id = ov.id;
    overrides_.push_back(std::move(ov));
    if (!dirty_) {
        dirty_ = true;
        first_dirty_ms_ = nowMs();
    }
    pending_source_ = "override";
    cv_.notify_one();
    return id;
}

std::vector<uint64_t> MetricManager::addBatchOverrides(std::vector<MetricOverride> batch) {
    std::vector<uint64_t> ids;
    ids.reserve(batch.size());
    std::lock_guard<std::mutex> lk(mtx_);
    for (auto& ov : batch) {
        ov.id = next_override_id_++;
        ids.push_back(ov.id);
        overrides_.push_back(std::move(ov));
    }
    if (!batch.empty()) {
        if (!dirty_) {
            dirty_ = true;
            first_dirty_ms_ = nowMs();
        }
        pending_source_ = "override";
        cv_.notify_one();
    }
    return ids;
}

bool MetricManager::removeOverride(uint64_t id) {
    std::lock_guard<std::mutex> lk(mtx_);
    auto it = std::remove_if(overrides_.begin(), overrides_.end(),
                             [id](const MetricOverride& o) { return o.id == id; });
    if (it == overrides_.end()) return false;
    overrides_.erase(it, overrides_.end());
    if (!dirty_) {
        dirty_ = true;
        first_dirty_ms_ = nowMs();
    }
    pending_source_ = "override";
    cv_.notify_one();
    return true;
}

void MetricManager::rebuildNow(const std::string& source) {
    std::vector<MetricOverride> ov_copy;
    {
        std::lock_guard<std::mutex> lk(mtx_);
        int64_t u_now = unixNowMs();
        overrides_.erase(
            std::remove_if(overrides_.begin(), overrides_.end(),
                           [u_now](const MetricOverride& o) {
                               return o.expires_unix_ms > 0 && o.expires_unix_ms <= u_now;
                           }),
            overrides_.end());
        ov_copy = overrides_;
        dirty_ = false;
    }
    executeRebuildLocked(std::move(ov_copy), source);
}

MetricManagerStatus MetricManager::getStatus() const {
    MetricManagerStatus st;
    auto snap = store_.acquire();
    if (snap) {
        st.current_version = snap->version;
        st.last_created_unix_ms = snap->created_unix_ms;
        st.last_source = snap->source;
    }
    std::lock_guard<std::mutex> lk(mtx_);
    st.active_overrides = overrides_.size();
    st.last_customize_ms = last_customize_ms_;
    st.last_rebuild_ms = last_rebuild_ms_;
    st.rebuild_count = rebuild_count_;
    st.rebuild_failures = rebuild_failures_;
    return st;
}

void MetricManager::workerLoop() {
    while (true) {
        std::vector<MetricOverride> ov_copy;
        std::string source;

        {
            std::unique_lock<std::mutex> lk(mtx_);
            while (running_) {
                int64_t u_now = unixNowMs();
                size_t before = overrides_.size();
                overrides_.erase(
                    std::remove_if(overrides_.begin(), overrides_.end(),
                                   [u_now](const MetricOverride& o) {
                                       return o.expires_unix_ms > 0 && o.expires_unix_ms <= u_now;
                                   }),
                    overrides_.end());
                if (overrides_.size() != before && !dirty_) {
                    dirty_ = true;
                    first_dirty_ms_ = nowMs();
                    pending_source_ = "override";
                }

                if (dirty_) {
                    int64_t now = nowMs();
                    int64_t wait_debounce = (first_dirty_ms_ + debounce_ms_) - now;
                    int64_t wait_cooldown = (last_rebuild_end_ms_ + min_interval_ms_) - now;
                    int64_t wait_ms = std::max(wait_debounce, wait_cooldown);
                    if (force_immediate_ || wait_ms <= 0) {
                        ov_copy = overrides_;
                        source = pending_source_;
                        dirty_ = false;
                        force_immediate_ = false;
                        break;
                    }
                    cv_.wait_for(lk, std::chrono::milliseconds(wait_ms));
                } else {
                    // Tính thời điểm hết hạn TTL gần nhất để tự đánh thức
                    int64_t next_exp = 0;
                    for (const auto& o : overrides_) {
                        if (o.expires_unix_ms > 0 && (next_exp == 0 || o.expires_unix_ms < next_exp)) {
                            next_exp = o.expires_unix_ms;
                        }
                    }
                    if (next_exp > 0) {
                        int64_t sleep_ms = std::max<int64_t>(10, next_exp - unixNowMs());
                        cv_.wait_for(lk, std::chrono::milliseconds(sleep_ms));
                    } else {
                        cv_.wait(lk);
                    }
                }
            }
            if (!running_) break;
        }

        executeRebuildLocked(std::move(ov_copy), source);
    }
}

void MetricManager::executeRebuildLocked(
    std::vector<MetricOverride> snapshot_overrides,
    const std::string& source)
{
    auto t_start = std::chrono::steady_clock::now();
    try {
        auto metric = std::make_shared<CCHMetric>();
        metric->initEmpty(topo_->num_arcs);

        // 1. Nạp trọng số gốc vào metric
        std::vector<uint32_t> edge_w(orig_edges_.size(), W_INF);
        for (size_t i = 0; i < orig_edges_.size(); ++i) {
            edge_w[i] = orig_edges_[i].base_w_ds;
        }

        // 2. Áp dụng các lớp overrides (edge_indices và bbox)
        for (const auto& ov : snapshot_overrides) {
            auto applyEdge = [&](size_t idx) {
                if (idx >= edge_w.size() || edge_w[idx] >= W_INF) return;
                if (ov.closed) {
                    edge_w[idx] = W_INF;
                } else if (ov.speed_mult > 0.0 && ov.speed_mult != 1.0) {
                    double nw = std::round(static_cast<double>(edge_w[idx]) / ov.speed_mult);
                    if (nw < 1.0) nw = 1.0;
                    if (nw >= static_cast<double>(W_INF)) nw = static_cast<double>(W_INF - 1);
                    edge_w[idx] = static_cast<uint32_t>(nw);
                }
            };

            if (!ov.edge_indices.empty()) {
                for (uint32_t idx : ov.edge_indices) {
                    applyEdge(idx);
                }
            }
            if (ov.has_bbox) {
                for (size_t i = 0; i < orig_edges_.size(); ++i) {
                    float lat = orig_edges_[i].mid_lat;
                    float lon = orig_edges_[i].mid_lon;
                    if (lat >= ov.min_lat && lat <= ov.max_lat &&
                        lon >= ov.min_lon && lon <= ov.max_lon) {
                        applyEdge(i);
                    }
                }
            }
        }

        for (size_t i = 0; i < orig_edges_.size(); ++i) {
            uint32_t w = edge_w[i];
            if (w >= W_INF) continue;
            uint32_t arc = orig_edges_[i].arc_id;
            if (arc == CCH_NO_ARC) continue;
            if (orig_edges_[i].is_upward) {
                if (w < metric->mu[arc]) {
                    metric->mu[arc] = w;
                    metric->mid_u[arc] = CCH_NO_NODE;
                }
            } else {
                if (w < metric->md[arc]) {
                    metric->md[arc] = w;
                    metric->mid_d[arc] = CCH_NO_NODE;
                }
            }
        }

        // 3. Customize song song theo DAG level
        auto t_cust = std::chrono::steady_clock::now();
        customizeBasicParallel(*topo_, *metric, num_threads_);
        double cust_ms = std::chrono::duration<double, std::milli>(
            std::chrono::steady_clock::now() - t_cust).count();

        uint64_t ver = 0;
        {
            std::lock_guard<std::mutex> lk(mtx_);
            ver = ++next_version_;
        }
        metric->version = ver;

        // 4. Atomic publish snapshot mới
        auto snap = std::make_shared<MetricSnapshot>();
        snap->version = ver;
        snap->created_unix_ms = unixNowMs();
        snap->source = source;
        snap->metric = metric;
        snap->customize_ms = cust_ms;
        store_.publish(std::move(snap));

        double total_ms = std::chrono::duration<double, std::milli>(
            std::chrono::steady_clock::now() - t_start).count();

        std::lock_guard<std::mutex> lk(mtx_);
        last_customize_ms_ = cust_ms;
        last_rebuild_ms_ = total_ms;
        last_rebuild_end_ms_ = nowMs();
        rebuild_count_++;
    } catch (...) {
        // Fail-safe: giữ nguyên snapshot cũ và ghi nhận lỗi
        std::lock_guard<std::mutex> lk(mtx_);
        last_rebuild_end_ms_ = nowMs();
        rebuild_failures_++;
    }
}
