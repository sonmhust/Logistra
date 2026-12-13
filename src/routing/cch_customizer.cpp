#include "routing/cch_metric.h"
#include <algorithm>
#include <atomic>
#include <condition_variable>
#include <mutex>
#include <thread>
#include <utility>

void loadRespectingMetric(
    const CCHTopology& topo,
    const std::vector<OrigToCCHArc>& edge_map,
    const std::vector<uint32_t>& weights_ds,
    CCHMetric& metric)
{
    metric.initEmpty(topo.num_arcs);
    size_t m_orig = std::min(edge_map.size(), weights_ds.size());
    for (size_t i = 0; i < m_orig; ++i) {
        const auto& m = edge_map[i];
        if (m.arc_id == CCH_NO_ARC) continue;
        uint32_t w = weights_ds[i];
        if (w >= W_INF) continue;

        if (m.is_upward) {
            if (w < metric.mu[m.arc_id]) {
                metric.mu[m.arc_id] = w;
                metric.mid_u[m.arc_id] = CCH_NO_NODE;
            }
        } else {
            if (w < metric.md[m.arc_id]) {
                metric.md[m.arc_id] = w;
                metric.mid_d[m.arc_id] = CCH_NO_NODE;
            }
        }
    }
}

namespace {

// Helper dùng chung cho cả bản serial và bản song song (đảm bảo kết quả giống nhau từng bit)
inline void customizeSingleArc(const CCHTopology& topo, CCHMetric& metric, uint32_t a) {
    uint32_t x = topo.up_tail[a];
    uint32_t y = topo.up_head[a];

    auto relaxTriangle = [&](uint32_t arc_zx, uint32_t arc_zy, uint32_t z) {
        uint32_t cand_u = sat_add(metric.md[arc_zx], metric.mu[arc_zy]);
        if (cand_u < metric.mu[a]) {
            metric.mu[a] = cand_u;
            metric.mid_u[a] = z;
        }
        uint32_t cand_d = sat_add(metric.md[arc_zy], metric.mu[arc_zx]);
        if (cand_d < metric.md[a]) {
            metric.md[a] = cand_d;
            metric.mid_d[a] = z;
        }
    };

    if (topo.level[x] < topo.level_threshold) {
        uint32_t ts = topo.pre_tri_offsets[a];
        uint32_t te = topo.pre_tri_offsets[a + 1];
        for (uint32_t t = ts; t < te; ++t) {
            const auto& tri = topo.pre_triangles[t];
            relaxTriangle(tri.arc_zx, tri.arc_zy, topo.up_tail[tri.arc_zx]);
        }
    } else {
        uint32_t ix = topo.down_offsets[x], ex = topo.down_offsets[x + 1];
        uint32_t iy = topo.down_offsets[y], ey = topo.down_offsets[y + 1];
        while (ix < ex && iy < ey) {
            uint32_t zx = topo.down_entries[ix].tail;
            uint32_t zy = topo.down_entries[iy].tail;
            if (zx == zy) {
                relaxTriangle(topo.down_entries[ix].arc_id,
                              topo.down_entries[iy].arc_id,
                              zx);
                ++ix;
                ++iy;
            } else if (zx < zy) {
                ++ix;
            } else {
                ++iy;
            }
        }
    }
}

inline void customizeSingleCompactArc(const CCHTopology& topo, CCHCompactProfileMetric& metric, uint32_t a) {
    uint32_t x = topo.up_tail[a];
    uint32_t y = topo.up_head[a];

    auto relaxTriangle = [&](uint32_t arc_zx, uint32_t arc_zy) {
        uint32_t cand_u = sat_add(metric.md[arc_zx], metric.mu[arc_zy]);
        if (cand_u < metric.mu[a]) {
            metric.mu[a] = cand_u;
        }
        uint32_t cand_d = sat_add(metric.md[arc_zy], metric.mu[arc_zx]);
        if (cand_d < metric.md[a]) {
            metric.md[a] = cand_d;
        }
    };

    if (topo.level[x] < topo.level_threshold) {
        uint32_t ts = topo.pre_tri_offsets[a];
        uint32_t te = topo.pre_tri_offsets[a + 1];
        for (uint32_t t = ts; t < te; ++t) {
            const auto& tri = topo.pre_triangles[t];
            relaxTriangle(tri.arc_zx, tri.arc_zy);
        }
    } else {
        uint32_t ix = topo.down_offsets[x], ex = topo.down_offsets[x + 1];
        uint32_t iy = topo.down_offsets[y], ey = topo.down_offsets[y + 1];
        while (ix < ex && iy < ey) {
            uint32_t zx = topo.down_entries[ix].tail;
            uint32_t zy = topo.down_entries[iy].tail;
            if (zx == zy) {
                relaxTriangle(topo.down_entries[ix].arc_id,
                              topo.down_entries[iy].arc_id);
                ++ix;
                ++iy;
            } else if (zx < zy) {
                ++ix;
            } else {
                ++iy;
            }
        }
    }
}

} // namespace

