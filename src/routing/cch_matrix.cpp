#include "routing/cch_matrix.h"
#include "routing/cch_serializer.h"
#include "haversine.h"
#include <algorithm>
#include <chrono>
#include <cmath>
#include <limits>
#include <memory>
#include <mutex>
#include <shared_mutex>
#include <thread>
#include <unordered_map>
#include <unordered_set>
#if defined(__linux__) && defined(__GLIBC__)
#include <malloc.h>
#endif

namespace {

inline void trimMatrixHeap() noexcept {
#if defined(__linux__) && defined(__GLIBC__)
    (void)::malloc_trim(0);
#endif
}

constexpr uint32_t DIST_INF = 4000000000u; // 400,000 km (decimeters)
constexpr uint32_t DIST_VISITING = 4000000001u;
constexpr uint32_t DIST_UNSET = std::numeric_limits<uint32_t>::max();

inline uint32_t satAddDistDm(uint32_t a, uint32_t b) {
    if (a >= DIST_INF || b >= DIST_INF) return DIST_INF;
    uint64_t s = static_cast<uint64_t>(a) + static_cast<uint64_t>(b);
    return (s >= DIST_INF) ? DIST_INF : static_cast<uint32_t>(s);
}

inline uint32_t directEdgeDistDm(
    const CCHTopology& topo,
    const CCHEngineContext& ctx,
    uint32_t u_rank,
    uint32_t v_rank)
{
    if (u_rank >= topo.num_nodes || v_rank >= topo.num_nodes) return DIST_INF;
    uint32_t ou = topo.order[u_rank];
    uint32_t ov = topo.order[v_rank];
    const size_t n_coords = ctx.numCoords();
    if (ou >= n_coords || ov >= n_coords) return DIST_INF;
    double d_m = haversine(ctx.nodeLat(ou), ctx.nodeLon(ou), ctx.nodeLat(ov), ctx.nodeLon(ov));
    uint64_t dm = static_cast<uint64_t>(std::llround(std::max(0.0, d_m) * 10.0));
    return (dm >= DIST_INF) ? (DIST_INF - 1) : static_cast<uint32_t>(dm);
}

static uint32_t lookupEdgeWeightDS(
    const CCHTopology& topo,
    const CCHMetric& metric,
    uint32_t old_u,
    uint32_t old_v,
    const CCHEngineContext* ctx = nullptr)
{
    if (old_u >= topo.num_nodes || old_v >= topo.num_nodes || old_u == old_v) return W_INF;
    uint32_t ru = topo.rank[old_u];
    uint32_t rv = topo.rank[old_v];
    const bool is_up = (ru < rv);
    const uint32_t arc = is_up ? topo.findArc(ru, rv) : topo.findArc(rv, ru);
    if (arc == CCH_NO_ARC) return W_INF;
    if (ctx && ctx->has_arc_classes &&
        ctx->arc_class_u.size() == topo.num_arcs && ctx->arc_class_d.size() == topo.num_arcs) {
        const uint8_t c = is_up ? ctx->arc_class_u[arc] : ctx->arc_class_d[arc];
        if (c == CCH_ARC_CLASS_NONE) return W_INF;
    }
    const auto& mid_vec = is_up ? metric.mid_u : metric.mid_d;
    if (arc < mid_vec.size() && mid_vec[arc] != CCH_NO_NODE) return W_INF;
    return is_up ? metric.mu[arc] : metric.md[arc];
}

struct EndpointCand {
    uint32_t node = 0;
    uint32_t off_ds = 0;
    uint32_t off_dm = 0;
};

struct StopCands {
    uint8_t count = 0;
    EndpointCand cands[2];
};

static StopCands buildSourceCands(
    const CCHEngineContext& ctx,
    const CCHMetric& metric,
    const MatrixSnapMeta& s)
{
    StopCands out;
    if (!s.valid || !ctx.topo) return out;
    const CCHTopology& topo = *ctx.topo;
    uint32_t u = s.edge_u;
    uint32_t v = s.edge_v;
    uint32_t w_fwd = lookupEdgeWeightDS(topo, metric, u, v, &ctx);
    uint32_t w_rev = lookupEdgeWeightDS(topo, metric, v, u, &ctx);

    auto dmToNode = [&](uint32_t nid) -> uint32_t {
        if (nid >= ctx.numCoords()) return 0;
        double d_m = haversine(s.proj_lat, s.proj_lon, ctx.nodeLat(nid), ctx.nodeLon(nid));
        return static_cast<uint32_t>(std::llround(std::max(0.0, d_m) * 10.0));
    };

    if (w_rev < W_INF) {
        out.cands[out.count++] = {
            u,
            static_cast<uint32_t>(std::llround(s.t * w_rev)),
            dmToNode(u)
        };
    }
    if (w_fwd < W_INF) {
        out.cands[out.count++] = {
            v,
            static_cast<uint32_t>(std::llround((1.0 - s.t) * w_fwd)),
            dmToNode(v)
        };
    }
    if (out.count == 0) {
        uint32_t fb = (s.t < 0.5) ? u : v;
        out.cands[out.count++] = {fb, 0u, dmToNode(fb)};
    }
    return out;
}

static StopCands buildTargetCands(
    const CCHEngineContext& ctx,
    const CCHMetric& metric,
    const MatrixSnapMeta& s)
{
    StopCands out;
    if (!s.valid || !ctx.topo) return out;
    const CCHTopology& topo = *ctx.topo;
    uint32_t u = s.edge_u;
    uint32_t v = s.edge_v;
    uint32_t w_fwd = lookupEdgeWeightDS(topo, metric, u, v, &ctx);
    uint32_t w_rev = lookupEdgeWeightDS(topo, metric, v, u, &ctx);

    auto dmFromNode = [&](uint32_t nid) -> uint32_t {
        if (nid >= ctx.numCoords()) return 0;
        double d_m = haversine(ctx.nodeLat(nid), ctx.nodeLon(nid), s.proj_lat, s.proj_lon);
        return static_cast<uint32_t>(std::llround(std::max(0.0, d_m) * 10.0));
    };

    if (w_fwd < W_INF) {
        out.cands[out.count++] = {
            u,
            static_cast<uint32_t>(std::llround(s.t * w_fwd)),
            dmFromNode(u)
        };
    }
    if (w_rev < W_INF) {
        out.cands[out.count++] = {
            v,
            static_cast<uint32_t>(std::llround((1.0 - s.t) * w_rev)),
            dmFromNode(v)
        };
    }
    if (out.count == 0) {
        uint32_t fb = (s.t < 0.5) ? u : v;
        out.cands[out.count++] = {fb, 0u, dmFromNode(fb)};
    }
    return out;
}

struct BucketEntry {
    uint32_t target_idx;
    uint32_t primary_w;
    uint32_t time_ds;
    uint32_t dist_dm;
    uint32_t toll_cents;
    uint32_t energy_dm;
};

struct NodeState {
    uint32_t d = W_INF;
    uint32_t time_ds = 0;
    uint32_t dist_dm = 0;
    uint32_t toll_cents = 0;
    uint32_t energy_dm = 0;
};

struct NodeStatePool {
    std::mutex mtx;
    uint32_t current_n = 0;
    std::vector<std::unique_ptr<std::vector<NodeState>>> buffers;

    std::unique_ptr<std::vector<NodeState>> acquire(uint32_t n) {
        std::lock_guard<std::mutex> lk(mtx);
        if (current_n != n) {
            buffers.clear();
            current_n = n;
        }
        if (!buffers.empty()) {
            auto ptr = std::move(buffers.back());
            buffers.pop_back();
            return ptr;
        }
        return std::make_unique<std::vector<NodeState>>(n, NodeState{W_INF, 0u});
    }

    void release(uint32_t n, std::unique_ptr<std::vector<NodeState>> ptr) {
        if (!ptr) return;
        // Không giữ chết buffer 261 MiB trên đồ thị lớn (> 500k đỉnh) để nhường RAM cho bể hồ sơ xe
        if (n > 500000u) return;
        std::lock_guard<std::mutex> lk(mtx);
        if (current_n == n && buffers.size() < 1) {
            buffers.push_back(std::move(ptr));
        }
    }
};

static NodeStatePool g_state_pool;

struct BucketIndexPool {
    std::mutex mtx;
    uint32_t current_n = 0;
    std::vector<std::unique_ptr<std::vector<int32_t>>> buffers;

    std::unique_ptr<std::vector<int32_t>> acquire(uint32_t n) {
        std::lock_guard<std::mutex> lk(mtx);
        if (current_n != n) {
            buffers.clear();
            current_n = n;
        }
        if (!buffers.empty()) {
            auto ptr = std::move(buffers.back());
            buffers.pop_back();
            return ptr;
        }
        return std::make_unique<std::vector<int32_t>>(n, -1);
    }

