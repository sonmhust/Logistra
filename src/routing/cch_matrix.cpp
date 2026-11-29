#include "routing/cch_matrix.h"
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

namespace {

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
    const std::vector<double>& lat,
    const std::vector<double>& lon,
    uint32_t u_rank,
    uint32_t v_rank)
{
    if (u_rank >= topo.num_nodes || v_rank >= topo.num_nodes) return DIST_INF;
    uint32_t ou = topo.order[u_rank];
    uint32_t ov = topo.order[v_rank];
    if (ou >= lat.size() || ov >= lat.size()) return DIST_INF;
    double d_m = haversine(lat[ou], lon[ou], lat[ov], lon[ov]);
    uint64_t dm = static_cast<uint64_t>(std::llround(std::max(0.0, d_m) * 10.0));
    return (dm >= DIST_INF) ? (DIST_INF - 1) : static_cast<uint32_t>(dm);
}

static uint32_t lookupEdgeWeightDS(
    const CCHTopology& topo,
    const CCHMetric& metric,
    uint32_t old_u,
    uint32_t old_v)
{
    if (old_u >= topo.num_nodes || old_v >= topo.num_nodes || old_u == old_v) return W_INF;
    uint32_t ru = topo.rank[old_u];
    uint32_t rv = topo.rank[old_v];
    if (ru < rv) {
        uint32_t arc = topo.findArc(ru, rv);
        return (arc != CCH_NO_ARC) ? metric.mu[arc] : W_INF;
    }
    uint32_t arc = topo.findArc(rv, ru);
    return (arc != CCH_NO_ARC) ? metric.md[arc] : W_INF;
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
    uint32_t w_fwd = lookupEdgeWeightDS(topo, metric, u, v);
    uint32_t w_rev = lookupEdgeWeightDS(topo, metric, v, u);

    auto dmToNode = [&](uint32_t nid) -> uint32_t {
        if (nid >= ctx.lat.size()) return 0;
        double d_m = haversine(s.proj_lat, s.proj_lon, ctx.lat[nid], ctx.lon[nid]);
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
    uint32_t w_fwd = lookupEdgeWeightDS(topo, metric, u, v);
    uint32_t w_rev = lookupEdgeWeightDS(topo, metric, v, u);

    auto dmFromNode = [&](uint32_t nid) -> uint32_t {
        if (nid >= ctx.lat.size()) return 0;
        double d_m = haversine(ctx.lat[nid], ctx.lon[nid], s.proj_lat, s.proj_lon);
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
    uint32_t time_ds;
    uint32_t dist_dm;
};

struct NodeState {
    uint32_t d = W_INF;
    uint32_t dist_dm = 0;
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
        std::lock_guard<std::mutex> lk(mtx);
        if (current_n == n && buffers.size() < 6) {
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
        std::lock_guard<std::mutex> lk(mtx);
        if (current_n == n && buffers.size() < 2) {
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
    const std::vector<double>& lat,
    const std::vector<double>& lon,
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
                slot = directEdgeDistDm(topo, lat, lon, u, v);
                stk.pop_back();
                continue;
            }

            bool up1 = (u < mid);
            uint32_t arc1 = topo.findArc(std::min(u, mid), std::max(u, mid));
            bool up2 = (mid < v);
            uint32_t arc2 = topo.findArc(std::min(mid, v), std::max(mid, v));

            if (arc1 == CCH_NO_ARC || arc2 == CCH_NO_ARC) {
                slot = directEdgeDistDm(topo, lat, lon, u, v);
                stk.pop_back();
                continue;
            }

            uint32_t v1 = getSlot(arc1, up1);
            uint32_t v2 = getSlot(arc2, up2);
            if (v1 == DIST_VISITING || v2 == DIST_VISITING) {
                slot = directEdgeDistDm(topo, lat, lon, u, v);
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
                slot = directEdgeDistDm(topo, lat, lon, u, v);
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
                resolveArcDist(topo, metric, ctx.lat, ctx.lon, ch, a, true, stk);
            }
            if ((!use_pruned || metric.keep_d[a]) && metric.md[a] < W_INF && ch.dist_d_dm[a] == DIST_UNSET) {
                resolveArcDist(topo, metric, ctx.lat, ctx.lon, ch, a, false, stk);
            }
        }
    }
}

// Tính vết cây khử (fwd hoặc bwd) cho danh sách điểm (song song nhiều luồng).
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
    uint32_t max_threads = std::min<uint32_t>(hw, 8u);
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

                st[r0] = {0u, 0u};
                visited.push_back(r0);

                for (uint32_t cur = r0; cur != CCH_NO_NODE; cur = topo.parent[cur]) {
                    uint32_t d = st[cur].d;
                    if (d >= W_INF) continue;

                    uint32_t tot_ds = sat_add(d, off_ds);
                    uint32_t tot_dm = satAddDistDm(st[cur].dist_dm, off_dm);
                    out_tr.push_back({cur, tot_ds, tot_dm});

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
                    st[node_r] = {W_INF, 0u};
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

// Giao vết đã tính sẵn (0 lần duyệt đồ thị!) để điền CCHMatrixBlock R x C.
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

    // Dựng bucket CSR từ bwd_traces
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
                b.push_back({static_cast<uint32_t>(j), tr.time_ds, tr.dist_dm});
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
                uint32_t w_fwd = lookupEdgeWeightDS(topo, metric, ss.edge_u, ss.edge_v);
                uint32_t w_rev = lookupEdgeWeightDS(topo, metric, ss.edge_v, ss.edge_u);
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
    if (!ctx.topo || !snap.metric || ctx.lat.size() < ctx.topo->num_nodes || ctx.lon.size() < ctx.topo->num_nodes) {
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
        if (ch.dist_u_dm[a] == DIST_UNSET) resolveArcDist(topo, metric, ctx.lat, ctx.lon, ch, a, true, stk);
        if (ch.dist_d_dm[a] == DIST_UNSET) resolveArcDist(topo, metric, ctx.lat, ctx.lon, ch, a, false, stk);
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
    if (!snap || !snap->metric || ctx.lat.size() < ctx.topo->num_nodes || ctx.lon.size() < ctx.topo->num_nodes) {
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
    if (!ctx.topo || !snap || !snap->metric || ctx.lat.size() < ctx.topo->num_nodes || ctx.lon.size() < ctx.topo->num_nodes) {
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
    if (!ctx.topo || !snap || !snap->metric || ctx.lat.size() < ctx.topo->num_nodes || ctx.lon.size() < ctx.topo->num_nodes) {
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

    // Nếu prev_matrix không hợp lệ hoặc metric_version đã đổi (ví dụ mưa/ML Phase 5/7): tính lại toàn bộ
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

    // CHỈ đi đồ thị cho m điểm mới! N điểm cũ dùng lại fwd_traces/bwd_traces đã cache.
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

    // 1) m hàng mới: new_metas -> all_metas (giao vết O(m * 350))
    CCHMatrixBlock new_rows = intersectTracesBlock(
        ctx, *snap->metric, snap->version, new_metas, all_metas, new_fwd_ptrs, all_bwd_ptrs, num_threads);
    // 2) m cột mới: old_metas -> new_metas (giao vết O(N * 350), KHÔNG đi đồ thị cho N điểm cũ!)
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

    // Bảo toàn trace cache cho lần mở rộng tiếp theo
    res.fwd_traces = prev_matrix.fwd_traces;
    res.bwd_traces = prev_matrix.bwd_traces;
    res.fwd_traces.insert(res.fwd_traces.end(), std::make_move_iterator(new_fwd.begin()), std::make_move_iterator(new_fwd.end()));
    res.bwd_traces.insert(res.bwd_traces.end(), std::make_move_iterator(new_bwd.begin()), std::make_move_iterator(new_bwd.end()));

    res.compute_ms = std::chrono::duration<double, std::milli>(
        std::chrono::steady_clock::now() - t0).count();
    return res;
}