void customizeBasic(const CCHTopology& topo, CCHMetric& metric) {
    for (uint32_t a = 0; a < topo.num_arcs; ++a) {
        customizeSingleArc(topo, metric, a);
    }
}

void ensureCCHLevelSchedule(const CCHTopology& topo) {
    if (topo.num_arcs == 0) return;
    static std::mutex g_sched_mtx;
    if (topo.cached_level_arcs.size() == topo.num_arcs) return;
    std::lock_guard<std::mutex> lk(g_sched_mtx);
    if (topo.cached_level_arcs.size() == topo.num_arcs) return;

    uint32_t max_lv = topo.max_level;
    std::vector<uint32_t> off(max_lv + 2, 0);
    for (uint32_t a = 0; a < topo.num_arcs; ++a) {
        off[topo.level[topo.up_tail[a]] + 1]++;
    }
    for (uint32_t lv = 1; lv <= max_lv + 1; ++lv) {
        off[lv] += off[lv - 1];
    }
    std::vector<uint32_t> arcs(topo.num_arcs);
    std::vector<uint32_t> cur = off;
    for (uint32_t a = 0; a < topo.num_arcs; ++a) {
        uint32_t lv = topo.level[topo.up_tail[a]];
        arcs[cur[lv]++] = a;
    }
    topo.cached_level_offsets = std::move(off);
    topo.cached_level_arcs = std::move(arcs);
}