    void release(uint32_t n, std::unique_ptr<std::vector<int32_t>> ptr) {
        if (!ptr) return;
        if (n > 500000u) return;
        std::lock_guard<std::mutex> lk(mtx);
        if (current_n == n && buffers.size() < 1) {
            buffers.push_back(std::move(ptr));
        }
    }
};

static BucketIndexPool g_bidx_pool;

struct DistFrame {
    uint32_t arc;
    bool is_up;
    uint8_t state;
    uint32_t arc1;
    bool up1;
    uint32_t arc2;
    bool up2;
};

static void resolveArcDist(
    const CCHTopology& topo,
    const CCHMetric& metric,
    const CCHEngineContext& ctx,
    CCHDistanceChannel& ch,
    uint32_t start_arc,
    bool start_up,
    std::vector<DistFrame>& stk)
{
    auto getSlot = [&](uint32_t arc, bool up) -> uint32_t& {
        return up ? ch.dist_u_dm[arc] : ch.dist_d_dm[arc];
    };
    if (getSlot(start_arc, start_up) != DIST_UNSET) return;

    stk.clear();
    stk.push_back({start_arc, start_up, 0, CCH_NO_ARC, false, CCH_NO_ARC, false});
    while (!stk.empty()) {
        DistFrame& top = stk.back();
        uint32_t a = top.arc;
        bool up = top.is_up;
        uint32_t& slot = getSlot(a, up);

        if (top.state == 0) {
            if (slot != DIST_UNSET) {
                stk.pop_back();
                continue;
            }
            uint32_t w = up ? metric.mu[a] : metric.md[a];
            if (w >= W_INF) {
                slot = DIST_INF;
                stk.pop_back();
                continue;
            }

            uint32_t x = topo.up_tail[a];
            uint32_t y = topo.up_head[a];
            uint32_t u = up ? x : y;
            uint32_t v = up ? y : x;
            uint32_t mid = up ? metric.mid_u[a] : metric.mid_d[a];

            if (mid == CCH_NO_NODE || mid == u || mid == v) {
                slot = directEdgeDistDm(topo, ctx, u, v);
                stk.pop_back();
                continue;
            }

            bool up1 = (u < mid);
            uint32_t arc1 = topo.findArc(std::min(u, mid), std::max(u, mid));
            bool up2 = (mid < v);
            uint32_t arc2 = topo.findArc(std::min(mid, v), std::max(mid, v));

            if (arc1 == CCH_NO_ARC || arc2 == CCH_NO_ARC) {
                slot = directEdgeDistDm(topo, ctx, u, v);
                stk.pop_back();
                continue;
            }

            uint32_t v1 = getSlot(arc1, up1);
            uint32_t v2 = getSlot(arc2, up2);
            if (v1 == DIST_VISITING || v2 == DIST_VISITING) {
                slot = directEdgeDistDm(topo, ctx, u, v);
                stk.pop_back();
                continue;
            }

            slot = DIST_VISITING;
            top.state = 1;
            top.arc1 = arc1;
            top.up1 = up1;
            top.arc2 = arc2;
            top.up2 = up2;

            if (v2 == DIST_UNSET) {
                stk.push_back({arc2, up2, 0, CCH_NO_ARC, false, CCH_NO_ARC, false});
            }
            if (v1 == DIST_UNSET) {
                stk.push_back({arc1, up1, 0, CCH_NO_ARC, false, CCH_NO_ARC, false});
            }
        } else {
            uint32_t d1 = getSlot(top.arc1, top.up1);
            uint32_t d2 = getSlot(top.arc2, top.up2);
            if (d1 >= DIST_INF || d2 >= DIST_INF) {
                uint32_t x = topo.up_tail[a];
                uint32_t y = topo.up_head[a];
                uint32_t u = up ? x : y;
                uint32_t v = up ? y : x;
                slot = directEdgeDistDm(topo, ctx, u, v);
            } else {
                slot = satAddDistDm(d1, d2);
            }
            stk.pop_back();
        }
    }
}

static void ensureDistanceChannelForAncestors(
    const CCHEngineContext& ctx,
    const MetricSnapshot& snap,
    const std::vector<uint32_t>& unique_ancestors)
{
    if (!ctx.topo || !snap.metric) return;
    const CCHTopology& topo = *ctx.topo;
    const CCHMetric& metric = *snap.metric;
    const bool use_pruned = metric.pruned;

    std::unique_lock<std::shared_mutex> lk(snap.dist_mtx);
    if (!snap.dist_channel) {
        auto ch = std::make_shared<CCHDistanceChannel>();
        ch->version = snap.version;
        ch->dist_u_dm.assign(topo.num_arcs, DIST_UNSET);
        ch->dist_d_dm.assign(topo.num_arcs, DIST_UNSET);
        snap.dist_channel = std::move(ch);
    }

    CCHDistanceChannel& ch = *snap.dist_channel;
    std::vector<DistFrame> stk;
    stk.reserve(256);

    for (uint32_t cur : unique_ancestors) {
        uint32_t as = topo.up_offsets[cur];
        uint32_t ae = topo.up_offsets[cur + 1];
        for (uint32_t a = as; a < ae; ++a) {
            if ((!use_pruned || metric.keep_u[a]) && metric.mu[a] < W_INF && ch.dist_u_dm[a] == DIST_UNSET) {
                resolveArcDist(topo, metric, ctx, ch, a, true, stk);
            }
            if ((!use_pruned || metric.keep_d[a]) && metric.md[a] < W_INF && ch.dist_d_dm[a] == DIST_UNSET) {
                resolveArcDist(topo, metric, ctx, ch, a, false, stk);
            }
        }
    }
}

// TÃ­nh váº¿t cÃ¢y khá»­ (fwd hoáº·c bwd) cho danh sÃ¡ch Ä‘iá»ƒm (song song nhiá»u luá»“ng).
static std::vector<std::vector<MatrixNodeTraceEntry>> computeStopTraces(
    const CCHEngineContext& ctx,
    const MetricSnapshot& snap,
    const CCHDistanceChannel& dist_ch,
    const std::vector<MatrixSnapMeta>& snaps,
    bool forward,
    uint32_t num_threads)
{
    const size_t K = snaps.size();
    std::vector<std::vector<MatrixNodeTraceEntry>> traces(K);
    if (K == 0 || !ctx.topo || !snap.metric) return traces;

    const CCHTopology& topo = *ctx.topo;
    const CCHMetric& metric = *snap.metric;
    const uint32_t N = topo.num_nodes;
    const bool use_pruned = metric.pruned;

    std::vector<StopCands> cands(K);
    for (size_t i = 0; i < K; ++i) {
        cands[i] = forward
            ? buildSourceCands(ctx, metric, snaps[i])
            : buildTargetCands(ctx, metric, snaps[i]);
    }

    uint32_t hw = std::thread::hardware_concurrency();
    if (hw == 0) hw = 2;
    uint32_t max_threads = (N > 1000000u)
        ? (K <= 512 ? 1u : 2u)
        : std::min<uint32_t>(hw, 8u);
    uint32_t workers = std::max<uint32_t>(1u, std::min<uint32_t>(num_threads, max_threads));
    workers = std::min<uint32_t>(workers, static_cast<uint32_t>(K));

    std::vector<std::unique_ptr<std::vector<NodeState>>> worker_states(workers);
    for (uint32_t w = 0; w < workers; ++w) {
        worker_states[w] = g_state_pool.acquire(N);
    }

    auto runSlice = [&](uint32_t worker_id, size_t r_begin, size_t r_end) {
        auto& st = *worker_states[worker_id];
        std::vector<uint32_t> visited;
        visited.reserve(512);

        for (size_t i = r_begin; i < r_end; ++i) {
            if (!snaps[i].valid) continue;
            const auto& sc = cands[i];
            auto& out_tr = traces[i];
            out_tr.reserve(300);

            for (uint8_t c = 0; c < sc.count; ++c) {
                uint32_t node = sc.cands[c].node;
                if (node >= N) continue;
                uint32_t r0 = topo.rank[node];
                uint32_t off_ds = sc.cands[c].off_ds;
                uint32_t off_dm = sc.cands[c].off_dm;

                st[r0] = {0u, 0u, 0u, 0u, 0u};
                visited.push_back(r0);

                for (uint32_t cur = r0; cur != CCH_NO_NODE; cur = topo.parent[cur]) {
                    uint32_t d = st[cur].d;
                    if (d >= W_INF) continue;

                    uint32_t tot_ds = sat_add(d, off_ds);
                    uint32_t tot_dm = satAddDistDm(st[cur].dist_dm, off_dm);
                    out_tr.push_back({cur, tot_ds, tot_ds, tot_dm, 0u, tot_dm});

                    uint32_t as = topo.up_offsets[cur];
                    uint32_t ae = topo.up_offsets[cur + 1];
                    for (uint32_t a = as; a < ae; ++a) {
                        if (forward) {
                            if (use_pruned && !metric.keep_u[a]) continue;
                        } else {
                            if (use_pruned && !metric.keep_d[a]) continue;
                        }
                        uint32_t w = forward ? metric.mu[a] : metric.md[a];
                        if (w >= W_INF) continue;
                        uint32_t d_dm = forward ? dist_ch.dist_u_dm[a] : dist_ch.dist_d_dm[a];
                        if (d_dm >= DIST_INF) continue;
                        uint32_t nd = sat_add(d, w);
                        if (nd >= W_INF) continue;
                        uint32_t head = topo.up_head[a];
                        if (nd < st[head].d) {
                            if (st[head].d >= W_INF) visited.push_back(head);
                            st[head].d = nd;
                            st[head].dist_dm = satAddDistDm(st[cur].dist_dm, d_dm);
                        }
                    }
                }

                for (uint32_t node_r : visited) {
                    st[node_r] = {W_INF, 0u, 0u, 0u, 0u};
                }
                visited.clear();
            }
        }
    };

    if (workers <= 1) {
        runSlice(0, 0, K);
    } else {
        std::vector<std::thread> threads;
        threads.reserve(workers);
        size_t chunk = (K + workers - 1) / workers;
        for (uint32_t w = 0; w < workers; ++w) {
            size_t b = w * chunk;
            size_t e = std::min(K, b + chunk);
            if (b >= e) break;
            threads.emplace_back(runSlice, w, b, e);
        }
        for (auto& th : threads) th.join();
    }

    for (auto& ws : worker_states) {
        g_state_pool.release(N, std::move(ws));
    }
    return traces;
}

// Giao váº¿t Ä‘Ã£ tÃ­nh sáºµn (0 láº§n duyá»‡t Ä‘á»“ thá»‹!) Ä‘á»ƒ Ä‘iá»n CCHMatrixBlock R x C.
static CCHMatrixBlock intersectTracesBlock(
    const CCHEngineContext& ctx,
    const CCHMetric& metric,
    uint64_t metric_version,
    const std::vector<MatrixSnapMeta>& src_snaps,
    const std::vector<MatrixSnapMeta>& dst_snaps,
    const std::vector<const std::vector<MatrixNodeTraceEntry>*>& fwd_traces,
    const std::vector<const std::vector<MatrixNodeTraceEntry>*>& bwd_traces,
    uint32_t num_threads)
{
    CCHMatrixBlock blk;
    blk.rows = src_snaps.size();
    blk.cols = dst_snaps.size();
    blk.metric_version = metric_version;
    const size_t total_cells = blk.rows * blk.cols;
    blk.time_s.assign(total_cells, -1.0);
    blk.dist_m.assign(total_cells, -1.0);
    blk.reachable.assign(total_cells, 0);

    if (blk.rows == 0 || blk.cols == 0 || !ctx.topo) return blk;
    const CCHTopology& topo = *ctx.topo;
    const uint32_t N = topo.num_nodes;

    // Same-edge lookup
    std::unordered_map<uint64_t, std::vector<size_t>> edge_to_dsts;
    edge_to_dsts.reserve(blk.cols * 2);
    for (size_t j = 0; j < blk.cols; ++j) {
        if (dst_snaps[j].valid) {
            uint64_t ekey = (static_cast<uint64_t>(dst_snaps[j].edge_u) << 32) |
                             static_cast<uint64_t>(dst_snaps[j].edge_v);
            edge_to_dsts[ekey].push_back(j);
        }
    }

    // Dá»±ng bucket CSR tá»« bwd_traces
    auto node_to_bidx_ptr = g_bidx_pool.acquire(N);
    auto& node_to_bidx = *node_to_bidx_ptr;
    std::vector<uint32_t> touched_bidx_nodes;
    touched_bidx_nodes.reserve(blk.cols * 256);
    std::vector<std::vector<BucketEntry>> temp_buckets;
    temp_buckets.reserve(blk.cols * 128);

    for (size_t j = 0; j < blk.cols; ++j) {
        if (!dst_snaps[j].valid || !bwd_traces[j]) continue;
        for (const auto& tr : *bwd_traces[j]) {
            int32_t bi = node_to_bidx[tr.node];
            if (bi < 0) {
                bi = static_cast<int32_t>(temp_buckets.size());
                node_to_bidx[tr.node] = bi;
                touched_bidx_nodes.push_back(tr.node);
                temp_buckets.emplace_back();
            }
            auto& b = temp_buckets[bi];
            if (!b.empty() && b.back().target_idx == static_cast<uint32_t>(j)) {
                if (tr.time_ds < b.back().time_ds) {
                    b.back().time_ds = tr.time_ds;
                    b.back().dist_dm = tr.dist_dm;
                }
            } else {
                b.push_back({static_cast<uint32_t>(j), tr.time_ds, tr.time_ds, tr.dist_dm, 0u, tr.dist_dm});
            }
        }
    }

    const size_t nb = temp_buckets.size();
    std::vector<uint32_t> bucket_offsets(nb + 1, 0);
    size_t total_entries = 0;
    for (size_t b = 0; b < nb; ++b) {
        bucket_offsets[b] = static_cast<uint32_t>(total_entries);
        total_entries += temp_buckets[b].size();
    }
    bucket_offsets[nb] = static_cast<uint32_t>(total_entries);
    std::vector<BucketEntry> bucket_entries;
    bucket_entries.reserve(total_entries);
    for (size_t b = 0; b < nb; ++b) {
        bucket_entries.insert(bucket_entries.end(), temp_buckets[b].begin(), temp_buckets[b].end());
        std::vector<BucketEntry>().swap(temp_buckets[b]);
    }

    uint32_t hw = std::thread::hardware_concurrency();
    if (hw == 0) hw = 2;
    uint32_t max_threads = std::min<uint32_t>(hw, 8u);
    uint32_t workers = std::max<uint32_t>(1u, std::min<uint32_t>(num_threads, max_threads));
    workers = std::min<uint32_t>(workers, static_cast<uint32_t>(blk.rows));

    auto runSlice = [&](size_t r_begin, size_t r_end) {
        std::vector<uint32_t> row_ds(blk.cols, W_INF);
        std::vector<uint32_t> row_dm(blk.cols, 0);

        for (size_t i = r_begin; i < r_end; ++i) {
            if (!src_snaps[i].valid || !fwd_traces[i]) continue;
            std::fill(row_ds.begin(), row_ds.end(), W_INF);
            std::fill(row_dm.begin(), row_dm.end(), 0);

            for (const auto& ftr : *fwd_traces[i]) {
                int32_t bi = node_to_bidx[ftr.node];
                if (bi < 0) continue;
                uint32_t bs = bucket_offsets[bi];
                uint32_t be = bucket_offsets[bi + 1];
                for (uint32_t k = bs; k < be; ++k) {
                    const BucketEntry& ent = bucket_entries[k];
                    uint32_t tot = sat_add(ftr.time_ds, ent.time_ds);
                    if (tot < row_ds[ent.target_idx]) {
                        row_ds[ent.target_idx] = tot;
                        row_dm[ent.target_idx] = satAddDistDm(ftr.dist_dm, ent.dist_dm);
                    }
                }
            }

            // Same-edge exact override
            const auto& ss = src_snaps[i];
            uint64_t ekey = (static_cast<uint64_t>(ss.edge_u) << 32) |
                             static_cast<uint64_t>(ss.edge_v);
            auto it = edge_to_dsts.find(ekey);
            if (it != edge_to_dsts.end()) {
                uint32_t w_fwd = lookupEdgeWeightDS(topo, metric, ss.edge_u, ss.edge_v, &ctx);
                uint32_t w_rev = lookupEdgeWeightDS(topo, metric, ss.edge_v, ss.edge_u, &ctx);
                for (size_t j : it->second) {
                    const auto& ds = dst_snaps[j];
                    if (ss.t <= ds.t && w_fwd < W_INF) {
                        uint32_t seg_w = static_cast<uint32_t>(std::round((ds.t - ss.t) * w_fwd));
                        double dm = haversine(ss.proj_lat, ss.proj_lon, ds.proj_lat, ds.proj_lon);
                        row_ds[j] = seg_w;
                        row_dm[j] = static_cast<uint32_t>(std::llround(std::max(0.0, dm) * 10.0));
                    } else if (ss.t > ds.t && w_rev < W_INF) {
                        uint32_t seg_w = static_cast<uint32_t>(std::round((ss.t - ds.t) * w_rev));
                        double dm = haversine(ss.proj_lat, ss.proj_lon, ds.proj_lat, ds.proj_lon);
                        row_ds[j] = seg_w;
                        row_dm[j] = static_cast<uint32_t>(std::llround(std::max(0.0, dm) * 10.0));
                    }
                }
            }

            size_t base = i * blk.cols;
            for (size_t j = 0; j < blk.cols; ++j) {
                if (row_ds[j] < W_INF && dst_snaps[j].valid) {
                    blk.reachable[base + j] = 1;
                    blk.time_s[base + j] = ds_to_seconds(row_ds[j]);
                    blk.dist_m[base + j] = static_cast<double>(row_dm[j]) / 10.0;
                }
            }
        }
    };

    if (workers <= 1) {
        runSlice(0, blk.rows);
    } else {
        std::vector<std::thread> threads;
        threads.reserve(workers);
        size_t chunk = (blk.rows + workers - 1) / workers;
        for (uint32_t w = 0; w < workers; ++w) {
            size_t b = w * chunk;
            size_t e = std::min(blk.rows, b + chunk);
            if (b >= e) break;
            threads.emplace_back(runSlice, b, e);
        }
        for (auto& th : threads) th.join();
    }

    for (uint32_t node_r : touched_bidx_nodes) {
        node_to_bidx[node_r] = -1;
    }
    g_bidx_pool.release(N, std::move(node_to_bidx_ptr));
    return blk;
}

static void collectUniqueAncestorsForSnaps(
    const CCHEngineContext& ctx,
    const CCHMetric& metric,
    const std::vector<MatrixSnapMeta>& snaps,
    std::unordered_set<uint32_t>& anc_set)
{
    const CCHTopology& topo = *ctx.topo;
    const uint32_t N = topo.num_nodes;
    auto walk = [&](uint32_t node_id) {
        if (node_id >= N) return;
        for (uint32_t cur = topo.rank[node_id]; cur != CCH_NO_NODE; cur = topo.parent[cur]) {
            if (!anc_set.insert(cur).second) break;
        }
    };
    for (const auto& s : snaps) {
        if (!s.valid) continue;
        walk(s.edge_u);
        walk(s.edge_v);
    }
}

} // namespace

