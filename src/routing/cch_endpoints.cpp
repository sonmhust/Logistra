#include "routing/cch_endpoints.h"
#include "routing/cch_backend.h"
#include "routing/cch_serializer.h"
#include "haversine.h"
#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <fstream>
#include <list>
#include <memory>
#include <mutex>
#include <thread>
#include <unordered_map>

struct OrigWeatherArc {
    uint32_t arc_id;
    uint32_t cell_id;
    uint32_t base_mu;
    uint32_t base_md;
};

struct WeatherCacheState {
    std::mutex mtx;
    uint64_t topology_id = 0;
    uint32_t grid_cells = 0;
    double grid_cell_deg = 0.0;
    double grid_min_lat = 0.0;
    double grid_min_lon = 0.0;
    std::vector<OrigWeatherArc> orig_arcs;
    std::vector<std::shared_ptr<CCHMetric>> metric_pool;
};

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

    void clear() {
        std::lock_guard<std::mutex> lk(mtx);
        items.clear();
        map.clear();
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

void clearCCHSnapCache()
{
    for (auto& shard : g_cch_snap_shards) {
        shard.clear();
    }
}

uint32_t computeLargestSCC(const CCHTopology& topo,
                           const CCHMetric& metric,
                           std::vector<uint8_t>& out_in_largest_scc)
{
    const uint32_t n = topo.num_nodes;
    out_in_largest_scc.assign(n, 0);
    if (n == 0 || topo.order.size() < n || topo.up_offsets.size() < n + 1) {
        return 0;
    }

    const uint32_t m = topo.num_arcs;
    if (metric.mu.size() < m || metric.md.size() < m) {
        return 0;
    }

    // 1. Đếm bậc ra cho đồ thị có hướng MODE_CAR (cạnh có trọng số < W_INF) trên không gian rank_id
    std::vector<uint32_t> off(n + 1, 0);
    uint64_t dir_edges = 0;
    for (uint32_t r = 0; r < n; ++r) {
        uint32_t beg = topo.up_offsets[r];
        uint32_t end = topo.up_offsets[r + 1];
        for (uint32_t a = beg; a < end; ++a) {
            uint32_t h = topo.up_head[a];
            if (metric.mu[a] < W_INF) {
                ++off[r + 1];
                ++dir_edges;
            }
            if (metric.md[a] < W_INF) {
                ++off[h + 1];
                ++dir_edges;
            }
        }
    }

    if (dir_edges == 0) {
        return 0;
    }

    for (uint32_t i = 1; i <= n; ++i) {
        off[i] += off[i - 1];
    }

    std::vector<uint32_t> cur_pos = off;
    std::vector<uint32_t> adj(dir_edges);
    for (uint32_t r = 0; r < n; ++r) {
        uint32_t beg = topo.up_offsets[r];
        uint32_t end = topo.up_offsets[r + 1];
        for (uint32_t a = beg; a < end; ++a) {
            uint32_t h = topo.up_head[a];
            if (metric.mu[a] < W_INF) {
                adj[cur_pos[r]++] = h;
            }
            if (metric.md[a] < W_INF) {
                adj[cur_pos[h]++] = r;
            }
        }
    }
    std::vector<uint32_t>().swap(cur_pos); // giải phóng sớm

    // 2. Iterative Tarjan's SCC (tránh tràn stack khi đồ thị hàng triệu đỉnh)
    std::vector<uint32_t> dfn(n, 0);
    std::vector<uint32_t> low(n, 0);
    std::vector<uint8_t> on_stack(n, 0);
    std::vector<uint32_t> scc_id(n, CCH_NO_NODE);
    std::vector<uint32_t> tarjan_stack;
    tarjan_stack.reserve(std::min<uint32_t>(n, 65536u));

    struct Frame {
        uint32_t u;
        uint32_t edge_idx;
    };
    std::vector<Frame> frames;
    frames.reserve(std::min<uint32_t>(n, 65536u));

    uint32_t timer = 0;
    uint32_t cur_scc = 0;
    uint32_t best_scc = CCH_NO_NODE;
    uint32_t best_count = 0;

    for (uint32_t start = 0; start < n; ++start) {
        if (dfn[start] != 0) continue;

        dfn[start] = low[start] = ++timer;
        tarjan_stack.push_back(start);
        on_stack[start] = 1;
        frames.push_back({start, off[start]});

        while (!frames.empty()) {
            Frame& f = frames.back();
            uint32_t u = f.u;
            if (f.edge_idx < off[u + 1]) {
                uint32_t v = adj[f.edge_idx++];
                if (dfn[v] == 0) {
                    dfn[v] = low[v] = ++timer;
                    tarjan_stack.push_back(v);
                    on_stack[v] = 1;
                    frames.push_back({v, off[v]});
                } else if (on_stack[v]) {
                    if (dfn[v] < low[u]) low[u] = dfn[v];
                }
            } else {
                frames.pop_back();
                if (!frames.empty()) {
                    uint32_t p = frames.back().u;
                    if (low[u] < low[p]) low[p] = low[u];
                }
                if (low[u] == dfn[u]) {
                    uint32_t count = 0;
                    while (true) {
                        uint32_t w = tarjan_stack.back();
                        tarjan_stack.pop_back();
                        on_stack[w] = 0;
                        scc_id[w] = cur_scc;
                        ++count;
                        if (w == u) break;
                    }
                    if (count > best_count) {
                        best_count = count;
                        best_scc = cur_scc;
                    }
                    ++cur_scc;
                }
            }
        }
    }

    if (best_scc == CCH_NO_NODE || best_count == 0) {
        return 0;
    }

    for (uint32_t r = 0; r < n; ++r) {
        if (scc_id[r] == best_scc) {
            uint32_t old_id = topo.order[r];
            if (old_id < n) {
                out_in_largest_scc[old_id] = 1;
            }
        }
    }
    return best_count;
}

bool saveSCCMask(const std::string& mask_path, uint32_t num_nodes,
                 uint32_t largest_scc_nodes, const std::vector<uint8_t>& mask)
{
    if (mask.size() != num_nodes) return false;
    std::ofstream out(mask_path, std::ios::binary | std::ios::trunc);
    if (!out) return false;

    const uint32_t magic = 0x4D434353u; // "SCCM"
    const uint32_t version = 1u;
    out.write(reinterpret_cast<const char*>(&magic), sizeof(magic));
    out.write(reinterpret_cast<const char*>(&version), sizeof(version));
    out.write(reinterpret_cast<const char*>(&num_nodes), sizeof(num_nodes));
    out.write(reinterpret_cast<const char*>(&largest_scc_nodes), sizeof(largest_scc_nodes));
    if (num_nodes > 0) {
        out.write(reinterpret_cast<const char*>(mask.data()), num_nodes);
    }
    return static_cast<bool>(out);
}

bool loadSCCMask(const std::string& mask_path, uint32_t expected_num_nodes,
                 uint32_t& out_largest_scc_nodes, std::vector<uint8_t>& out_mask)
{
    std::ifstream in(mask_path, std::ios::binary);
    if (!in) return false;

    uint32_t magic = 0, version = 0, file_nodes = 0, largest = 0;
    in.read(reinterpret_cast<char*>(&magic), sizeof(magic));
    in.read(reinterpret_cast<char*>(&version), sizeof(version));
    in.read(reinterpret_cast<char*>(&file_nodes), sizeof(file_nodes));
    in.read(reinterpret_cast<char*>(&largest), sizeof(largest));
    if (!in || magic != 0x4D434353u || version != 1u || file_nodes != expected_num_nodes) {
        return false;
    }

    std::vector<uint8_t> buf(file_nodes, 0);
    if (file_nodes > 0) {
        in.read(reinterpret_cast<char*>(buf.data()), file_nodes);
        if (!in) return false;
    }
    out_largest_scc_nodes = largest;
    out_mask = std::move(buf);
    return true;
}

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
    ctx.base_snapshot = snap;
    ctx.store.publish(std::move(snap));

    clearCCHSnapCache();
    ensureCCHLevelSchedule(*topo);

    // Nạp hoặc tính Iterative Tarjan Largest SCC cho MODE_CAR rồi cache ra scc_mask.bin
    std::string mask_path = "scc_mask.bin";
    size_t slash = topo_path.find_last_of("/\\");
    if (slash != std::string::npos) {
        mask_path = topo_path.substr(0, slash + 1) + "scc_mask.bin";
    }
    if (!loadSCCMask(mask_path, topo->num_nodes, ctx.largest_scc_nodes, ctx.in_largest_scc)) {
        ctx.largest_scc_nodes = computeLargestSCC(*topo, *metric, ctx.in_largest_scc);
        saveSCCMask(mask_path, topo->num_nodes, ctx.largest_scc_nodes, ctx.in_largest_scc);
    }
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

    // Chỉ snap vào cạnh thuộc Largest SCC của MODE_CAR (tránh đảo cô lập, ngõ cụt 1 chiều và footway)
    auto snap_base = ctx.base_snapshot ? ctx.base_snapshot : ctx.store.acquire();
    SnapResult res;
    if (ctx.topo && snap_base && snap_base->metric) {
        const CCHTopology& topo = *ctx.topo;
        const CCHMetric& met = *snap_base->metric;
        const bool use_scc = (ctx.in_largest_scc.size() == topo.num_nodes);
        res = snapNearestCoordsFiltered(tree, ctx.lat, ctx.lon, lat, lon,
            [&](uint32_t u, uint32_t v) -> bool {
                if (use_scc && (u >= topo.num_nodes || v >= topo.num_nodes ||
                                !ctx.in_largest_scc[u] || !ctx.in_largest_scc[v])) {
                    return false;
                }
                return lookupEdgeWeightDS(topo, met, u, v) < W_INF ||
                       lookupEdgeWeightDS(topo, met, v, u) < W_INF;
            });
    } else {
        res = snapNearestCoords(tree, ctx.lat, ctx.lon, lat, lon);
    }

    g_cch_snap_shards[idx].put(key, res);
    return res;
}