void customizeBasicParallel(const CCHTopology& topo, CCHMetric& metric, uint32_t num_threads) {
    if (topo.num_arcs == 0) return;
    if (num_threads == 0) {
        num_threads = std::max(1u, std::thread::hardware_concurrency());
    }
    if (num_threads <= 1) {
        customizeBasic(topo, metric);
        return;
    }

    ensureCCHLevelSchedule(topo);
    topo.adviseColdSequential();
    uint32_t max_lv = topo.max_level;

    const auto& level_offsets = topo.cached_level_offsets;
    const auto& level_arcs = topo.cached_level_arcs;

    // Giới hạn tối đa 12 worker + main thread hỗ trợ, dùng atomic spin-yield barrier tránh 2700+ futex syscalls
    uint32_t pool_size = std::min<uint32_t>(num_threads, 12u);
    std::atomic<uint64_t> work_seq{0};
    std::atomic<bool> stop_pool{false};
    std::atomic<uint32_t> cur_idx{0};
    std::atomic<uint32_t> workers_done{0};
    uint32_t cur_end = 0;
    uint32_t cur_batch = 64;

    auto runChunks = [&]() {
        const uint32_t end_v = cur_end;
        const uint32_t bsz = cur_batch;
        while (true) {
            uint32_t s = cur_idx.fetch_add(bsz, std::memory_order_relaxed);
            if (s >= end_v) break;
            uint32_t e = std::min(end_v, s + bsz);
            for (uint32_t i = s; i < e; ++i) {
                customizeSingleArc(topo, metric, level_arcs[i]);
            }
        }
    };

    std::vector<std::thread> pool;
    pool.reserve(pool_size);
    for (uint32_t w = 0; w < pool_size; ++w) {
        pool.emplace_back([&]() {
            uint64_t next_seq = 1;
            while (true) {
                uint32_t spins = 0;
                while (work_seq.load(std::memory_order_acquire) < next_seq) {
                    if (++spins > 256) std::this_thread::yield();
                }
                if (stop_pool.load(std::memory_order_relaxed)) return;
                runChunks();
                workers_done.fetch_add(1, std::memory_order_release);
                ++next_seq;
            }
        });
    }

    for (uint32_t lv = 0; lv <= max_lv; ++lv) {
        uint32_t begin = level_offsets[lv];
        uint32_t end   = level_offsets[lv + 1];
        uint32_t count = end - begin;
        if (count == 0) continue;

        if (count < 256) {
            for (uint32_t i = begin; i < end; ++i) {
                customizeSingleArc(topo, metric, level_arcs[i]);
            }
        } else {
            cur_end = end;
            cur_batch = (lv >= topo.level_threshold && count < 4096) ? 16u : 64u;
            cur_idx.store(begin, std::memory_order_relaxed);
            workers_done.store(0, std::memory_order_relaxed);
            work_seq.fetch_add(1, std::memory_order_release);
            runChunks();
            uint32_t spins = 0;
            while (workers_done.load(std::memory_order_acquire) < pool_size) {
                if (++spins > 256) std::this_thread::yield();
            }
        }
    }

    stop_pool.store(true, std::memory_order_relaxed);
    work_seq.fetch_add(1, std::memory_order_release);
    for (auto& th : pool) th.join();
}

void customizeCompactBasic(const CCHTopology& topo, CCHCompactProfileMetric& metric) {
    for (uint32_t a = 0; a < topo.num_arcs; ++a) {
        customizeSingleCompactArc(topo, metric, a);
    }
}

void customizeCompactBasicParallel(const CCHTopology& topo, CCHCompactProfileMetric& metric, uint32_t num_threads) {
    if (topo.num_arcs == 0) return;
    if (num_threads == 0) {
        num_threads = std::max(1u, std::thread::hardware_concurrency());
    }
    if (num_threads <= 1) {
        customizeCompactBasic(topo, metric);
        return;
    }

    ensureCCHLevelSchedule(topo);
    topo.adviseColdSequential();
    uint32_t max_lv = topo.max_level;

    const auto& level_offsets = topo.cached_level_offsets;
    const auto& level_arcs = topo.cached_level_arcs;

    uint32_t pool_size = std::min<uint32_t>(num_threads, 12u);
    std::atomic<uint64_t> work_seq{0};
    std::atomic<bool> stop_pool{false};
    std::atomic<uint32_t> cur_idx{0};
    std::atomic<uint32_t> workers_done{0};
    uint32_t cur_end = 0;
    uint32_t cur_batch = 64;

    auto runChunks = [&]() {
        const uint32_t end_v = cur_end;
        const uint32_t bsz = cur_batch;
        while (true) {
            uint32_t s = cur_idx.fetch_add(bsz, std::memory_order_relaxed);
            if (s >= end_v) break;
            uint32_t e = std::min(end_v, s + bsz);
            for (uint32_t i = s; i < e; ++i) {
                customizeSingleCompactArc(topo, metric, level_arcs[i]);
            }
        }
    };

    std::vector<std::thread> pool;
    pool.reserve(pool_size);
    for (uint32_t w = 0; w < pool_size; ++w) {
        pool.emplace_back([&]() {
            uint64_t next_seq = 1;
            while (true) {
                uint32_t spins = 0;
                while (work_seq.load(std::memory_order_acquire) < next_seq) {
                    if (++spins > 256) std::this_thread::yield();
                }
                if (stop_pool.load(std::memory_order_relaxed)) return;
                runChunks();
                workers_done.fetch_add(1, std::memory_order_release);
                ++next_seq;
            }
        });
    }

    for (uint32_t lv = 0; lv <= max_lv; ++lv) {
        uint32_t begin = level_offsets[lv];
        uint32_t end   = level_offsets[lv + 1];
        uint32_t count = end - begin;
        if (count == 0) continue;

        if (count < 256) {
            for (uint32_t i = begin; i < end; ++i) {
                customizeSingleCompactArc(topo, metric, level_arcs[i]);
            }
        } else {
            cur_end = end;
            cur_batch = (lv >= topo.level_threshold && count < 4096) ? 16u : 64u;
            cur_idx.store(begin, std::memory_order_relaxed);
            workers_done.store(0, std::memory_order_relaxed);
            work_seq.fetch_add(1, std::memory_order_release);
            runChunks();
            uint32_t spins = 0;
            while (workers_done.load(std::memory_order_acquire) < pool_size) {
                if (++spins > 256) std::this_thread::yield();
            }
        }
    }

    stop_pool.store(true, std::memory_order_relaxed);
    work_seq.fetch_add(1, std::memory_order_release);
    for (auto& th : pool) th.join();
}