std::shared_ptr<const CCHDistanceChannel> getOrBuildDistanceChannel(
    const CCHEngineContext& ctx,
    const MetricSnapshot& snap)
{
    if (!ctx.topo || !snap.metric || !ctx.hasCoordsFor(ctx.topo->num_nodes)) {
        return nullptr;
    }
    const CCHTopology& topo = *ctx.topo;
    const CCHMetric& metric = *snap.metric;

    std::unique_lock<std::shared_mutex> lk(snap.dist_mtx);
    if (!snap.dist_channel) {
        auto ch = std::make_shared<CCHDistanceChannel>();
        ch->version = snap.version;
        ch->dist_u_dm.assign(topo.num_arcs, DIST_UNSET);
        ch->dist_d_dm.assign(topo.num_arcs, DIST_UNSET);
        snap.dist_channel = std::move(ch);
    }
    CCHDistanceChannel& ch = *snap.dist_channel;
    std::vector<DistFrame> stk;
    stk.reserve(256);
    for (uint32_t a = 0; a < topo.num_arcs; ++a) {
        if (ch.dist_u_dm[a] == DIST_UNSET) resolveArcDist(topo, metric, ctx, ch, a, true, stk);
        if (ch.dist_d_dm[a] == DIST_UNSET) resolveArcDist(topo, metric, ctx, ch, a, false, stk);
    }
    return snap.dist_channel;
}

CCHMatrixBlock computeCCHMatrixSnapsBlock(
    const CCHEngineContext& ctx,
    const std::vector<MatrixSnapMeta>& src_snaps,
    const std::vector<MatrixSnapMeta>& dst_snaps,
    uint32_t num_threads,
    bool use_base_metric)
{
    CCHMatrixBlock empty_blk;
    empty_blk.rows = src_snaps.size();
    empty_blk.cols = dst_snaps.size();
    const size_t total = empty_blk.rows * empty_blk.cols;
    empty_blk.time_s.assign(total, -1.0);
    empty_blk.dist_m.assign(total, -1.0);
    empty_blk.reachable.assign(total, 0);

    if (empty_blk.rows == 0 || empty_blk.cols == 0 || !ctx.topo) return empty_blk;
    auto snap = (use_base_metric && ctx.base_snapshot) ? ctx.base_snapshot : ctx.store.acquire();
    if (!snap || !snap->metric || !ctx.hasCoordsFor(ctx.topo->num_nodes)) {
        return empty_blk;
    }

    std::unordered_set<uint32_t> anc_set;
    anc_set.reserve((src_snaps.size() + dst_snaps.size()) * 64);
    collectUniqueAncestorsForSnaps(ctx, *snap->metric, src_snaps, anc_set);
    collectUniqueAncestorsForSnaps(ctx, *snap->metric, dst_snaps, anc_set);
    std::vector<uint32_t> unique_anc(anc_set.begin(), anc_set.end());
    std::sort(unique_anc.begin(), unique_anc.end());

    ensureDistanceChannelForAncestors(ctx, *snap, unique_anc);
    std::shared_lock<std::shared_mutex> dist_lock(snap->dist_mtx);
    const CCHDistanceChannel& dist_ch = *snap->dist_channel;

    auto fwd = computeStopTraces(ctx, *snap, dist_ch, src_snaps, true, num_threads);
    auto bwd = computeStopTraces(ctx, *snap, dist_ch, dst_snaps, false, num_threads);

    std::vector<const std::vector<MatrixNodeTraceEntry>*> fwd_ptrs(fwd.size());
    for (size_t i = 0; i < fwd.size(); ++i) fwd_ptrs[i] = &fwd[i];
    std::vector<const std::vector<MatrixNodeTraceEntry>*> bwd_ptrs(bwd.size());
    for (size_t j = 0; j < bwd.size(); ++j) bwd_ptrs[j] = &bwd[j];

    return intersectTracesBlock(ctx, *snap->metric, snap->version, src_snaps, dst_snaps, fwd_ptrs, bwd_ptrs, num_threads);
}

static std::vector<MatrixSnapMeta> snapMatrixStops(
    const CCHEngineContext& ctx,
    const SnapTree& tree,
    const std::vector<MatrixStopInput>& stops,
    double max_snap_dist_m)
{
    std::vector<MatrixSnapMeta> metas(stops.size());
    for (size_t i = 0; i < stops.size(); ++i) {
        const auto& st = stops[i];
        if (!ctx.isWithinBounds(st.lat, st.lon)) {
            metas[i].valid = false;
            metas[i].error_code = "out_of_bounds";
            continue;
        }
        SnapResult sr = snapNearestCCHCached(tree, ctx, st.lat, st.lon);
        if (!sr.valid || sr.dist_m > max_snap_dist_m) {
            metas[i].valid = false;
            metas[i].error_code = "snap_too_far";
            metas[i].snap_dist_m = sr.valid ? sr.dist_m : -1.0;
            continue;
        }
        metas[i].valid = true;
        metas[i].error_code = "ok";
        metas[i].proj_lat = sr.proj_lat;
        metas[i].proj_lon = sr.proj_lon;
        metas[i].snap_dist_m = sr.dist_m;
        metas[i].edge_u = sr.edge_u;
        metas[i].edge_v = sr.edge_v;
        metas[i].t = sr.t;
    }
    return metas;
}