CCHRouteResult findShortestPathCCHEndpoints(const CCHEngineContext& ctx,
                                            const SnapResult& snap_from,
                                            const SnapResult& snap_to,
                                            bool use_base_metric)
{
    CCHRouteResult result;
    if (!ctx.topo || !snap_from.valid || !snap_to.valid) return result;

    // Acquire atomic snapshot đúng 1 lần cho toàn bộ truy vấn (P3.1 / P5.4)
    auto snap = use_base_metric && ctx.base_snapshot ? ctx.base_snapshot : ctx.store.acquire();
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

uint64_t applyWeatherGridOverrides(CCHEngineContext& ctx,
                                   const WeatherGrid& grid,
                                   const std::vector<double>& cell_speed_mult,
                                   const std::string& source,
                                   uint32_t num_threads)
{
    if (!ctx.topo || !ctx.base_snapshot || !ctx.base_snapshot->metric) {
        return 0;
    }
    auto cur_snap = ctx.store.acquire();
    uint64_t cur_ver = cur_snap ? cur_snap->version : ctx.base_snapshot->version;
    uint64_t next_ver = cur_ver + 1;
    int64_t unix_ms = std::chrono::duration_cast<std::chrono::milliseconds>(
        std::chrono::system_clock::now().time_since_epoch()).count();

    bool any_modified = false;
    uint32_t n_cells = grid.numCells();
    double chg_min_lat = 90.0, chg_max_lat = -90.0;
    double chg_min_lon = 180.0, chg_max_lon = -180.0;
    if (cell_speed_mult.size() >= n_cells) {
        for (uint32_t cid = 0; cid < n_cells; ++cid) {
            if (std::abs(cell_speed_mult[cid] - 1.0) > 1e-4) {
                any_modified = true;
                WeatherCellBBox b = grid.getCellBBox(cid);
                chg_min_lat = std::min(chg_min_lat, b.min_lat);
                chg_max_lat = std::max(chg_max_lat, b.max_lat);
                chg_min_lon = std::min(chg_min_lon, b.min_lon);
                chg_max_lon = std::max(chg_max_lon, b.max_lon);
            }
        }
    }

    // Nếu mọi ô đều bình thường (1.0) -> khôi phục nhanh từ base_snapshot mà không cần chạy customize
    if (!any_modified) {
        auto dry_snap = std::make_shared<MetricSnapshot>();
        dry_snap->version = next_ver;
        dry_snap->created_unix_ms = unix_ms;
        dry_snap->source = source.empty() ? std::string("base") : source;
        dry_snap->metric = ctx.base_snapshot->metric;
        dry_snap->topology_id = ctx.topology_id;
        dry_snap->customize_ms = 0.0;
        ctx.store.publish(std::move(dry_snap));
        return next_ver;
    }

    auto t0 = std::chrono::steady_clock::now();
    const CCHTopology& topo = *ctx.topo;
    const CCHMetric& base_met = *ctx.base_snapshot->metric;
    uint32_t m = topo.num_arcs;

    uint32_t threads = num_threads == 0 ? std::max(1u, std::thread::hardware_concurrency()) : num_threads;
    threads = std::min<uint32_t>(threads, std::max<uint32_t>(1u, m / 4096u + 1u));

    if (!ctx.weather_cache) {
        ctx.weather_cache = std::make_shared<WeatherCacheState>();
    }
    WeatherCacheState& wc = *ctx.weather_cache;

    std::shared_ptr<CCHMetric> new_metric;
    bool need_build_orig = false;
    {
        std::lock_guard<std::mutex> lk(wc.mtx);
        need_build_orig = (
            wc.topology_id != ctx.topology_id ||
            wc.grid_cells != n_cells ||
            std::abs(wc.grid_cell_deg - grid.cell_size_deg) > 1e-9 ||
            std::abs(wc.grid_min_lat - grid.min_lat) > 1e-9 ||
            std::abs(wc.grid_min_lon - grid.min_lon) > 1e-9 ||
            wc.orig_arcs.empty()
        );
        if (need_build_orig) {
            std::vector<OrigWeatherArc> rebuilt;
            rebuilt.reserve(m / 3 + 1);
            for (uint32_t a = 0; a < m; ++a) {
                bool orig_u = (base_met.mid_u[a] == CCH_NO_NODE && base_met.mu[a] < W_INF);
                bool orig_d = (base_met.mid_d[a] == CCH_NO_NODE && base_met.md[a] < W_INF);
                if (!orig_u && !orig_d) continue;
                uint32_t u_old = topo.order[topo.up_tail[a]];
                uint32_t v_old = topo.order[topo.up_head[a]];
                double mid_lat = 0.5 * (ctx.lat[u_old] + ctx.lat[v_old]);
                double mid_lon = 0.5 * (ctx.lon[u_old] + ctx.lon[v_old]);
                rebuilt.push_back(OrigWeatherArc{
                    a,
                    grid.getCellId(mid_lat, mid_lon),
                    orig_u ? base_met.mu[a] : W_INF,
                    orig_d ? base_met.md[a] : W_INF,
                });
            }
            wc.orig_arcs = std::move(rebuilt);
            wc.topology_id = ctx.topology_id;
            wc.grid_cells = n_cells;
            wc.grid_cell_deg = grid.cell_size_deg;
            wc.grid_min_lat = grid.min_lat;
            wc.grid_min_lon = grid.min_lon;
        }
        for (auto& candidate : wc.metric_pool) {
            if (candidate && candidate.use_count() == 1 && candidate->num_arcs == m) {
                new_metric = candidate;
                break;
            }
        }
        if (!new_metric) {
            new_metric = std::make_shared<CCHMetric>();
            if (wc.metric_pool.size() < 3) {
                wc.metric_pool.push_back(new_metric);
            }
        }
    }

    if (new_metric->mu.size() != m) {
        new_metric->num_arcs = m;
        new_metric->mu.resize(m);
        new_metric->md.resize(m);
        new_metric->mid_u.resize(m);
        new_metric->mid_d.resize(m);
        new_metric->keep_u.clear();
        new_metric->keep_d.clear();
    }
    new_metric->pruned = false;
    new_metric->version = next_ver;

    // Bảng scale nhanh cho từng cell (tính sẵn clamp để không gọi std::abs/min/max trên từng cạnh)
    std::vector<double> cell_mult_fast(n_cells, 1.0);
    std::vector<uint8_t> cell_is_closed(n_cells, 0);
    std::vector<uint8_t> cell_is_scaled(n_cells, 0);
    for (uint32_t cid = 0; cid < n_cells; ++cid) {
        double sp = (cid < cell_speed_mult.size()) ? cell_speed_mult[cid] : 1.0;
        if (sp <= 0.0) {
            cell_is_closed[cid] = 1;
        } else if (std::abs(sp - 1.0) > 1e-4) {
            cell_is_scaled[cid] = 1;
            cell_mult_fast[cid] = std::max(0.2, std::min(1.5, sp));
        }
    }

    const std::vector<OrigWeatherArc>& orig_arcs = wc.orig_arcs;
    uint32_t n_orig = static_cast<uint32_t>(orig_arcs.size());

    auto reset_worker = [&](uint32_t t_idx) {
        uint32_t chunk_m = (m + threads - 1) / threads;
        uint32_t mb = t_idx * chunk_m;
        if (mb < m) {
            uint32_t me = std::min<uint32_t>(m, mb + chunk_m);
            std::fill(new_metric->mu.begin() + mb, new_metric->mu.begin() + me, W_INF);
            std::fill(new_metric->md.begin() + mb, new_metric->md.begin() + me, W_INF);
            std::fill(new_metric->mid_u.begin() + mb, new_metric->mid_u.begin() + me, CCH_NO_NODE);
            std::fill(new_metric->mid_d.begin() + mb, new_metric->mid_d.begin() + me, CCH_NO_NODE);
        }
    };

    if (threads <= 1) {
        reset_worker(0);
    } else {
        std::vector<std::thread> pool;
        pool.reserve(threads);
        for (uint32_t t = 0; t < threads; ++t) pool.emplace_back(reset_worker, t);
        for (auto& th : pool) th.join();
    }

    auto scale_worker = [&](uint32_t beg, uint32_t end) {
        for (uint32_t i = beg; i < end; ++i) {
            const OrigWeatherArc& oa = orig_arcs[i];
            uint32_t cid = oa.cell_id;
            if (cid < n_cells && cell_is_closed[cid]) continue;

            if (cid < n_cells && cell_is_scaled[cid]) {
                double inv_sp = 1.0 / cell_mult_fast[cid];
                auto scaleW = [&](uint32_t w) -> uint32_t {
                    double nw = std::round(static_cast<double>(w) * inv_sp);
                    if (nw < 1.0) nw = 1.0;
                    if (nw >= static_cast<double>(W_INF)) nw = static_cast<double>(W_INF - 1);
                    return static_cast<uint32_t>(nw);
                };
                if (oa.base_mu < W_INF) new_metric->mu[oa.arc_id] = scaleW(oa.base_mu);
                if (oa.base_md < W_INF) new_metric->md[oa.arc_id] = scaleW(oa.base_md);
            } else {
                if (oa.base_mu < W_INF) new_metric->mu[oa.arc_id] = oa.base_mu;
                if (oa.base_md < W_INF) new_metric->md[oa.arc_id] = oa.base_md;
            }
        }
    };

    if (threads <= 1) {
        scale_worker(0, n_orig);
    } else {
        std::vector<std::thread> pool;
        pool.reserve(threads);
        uint32_t chunk = (n_orig + threads - 1) / threads;
        for (uint32_t t = 0; t < threads; ++t) {
            uint32_t beg = t * chunk;
            if (beg >= n_orig) break;
            uint32_t end = std::min<uint32_t>(n_orig, beg + chunk);
            pool.emplace_back(scale_worker, beg, end);
        }
        for (auto& th : pool) th.join();
    }

    customizeBasicParallel(topo, *new_metric, threads);
    double cust_ms = std::chrono::duration<double, std::milli>(
        std::chrono::steady_clock::now() - t0).count();

    auto snap = std::make_shared<MetricSnapshot>();
    snap->version = next_ver;
    snap->created_unix_ms = unix_ms;
    snap->source = source.empty() ? std::string("weather") : source;
    snap->metric = std::move(new_metric);
    snap->topology_id = ctx.topology_id;
    snap->customize_ms = cust_ms;
    ctx.store.publish(std::move(snap));
    return next_ver;
}