void customizePerfect(const CCHTopology& topo, CCHMetric& metric, bool prune_redundant_arcs) {
    // Section 7.2 & 7.5: Duyệt top-down theo rank giảm dần của x
    // Với mỗi cung (x, y) (x < y), xét mọi tam giác trung gian và tam giác trên {x, y, z} với z > x.
    // Tức giao hai danh sách láng giềng hướng lên N_u(x) và kề của y (N_d(y) phần > x + N_u(y)):
    //   - Nếu z ∈ N_u(x) ∩ N_d(y) với x < z < y: Intermediate triangle!
    //       mu(x,y) = min(mu(x,y), mu(x,z) + mu(z,y))
    //       md(x,y) = min(md(x,y), md(z,y) + md(x,z))
    //   - Nếu z ∈ N_u(x) ∩ N_u(y) với x < y < z: Upper triangle!
    //       mu(x,y) = min(mu(x,y), mu(x,z) + md(y,z))
    //       md(x,y) = min(md(x,y), mu(y,z) + md(x,z))
    if (topo.num_nodes == 0) return;

    std::vector<uint8_t> remove_u(topo.num_arcs, 0);
    std::vector<uint8_t> remove_d(topo.num_arcs, 0);

    for (uint32_t xi = topo.num_nodes; xi-- > 0;) {
        uint32_t x = xi;
        uint32_t xs = topo.up_offsets[x];
        uint32_t xe = topo.up_offsets[x + 1];

        for (uint32_t a = xs; a < xe; ++a) {
            uint32_t y = topo.up_head[a];

            // 1. Intermediate triangles: z ∈ N_u(x) ∩ N_d(y) (x < z < y)
            uint32_t ix = xs;
            uint32_t iy = topo.down_offsets[y];
            uint32_t ey = topo.down_offsets[y + 1];
            // Bỏ qua phần N_d(y) có tail <= x
            while (iy < ey && topo.down_entries[iy].tail <= x) ++iy;

            while (ix < xe && iy < ey) {
                uint32_t zx = topo.up_head[ix];
                uint32_t zy = topo.down_entries[iy].tail;
                if (zx == zy) {
                    uint32_t arc_xz = ix;
                    uint32_t arc_zy = topo.down_entries[iy].arc_id;
                    uint32_t cand_u = sat_add(metric.mu[arc_xz], metric.mu[arc_zy]);
                    if (cand_u <= metric.mu[a] && cand_u < W_INF) {
                        if (cand_u < metric.mu[a]) {
                            metric.mu[a] = cand_u;
                            metric.mid_u[a] = zx;
                        }
                        if (prune_redundant_arcs) remove_u[a] = 1;
                    }
                    uint32_t cand_d = sat_add(metric.md[arc_zy], metric.md[arc_xz]);
                    if (cand_d <= metric.md[a] && cand_d < W_INF) {
                        if (cand_d < metric.md[a]) {
                            metric.md[a] = cand_d;
                            metric.mid_d[a] = zx;
                        }
                        if (prune_redundant_arcs) remove_d[a] = 1;
                    }
                    ++ix;
                    ++iy;
                } else if (zx < zy) {
                    ++ix;
                } else {
                    ++iy;
                }
            }

            // 2. Upper triangles: z ∈ N_u(x) ∩ N_u(y) (x < y < z)
            ix = xs;
            while (ix < xe && topo.up_head[ix] <= y) ++ix;
            uint32_t iuy = topo.up_offsets[y];
            uint32_t euy = topo.up_offsets[y + 1];

            while (ix < xe && iuy < euy) {
                uint32_t zx = topo.up_head[ix];
                uint32_t zy = topo.up_head[iuy];
                if (zx == zy) {
                    uint32_t arc_xz = ix;
                    uint32_t arc_yz = iuy;
                    uint32_t cand_u = sat_add(metric.mu[arc_xz], metric.md[arc_yz]);
                    if (cand_u <= metric.mu[a] && cand_u < W_INF) {
                        if (cand_u < metric.mu[a]) {
                            metric.mu[a] = cand_u;
                            metric.mid_u[a] = zx;
                        }
                        if (prune_redundant_arcs) remove_u[a] = 1;
                    }
                    uint32_t cand_d = sat_add(metric.mu[arc_yz], metric.md[arc_xz]);
                    if (cand_d <= metric.md[a] && cand_d < W_INF) {
                        if (cand_d < metric.md[a]) {
                            metric.md[a] = cand_d;
                            metric.mid_d[a] = zx;
                        }
                        if (prune_redundant_arcs) remove_d[a] = 1;
                    }
                    ++ix;
                    ++iuy;
                } else if (zx < zy) {
                    ++ix;
                } else {
                    ++iuy;
                }
            }
        }
    }

    if (prune_redundant_arcs) {
        for (uint32_t a = 0; a < topo.num_arcs; ++a) {
            metric.keep_u[a] = remove_u[a] ? 0 : 1;
            metric.keep_d[a] = remove_d[a] ? 0 : 1;
        }
        metric.pruned = true;
    }
}