CCHMatrixResult computeCCHMatrix(
    const CCHEngineContext& ctx,
    const SnapTree& tree,
    const std::vector<MatrixStopInput>& stops,
    uint32_t num_threads,
    double max_snap_dist_m,
    bool use_base_metric)
{
    auto t0 = std::chrono::steady_clock::now();
    CCHMatrixResult res;
    res.n = stops.size();

    auto snap = (use_base_metric && ctx.base_snapshot) ? ctx.base_snapshot : ctx.store.acquire();
    if (!ctx.topo || !snap || !snap->metric || !ctx.hasCoordsFor(ctx.topo->num_nodes)) {
        res.valid = false;
        return res;
    }

    res.stops = snapMatrixStops(ctx, tree, stops, max_snap_dist_m);

    std::unordered_set<uint32_t> anc_set;
    anc_set.reserve(res.stops.size() * 64);
    collectUniqueAncestorsForSnaps(ctx, *snap->metric, res.stops, anc_set);
    std::vector<uint32_t> unique_anc(anc_set.begin(), anc_set.end());
    std::sort(unique_anc.begin(), unique_anc.end());

    ensureDistanceChannelForAncestors(ctx, *snap, unique_anc);
    std::shared_lock<std::shared_mutex> dist_lock(snap->dist_mtx);
    const CCHDistanceChannel& dist_ch = *snap->dist_channel;

    res.fwd_traces = computeStopTraces(ctx, *snap, dist_ch, res.stops, true, num_threads);
    res.bwd_traces = computeStopTraces(ctx, *snap, dist_ch, res.stops, false, num_threads);

    std::vector<const std::vector<MatrixNodeTraceEntry>*> fwd_ptrs(res.n), bwd_ptrs(res.n);
    for (size_t i = 0; i < res.n; ++i) {
        fwd_ptrs[i] = &res.fwd_traces[i];
        bwd_ptrs[i] = &res.bwd_traces[i];
    }

    CCHMatrixBlock blk = intersectTracesBlock(
        ctx, *snap->metric, snap->version, res.stops, res.stops, fwd_ptrs, bwd_ptrs, num_threads);

    res.valid = true;
    res.recomputed_full = true;
    res.metric_version = blk.metric_version;
    res.time_s = std::move(blk.time_s);
    res.dist_m = std::move(blk.dist_m);
    res.reachable = std::move(blk.reachable);
    res.compute_ms = std::chrono::duration<double, std::milli>(
        std::chrono::steady_clock::now() - t0).count();
    return res;
}

namespace {

struct AuxArcVal {
    uint32_t time_ds = 0;
    uint32_t dist_dm = 0;
    uint32_t toll_cents = 0;
    uint32_t energy_dm = 0;
    uint8_t state = 0; // 1 = visiting, 2 = resolved
};

inline uint64_t auxArcKey(uint32_t arc, bool is_up) {
    return (static_cast<uint64_t>(arc) << 1) | (is_up ? 1ULL : 0ULL);
}

static AuxArcVal computeBaseAuxVal(
    const CCHEngineContext& ctx,
    const CCHTopology& topo,
    const CCHMetric& time_metric,
    const CCHMetric* base_met,
    const RoutingVehicleProfile& profile,
    uint32_t arc,
    bool is_up)
{
    AuxArcVal val;
    uint32_t u = topo.up_tail[arc];
    uint32_t v = topo.up_head[arc];
    uint32_t from_r = is_up ? u : v;
    uint32_t to_r   = is_up ? v : u;
    uint32_t dm = directEdgeDistDm(topo, ctx, from_r, to_r);
    if (dm >= DIST_INF) dm = 0u;

    uint32_t t_ds = is_up ? time_metric.mu[arc] : time_metric.md[arc];
    if (t_ds >= W_INF) t_ds = 0u;
    uint32_t b_ds = base_met ? (is_up ? base_met->mu[arc] : base_met->md[arc]) : t_ds;

    uint8_t rc = 3u;
    if (ctx.has_arc_classes && arc < ctx.arc_class_u.size() && arc < ctx.arc_class_d.size()) {
        uint8_t c = is_up ? ctx.arc_class_u[arc] : ctx.arc_class_d[arc];
        if (c < 4u) rc = c;
    }
    double gamma = (rc >= 2u) ? 1.15 : 1.0;
    if (b_ds > 0 && b_ds < W_INF && t_ds > b_ds) {
        double alpha = static_cast<double>(t_ds) / static_cast<double>(b_ds);
        if (alpha > 1.25) gamma *= std::min(1.45, 1.0 + 0.25 * (alpha - 1.25));
    }

    uint32_t tc = 0u;
    if (ctx.has_arc_restrictions) {
        const ArcRestrictionEntry* r = ctx.arc_restrictions.find(arc, is_up);
        if (r && r->gantry_id != GANTRY_NONE && r->gantry_id < profile.gantry_2axle_cents.size()) {
            uint32_t base_c = profile.gantry_2axle_cents[r->gantry_id];
            if (base_c > 0u) {
                double axle_mult = std::max(1.0, static_cast<double>(profile.axles) * 0.5);
                tc = static_cast<uint32_t>(std::llround(static_cast<double>(base_c) * axle_mult));
            }
        }
    }

    val.time_ds = t_ds;
    val.dist_dm = dm;
    val.toll_cents = tc;
    val.energy_dm = static_cast<uint32_t>(std::llround(static_cast<double>(dm) * gamma));
    val.state = 2;
    return val;
}

static uint32_t lookupCompactEdgeWeightDS(
    const CCHTopology& topo,
    const CCHCompactProfileMetric& metric,
    const CCHMetric& time_metric,
    uint32_t old_u,
    uint32_t old_v,
    const CCHEngineContext* ctx = nullptr)
{
    if (lookupEdgeWeightDS(topo, time_metric, old_u, old_v, ctx) >= W_INF) return W_INF;
    uint32_t ru = topo.rank[old_u];
    uint32_t rv = topo.rank[old_v];
    if (ru < rv) {
        uint32_t arc = topo.findArc(ru, rv);
        return (arc != CCH_NO_ARC) ? metric.mu[arc] : W_INF;
    }
    uint32_t arc = topo.findArc(rv, ru);
    return (arc != CCH_NO_ARC) ? metric.md[arc] : W_INF;
}

static inline uint32_t flatAuxArcKey(uint32_t arc, bool is_up) {
    if (arc >= 0x7FFFFFFFu) return FlatAuxArcCache::EMPTY_KEY;
    return (arc << 1u) | (is_up ? 1u : 0u);
}

static AuxArcVal resolveAuxArcSparse(
    const CCHEngineContext& ctx,
    const CCHTopology& topo,
    const CCHCompactProfileMetric& cost_metric,
    const CCHMetric& time_metric,
    const CCHMetric* base_met,
    const RoutingVehicleProfile& profile,
    const FlatAuxArcCache* shared_cache,
    std::unordered_map<uint64_t, AuxArcVal>& aux_map,
    std::vector<uint64_t>& missed_pred_keys,
    uint32_t start_arc,
    bool start_up,
    std::vector<DistFrame>& stk)
{
    const uint32_t start_fkey = flatAuxArcKey(start_arc, start_up);
    if (shared_cache && start_fkey != FlatAuxArcCache::EMPTY_KEY) {
        const auto* s_slot = shared_cache->find(start_fkey);
        if (s_slot) {
            return AuxArcVal{s_slot->time_ds, s_slot->dist_dm, s_slot->toll_cents, s_slot->energy_dm, 2u};
        }
    }
    uint64_t start_key = auxArcKey(start_arc, start_up);
    auto it0 = aux_map.find(start_key);
    if (it0 != aux_map.end() && it0->second.state == 2) return it0->second;

    missed_pred_keys.push_back(start_key);
    stk.clear();
    stk.push_back({start_arc, start_up, 0, CCH_NO_ARC, false, CCH_NO_ARC, false});
    while (!stk.empty()) {
        DistFrame& top = stk.back();
        uint32_t a = top.arc;
        bool up = top.is_up;
        uint64_t key = auxArcKey(a, up);

        if (top.state == 0) {
            auto it = aux_map.find(key);
            if (it != aux_map.end() && it->second.state == 2) {
                stk.pop_back();
                continue;
            }
            const uint32_t fkey = flatAuxArcKey(a, up);
            if (shared_cache && fkey != FlatAuxArcCache::EMPTY_KEY) {
                const auto* s_slot = shared_cache->find(fkey);
                if (s_slot) {
                    aux_map[key] = AuxArcVal{
                        s_slot->time_ds, s_slot->dist_dm, s_slot->toll_cents, s_slot->energy_dm, 2u
                    };
                    stk.pop_back();
                    continue;
                }
            }
            uint32_t w = up ? cost_metric.mu[a] : cost_metric.md[a];
            if (w >= W_INF) {
                AuxArcVal v;
                v.state = 2;
                aux_map[key] = v;
                stk.pop_back();
                continue;
            }
            uint32_t arc1 = CCH_NO_ARC, arc2 = CCH_NO_ARC;
            bool up1 = false, up2 = false;
            if (!findCompactWitness(ctx, topo, cost_metric, time_metric, base_met, profile, a, up, arc1, up1, arc2, up2) ||
                arc1 == CCH_NO_ARC || arc2 == CCH_NO_ARC) {
                aux_map[key] = computeBaseAuxVal(ctx, topo, time_metric, base_met, profile, a, up);
                stk.pop_back();
                continue;
            }
            uint64_t k1 = auxArcKey(arc1, up1), k2 = auxArcKey(arc2, up2);
            auto it1 = aux_map.find(k1), it2 = aux_map.find(k2);
            if ((it1 != aux_map.end() && it1->second.state == 1) ||
                (it2 != aux_map.end() && it2->second.state == 1)) {
                aux_map[key] = computeBaseAuxVal(ctx, topo, time_metric, base_met, profile, a, up);
                stk.pop_back();
                continue;
            }
            aux_map[key].state = 1;
            top.state = 1;
            top.arc1 = arc1; top.up1 = up1;
            top.arc2 = arc2; top.up2 = up2;
            if (it2 == aux_map.end() || it2->second.state == 0) {
                stk.push_back({arc2, up2, 0, CCH_NO_ARC, false, CCH_NO_ARC, false});
            }
            if (it1 == aux_map.end() || it1->second.state == 0) {
                stk.push_back({arc1, up1, 0, CCH_NO_ARC, false, CCH_NO_ARC, false});
            }
        } else {
            const AuxArcVal& v1 = aux_map[auxArcKey(top.arc1, top.up1)];
            const AuxArcVal& v2 = aux_map[auxArcKey(top.arc2, top.up2)];
            AuxArcVal combined;
            combined.time_ds = sat_add(v1.time_ds, v2.time_ds);
            combined.dist_dm = satAddDistDm(v1.dist_dm, v2.dist_dm);
            combined.toll_cents = v1.toll_cents + v2.toll_cents;
            combined.energy_dm = satAddDistDm(v1.energy_dm, v2.energy_dm);
            combined.state = 2;
            aux_map[key] = combined;
            stk.pop_back();
        }
    }
    return aux_map[start_key];
}

struct ProfCand {
    uint32_t node = 0;
    uint32_t cost_off = 0;
    uint32_t time_off = 0;
    uint32_t dist_off = 0;
};

struct ProfStopCands {
    uint8_t count = 0;
    ProfCand cands[2];
};

static ProfStopCands buildProfCands(
    const CCHEngineContext& ctx,
    const CCHTopology& topo,
    const CCHCompactProfileMetric& cost_metric,
    const CCHMetric& time_metric,
    const MatrixSnapMeta& s,
    bool is_source)
{
    ProfStopCands out;
    if (!s.valid) return out;
    uint32_t u = s.edge_u, v = s.edge_v;
    uint32_t cw_fwd = lookupCompactEdgeWeightDS(topo, cost_metric, time_metric, u, v, &ctx);
    uint32_t cw_rev = lookupCompactEdgeWeightDS(topo, cost_metric, time_metric, v, u, &ctx);
    uint32_t tw_fwd = lookupEdgeWeightDS(topo, time_metric, u, v, &ctx);
    uint32_t tw_rev = lookupEdgeWeightDS(topo, time_metric, v, u, &ctx);

    auto dmFn = [&](uint32_t nid) -> uint32_t {
        if (nid >= ctx.numCoords()) return 0u;
        double d_m = haversine(s.proj_lat, s.proj_lon, ctx.nodeLat(nid), ctx.nodeLon(nid));
        return static_cast<uint32_t>(std::llround(std::max(0.0, d_m) * 10.0));
    };

    if (s.t <= 1e-6) {
        out.cands[out.count++] = {u, 0u, 0u, dmFn(u)};
        return out;
    }
    if (s.t >= 1.0 - 1e-6) {
        out.cands[out.count++] = {v, 0u, 0u, dmFn(v)};
        return out;
    }
    if (is_source) {
        if (cw_rev < W_INF) {
            out.cands[out.count++] = {u, static_cast<uint32_t>(std::llround(s.t * cw_rev)),
                                      tw_rev < W_INF ? static_cast<uint32_t>(std::llround(s.t * tw_rev)) : 0u, dmFn(u)};
        }
        if (cw_fwd < W_INF) {
            out.cands[out.count++] = {v, static_cast<uint32_t>(std::llround((1.0 - s.t) * cw_fwd)),
                                      tw_fwd < W_INF ? static_cast<uint32_t>(std::llround((1.0 - s.t) * tw_fwd)) : 0u, dmFn(v)};
        }
    } else {
        if (cw_fwd < W_INF) {
            out.cands[out.count++] = {u, static_cast<uint32_t>(std::llround(s.t * cw_fwd)),
                                      tw_fwd < W_INF ? static_cast<uint32_t>(std::llround(s.t * tw_fwd)) : 0u, dmFn(u)};
        }
        if (cw_rev < W_INF) {
            out.cands[out.count++] = {v, static_cast<uint32_t>(std::llround((1.0 - s.t) * cw_rev)),
                                      tw_rev < W_INF ? static_cast<uint32_t>(std::llround((1.0 - s.t) * tw_rev)) : 0u, dmFn(v)};
        }
    }
    if (out.count == 0) {
        uint32_t fb = (s.t < 0.5) ? u : v;
        out.cands[out.count++] = {fb, 0u, 0u, dmFn(fb)};
    }
    return out;
}

struct ProfTraceNodeState {
    uint32_t d = W_INF;
    uint32_t pred_node = CCH_NO_NODE;
    uint32_t pred_arc = CCH_NO_ARC;
    uint32_t time_ds = 0;
    uint32_t dist_dm = 0;
    uint32_t toll_cents = 0;
    uint32_t energy_dm = 0;
};

// Bảng băm phẳng O(1) nằm gọn trong L2/L3 cache (~448 KB thay cho 261 MiB NodeState toàn đồ thị)
struct CompactTraceStateMap {
    struct Slot {
        uint32_t key = 0;
        uint32_t gen = 0;
        ProfTraceNodeState st;
    };
    std::vector<Slot> table;
    uint32_t mask = 0;
    uint32_t cur_gen = 1;
    uint32_t used = 0;

