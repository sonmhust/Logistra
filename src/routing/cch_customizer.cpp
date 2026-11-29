#include "routing/cch_metric.h"
#include <algorithm>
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

} // namespace

void customizeBasic(const CCHTopology& topo, CCHMetric& metric) {
    for (uint32_t a = 0; a < topo.num_arcs; ++a) {
        customizeSingleArc(topo, metric, a);
    }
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

    // Gom các cung theo level[x] (Section 7.4: các cung cùng level độc lập nhau hoàn toàn)
    uint32_t max_lv = topo.max_level;
    std::vector<uint32_t> level_offsets(max_lv + 2, 0);
    for (uint32_t a = 0; a < topo.num_arcs; ++a) {
        level_offsets[topo.level[topo.up_tail[a]] + 1]++;
    }
    for (uint32_t lv = 1; lv <= max_lv + 1; ++lv) {
        level_offsets[lv] += level_offsets[lv - 1];
    }

    std::vector<uint32_t> level_arcs(topo.num_arcs);
    std::vector<uint32_t> cur = level_offsets;
    for (uint32_t a = 0; a < topo.num_arcs; ++a) {
        uint32_t lv = topo.level[topo.up_tail[a]];
        level_arcs[cur[lv]++] = a;
    }

    for (uint32_t lv = 0; lv <= max_lv; ++lv) {
        uint32_t begin = level_offsets[lv];
        uint32_t end   = level_offsets[lv + 1];
        uint32_t count = end - begin;
        if (count == 0) continue;

        if (count < 2048) {
            for (uint32_t i = begin; i < end; ++i) {
                customizeSingleArc(topo, metric, level_arcs[i]);
            }
        } else {
            uint32_t n_thr = std::min(num_threads, count / 1024);
            std::vector<std::thread> workers;
            workers.reserve(n_thr);
            uint32_t chunk = (count + n_thr - 1) / n_thr;
            for (uint32_t t = 0; t < n_thr; ++t) {
                uint32_t s = begin + t * chunk;
                uint32_t e = std::min(end, s + chunk);
                if (s >= e) break;
                workers.emplace_back([&, s, e]() {
                    for (uint32_t i = s; i < e; ++i) {
                        customizeSingleArc(topo, metric, level_arcs[i]);
                    }
                });
            }
            for (auto& w : workers) w.join();
        }
    }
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
