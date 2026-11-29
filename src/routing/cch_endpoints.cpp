#include "routing/cch_endpoints.h"
#include "routing/cch_backend.h"
#include "routing/cch_serializer.h"
#include "haversine.h"
#include <algorithm>
#include <array>
#include <chrono>
#include <cmath>
#include <list>
#include <mutex>
#include <unordered_map>

namespace {

// Sharded LRU Snap Cache riêng cho CCH (thread-safe, 16 shards × 64 entries)
struct CCHSnapKey {
    int32_t qlat, qlon;
    bool operator==(const CCHSnapKey& o) const { return qlat == o.qlat && qlon == o.qlon; }
};
struct CCHSnapHash {
    size_t operator()(const CCHSnapKey& k) const {
        return (static_cast<size_t>(static_cast<uint32_t>(k.qlat)) * 73856093u)
             ^ (static_cast<size_t>(static_cast<uint32_t>(k.qlon)) * 19349663u);
    }
};
struct CCHSnapShard {
    static constexpr size_t CAP = 64;
    std::mutex mtx;
    std::list<std::pair<CCHSnapKey, SnapResult>> items;
    std::unordered_map<CCHSnapKey, std::list<std::pair<CCHSnapKey, SnapResult>>::iterator, CCHSnapHash> map;

    bool get(const CCHSnapKey& k, SnapResult& out) {
        std::lock_guard<std::mutex> lk(mtx);
        auto it = map.find(k);
        if (it == map.end()) return false;
        items.splice(items.begin(), items, it->second);
        out = it->second->second;
        return true;
    }

    void put(const CCHSnapKey& k, const SnapResult& val) {
        std::lock_guard<std::mutex> lk(mtx);
        auto it = map.find(k);
        if (it != map.end()) {
            it->second->second = val;
            items.splice(items.begin(), items, it->second);
            return;
        }
        if (items.size() >= CAP) {
            map.erase(items.back().first);
            items.pop_back();
        }
        items.emplace_front(k, val);
        map[k] = items.begin();
    }
};

static constexpr size_t CCH_SNAP_SHARDS = 16;
static std::array<CCHSnapShard, CCH_SNAP_SHARDS> g_cch_snap_shards;

// Tra cứu chi phí cạnh trực tiếp (old_u -> old_v) trong CCHMetric
static uint32_t lookupEdgeWeightDS(const CCHTopology& topo, const CCHMetric& metric,
                                   uint32_t old_u, uint32_t old_v)
{
    if (old_u >= topo.num_nodes || old_v >= topo.num_nodes || old_u == old_v) return W_INF;
    uint32_t ru = topo.rank[old_u];
    uint32_t rv = topo.rank[old_v];
    if (ru < rv) {
        uint32_t arc = topo.findArc(ru, rv);
        return (arc != CCH_NO_ARC) ? metric.mu[arc] : W_INF;
    } else {
        uint32_t arc = topo.findArc(rv, ru);
        return (arc != CCH_NO_ARC) ? metric.md[arc] : W_INF;
    }
}

} // namespace

bool loadCCHContext(CCHEngineContext& ctx,
                    const std::string& topo_path,
                    const std::string& metric_path)
{
    auto topo = std::make_shared<CCHTopology>();
    std::vector<double> lat_r, lon_r;
    if (!loadCCHTopology(*topo, lat_r, lon_r, topo_path)) {
        return false;
    }

    auto metric = std::make_shared<CCHMetric>();
    if (!loadCCHMetric(*metric, metric_path)) {
        return false;
    }

    ctx.topo = topo;
    ctx.lat.resize(topo->num_nodes);
    ctx.lon.resize(topo->num_nodes);

    double sum_lat = 0.0, sum_lon = 0.0;
    double min_la = 90.0, max_la = -90.0;
    double min_lo = 180.0, max_lo = -180.0;
    for (uint32_t r = 0; r < topo->num_nodes; ++r) {
        uint32_t old_id = topo->order[r];
        double la = lat_r[r];
        double lo = lon_r[r];
        ctx.lat[old_id] = la;
        ctx.lon[old_id] = lo;
        sum_lat += la;
        sum_lon += lo;
        if (la < min_la) min_la = la;
        if (la > max_la) max_la = la;
        if (lo < min_lo) min_lo = lo;
        if (lo > max_lo) max_lo = lo;
    }
    if (topo->num_nodes > 0) {
        ctx.center_lat = sum_lat / static_cast<double>(topo->num_nodes);
        ctx.center_lon = sum_lon / static_cast<double>(topo->num_nodes);
        ctx.min_lat = min_la;
        ctx.max_lat = max_la;
        ctx.min_lon = min_lo;
        ctx.max_lon = max_lo;
    }

    auto snap = std::make_shared<MetricSnapshot>();
    snap->version = metric->version;
    snap->created_unix_ms = std::chrono::duration_cast<std::chrono::milliseconds>(
        std::chrono::system_clock::now().time_since_epoch()).count();
    snap->source = "base";
    snap->metric = metric;
    snap->topology_id = ctx.topology_id;
    ctx.store.publish(std::move(snap));
    return true;
}