    void initCap(size_t cap_pow2) {
        table.assign(cap_pow2, Slot{});
        mask = static_cast<uint32_t>(cap_pow2 - 1);
        cur_gen = 1;
        used = 0;
    }

    void reset() {
        if (table.empty()) {
            initCap(16384);
            return;
        }
        ++cur_gen;
        if (cur_gen == 0) {
            for (auto& s : table) s.gen = 0;
            cur_gen = 1;
        }
        used = 0;
    }

    void rehash() {
        std::vector<Slot> old = std::move(table);
        uint32_t old_gen = cur_gen;
        initCap(old.size() * 2);
        for (const auto& s : old) {
            if (s.gen == old_gen) set(s.key, s.st);
        }
    }

    inline const ProfTraceNodeState* find(uint32_t k) const {
        uint32_t idx = (k * 2654435761u) & mask;
        while (table[idx].gen == cur_gen) {
            if (table[idx].key == k) return &table[idx].st;
            idx = (idx + 1) & mask;
        }
        return nullptr;
    }

    inline void set(uint32_t k, const ProfTraceNodeState& val) {
        if ((used + 1) * 2 > table.size()) rehash();
        uint32_t idx = (k * 2654435761u) & mask;
        while (table[idx].gen == cur_gen) {
            if (table[idx].key == k) {
                table[idx].st = val;
                return;
            }
            idx = (idx + 1) & mask;
        }
        table[idx] = Slot{k, cur_gen, val};
        ++used;
    }
};

// Bảng ánh xạ node -> bucket_idx nhỏ gọn trong CPU cache (tránh memset 52 MiB mỗi lần mở rộng 2 điểm mới)
struct CompactBucketIdxMap {
    struct Slot {
        uint32_t key = CCH_NO_NODE;
        int32_t bidx = -1;
    };
    std::vector<Slot> table;
    uint32_t mask = 0;
    uint32_t used = 0;

    explicit CompactBucketIdxMap(size_t hint_entries) {
        size_t cap = 1024;
        while (cap < hint_entries * 2) cap <<= 1;
        table.assign(cap, Slot{});
        mask = static_cast<uint32_t>(cap - 1);
    }

    void rehash() {
        std::vector<Slot> old = std::move(table);
        table.assign(old.size() * 2, Slot{});
        mask = static_cast<uint32_t>(table.size() - 1);
        used = 0;
        for (const auto& s : old) {
            if (s.bidx >= 0) put(s.key, s.bidx);
        }
    }

    inline int32_t get(uint32_t k) const {
        uint32_t idx = (k * 2654435761u) & mask;
        while (table[idx].bidx >= 0) {
            if (table[idx].key == k) return table[idx].bidx;
            idx = (idx + 1) & mask;
        }
        return -1;
    }