void unpackCCHSegment(
    const CCHTopology& topo,
    const CCHMetric& metric,
    uint32_t u_rank,
    uint32_t v_rank,
    std::vector<uint32_t>& out_rank_path)
{
    if (u_rank == v_rank) return;

    // Explicit stack tránh tràn stack khi đường đi dài
    std::vector<std::pair<uint32_t, uint32_t>> stk;
    stk.emplace_back(u_rank, v_rank);

    while (!stk.empty()) {
        auto [u, v] = stk.back();
        stk.pop_back();

        uint32_t mid = CCH_NO_NODE;
        if (u < v) {
            uint32_t arc = topo.findArc(u, v);
            if (arc != CCH_NO_ARC) mid = metric.mid_u[arc];
        } else {
            uint32_t arc = topo.findArc(v, u);
            if (arc != CCH_NO_ARC) mid = metric.mid_d[arc];
        }

        if (mid == CCH_NO_NODE) {
            if (out_rank_path.empty() || out_rank_path.back() != v) {
                out_rank_path.push_back(v);
            }
        } else {
            // Đẩy (mid -> v) trước, (u -> mid) sau để pop ra theo đúng thứ tự u -> mid -> v
            stk.emplace_back(mid, v);
            stk.emplace_back(u, mid);
        }
    }
}