SnapResult snapNearestCCHCached(const SnapTree& tree,
                                const CCHEngineContext& ctx,
                                double lat, double lon)
{
    CCHSnapKey key{
        static_cast<int32_t>(std::lround(lat * 100000.0)),
        static_cast<int32_t>(std::lround(lon * 100000.0))
    };
    size_t idx = CCHSnapHash{}(key) & (CCH_SNAP_SHARDS - 1);
    SnapResult cached;
    if (g_cch_snap_shards[idx].get(key, cached)) {
        return cached;
    }
    SnapResult res = snapNearestCoords(tree, ctx.lat, ctx.lon, lat, lon);
    g_cch_snap_shards[idx].put(key, res);
    return res;
}

CCHRouteResult findShortestPathCCHEndpoints(const CCHEngineContext& ctx,
                                            const SnapResult& snap_from,
                                            const SnapResult& snap_to)
{
    CCHRouteResult result;
    if (!ctx.topo || !snap_from.valid || !snap_to.valid) return result;

    // Acquire atomic snapshot đúng 1 lần cho toàn bộ truy vấn (P3.1)
    auto snap = ctx.store.acquire();
    if (!snap || !snap->metric) return result;
    result.metric_version = snap->version;

    const CCHTopology& topo = *ctx.topo;
    const CCHMetric& metric = *snap->metric;

    uint32_t u_s = snap_from.edge_u, v_s = snap_from.edge_v;
    uint32_t u_t = snap_to.edge_u,   v_t = snap_to.edge_v;
    double t_s = snap_from.t;
    double t_t = snap_to.t;

    uint32_t w_s_fwd = lookupEdgeWeightDS(topo, metric, u_s, v_s);
    uint32_t w_s_rev = lookupEdgeWeightDS(topo, metric, v_s, u_s);
    uint32_t w_t_fwd = lookupEdgeWeightDS(topo, metric, u_t, v_t);
    uint32_t w_t_rev = lookupEdgeWeightDS(topo, metric, v_t, u_t);

    // 1. Trường hợp cùng cạnh (same edge)
    if (u_s == u_t && v_s == v_t) {
        if (t_s <= t_t && w_s_fwd < W_INF) {
            uint32_t seg_w = static_cast<uint32_t>(std::round((t_t - t_s) * w_s_fwd));
            result.valid = true;
            result.time_s = ds_to_seconds(seg_w);
            result.distance_m = haversine(snap_from.proj_lat, snap_from.proj_lon,
                                          snap_to.proj_lat, snap_to.proj_lon);
            result.path_coords = {{snap_from.proj_lat, snap_from.proj_lon},
                                  {snap_to.proj_lat, snap_to.proj_lon}};
            result.path_nodes = {u_s, v_s};
            return result;
        }
        if (t_s > t_t && w_s_rev < W_INF) {
            uint32_t seg_w = static_cast<uint32_t>(std::round((t_s - t_t) * w_s_rev));
            result.valid = true;
            result.time_s = ds_to_seconds(seg_w);
            result.distance_m = haversine(snap_from.proj_lat, snap_from.proj_lon,
                                          snap_to.proj_lat, snap_to.proj_lon);
            result.path_coords = {{snap_from.proj_lat, snap_from.proj_lon},
                                  {snap_to.proj_lat, snap_to.proj_lon}};
            result.path_nodes = {v_s, u_s};
            return result;
        }
    }

    // 2. Tính offset 2 đầu mút
    struct Cand { uint32_t node; uint32_t off; };
    std::vector<Cand> sources, targets;

    if (w_s_rev < W_INF) sources.push_back({u_s, static_cast<uint32_t>(std::round(t_s * w_s_rev))});
    if (w_s_fwd < W_INF) sources.push_back({v_s, static_cast<uint32_t>(std::round((1.0 - t_s) * w_s_fwd))});
    if (sources.empty()) sources.push_back({(t_s < 0.5 ? u_s : v_s), 0u});

    if (w_t_fwd < W_INF) targets.push_back({u_t, static_cast<uint32_t>(std::round(t_t * w_t_fwd))});
    if (w_t_rev < W_INF) targets.push_back({v_t, static_cast<uint32_t>(std::round((1.0 - t_t) * w_t_rev))});
    if (targets.empty()) targets.push_back({(t_t < 0.5 ? u_t : v_t), 0u});

    CchBackend cch(ctx.topo, snap->metric);
    uint32_t best_total_ds = W_INF;
    BackendRouteResult best_core;

    for (const auto& s : sources) {
        for (const auto& t : targets) {
            BackendRouteResult r = cch.route_nodes(s.node, t.node);
            if (!r.valid) continue;
            uint32_t total = sat_add(sat_add(s.off, r.dist_ds), t.off);
            if (total < best_total_ds) {
                best_total_ds = total;
                best_core = std::move(r);
            }
        }
    }

    if (!best_core.valid) return result;

    result.valid = true;
    result.time_s = ds_to_seconds(best_total_ds);
    result.path_nodes = std::move(best_core.path_nodes);

    result.path_coords.reserve(result.path_nodes.size() + 2);
    result.path_coords.push_back({snap_from.proj_lat, snap_from.proj_lon});
    for (uint32_t nid : result.path_nodes) {
        result.path_coords.push_back({ctx.lat[nid], ctx.lon[nid]});
    }
    result.path_coords.push_back({snap_to.proj_lat, snap_to.proj_lon});

    double dist_m = 0.0;
    for (size_t i = 1; i < result.path_coords.size(); ++i) {
        dist_m += haversine(result.path_coords[i - 1].first, result.path_coords[i - 1].second,
                            result.path_coords[i].first,     result.path_coords[i].second);
    }
    result.distance_m = dist_m;
    return result;
}