    inline void put(uint32_t k, int32_t val) {
        if ((used + 1) * 2 > table.size()) rehash();
        uint32_t idx = (k * 2654435761u) & mask;
        while (table[idx].bidx >= 0) {
            if (table[idx].key == k) {
                table[idx].bidx = val;
                return;
            }
            idx = (idx + 1) & mask;
        }
        table[idx] = Slot{k, val};
        ++used;
    }
};

static std::vector<MatrixSnapMeta> snapProfileMatrixStops(
    const CCHEngineContext& ctx,
    const SnapTree& tree,
    const std::vector<MatrixStopInput>& stops,
    const RoutingVehicleProfile& profile,
    double max_snap_dist_m)
{
    std::vector<MatrixSnapMeta> out(stops.size());
    for (size_t i = 0; i < stops.size(); ++i) {
        const auto& st = stops[i];
        if (!ctx.isWithinBounds(st.lat, st.lon)) {
            out[i].valid = false;
            out[i].error_code = "out_of_bounds";
            continue;
        }
        SnapResult sr = (profile.is_hgv || profile.is_hazmat)
            ? snapNearestCCHForProfile(tree, ctx, profile, st.lat, st.lon)
            : snapNearestCCHCached(tree, ctx, st.lat, st.lon);
        if (!sr.valid || sr.dist_m > max_snap_dist_m) {
            out[i].valid = false;
            out[i].error_code = "snap_too_far";
            out[i].snap_dist_m = sr.valid ? sr.dist_m : -1.0;
            continue;
        }
        out[i].valid = true;
        out[i].error_code = "ok";
        out[i].proj_lat = sr.proj_lat;
        out[i].proj_lon = sr.proj_lon;
        out[i].snap_dist_m = sr.dist_m;
        out[i].edge_u = sr.edge_u;
        out[i].edge_v = sr.edge_v;
        out[i].t = sr.t;
    }
    return out;
}

static void buildProfileTracesForSnaps(
    const CCHEngineContext& ctx,
    const CCHTopology& topo,
    const CCHCompactProfileMetric& cost_metric,
    const CCHMetric& time_metric,
    const CCHMetric* base_met,
    const RoutingVehicleProfile& profile,
    const std::vector<MatrixSnapMeta>& snaps,
    std::vector<std::vector<MatrixNodeTraceEntry>>& out_fwd,
    std::vector<std::vector<MatrixNodeTraceEntry>>& out_bwd,
    uint32_t num_threads = 4)
{
    const size_t K = snaps.size();
    out_fwd.assign(K, {});
    out_bwd.assign(K, {});
    if (K == 0) return;

    // CHỈ giải nén lười (lazy on-demand) cho đúng cung cha thắng cuộc (pred_arc) của từng tổ tiên thực sự dùng tới
    // (~300 cung/điểm dừng thay vì 1.96 triệu cung clique đỉnh!), song song theo lát điểm dừng với 448 KB trạng thái/luồng.
    const uint32_t N = topo.num_nodes;
    uint32_t hw = std::thread::hardware_concurrency();
    if (hw == 0) hw = 4;
    uint32_t max_workers = (N > 1000000u)
        ? ((cost_metric.aux_cache.size() == 0) ? 1u : 2u)
        : std::min<uint32_t>(hw, 8u);
    uint32_t workers = std::max<uint32_t>(1u, std::min<uint32_t>(num_threads > 0 ? num_threads : 4u, max_workers));
    workers = std::min<uint32_t>(workers, static_cast<uint32_t>(K));

    std::vector<std::unordered_map<uint64_t, AuxArcVal>> worker_aux(workers);
    std::vector<std::vector<uint64_t>> worker_missed_preds(workers);

    {
        std::shared_lock<std::shared_mutex> r_lk(cost_metric.aux_mtx);
        const FlatAuxArcCache* shared_ptr = &cost_metric.aux_cache;

        auto runWorker = [&](uint32_t wid, size_t b_idx, size_t e_idx) {
            auto& aux_map = worker_aux[wid];
            auto& missed_preds = worker_missed_preds[wid];
            missed_preds.reserve((e_idx - b_idx) * 128 + 64);
            std::vector<DistFrame> stk;
            stk.reserve(256);
            CompactTraceStateMap st_map;

            auto runDirSlice = [&](bool forward, std::vector<std::vector<MatrixNodeTraceEntry>>& traces) {
                for (size_t i = b_idx; i < e_idx; ++i) {
                    if (!snaps[i].valid) continue;
                    ProfStopCands sc = buildProfCands(ctx, topo, cost_metric, time_metric, snaps[i], forward);
                    auto& out_tr = traces[i];
                    out_tr.reserve(300);
                    for (uint8_t c = 0; c < sc.count; ++c) {
                        uint32_t node = sc.cands[c].node;
                        if (node >= N) continue;
                        uint32_t r0 = topo.rank[node];
                        st_map.reset();
                        st_map.set(r0, ProfTraceNodeState{0u, CCH_NO_NODE, CCH_NO_ARC, 0u, 0u, 0u, 0u});

                        for (uint32_t cur = r0; cur != CCH_NO_NODE; cur = topo.parent[cur]) {
                            const ProfTraceNodeState* cur_ptr = st_map.find(cur);
                            if (!cur_ptr || cur_ptr->d >= W_INF) continue;
                            ProfTraceNodeState cur_st = *cur_ptr;

                            if (cur_st.pred_arc != CCH_NO_ARC && cur_st.pred_node != CCH_NO_NODE) {
                                const AuxArcVal av = resolveAuxArcSparse(
                                    ctx, topo, cost_metric, time_metric, base_met, profile,
                                    shared_ptr, aux_map, missed_preds, cur_st.pred_arc, forward, stk);
                                const ProfTraceNodeState* p_ptr = st_map.find(cur_st.pred_node);
                                if (p_ptr) {
                                    cur_st.time_ds = sat_add(p_ptr->time_ds, av.time_ds);
                                    cur_st.dist_dm = satAddDistDm(p_ptr->dist_dm, av.dist_dm);
                                    cur_st.toll_cents = p_ptr->toll_cents + av.toll_cents;
                                    cur_st.energy_dm = satAddDistDm(p_ptr->energy_dm, av.energy_dm);
                                    st_map.set(cur, cur_st);
                                }
                            }

                            out_tr.push_back({
                                cur,
                                sat_add(cur_st.d, sc.cands[c].cost_off),
                                sat_add(cur_st.time_ds, sc.cands[c].time_off),
                                satAddDistDm(cur_st.dist_dm, sc.cands[c].dist_off),
                                cur_st.toll_cents,
                                satAddDistDm(cur_st.energy_dm, sc.cands[c].dist_off)
                            });

                            uint32_t as = topo.up_offsets[cur], ae = topo.up_offsets[cur + 1];
                            for (uint32_t a = as; a < ae; ++a) {
                                uint32_t w = forward ? cost_metric.mu[a] : cost_metric.md[a];
                                if (w >= W_INF) continue;
                                uint32_t nd = sat_add(cur_st.d, w);
                                if (nd >= W_INF) continue;
                                uint32_t head = topo.up_head[a];
                                const ProfTraceNodeState* head_ptr = st_map.find(head);
                                uint32_t cur_hd = head_ptr ? head_ptr->d : W_INF;
                                if (nd < cur_hd) {
                                    st_map.set(head, ProfTraceNodeState{nd, cur, a, 0u, 0u, 0u, 0u});
                                }
                            }
                        }
                    }
                }
            };

            runDirSlice(true, out_fwd);
            runDirSlice(false, out_bwd);
        };

        if (workers <= 1) {
            runWorker(0, 0, K);
        } else {
            std::vector<std::thread> ths;
            ths.reserve(workers);
            size_t chunk = (K + workers - 1) / workers;
            for (uint32_t w = 0; w < workers; ++w) {
                size_t b = w * chunk;
                size_t e = std::min(K, b + chunk);
                if (b >= e) break;
                ths.emplace_back(runWorker, w, b, e);
            }
            for (auto& th : ths) th.join();
        }
    }

    // Ghi bổ sung vào FlatAuxArcCache dùng chung theo chính sách 2 mức:
    // - Mức 1 (ưu tiên tuyệt đối): toàn bộ các cung cha thắng cuộc (pred_arc) mà cây khử thực sự gọi tới.
    // - Mức 2 (khung đường trục): các cung tắt tầng phân tách cao (level[tail] >= level_threshold);
    //   bỏ qua cung lá tầng thấp (level < level_threshold đã có pre_triangles O(1)) để không bao giờ đẩy rớt pred_arc.
    size_t total_missed_preds = 0;
    for (const auto& mp : worker_missed_preds) {
        total_missed_preds += mp.size();
    }
    if (total_missed_preds > 0) {
        std::unique_lock<std::shared_mutex> w_lk(cost_metric.aux_mtx);
        cost_metric.aux_cache.ensureCap(topo.num_arcs);
        if (cost_metric.aux_cache.size() + std::min<size_t>(total_missed_preds, cost_metric.aux_cache.maxLoad() / 2u) >
            cost_metric.aux_cache.maxLoad()) {
            cost_metric.aux_cache.clear();
        }
        // Pass 1: Ghim 100% các pred_arc thắng cuộc vừa giải nén
        for (uint32_t w = 0; w < workers; ++w) {
            const auto& wm = worker_aux[w];
            for (uint64_t k64 : worker_missed_preds[w]) {
                uint32_t a = static_cast<uint32_t>(k64 >> 1u);
                bool is_up = (k64 & 1ULL) != 0ULL;
                uint32_t fk = flatAuxArcKey(a, is_up);
                if (fk == FlatAuxArcCache::EMPTY_KEY) continue;
                auto it = wm.find(k64);
                if (it != wm.end() && it->second.state == 2u) {
                    cost_metric.aux_cache.insert(fk, CCHCompactAuxEntry{
                        it->second.time_ds,
                        it->second.dist_dm,
                        it->second.toll_cents,
                        it->second.energy_dm
                    });
                }
            }
        }
        // Pass 2: Ghim thêm các cung tắt tầng separator cao (>= level_threshold) cho các truy vấn vùng lân cận
        const size_t trunk_lim = cost_metric.aux_cache.softTrunkLimit();
        for (uint32_t w = 0; w < workers && cost_metric.aux_cache.size() < trunk_lim; ++w) {
            for (const auto& kv : worker_aux[w]) {
                if (cost_metric.aux_cache.size() >= trunk_lim) break;
                if (kv.second.state != 2u) continue;
                uint32_t a = static_cast<uint32_t>(kv.first >> 1u);
                if (a >= topo.num_arcs) continue;
                uint32_t tail = topo.up_tail[a];
                if (tail >= topo.level.size() || topo.level[tail] < topo.level_threshold) continue;
                bool is_up = (kv.first & 1ULL) != 0ULL;
                uint32_t fk = flatAuxArcKey(a, is_up);
                if (fk != FlatAuxArcCache::EMPTY_KEY) {
                    cost_metric.aux_cache.insert(fk, CCHCompactAuxEntry{
                        kv.second.time_ds,
                        kv.second.dist_dm,
                        kv.second.toll_cents,
                        kv.second.energy_dm
                    });
                }
            }
        }
    }
    std::vector<std::unordered_map<uint64_t, AuxArcVal>>().swap(worker_aux);
    std::vector<std::vector<uint64_t>>().swap(worker_missed_preds);
    trimMatrixHeap();
}

static CCHMatrixBlock intersectProfileTracesBlock(
    const CCHTopology& topo,
    const CCHCompactProfileMetric& cost_metric,
    const CCHMetric& time_metric,
    uint64_t metric_version,
    const std::vector<MatrixSnapMeta>& src_snaps,
    const std::vector<MatrixSnapMeta>& dst_snaps,
    const std::vector<const std::vector<MatrixNodeTraceEntry>*>& fwd_ptrs,
    const std::vector<const std::vector<MatrixNodeTraceEntry>*>& bwd_ptrs)
{
    const size_t R = src_snaps.size();
    const size_t C = dst_snaps.size();
    CCHMatrixBlock blk;
    blk.rows = R;
    blk.cols = C;
    blk.metric_version = metric_version;
    const size_t total = R * C;
    blk.time_s.assign(total, -1.0);
    blk.dist_m.assign(total, -1.0);
    blk.toll_usd.assign(total, 0.0);
    blk.energy_dist_m.assign(total, -1.0);
    blk.reachable.assign(total, 0);
    if (R == 0 || C == 0) return blk;

    CompactBucketIdxMap node_to_bidx(C * 64 + 256);
    std::vector<std::vector<BucketEntry>> temp_buckets;
    temp_buckets.reserve(C * 32 + 64);

    for (size_t j = 0; j < C; ++j) {
        if (!dst_snaps[j].valid || !bwd_ptrs[j]) continue;
        for (const auto& tr : *bwd_ptrs[j]) {
            int32_t bi = node_to_bidx.get(tr.node);
            if (bi < 0) {
                bi = static_cast<int32_t>(temp_buckets.size());
                node_to_bidx.put(tr.node, bi);
                temp_buckets.emplace_back();
            }
            auto& b = temp_buckets[bi];
            if (!b.empty() && b.back().target_idx == static_cast<uint32_t>(j)) {
                if (tr.primary_w < b.back().primary_w) {
                    b.back() = {static_cast<uint32_t>(j), tr.primary_w, tr.time_ds, tr.dist_dm, tr.toll_cents, tr.energy_dm};
                }
            } else {
                b.push_back({static_cast<uint32_t>(j), tr.primary_w, tr.time_ds, tr.dist_dm, tr.toll_cents, tr.energy_dm});
            }
        }
    }

    std::unordered_map<uint64_t, std::vector<size_t>> edge_to_dsts;
    for (size_t j = 0; j < C; ++j) {
        if (dst_snaps[j].valid) {
            edge_to_dsts[(static_cast<uint64_t>(dst_snaps[j].edge_u) << 32) | static_cast<uint64_t>(dst_snaps[j].edge_v)].push_back(j);
        }
    }

    std::vector<uint32_t> row_w(C, W_INF), row_t(C, 0), row_d(C, 0), row_toll(C, 0), row_ed(C, 0);
    for (size_t i = 0; i < R; ++i) {
        if (!src_snaps[i].valid || !fwd_ptrs[i]) continue;
        std::fill(row_w.begin(), row_w.end(), W_INF);
        std::fill(row_t.begin(), row_t.end(), 0u);
        std::fill(row_d.begin(), row_d.end(), 0u);
        std::fill(row_toll.begin(), row_toll.end(), 0u);
        std::fill(row_ed.begin(), row_ed.end(), 0u);

        for (const auto& ftr : *fwd_ptrs[i]) {
            int32_t bi = node_to_bidx.get(ftr.node);
            if (bi < 0) continue;
            for (const auto& ent : temp_buckets[bi]) {
                uint32_t tot_w = sat_add(ftr.primary_w, ent.primary_w);
                if (tot_w < row_w[ent.target_idx]) {
                    row_w[ent.target_idx] = tot_w;
                    row_t[ent.target_idx] = sat_add(ftr.time_ds, ent.time_ds);
                    row_d[ent.target_idx] = satAddDistDm(ftr.dist_dm, ent.dist_dm);
                    row_toll[ent.target_idx] = ftr.toll_cents + ent.toll_cents;
                    row_ed[ent.target_idx] = satAddDistDm(ftr.energy_dm, ent.energy_dm);
                }
            }
        }

        const auto& ss = src_snaps[i];
        auto it_same = edge_to_dsts.find((static_cast<uint64_t>(ss.edge_u) << 32) | static_cast<uint64_t>(ss.edge_v));
        if (it_same != edge_to_dsts.end()) {
            uint32_t cw_fwd = lookupCompactEdgeWeightDS(topo, cost_metric, time_metric, ss.edge_u, ss.edge_v);
            uint32_t cw_rev = lookupCompactEdgeWeightDS(topo, cost_metric, time_metric, ss.edge_v, ss.edge_u);
            uint32_t tw_fwd = lookupEdgeWeightDS(topo, time_metric, ss.edge_u, ss.edge_v);
            uint32_t tw_rev = lookupEdgeWeightDS(topo, time_metric, ss.edge_v, ss.edge_u);
            for (size_t j : it_same->second) {
                const auto& ds = dst_snaps[j];
                if (std::abs(ss.t - ds.t) <= 1e-12 && (cw_fwd < W_INF || cw_rev < W_INF)) {
                    row_w[j] = 0u;
                    row_t[j] = 0u;
                    row_d[j] = 0u;
                    row_ed[j] = 0u;
                    row_toll[j] = 0u;
                } else if (ss.t <= ds.t && cw_fwd < W_INF) {
                    double frac = ds.t - ss.t;
                    uint32_t cand_w = static_cast<uint32_t>(std::round(frac * cw_fwd));
                    if (cand_w <= row_w[j]) {
                        row_w[j] = cand_w;
                        row_t[j] = tw_fwd < W_INF ? static_cast<uint32_t>(std::round(frac * tw_fwd)) : 0u;
                        double dm = haversine(ss.proj_lat, ss.proj_lon, ds.proj_lat, ds.proj_lon);
                        uint32_t dm10 = static_cast<uint32_t>(std::llround(std::max(0.0, dm) * 10.0));
                        row_d[j] = dm10;
                        row_ed[j] = dm10;
                        row_toll[j] = 0u;
                    }
                } else if (ss.t > ds.t && cw_rev < W_INF) {
                    double frac = ss.t - ds.t;
                    uint32_t cand_w = static_cast<uint32_t>(std::round(frac * cw_rev));
                    if (cand_w <= row_w[j]) {
                        row_w[j] = cand_w;
                        row_t[j] = tw_rev < W_INF ? static_cast<uint32_t>(std::round(frac * tw_rev)) : 0u;
                        double dm = haversine(ss.proj_lat, ss.proj_lon, ds.proj_lat, ds.proj_lon);
                        uint32_t dm10 = static_cast<uint32_t>(std::llround(std::max(0.0, dm) * 10.0));
                        row_d[j] = dm10;
                        row_ed[j] = dm10;
                        row_toll[j] = 0u;
                    }
                }
            }
        }

        size_t base = i * C;
        for (size_t j = 0; j < C; ++j) {
            if (row_w[j] < W_INF && dst_snaps[j].valid) {
                blk.reachable[base + j] = 1;
                blk.time_s[base + j] = ds_to_seconds(row_t[j]);
                blk.dist_m[base + j] = static_cast<double>(row_d[j]) / 10.0;
                blk.toll_usd[base + j] = static_cast<double>(row_toll[j]) / 100.0;
                blk.energy_dist_m[base + j] = static_cast<double>(row_ed[j]) / 10.0;
            }
        }
    }
    return blk;
}

} // namespace

CCHMatrixResult computeCCHMatrixForProfile(
    const CCHEngineContext& ctx,
    const SnapTree& tree,
    const std::vector<MatrixStopInput>& stops,
    const RoutingVehicleProfile& profile,
    uint32_t num_threads,
    double max_snap_dist_m,
    bool use_base_metric)
{
    auto t0 = std::chrono::steady_clock::now();
    CCHMatrixResult res;
    res.n = stops.size();

    auto snap = (use_base_metric && ctx.base_snapshot) ? ctx.base_snapshot : ctx.store.acquire();
    if (!ctx.topo || !snap || !snap->metric || !ctx.hasCoordsFor(ctx.topo->num_nodes)) {
        res.valid = false;
        return res;
    }

    const CCHTopology& topo = *ctx.topo;
    const CCHMetric& time_metric = *snap->metric;
    const CCHMetric* base_met = (ctx.base_snapshot && ctx.base_snapshot->metric) ? ctx.base_snapshot->metric.get() : nullptr;

    res.stops = snapProfileMatrixStops(ctx, tree, stops, profile, max_snap_dist_m);

    bool cache_hit = false;
    auto cost_metric = acquireCompactProfileMetric(ctx, profile, time_metric, num_threads, &cache_hit);
    if (!cost_metric) {
        res.valid = false;
        return res;
    }

    buildProfileTracesForSnaps(ctx, topo, *cost_metric, time_metric, base_met, profile, res.stops, res.fwd_traces, res.bwd_traces, num_threads);

    std::vector<const std::vector<MatrixNodeTraceEntry>*> fwd_ptrs(res.n), bwd_ptrs(res.n);
    for (size_t i = 0; i < res.n; ++i) {
        fwd_ptrs[i] = &res.fwd_traces[i];
        bwd_ptrs[i] = &res.bwd_traces[i];
    }

    CCHMatrixBlock blk = intersectProfileTracesBlock(
        topo, *cost_metric, time_metric, snap->version, res.stops, res.stops, fwd_ptrs, bwd_ptrs);

    cost_metric.reset();
    trimMatrixHeap();

    res.valid = true;
    res.recomputed_full = true;
    res.profile_cache_hit = cache_hit;
    res.metric_version = snap->version;
    res.time_s = std::move(blk.time_s);
    res.dist_m = std::move(blk.dist_m);
    res.toll_usd = std::move(blk.toll_usd);
    res.energy_dist_m = std::move(blk.energy_dist_m);
    res.reachable = std::move(blk.reachable);
    res.compute_ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t0).count();
    return res;
}

CCHMatrixResult expandCCHMatrixForProfile(
    const CCHEngineContext& ctx,
    const SnapTree& tree,
    const CCHMatrixResult& prev_matrix,
    const std::vector<MatrixStopInput>& new_stops,
    const RoutingVehicleProfile& profile,
    uint32_t num_threads,
    double max_snap_dist_m,
    bool use_base_metric)
{
    auto t0 = std::chrono::steady_clock::now();
    CCHMatrixResult res;

    auto snap = (use_base_metric && ctx.base_snapshot) ? ctx.base_snapshot : ctx.store.acquire();
    if (!ctx.topo || !snap || !snap->metric || !ctx.hasCoordsFor(ctx.topo->num_nodes)) {
        res.valid = false;
        return res;
    }

    const CCHTopology& topo = *ctx.topo;
    const CCHMetric& time_metric = *snap->metric;
    const CCHMetric* base_met = (ctx.base_snapshot && ctx.base_snapshot->metric) ? ctx.base_snapshot->metric.get() : nullptr;

    const size_t N = prev_matrix.n;
    const size_t m = new_stops.size();
    const bool shape_ok = prev_matrix.valid &&
        prev_matrix.stops.size() == N &&
        prev_matrix.time_s.size() == N * N &&
        prev_matrix.dist_m.size() == N * N &&
        prev_matrix.toll_usd.size() == N * N &&
        prev_matrix.energy_dist_m.size() == N * N &&
        prev_matrix.reachable.size() == N * N &&
        prev_matrix.fwd_traces.size() == N &&
        prev_matrix.bwd_traces.size() == N;

    if (shape_ok && prev_matrix.metric_version == snap->version && m == 0) {
        res = prev_matrix;
        res.recomputed_full = false;
        res.profile_cache_hit = isProfileCached(ctx, profile, use_base_metric);
        res.compute_ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t0).count();
        return res;
    }

    std::vector<MatrixSnapMeta> new_metas = snapProfileMatrixStops(ctx, tree, new_stops, profile, max_snap_dist_m);

    bool cache_hit = false;
    auto cost_metric = acquireCompactProfileMetric(ctx, profile, time_metric, num_threads, &cache_hit);
    if (!cost_metric) {
        res.valid = false;
        return res;
    }

    std::vector<MatrixSnapMeta> all_metas;
    const size_t M = (shape_ok ? N : 0) + m;
    all_metas.reserve(M);
    if (shape_ok) {
        all_metas.insert(all_metas.end(), prev_matrix.stops.begin(), prev_matrix.stops.end());
    }
    all_metas.insert(all_metas.end(), new_metas.begin(), new_metas.end());

    // Nếu prev_matrix không hợp lệ hoặc thời tiết vừa đổi metric_version -> tính lại toàn bộ M x M trên phiên bản mới
    if (!shape_ok || prev_matrix.metric_version != snap->version) {
        buildProfileTracesForSnaps(ctx, topo, *cost_metric, time_metric, base_met, profile, all_metas, res.fwd_traces, res.bwd_traces, num_threads);
        std::vector<const std::vector<MatrixNodeTraceEntry>*> fwd_ptrs(M), bwd_ptrs(M);
        for (size_t i = 0; i < M; ++i) {
            fwd_ptrs[i] = &res.fwd_traces[i];
            bwd_ptrs[i] = &res.bwd_traces[i];
        }
        CCHMatrixBlock full_blk = intersectProfileTracesBlock(
            topo, *cost_metric, time_metric, snap->version, all_metas, all_metas, fwd_ptrs, bwd_ptrs);

        res.n = M;
        res.valid = true;
        res.recomputed_full = true;
        res.profile_cache_hit = cache_hit;
        res.metric_version = snap->version;
        res.stops = std::move(all_metas);
        res.time_s = std::move(full_blk.time_s);
        res.dist_m = std::move(full_blk.dist_m);
        res.toll_usd = std::move(full_blk.toll_usd);
        res.energy_dist_m = std::move(full_blk.energy_dist_m);
        res.reachable = std::move(full_blk.reachable);
        res.compute_ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t0).count();
        return res;
    }

    if (m == 0) {
        res = prev_matrix;
        res.recomputed_full = false;
        res.profile_cache_hit = cache_hit;
        res.compute_ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t0).count();
        return res;
    }

    // CHỈ leo đồ thị và giải nén AuxArcVal cho m điểm mới! N điểm cũ dùng nguyên fwd_traces/bwd_traces đã cache.
    std::vector<std::vector<MatrixNodeTraceEntry>> new_fwd, new_bwd;
    buildProfileTracesForSnaps(ctx, topo, *cost_metric, time_metric, base_met, profile, new_metas, new_fwd, new_bwd, num_threads);

    std::vector<const std::vector<MatrixNodeTraceEntry>*> old_fwd_ptrs(N), all_bwd_ptrs(M), new_fwd_ptrs(m), new_bwd_ptrs(m);
    for (size_t i = 0; i < N; ++i) {
        old_fwd_ptrs[i] = &prev_matrix.fwd_traces[i];
        all_bwd_ptrs[i] = &prev_matrix.bwd_traces[i];
    }
    for (size_t i = 0; i < m; ++i) {
        new_fwd_ptrs[i] = &new_fwd[i];
        new_bwd_ptrs[i] = &new_bwd[i];
        all_bwd_ptrs[N + i] = &new_bwd[i];
    }

    // 1) m hàng mới: new_metas -> all_metas
    CCHMatrixBlock new_rows = intersectProfileTracesBlock(
        topo, *cost_metric, time_metric, snap->version, new_metas, all_metas, new_fwd_ptrs, all_bwd_ptrs);
    // 2) m cột mới: prev_matrix.stops -> new_metas
    CCHMatrixBlock new_cols = intersectProfileTracesBlock(
        topo, *cost_metric, time_metric, snap->version, prev_matrix.stops, new_metas, old_fwd_ptrs, new_bwd_ptrs);

    res.n = M;
    res.valid = true;
    res.recomputed_full = false;
    res.profile_cache_hit = cache_hit;
    res.metric_version = snap->version;
    res.stops = std::move(all_metas);
    res.time_s.assign(M * M, -1.0);
    res.dist_m.assign(M * M, -1.0);
    res.toll_usd.assign(M * M, 0.0);
    res.energy_dist_m.assign(M * M, -1.0);
    res.reachable.assign(M * M, 0);

    for (size_t i = 0; i < N; ++i) {
        const size_t dst_row = i * M;
        const size_t prev_row = i * N;
        const size_t col_row = i * m;
        for (size_t j = 0; j < N; ++j) {
            res.time_s[dst_row + j] = prev_matrix.time_s[prev_row + j];
            res.dist_m[dst_row + j] = prev_matrix.dist_m[prev_row + j];
            res.toll_usd[dst_row + j] = prev_matrix.toll_usd[prev_row + j];
            res.energy_dist_m[dst_row + j] = prev_matrix.energy_dist_m[prev_row + j];
            res.reachable[dst_row + j] = prev_matrix.reachable[prev_row + j];
        }
        for (size_t j = 0; j < m; ++j) {
            res.time_s[dst_row + N + j] = new_cols.time_s[col_row + j];
            res.dist_m[dst_row + N + j] = new_cols.dist_m[col_row + j];
            res.toll_usd[dst_row + N + j] = new_cols.toll_usd[col_row + j];
            res.energy_dist_m[dst_row + N + j] = new_cols.energy_dist_m[col_row + j];
            res.reachable[dst_row + N + j] = new_cols.reachable[col_row + j];
        }
    }

    for (size_t i = 0; i < m; ++i) {
        const size_t dst_row = (N + i) * M;
        const size_t new_row = i * M;
        for (size_t j = 0; j < M; ++j) {
            res.time_s[dst_row + j] = new_rows.time_s[new_row + j];
            res.dist_m[dst_row + j] = new_rows.dist_m[new_row + j];
            res.toll_usd[dst_row + j] = new_rows.toll_usd[new_row + j];
            res.energy_dist_m[dst_row + j] = new_rows.energy_dist_m[new_row + j];
            res.reachable[dst_row + j] = new_rows.reachable[new_row + j];
        }
    }

    res.fwd_traces = prev_matrix.fwd_traces;
    res.bwd_traces = prev_matrix.bwd_traces;
    res.fwd_traces.insert(res.fwd_traces.end(), std::make_move_iterator(new_fwd.begin()), std::make_move_iterator(new_fwd.end()));
    res.bwd_traces.insert(res.bwd_traces.end(), std::make_move_iterator(new_bwd.begin()), std::make_move_iterator(new_bwd.end()));

    res.compute_ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t0).count();
    return res;
}

CCHMatrixResult expandCCHMatrix(
    const CCHEngineContext& ctx,
    const SnapTree& tree,
    const CCHMatrixResult& prev_matrix,
    const std::vector<MatrixStopInput>& new_stops,
    uint32_t num_threads,
    double max_snap_dist_m,
    bool use_base_metric)
{
    auto t0 = std::chrono::steady_clock::now();
    CCHMatrixResult res;

    auto snap = (use_base_metric && ctx.base_snapshot) ? ctx.base_snapshot : ctx.store.acquire();
    if (!ctx.topo || !snap || !snap->metric || !ctx.hasCoordsFor(ctx.topo->num_nodes)) {
        res.valid = false;
        return res;
    }

    const size_t N = prev_matrix.n;
    const size_t m = new_stops.size();
    const size_t M = N + m;

    const bool shape_ok = prev_matrix.valid &&
        prev_matrix.stops.size() == N &&
        prev_matrix.time_s.size() == N * N &&
        prev_matrix.dist_m.size() == N * N &&
        prev_matrix.reachable.size() == N * N &&
        prev_matrix.fwd_traces.size() == N &&
        prev_matrix.bwd_traces.size() == N;

    std::vector<MatrixSnapMeta> new_metas = snapMatrixStops(ctx, tree, new_stops, max_snap_dist_m);

    std::vector<MatrixSnapMeta> all_metas;
    all_metas.reserve(M);
    if (shape_ok) {
        all_metas.insert(all_metas.end(), prev_matrix.stops.begin(), prev_matrix.stops.end());
    }
    all_metas.insert(all_metas.end(), new_metas.begin(), new_metas.end());

    // Náº¿u prev_matrix khÃ´ng há»£p lá»‡ hoáº·c metric_version Ä‘Ã£ Ä‘á»•i (vÃ­ dá»¥ mÆ°a/ML Phase 5/7): tÃ­nh láº¡i toÃ n bá»™
    if (!shape_ok || prev_matrix.metric_version != snap->version) {
        std::unordered_set<uint32_t> anc_set;
        anc_set.reserve(all_metas.size() * 64);
        collectUniqueAncestorsForSnaps(ctx, *snap->metric, all_metas, anc_set);
        std::vector<uint32_t> unique_anc(anc_set.begin(), anc_set.end());
        std::sort(unique_anc.begin(), unique_anc.end());

        ensureDistanceChannelForAncestors(ctx, *snap, unique_anc);
        std::shared_lock<std::shared_mutex> dist_lock(snap->dist_mtx);
        const CCHDistanceChannel& dist_ch = *snap->dist_channel;

        res.fwd_traces = computeStopTraces(ctx, *snap, dist_ch, all_metas, true, num_threads);
        res.bwd_traces = computeStopTraces(ctx, *snap, dist_ch, all_metas, false, num_threads);

        std::vector<const std::vector<MatrixNodeTraceEntry>*> fwd_ptrs(M), bwd_ptrs(M);
        for (size_t i = 0; i < M; ++i) {
            fwd_ptrs[i] = &res.fwd_traces[i];
            bwd_ptrs[i] = &res.bwd_traces[i];
        }
        CCHMatrixBlock full_blk = intersectTracesBlock(
            ctx, *snap->metric, snap->version, all_metas, all_metas, fwd_ptrs, bwd_ptrs, num_threads);

        res.n = M;
        res.valid = true;
        res.recomputed_full = true;
        res.metric_version = full_blk.metric_version;
        res.stops = std::move(all_metas);
        res.time_s = std::move(full_blk.time_s);
        res.dist_m = std::move(full_blk.dist_m);
        res.reachable = std::move(full_blk.reachable);
        res.compute_ms = std::chrono::duration<double, std::milli>(
            std::chrono::steady_clock::now() - t0).count();
        return res;
    }

    if (m == 0) {
        res = prev_matrix;
        res.recomputed_full = false;
        res.compute_ms = std::chrono::duration<double, std::milli>(
            std::chrono::steady_clock::now() - t0).count();
        return res;
    }

    // CHá»ˆ Ä‘i Ä‘á»“ thá»‹ cho m Ä‘iá»ƒm má»›i! N Ä‘iá»ƒm cÅ© dÃ¹ng láº¡i fwd_traces/bwd_traces Ä‘Ã£ cache.
    std::unordered_set<uint32_t> anc_set;
    anc_set.reserve(new_metas.size() * 64);
    collectUniqueAncestorsForSnaps(ctx, *snap->metric, new_metas, anc_set);
    std::vector<uint32_t> unique_anc(anc_set.begin(), anc_set.end());
    std::sort(unique_anc.begin(), unique_anc.end());

    ensureDistanceChannelForAncestors(ctx, *snap, unique_anc);
    std::shared_lock<std::shared_mutex> dist_lock(snap->dist_mtx);
    const CCHDistanceChannel& dist_ch = *snap->dist_channel;

    auto new_fwd = computeStopTraces(ctx, *snap, dist_ch, new_metas, true, num_threads);
    auto new_bwd = computeStopTraces(ctx, *snap, dist_ch, new_metas, false, num_threads);

    std::vector<const std::vector<MatrixNodeTraceEntry>*> old_fwd_ptrs(N), all_bwd_ptrs(M), new_fwd_ptrs(m), new_bwd_ptrs(m);
    for (size_t i = 0; i < N; ++i) {
        old_fwd_ptrs[i] = &prev_matrix.fwd_traces[i];
        all_bwd_ptrs[i] = &prev_matrix.bwd_traces[i];
    }
    for (size_t i = 0; i < m; ++i) {
        new_fwd_ptrs[i] = &new_fwd[i];
        new_bwd_ptrs[i] = &new_bwd[i];
        all_bwd_ptrs[N + i] = &new_bwd[i];
    }

    // 1) m hÃ ng má»›i: new_metas -> all_metas (giao váº¿t O(m * 350))
    CCHMatrixBlock new_rows = intersectTracesBlock(
        ctx, *snap->metric, snap->version, new_metas, all_metas, new_fwd_ptrs, all_bwd_ptrs, num_threads);
    // 2) m cá»™t má»›i: old_metas -> new_metas (giao váº¿t O(N * 350), KHÃ”NG Ä‘i Ä‘á»“ thá»‹ cho N Ä‘iá»ƒm cÅ©!)
    CCHMatrixBlock new_cols = intersectTracesBlock(
        ctx, *snap->metric, snap->version, prev_matrix.stops, new_metas, old_fwd_ptrs, new_bwd_ptrs, num_threads);

    res.n = M;
    res.valid = true;
    res.recomputed_full = false;
    res.metric_version = snap->version;
    res.stops = std::move(all_metas);
    res.time_s.assign(M * M, -1.0);
    res.dist_m.assign(M * M, -1.0);
    res.reachable.assign(M * M, 0);

    for (size_t i = 0; i < N; ++i) {
        const size_t dst_row = i * M;
        const size_t prev_row = i * N;
        const size_t col_row = i * m;
        for (size_t j = 0; j < N; ++j) {
            res.time_s[dst_row + j] = prev_matrix.time_s[prev_row + j];
            res.dist_m[dst_row + j] = prev_matrix.dist_m[prev_row + j];
            res.reachable[dst_row + j] = prev_matrix.reachable[prev_row + j];
        }
        for (size_t j = 0; j < m; ++j) {
            res.time_s[dst_row + N + j] = new_cols.time_s[col_row + j];
            res.dist_m[dst_row + N + j] = new_cols.dist_m[col_row + j];
            res.reachable[dst_row + N + j] = new_cols.reachable[col_row + j];
        }
    }

    for (size_t i = 0; i < m; ++i) {
        const size_t dst_row = (N + i) * M;
        const size_t new_row = i * M;
        for (size_t j = 0; j < M; ++j) {
            res.time_s[dst_row + j] = new_rows.time_s[new_row + j];
            res.dist_m[dst_row + j] = new_rows.dist_m[new_row + j];
            res.reachable[dst_row + j] = new_rows.reachable[new_row + j];
        }
    }

    // Báº£o toÃ n trace cache cho láº§n má»Ÿ rá»™ng tiáº¿p theo
    res.fwd_traces = prev_matrix.fwd_traces;
    res.bwd_traces = prev_matrix.bwd_traces;
    res.fwd_traces.insert(res.fwd_traces.end(), std::make_move_iterator(new_fwd.begin()), std::make_move_iterator(new_fwd.end()));
    res.bwd_traces.insert(res.bwd_traces.end(), std::make_move_iterator(new_bwd.begin()), std::make_move_iterator(new_bwd.end()));

    res.compute_ms = std::chrono::duration<double, std::milli>(
        std::chrono::steady_clock::now() - t0).count();
    return res;
}
