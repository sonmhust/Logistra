#include "routing/cch_endpoints.h"
#include "routing/cch_backend.h"
#include "routing/cch_serializer.h"
#include "haversine.h"
#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <list>
#include <memory>
#include <mutex>
#include <thread>
#include <unordered_map>
#include <unordered_set>
#include <cstring>
#ifdef __linux__
#include <fcntl.h>
#include <unistd.h>
#if defined(__GLIBC__)
#include <malloc.h>
#endif
#endif

namespace {
inline void trimProcessHeap() {
#if defined(__linux__) && defined(__GLIBC__)
    (void)::malloc_trim(0);
#endif
}
} // namespace

struct OrigWeatherArc {
    uint32_t arc_id;
    uint32_t cell_id;
    uint32_t base_mu;
    uint32_t base_md;
    float dist_m;
    uint8_t class_u;
    uint8_t class_d;
};

struct ProfileFreqMeta {
    uint64_t base_key = 0;
    RoutingVehicleProfile profile;
    uint64_t hit_count = 0;
    uint32_t active_units = 1;
    uint64_t last_access_seq = 0;

    uint64_t score() const {
        return hit_count * 10ULL + static_cast<uint64_t>(active_units);
    }
};

struct CachedCompactProfileEntry {
    uint64_t full_key = 0;
    uint64_t base_key = 0;
    uint64_t weather_version = 0;
    std::shared_ptr<const CCHCompactProfileMetric> metric;
};

struct WeatherCacheState {
    std::mutex mtx;
    std::mutex reload_mtx;
    std::mutex profile_mtx;
    std::mutex customize_mtx;
    std::condition_variable build_cv;
    std::unordered_set<uint64_t> building_keys;

    uint64_t topology_id = 0;
    uint32_t grid_cells = 0;
    double grid_cell_deg = 0.0;
    double grid_min_lat = 0.0;
    double grid_min_lon = 0.0;
    bool has_arc_classes = false;
    std::shared_ptr<const std::vector<OrigWeatherArc>> orig_arcs;

    // Bể RAM Aging-LFU cho CCHCompactProfileMetric (406.5 MiB / hồ sơ, không ghi đĩa)
    size_t max_ram_profiles = 3;
    uint64_t access_seq = 0;
    std::unordered_map<uint64_t, ProfileFreqMeta> freq_table;
    std::vector<CachedCompactProfileEntry> ram_profiles;

    uint64_t stat_hits = 0;
    uint64_t stat_misses = 0;
    uint64_t stat_scratch_runs = 0;
    uint64_t stat_evictions = 0;
    uint64_t stat_warm_refreshes = 0;
};

namespace {

static bool isOrigArcCacheEnabled() noexcept {
    const char* env = std::getenv("ROUTING_CACHE_ORIG_ARCS");
    if (!env || env[0] == '\0') return true;
    return !(env[0] == '0' || env[0] == 'f' || env[0] == 'F' || env[0] == 'n' || env[0] == 'N');
}

static WeatherCacheState& ensureWeatherCache(const CCHEngineContext& ctx) {
    static std::mutex g_wc_init_mtx;
    std::lock_guard<std::mutex> lk(g_wc_init_mtx);
    if (!ctx.weather_cache) {
        auto wc_ptr = std::make_shared<WeatherCacheState>();
        if (const char* env_slots = std::getenv("ROUTING_MAX_RAM_PROFILES")) {
            if (*env_slots != '\0') {
                char* endp = nullptr;
                unsigned long parsed = std::strtoul(env_slots, &endp, 10);
                if (endp != env_slots) {
                    if (parsed > 16UL) parsed = 16UL;
                    wc_ptr->max_ram_profiles = static_cast<size_t>(parsed);
                }
            }
        }
        ctx.weather_cache = std::move(wc_ptr);
    }
    return *ctx.weather_cache;
}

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

// Tra cứu chi phí cạnh gốc trực tiếp (old_u -> old_v) trong CCHMetric.
// Nếu cung trên CCH chỉ là cung tắt qua đỉnh trung gian (mid != CCH_NO_NODE) hoặc không thuộc lớp đường gốc,
// trả về W_INF để không bao giờ cho phép đi ngược chiều trên đường một chiều.
static uint32_t lookupEdgeWeightDS(const CCHTopology& topo, const CCHMetric& metric,
                                   uint32_t old_u, uint32_t old_v,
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

static uint32_t lookupCompactEdgeWeightDS(const CCHTopology& topo,
                                          const CCHCompactProfileMetric& metric,
                                          const CCHMetric& time_metric,
                                          uint32_t old_u, uint32_t old_v,
                                          const CCHEngineContext* ctx = nullptr,
                                          const RoutingVehicleProfile* profile = nullptr)
{
    if (lookupEdgeWeightDS(topo, time_metric, old_u, old_v, ctx) >= W_INF) return W_INF;
    if (ctx && profile && !isEdgeAllowedForProfile(*ctx, old_u, old_v, *profile)) return W_INF;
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

static std::shared_ptr<const CCHCompactProfileMetric> acquireCompactProfileMetricInternal(
    const CCHEngineContext& ctx,
    const RoutingVehicleProfile& profile,
    const CCHMetric& time_metric,
    uint32_t num_threads,
    bool* out_cache_hit,
    bool is_warm_refresh);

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

uint32_t computeLargestSCC(const CCHTopology& topo,
                           const CCHMetric& metric,
                           VecOrSpan<uint8_t>& out_in_largest_scc)
{
    std::vector<uint8_t> vec;
    uint32_t cnt = computeLargestSCC(topo, metric, vec);
    out_in_largest_scc = std::move(vec);
    return cnt;
}

bool saveSCCMask(const std::string& mask_path, uint32_t num_nodes,
                 uint32_t largest_scc_nodes, const VecOrSpan<uint8_t>& mask)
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

bool loadSCCMaskMapped(const std::string& mask_path, uint32_t expected_num_nodes,
                       uint32_t& out_largest_scc_nodes, VecOrSpan<uint8_t>& out_mask)
{
    static constexpr size_t SCC_HDR_BYTES = 16;
    if (isRoutingMmapEnabled()) {
        auto mf = MappedFile::openReadOnly(mask_path);
        if (!mf || mf->size() != SCC_HDR_BYTES + static_cast<size_t>(expected_num_nodes)) {
            return false;
        }
        uint32_t magic = 0, version = 0, file_nodes = 0, largest = 0;
        std::memcpy(&magic,      mf->data() + 0,  4);
        std::memcpy(&version,    mf->data() + 4,  4);
        std::memcpy(&file_nodes, mf->data() + 8,  4);
        std::memcpy(&largest,    mf->data() + 12, 4);
        if (magic != 0x4D434353u || version != 1u || file_nodes != expected_num_nodes) {
            return false;
        }
        VecOrSpan<uint8_t> mapped;
        if (!mapped.bindMapped(mf, mf->data() + SCC_HDR_BYTES, expected_num_nodes)) {
            return false;
        }
        out_largest_scc_nodes = largest;
        out_mask = std::move(mapped);
        return true;
    }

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
    if (in.peek() != std::char_traits<char>::eof()) {
        return false;
    }
    out_largest_scc_nodes = largest;
    out_mask = std::move(buf);
    return true;
}

bool loadSCCMask(const std::string& mask_path, uint32_t expected_num_nodes,
                 uint32_t& out_largest_scc_nodes, std::vector<uint8_t>& out_mask)
{
    VecOrSpan<uint8_t> sp;
    if (!loadSCCMaskMapped(mask_path, expected_num_nodes, out_largest_scc_nodes, sp)) {
        return false;
    }
    out_mask = sp.toVector();
    return true;
}

bool setCCHArcClasses(CCHEngineContext& ctx,
                      const std::vector<uint8_t>& class_u,
                      const std::vector<uint8_t>& class_d)
{
    if (!ctx.topo) {
        ctx.arc_class_error = "topology not loaded";
        ctx.has_arc_classes = false;
        return false;
    }
    uint32_t m = ctx.topo->num_arcs;
    if (class_u.size() != m || class_d.size() != m) {
        ctx.arc_class_error = "arc class vector size mismatch";
        ctx.has_arc_classes = false;
        return false;
    }
    for (uint32_t a = 0; a < m; ++a) {
        uint8_t u = class_u[a], d = class_d[a];
        if ((u >= 4u && u != CCH_ARC_CLASS_NONE) || (d >= 4u && d != CCH_ARC_CLASS_NONE)) {
            ctx.arc_class_error = "invalid road_class code at arc " + std::to_string(a);
            ctx.has_arc_classes = false;
            return false;
        }
    }
    ctx.arc_class_u = class_u;
    ctx.arc_class_d = class_d;
    ctx.has_arc_classes = true;
    ctx.arc_class_error.clear();
    if (ctx.weather_cache) {
        std::lock_guard<std::mutex> lk(ctx.weather_cache->mtx);
        ctx.weather_cache->orig_arcs.reset();
    }
    return true;
}

bool loadCCHArcClassesContext(CCHEngineContext& ctx,
                              const std::string& arc_class_path)
{
    if (!ctx.topo) {
        ctx.arc_class_error = "topology not loaded";
        ctx.has_arc_classes = false;
        return false;
    }
    VecOrSpan<uint8_t> cu, cd;
    std::string err;
    if (!loadCCHArcClassesMapped(*ctx.topo, cu, cd, arc_class_path, &err)) {
        ctx.arc_class_u.clear();
        ctx.arc_class_d.clear();
        ctx.has_arc_classes = false;
        ctx.arc_class_error = err;
        std::cerr << "[loadCCHContext] Rejected arc class file '" << arc_class_path
                  << "': " << err << "\n";
        return false;
    }
    ctx.arc_class_u = std::move(cu);
    ctx.arc_class_d = std::move(cd);
    ctx.has_arc_classes = true;
    ctx.arc_class_error.clear();
    if (ctx.weather_cache) {
        std::lock_guard<std::mutex> lk(ctx.weather_cache->mtx);
        ctx.weather_cache->orig_arcs.reset();
    }
    return true;
}

bool loadCCHContext(CCHEngineContext& ctx,
                    const std::string& topo_path,
                    const std::string& metric_path,
                    const std::string& arc_class_path,
                    const std::string& arc_restr_path)
{
    auto topo = std::make_shared<CCHTopology>();
    VecOrSpan<LatLonPair> loaded_coords;
    double bounds6[6] = {0.0, 0.0, 0.0, 0.0, 0.0, 0.0};
    if (!loadCCHTopologyMapped(*topo, loaded_coords, bounds6, topo_path, nullptr)) {
        return false;
    }

    auto metric = std::make_shared<CCHMetric>();
    if (!loadCCHMetricMapped(*metric, metric_path)) {
        return false;
    }
    if (metric->num_arcs != topo->num_arcs) {
        std::cerr << "[loadCCHContext] Metric num_arcs (" << metric->num_arcs
                  << ") != topology num_arcs (" << topo->num_arcs << ")\n";
        return false;
    }

    // Kiểm tra và nạp cch_arc_class.bin TRƯỚC khi thay đổi ctx để nếu file lỗi thì từ chối an toàn
    std::string resolved_ac_path = arc_class_path;
    bool explicit_ac = !arc_class_path.empty();
    if (!explicit_ac) {
        std::string cand = "cch_arc_class.bin";
        size_t slash_ac = topo_path.find_last_of("/\\");
        if (slash_ac != std::string::npos) {
            cand = topo_path.substr(0, slash_ac + 1) + "cch_arc_class.bin";
        }
        if (std::filesystem::exists(cand)) {
            resolved_ac_path = cand;
        }
    }

    VecOrSpan<uint8_t> loaded_cu, loaded_cd;
    bool loaded_has_ac = false;
    if (!resolved_ac_path.empty()) {
        std::string err;
        if (!loadCCHArcClassesMapped(*topo, loaded_cu, loaded_cd, resolved_ac_path, &err)) {
            ctx.arc_class_error = err;
            ctx.has_arc_classes = false;
            std::cerr << "[loadCCHContext] Rejected arc class file '" << resolved_ac_path
                      << "': " << err << "\n";
            return false;
        }
        loaded_has_ac = true;
    }

    // Kiểm tra và nạp cch_arc_restrictions.bin (nếu có)
    std::string resolved_ar_path = arc_restr_path;
    if (resolved_ar_path.empty()) {
        std::string cand = "cch_arc_restrictions.bin";
        size_t slash_ar = topo_path.find_last_of("/\\");
        if (slash_ar != std::string::npos) {
            cand = topo_path.substr(0, slash_ar + 1) + "cch_arc_restrictions.bin";
        }
        if (std::filesystem::exists(cand)) {
            resolved_ar_path = cand;
        }
    }

    CCHArcRestrictions loaded_restr;
    bool loaded_has_ar = false;
    if (!resolved_ar_path.empty()) {
        std::string err;
        if (!loadCCHArcRestrictions(*topo, loaded_restr, resolved_ar_path, &err)) {
            ctx.arc_restrictions_error = err;
            ctx.has_arc_restrictions = false;
            std::cerr << "[loadCCHContext] Rejected arc restrictions file '" << resolved_ar_path
                      << "': " << err << "\n";
            return false;
        }
        loaded_has_ar = true;
    }

    ctx.topo = topo;
    ctx.arc_class_u = std::move(loaded_cu);
    ctx.arc_class_d = std::move(loaded_cd);
    ctx.has_arc_classes = loaded_has_ac;
    ctx.arc_class_error.clear();
    ctx.arc_restrictions = std::move(loaded_restr);
    ctx.has_arc_restrictions = loaded_has_ar;
    ctx.arc_restrictions_error.clear();
    if (ctx.weather_cache) {
        std::lock_guard<std::mutex> lk(ctx.weather_cache->mtx);
        ctx.weather_cache->orig_arcs.reset();
    }
    ctx.coords = std::move(loaded_coords);
    ctx.lat.clear();
    ctx.lat.shrink_to_fit();
    ctx.lon.clear();
    ctx.lon.shrink_to_fit();
    if (topo->num_nodes > 0) {
        ctx.center_lat = bounds6[0];
        ctx.center_lon = bounds6[1];
        ctx.min_lat    = bounds6[2];
        ctx.max_lat    = bounds6[3];
        ctx.min_lon    = bounds6[4];
        ctx.max_lon    = bounds6[5];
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

    (void)ensureWeatherCache(ctx);
    clearCCHSnapCache();
    ensureCCHLevelSchedule(*topo);

    // Nạp hoặc tính Iterative Tarjan Largest SCC cho MODE_CAR rồi cache ra scc_mask.bin
    std::string mask_path = "scc_mask.bin";
    size_t slash = topo_path.find_last_of("/\\");
    if (slash != std::string::npos) {
        mask_path = topo_path.substr(0, slash + 1) + "scc_mask.bin";
    }
    if (!loadSCCMaskMapped(mask_path, topo->num_nodes, ctx.largest_scc_nodes, ctx.in_largest_scc)) {
        ctx.largest_scc_nodes = computeLargestSCC(*topo, *metric, ctx.in_largest_scc);
        if (saveSCCMask(mask_path, topo->num_nodes, ctx.largest_scc_nodes, ctx.in_largest_scc)) {
            (void)loadSCCMaskMapped(mask_path, topo->num_nodes, ctx.largest_scc_nodes, ctx.in_largest_scc);
        }
    }
    topo->releaseColdPages();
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
    auto snap_base = (ctx.base_snapshot && ctx.base_snapshot->metric && !ctx.base_snapshot->metric->pages_evicted)
        ? ctx.base_snapshot
        : ctx.store.acquire();
    SnapResult res;
    if (ctx.topo && snap_base && snap_base->metric) {
        const CCHTopology& topo = *ctx.topo;
        const CCHMetric& met = *snap_base->metric;
        const bool use_scc = (ctx.in_largest_scc.size() == topo.num_nodes);
        auto filter_fn = [&](uint32_t u, uint32_t v) -> bool {
            if (use_scc && (u >= topo.num_nodes || v >= topo.num_nodes ||
                            !ctx.in_largest_scc[u] || !ctx.in_largest_scc[v])) {
                return false;
            }
            return lookupEdgeWeightDS(topo, met, u, v, &ctx) < W_INF ||
                   lookupEdgeWeightDS(topo, met, v, u, &ctx) < W_INF;
        };
        if (!ctx.coords.empty()) {
            res = snapNearestLatLonFiltered(tree, ctx.coords.data(), static_cast<uint32_t>(ctx.coords.size()), lat, lon, filter_fn);
        } else {
            res = snapNearestCoordsFiltered(tree, ctx.lat, ctx.lon, lat, lon, filter_fn);
        }
    } else {
        if (!ctx.coords.empty()) {
            res = snapNearestLatLon(tree, ctx.coords.data(), static_cast<uint32_t>(ctx.coords.size()), lat, lon);
        } else {
            res = snapNearestCoords(tree, ctx.lat, ctx.lon, lat, lon);
        }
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

    uint32_t w_s_fwd = lookupEdgeWeightDS(topo, metric, u_s, v_s, &ctx);
    uint32_t w_s_rev = lookupEdgeWeightDS(topo, metric, v_s, u_s, &ctx);
    uint32_t w_t_fwd = lookupEdgeWeightDS(topo, metric, u_t, v_t, &ctx);
    uint32_t w_t_rev = lookupEdgeWeightDS(topo, metric, v_t, u_t, &ctx);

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
        result.path_coords.push_back({ctx.nodeLat(nid), ctx.nodeLon(nid)});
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

namespace {

bool buildWeatherSlotTable(const WeatherGrid& grid,
                           const std::vector<double>& cell_speed_mult,
                           std::vector<double>& slot_inv_mult,
                           std::vector<uint8_t>& slot_state)
{
    const uint32_t n_cells = grid.numCells();
    const uint32_t n_slots = n_cells * 4u;
    const bool per_class_input = (n_cells > 0 && cell_speed_mult.size() == n_slots);

    slot_inv_mult.assign(n_slots, 1.0);
    slot_state.assign(n_slots, 0u);

    bool any_modified = false;
    for (uint32_t cid = 0; cid < n_cells; ++cid) {
        for (uint32_t rc = 0; rc < 4u; ++rc) {
            uint32_t idx = cid * 4u + rc;
            double sp = 1.0;
            if (per_class_input) {
                sp = cell_speed_mult[idx];
            } else if (cid < cell_speed_mult.size()) {
                sp = cell_speed_mult[cid];
            }
            if (std::isnan(sp)) {
                // NaN -> giữ nguyên 1.0 an toàn
                continue;
            }
            if (std::isinf(sp)) {
                any_modified = true;
                if (sp < 0.0) {
                    slot_state[idx] = 2u; // Đóng đường W_INF
                } else {
                    slot_state[idx] = 1u;
                    slot_inv_mult[idx] = 1.0 / 1.5;
                }
                continue;
            }
            if (sp <= 0.0) {
                any_modified = true;
                slot_state[idx] = 2u;
            } else if (std::abs(sp - 1.0) > 1e-4) {
                any_modified = true;
                slot_state[idx] = 1u;
                double clamped = std::max(0.2, std::min(1.5, sp));
                slot_inv_mult[idx] = 1.0 / clamped;
            }
        }
    }
    return any_modified;
}

std::shared_ptr<const std::vector<OrigWeatherArc>> ensureWeatherOrigArcs(
    const CCHEngineContext& ctx,
    const WeatherGrid& grid,
    const CCHMetric& base_met,
    WeatherCacheState& wc)
{
    const CCHTopology& topo = *ctx.topo;
    const uint32_t m = topo.num_arcs;
    const uint32_t n_cells = grid.numCells();
    const bool ctx_has_ac = (ctx.has_arc_classes &&
                             ctx.arc_class_u.size() == m &&
                             ctx.arc_class_d.size() == m);

    std::lock_guard<std::mutex> lk(wc.mtx);
    bool need_build_orig = (
        wc.topology_id != ctx.topology_id ||
        wc.grid_cells != n_cells ||
        std::abs(wc.grid_cell_deg - grid.cell_size_deg) > 1e-9 ||
        std::abs(wc.grid_min_lat - grid.min_lat) > 1e-9 ||
        std::abs(wc.grid_min_lon - grid.min_lon) > 1e-9 ||
        wc.has_arc_classes != ctx_has_ac ||
        !wc.orig_arcs ||
        wc.orig_arcs->empty()
    );
    if (need_build_orig) {
        auto rebuilt = std::make_shared<std::vector<OrigWeatherArc>>();
        rebuilt->reserve(m / 3 + 1);
        for (uint32_t a = 0; a < m; ++a) {
            bool orig_u = (base_met.mid_u[a] == CCH_NO_NODE && base_met.mu[a] < W_INF);
            bool orig_d = (base_met.mid_d[a] == CCH_NO_NODE && base_met.md[a] < W_INF);
            if (!orig_u && !orig_d) continue;
            uint32_t u_old = topo.order[topo.up_tail[a]];
            uint32_t v_old = topo.order[topo.up_head[a]];
            double u_la = ctx.nodeLat(u_old), u_lo = ctx.nodeLon(u_old);
            double v_la = ctx.nodeLat(v_old), v_lo = ctx.nodeLon(v_old);
            double mid_lat = 0.5 * (u_la + v_la);
            double mid_lon = 0.5 * (u_lo + v_lo);
            uint8_t cu = orig_u
                ? (ctx_has_ac && ctx.arc_class_u[a] < 4u ? ctx.arc_class_u[a] : 3u)
                : CCH_ARC_CLASS_NONE;
            uint8_t cd = orig_d
                ? (ctx_has_ac && ctx.arc_class_d[a] < 4u ? ctx.arc_class_d[a] : 3u)
                : CCH_ARC_CLASS_NONE;
            rebuilt->push_back(OrigWeatherArc{
                a,
                grid.getCellId(mid_lat, mid_lon),
                orig_u ? base_met.mu[a] : W_INF,
                orig_d ? base_met.md[a] : W_INF,
                static_cast<float>(haversine(u_la, u_lo, v_la, v_lo)),
                cu,
                cd,
            });
        }
        wc.orig_arcs = rebuilt;
        wc.topology_id = ctx.topology_id;
        wc.grid_cells = n_cells;
        wc.grid_cell_deg = grid.cell_size_deg;
        wc.grid_min_lat = grid.min_lat;
        wc.grid_min_lon = grid.min_lon;
        wc.has_arc_classes = ctx_has_ac;
    }
    return wc.orig_arcs;
}

std::shared_ptr<CCHMetric> buildCustomizedWeatherMetric(
    const CCHEngineContext& ctx,
    const WeatherGrid& grid,
    const CCHMetric& base_met,
    const std::vector<double>& slot_inv_mult,
    const std::vector<uint8_t>& slot_state,
    uint64_t next_ver,
    uint32_t threads,
    bool compute_congestion_codes,
    WeatherCacheState& wc,
    std::shared_ptr<CCHMetric> target_metric = nullptr)
{
    const CCHTopology& topo = *ctx.topo;
    const uint32_t m = topo.num_arcs;
    const uint32_t n_cells = grid.numCells();

    auto orig_arcs_sp = ensureWeatherOrigArcs(ctx, grid, base_met, wc);
    const std::vector<OrigWeatherArc>& orig_arcs = *orig_arcs_sp;
    const uint32_t n_orig = static_cast<uint32_t>(orig_arcs.size());

    std::shared_ptr<CCHMetric> new_metric;
    if (target_metric && target_metric->num_arcs == m &&
        target_metric->mu.size() == m && target_metric->md.size() == m &&
        target_metric->mid_u.size() == m && target_metric->mid_d.size() == m) {
        new_metric = std::move(target_metric);
    } else {
        new_metric = std::make_shared<CCHMetric>();
        new_metric->num_arcs = m;
        new_metric->mu.resize(m);
        new_metric->md.resize(m);
        new_metric->mid_u.resize(m);
        new_metric->mid_d.resize(m);
    }
    new_metric->keep_u.clear();
    new_metric->keep_d.clear();
    new_metric->pruned = false;
    new_metric->version = next_ver;

    auto reset_worker = [&](uint32_t t_idx) {
        uint32_t chunk_m = (m + threads - 1) / threads;
        uint32_t mb = t_idx * chunk_m;
        if (mb < m) {
            uint32_t me = std::min<uint32_t>(m, mb + chunk_m);
            std::fill(new_metric->mu.mutBegin() + mb, new_metric->mu.mutBegin() + me, W_INF);
            std::fill(new_metric->md.mutBegin() + mb, new_metric->md.mutBegin() + me, W_INF);
            std::fill(new_metric->mid_u.mutBegin() + mb, new_metric->mid_u.mutBegin() + me, CCH_NO_NODE);
            std::fill(new_metric->mid_d.mutBegin() + mb, new_metric->mid_d.mutBegin() + me, CCH_NO_NODE);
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

    auto scaleW = [](uint32_t w, double inv_sp) -> uint32_t {
        double nw = std::round(static_cast<double>(w) * inv_sp);
        if (nw < 1.0) nw = 1.0;
        if (nw >= static_cast<double>(W_INF)) nw = static_cast<double>(W_INF - 1);
        return static_cast<uint32_t>(nw);
    };

    auto scale_worker = [&](uint32_t beg, uint32_t end) {
        for (uint32_t i = beg; i < end; ++i) {
            const OrigWeatherArc& oa = orig_arcs[i];
            uint32_t cid = oa.cell_id;
            if (cid >= n_cells) {
                if (oa.base_mu < W_INF) new_metric->mu.mut(oa.arc_id) = oa.base_mu;
                if (oa.base_md < W_INF) new_metric->md.mut(oa.arc_id) = oa.base_md;
                continue;
            }

            if (oa.base_mu < W_INF) {
                uint32_t idx_u = cid * 4u + static_cast<uint32_t>(oa.class_u < 4u ? oa.class_u : 3u);
                uint8_t st_u = slot_state[idx_u];
                if (st_u == 0u) {
                    new_metric->mu.mut(oa.arc_id) = oa.base_mu;
                } else if (st_u == 1u) {
                    new_metric->mu.mut(oa.arc_id) = scaleW(oa.base_mu, slot_inv_mult[idx_u]);
                }
            }

            if (oa.base_md < W_INF) {
                uint32_t idx_d = cid * 4u + static_cast<uint32_t>(oa.class_d < 4u ? oa.class_d : 3u);
                uint8_t st_d = slot_state[idx_d];
                if (st_d == 0u) {
                    new_metric->md.mut(oa.arc_id) = oa.base_md;
                } else if (st_d == 1u) {
                    new_metric->md.mut(oa.arc_id) = scaleW(oa.base_md, slot_inv_mult[idx_d]);
                }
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

    if (compute_congestion_codes && m > 0) {
        if (new_metric->cong_u.isMappedWritable() && new_metric->cong_d.isMappedWritable() &&
            new_metric->cong_u.size() == m && new_metric->cong_d.size() == m) {
            std::memset(new_metric->cong_u.mutData(), 0, m);
            std::memset(new_metric->cong_d.mutData(), 0, m);
        } else {
            new_metric->cong_u.assign(m, 0u);
            new_metric->cong_d.assign(m, 0u);
        }
        for (const OrigWeatherArc& oa : orig_arcs) {
            if (oa.base_mu < W_INF && new_metric->mu[oa.arc_id] < W_INF) {
                new_metric->cong_u.mut(oa.arc_id) = encodeFuelCongestionCode(new_metric->mu[oa.arc_id], oa.base_mu);
            }
            if (oa.base_md < W_INF && new_metric->md[oa.arc_id] < W_INF) {
                new_metric->cong_d.mut(oa.arc_id) = encodeFuelCongestionCode(new_metric->md[oa.arc_id], oa.base_md);
            }
        }
    }

    customizeBasicParallel(topo, *new_metric, threads);
    return new_metric;
}

std::vector<RoutingVehicleProfile> popHotProfilesAndClearRamCache(WeatherCacheState& wc) {
    std::vector<RoutingVehicleProfile> hot_profiles;
    {
        std::lock_guard<std::mutex> prof_lk(wc.profile_mtx);
        if (!wc.ram_profiles.empty()) {
            std::vector<std::pair<uint64_t, RoutingVehicleProfile>> scored;
            scored.reserve(wc.ram_profiles.size());
            for (const auto& ent : wc.ram_profiles) {
                auto fit = wc.freq_table.find(ent.base_key);
                if (fit != wc.freq_table.end()) {
                    scored.emplace_back(fit->second.score(), fit->second.profile);
                }
            }
            std::sort(scored.begin(), scored.end(),
                      [](const auto& a, const auto& b) { return a.first > b.first; });
            hot_profiles.reserve(scored.size());
            for (auto& sp : scored) hot_profiles.push_back(std::move(sp.second));
            wc.ram_profiles.clear();
        }
    }
    trimProcessHeap();
    return hot_profiles;
}

} // namespace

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
    cur_snap.reset(); // Giải phóng tham chiếu snapshot cũ ngay để publish() thu hồi RAM tức thì
    uint64_t next_ver = cur_ver + 1;
    int64_t unix_ms = std::chrono::duration_cast<std::chrono::milliseconds>(
        std::chrono::system_clock::now().time_since_epoch()).count();

    std::vector<double> slot_inv_mult;
    std::vector<uint8_t> slot_state;
    const bool any_modified = buildWeatherSlotTable(grid, cell_speed_mult, slot_inv_mult, slot_state);

    WeatherCacheState& wc = ensureWeatherCache(ctx);
    uint32_t m = ctx.topo->num_arcs;
    uint32_t threads = num_threads == 0 ? std::max(1u, std::thread::hardware_concurrency()) : num_threads;
    threads = std::min<uint32_t>(threads, std::max<uint32_t>(1u, m / 4096u + 1u));

    std::vector<RoutingVehicleProfile> hot_profiles = popHotProfilesAndClearRamCache(wc);
    trimProcessHeap();

    // Nếu mọi mục đều bình thường (1.0) -> khôi phục nhanh từ base_snapshot mà không cần chạy customize nền
    if (!any_modified) {
        auto dry_snap = std::make_shared<MetricSnapshot>();
        dry_snap->version = next_ver;
        dry_snap->created_unix_ms = unix_ms;
        dry_snap->source = source.empty() ? std::string("base") : source;
        dry_snap->metric = ctx.base_snapshot->metric;
        dry_snap->topology_id = ctx.topology_id;
        dry_snap->customize_ms = 0.0;
        ctx.store.publish(std::move(dry_snap));
        trimProcessHeap();

        auto pub_snap = ctx.store.acquire();
        if (pub_snap && pub_snap->metric) {
            for (const auto& hp : hot_profiles) {
                (void)acquireCompactProfileMetricInternal(ctx, hp, *pub_snap->metric, threads, nullptr, true);
            }
        }
        return next_ver;
    }

    auto t0 = std::chrono::steady_clock::now();
    const CCHTopology& topo = *ctx.topo;
    const CCHMetric& base_met = *ctx.base_snapshot->metric;
    auto new_metric = buildCustomizedWeatherMetric(
        ctx, grid, base_met, slot_inv_mult, slot_state, next_ver, threads, false, wc);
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
    trimProcessHeap();

    // Bước 2: Làm ấm ngầm (warm-refresh) đúng danh sách các hồ sơ xe đang nóng trên RAM trước đó;
    // các loại xe chưa từng lên RAM không tính trước (lazy on-demand).
    auto pub_snap = ctx.store.acquire();
    if (pub_snap && pub_snap->metric) {
        for (const auto& hp : hot_profiles) {
            (void)acquireCompactProfileMetricInternal(ctx, hp, *pub_snap->metric, threads, nullptr, true);
        }
    }
    topo.releaseColdPages();
    return next_ver;
}

bool reloadSharedMetricIfChanged(CCHEngineContext& ctx,
                                 const std::string& shared_dir,
                                 std::string* out_error)
{
    auto fail = [&](const std::string& msg) -> bool {
        if (out_error) *out_error = msg;
        return false;
    };
    if (!ctx.topo || shared_dir.empty()) {
        return fail("context topology or shared_dir is empty");
    }

    SharedMetricPointer ptr;
    std::string ptr_err;
    if (!readSharedMetricPointer(shared_dir, ptr, &ptr_err)) {
        if (out_error) out_error->clear(); // Chưa có file pointer -> chưa có bản cập nhật mới
        return false;
    }

    {
        auto cur_snap = ctx.store.acquire();
        uint64_t cur_ver = cur_snap ? cur_snap->version : 0ULL;
        if (ptr.version <= cur_ver) {
            if (out_error) out_error->clear();
            return false;
        }
    }

    WeatherCacheState& wc = ensureWeatherCache(ctx);
    std::lock_guard<std::mutex> reload_lk(wc.reload_mtx);

    // Re-check sau khi giữ lock để nhiều luồng cùng thấy bản mới không mmap trùng lặp
    if (!readSharedMetricPointer(shared_dir, ptr, &ptr_err)) {
        if (out_error) out_error->clear();
        return false;
    }
    {
        auto cur_snap = ctx.store.acquire();
        uint64_t cur_ver = cur_snap ? cur_snap->version : 0ULL;
        if (ptr.version <= cur_ver) {
            if (out_error) out_error->clear();
            return false;
        }
    }

    const std::filesystem::path dir_path(shared_dir);
    const std::string bin_path = (dir_path / ptr.bin_filename).string();
    auto new_metric = std::make_shared<CCHMetric>();
    if (!loadCCHMetricMapped(*new_metric, bin_path, out_error)) {
        return false;
    }
    if (new_metric->num_arcs != ctx.topo->num_arcs) {
        return fail("shared metric num_arcs mismatch with topology");
    }
    new_metric->version = ptr.version;

    if (!ptr.cong_filename.empty()) {
        const std::string cong_path = (dir_path / ptr.cong_filename).string();
        if (std::filesystem::exists(cong_path)) {
            std::string cong_err;
            (void)loadSharedMetricCongestionMapped(*new_metric, cong_path, &cong_err);
        }
    }

    auto snap = std::make_shared<MetricSnapshot>();
    snap->version = ptr.version;
    snap->created_unix_ms = std::chrono::duration_cast<std::chrono::milliseconds>(
        std::chrono::system_clock::now().time_since_epoch()).count();
    snap->source = ptr.source.empty() ? std::string("weather") : ptr.source;
    snap->metric = std::move(new_metric);
    snap->topology_id = ctx.topology_id;
    ctx.store.publish(std::move(snap));

    // Xóa các compact profile phiên bản cũ khỏi RAM ngay để thu hồi bộ nhớ sớm
    {
        std::lock_guard<std::mutex> prof_lk(wc.profile_mtx);
        wc.ram_profiles.erase(
            std::remove_if(wc.ram_profiles.begin(), wc.ram_profiles.end(),
                           [&](const CachedCompactProfileEntry& e) {
                               return e.weather_version != ptr.version;
                           }),
            wc.ram_profiles.end());
    }
    trimProcessHeap();

    if (out_error) out_error->clear();
    return true;
}

uint64_t applyWeatherGridOverridesToSharedDir(
    CCHEngineContext& ctx,
    const std::string& base_metric_path,
    const WeatherGrid& grid,
    const std::vector<double>& cell_speed_mult,
    const std::string& shared_dir,
    uint64_t version,
    const std::string& source,
    uint32_t num_threads)
{
    if (!ctx.topo) return 0;

    auto cur_snap = ctx.store.acquire();
    uint64_t cur_ver = cur_snap ? cur_snap->version
                                : (ctx.base_snapshot ? ctx.base_snapshot->version : 0ULL);
    cur_snap.reset();
    const uint64_t next_ver = (version > 0) ? version : (cur_ver + 1ULL);

    std::shared_ptr<CCHMetric> local_base;
    const CCHMetric* base_ptr = nullptr;
    if (!base_metric_path.empty()) {
        local_base = std::make_shared<CCHMetric>();
        if (loadCCHMetricMapped(*local_base, base_metric_path, nullptr) &&
            local_base->num_arcs == ctx.topo->num_arcs) {
            local_base->adviseSequential();
            base_ptr = local_base.get();
        } else {
            local_base.reset();
        }
    }
    if (!base_ptr && ctx.base_snapshot && ctx.base_snapshot->metric &&
        ctx.base_snapshot->metric->num_arcs == ctx.topo->num_arcs) {
        base_ptr = ctx.base_snapshot->metric.get();
        base_ptr->adviseSequential();
    }
    if (!base_ptr) {
        return 0;
    }

    if (shared_dir.empty()) {
        // Fallback: không có shared_dir thì áp dụng trực tiếp vào MetricStore
        return applyWeatherGridOverrides(ctx, grid, cell_speed_mult, source, num_threads);
    }

    std::vector<double> slot_inv_mult;
    std::vector<uint8_t> slot_state;
    const bool any_modified = buildWeatherSlotTable(grid, cell_speed_mult, slot_inv_mult, slot_state);

    WeatherCacheState& wc = ensureWeatherCache(ctx);
    const uint32_t m = ctx.topo->num_arcs;
    uint32_t threads = num_threads == 0 ? std::max(1u, std::thread::hardware_concurrency()) : num_threads;
    threads = std::min<uint32_t>(threads, std::max<uint32_t>(1u, m / 4096u + 1u));

    std::vector<RoutingVehicleProfile> hot_profiles = popHotProfilesAndClearRamCache(wc);
    trimProcessHeap();

    bool saved = false;
    std::string save_err;
    if (!any_modified) {
        saved = saveSharedTimeMetric(
            shared_dir, next_ver, *base_ptr,
            source.empty() ? std::string("base") : source, &save_err);
    } else if (isRoutingMmapEnabled()) {
        // Ghi truc tiep qua mmap(PROT_READ|PROT_WRITE) vao /dev/shm (bo ban nhap 915 MiB tren heap).
        const std::string eff_src = source.empty() ? std::string("weather") : source;
        SharedMetricStaging staging;
        if (beginSharedTimeMetricDirectMmap(shared_dir, next_ver, m, true, eff_src, staging, &save_err)) {
            (void)buildCustomizedWeatherMetric(
                ctx, grid, *base_ptr, slot_inv_mult, slot_state, next_ver, threads, true, wc, staging.metric);
            saved = commitSharedTimeMetricDirectMmap(staging, &save_err);
        } else {
            saved = false;
        }
    } else {
        auto built = buildCustomizedWeatherMetric(
            ctx, grid, *base_ptr, slot_inv_mult, slot_state, next_ver, threads, true, wc);
        saved = saveSharedTimeMetric(
            shared_dir, next_ver, *built,
            source.empty() ? std::string("weather") : source, &save_err);
        built.reset();
    }

    // Xả toàn bộ trang của cch_metric.bin gốc khỏi RAM vật lý ngay sau khi ghi xong time_metric_v{N}.bin
    if (local_base) {
        local_base->evictPages();
        local_base.reset();
    }
    if (ctx.base_snapshot && ctx.base_snapshot->metric) {
        ctx.base_snapshot->metric->evictPages();
    }
    if (!isOrigArcCacheEnabled()) {
        std::lock_guard<std::mutex> wlk(wc.mtx);
        wc.orig_arcs.reset();
        wc.grid_cells = 0;
    }
    trimProcessHeap();

    if (!saved) {
        if (!save_err.empty()) {
            std::cerr << "[applyWeatherGridOverridesToSharedDir] " << save_err << "\n";
        }
        ctx.topo->releaseColdPages();
        return 0;
    }

    (void)reloadSharedMetricIfChanged(ctx, shared_dir, nullptr);

    auto pub_snap = ctx.store.acquire();
    if (pub_snap && pub_snap->metric) {
        for (const auto& hp : hot_profiles) {
            (void)acquireCompactProfileMetricInternal(ctx, hp, *pub_snap->metric, threads, nullptr, true);
        }
    }
    ctx.topo->releaseColdPages();
    return next_ver;
}

namespace {

inline bool checkRestrictionEntryAllowed(
    const ArcRestrictionEntry* r,
    const RoutingVehicleProfile& p)
{
    if (!r) return true;
    if (r->max_height_cm > 0 && p.height_cm > r->max_height_cm) return false;
    if (r->max_weight_100kg > 0 && p.gross_weight_100kg > r->max_weight_100kg) return false;
    if (r->max_length_cm > 0 && p.length_cm > r->max_length_cm) return false;
    if ((r->flags & ARC_RESTR_HGV_NO) && p.is_hgv) return false;
    if ((r->flags & ARC_RESTR_HAZMAT_NO) && p.is_hazmat) return false;
    if ((r->flags & ARC_RESTR_ETL_10K_LB) && p.gross_weight_100kg > 45) return false;
    if ((r->flags & ARC_RESTR_TOLL) && p.avoid_tolls) return false;
    if ((r->flags & ARC_RESTR_HGV_DEST) && p.is_hgv && !p.allow_dest_only) return false;
    return true;
}

inline uint32_t computeEntryTollCents(
    const ArcRestrictionEntry* r,
    const RoutingVehicleProfile& p)
{
    if (!r || r->gantry_id == GANTRY_NONE) return 0u;
    uint32_t base_cents = 0u;
    if (r->gantry_id < p.gantry_2axle_cents.size()) {
        base_cents = p.gantry_2axle_cents[r->gantry_id];
    }
    if (base_cents == 0u) return 0u;
    double axle_mult = std::max(1.0, static_cast<double>(p.axles) * 0.5);
    return static_cast<uint32_t>(std::llround(static_cast<double>(base_cents) * axle_mult));
}

} // namespace

bool setCCHArcRestrictions(CCHEngineContext& ctx, const CCHArcRestrictions& restr) {
    if (!ctx.topo || restr.num_arcs != ctx.topo->num_arcs) {
        ctx.arc_restrictions_error = "arc restrictions size mismatch";
        ctx.has_arc_restrictions = false;
        return false;
    }
    ctx.arc_restrictions = restr;
    ctx.has_arc_restrictions = true;
    ctx.arc_restrictions_error.clear();
    return true;
}

bool loadCCHArcRestrictionsContext(CCHEngineContext& ctx, const std::string& arc_restr_path) {
    if (!ctx.topo) {
        ctx.arc_restrictions_error = "topology not loaded";
        ctx.has_arc_restrictions = false;
        return false;
    }
    CCHArcRestrictions tmp;
    std::string err;
    if (!loadCCHArcRestrictions(*ctx.topo, tmp, arc_restr_path, &err)) {
        ctx.arc_restrictions_error = err;
        ctx.has_arc_restrictions = false;
        return false;
    }
    ctx.arc_restrictions = std::move(tmp);
    ctx.has_arc_restrictions = true;
    ctx.arc_restrictions_error.clear();
    return true;
}

bool isEdgeAllowedForProfile(const CCHEngineContext& ctx,
                             uint32_t old_u, uint32_t old_v,
                             const RoutingVehicleProfile& profile)
{
    if (!ctx.topo || old_u >= ctx.topo->num_nodes || old_v >= ctx.topo->num_nodes || old_u == old_v) {
        return false;
    }
    uint32_t ru = ctx.topo->rank[old_u];
    uint32_t rv = ctx.topo->rank[old_v];
    bool is_up = (ru < rv);
    uint32_t arc = is_up ? ctx.topo->findArc(ru, rv) : ctx.topo->findArc(rv, ru);
    if (arc == CCH_NO_ARC) return false;
    if (!ctx.has_arc_restrictions) return true;
    const ArcRestrictionEntry* r = ctx.arc_restrictions.find(arc, is_up);
    return checkRestrictionEntryAllowed(r, profile);
}

SnapResult snapNearestCCHForProfile(const SnapTree& tree,
                                    const CCHEngineContext& ctx,
                                    const RoutingVehicleProfile& profile,
                                    double lat, double lon)
{
    auto snap_base = (ctx.base_snapshot && ctx.base_snapshot->metric && !ctx.base_snapshot->metric->pages_evicted)
        ? ctx.base_snapshot
        : ctx.store.acquire();
    if (!ctx.topo || !snap_base || !snap_base->metric) {
        if (!ctx.coords.empty()) {
            return snapNearestLatLon(tree, ctx.coords.data(), static_cast<uint32_t>(ctx.coords.size()), lat, lon);
        }
        return snapNearestCoords(tree, ctx.lat, ctx.lon, lat, lon);
    }
    const CCHTopology& topo = *ctx.topo;
    const CCHMetric& met = *snap_base->metric;
    const bool use_scc = (ctx.in_largest_scc.size() == topo.num_nodes);
    auto filter_fn = [&](uint32_t u, uint32_t v) -> bool {
        if (use_scc && (u >= topo.num_nodes || v >= topo.num_nodes ||
                        !ctx.in_largest_scc[u] || !ctx.in_largest_scc[v])) {
            return false;
        }
        bool fwd_ok = (lookupEdgeWeightDS(topo, met, u, v) < W_INF) &&
                      isEdgeAllowedForProfile(ctx, u, v, profile);
        bool rev_ok = (lookupEdgeWeightDS(topo, met, v, u) < W_INF) &&
                      isEdgeAllowedForProfile(ctx, v, u, profile);
        return fwd_ok || rev_ok;
    };
    if (!ctx.coords.empty()) {
        return snapNearestLatLonFiltered(tree, ctx.coords.data(), static_cast<uint32_t>(ctx.coords.size()), lat, lon, filter_fn);
    }
    return snapNearestCoordsFiltered(tree, ctx.lat, ctx.lon, lat, lon, filter_fn);
}

static uint64_t computeProfileBaseKey(const CCHEngineContext& ctx,
                                      const RoutingVehicleProfile& p)
{
    uint64_t h = 14695981039346656037ULL;
    auto mix = [&](uint64_t v) {
        h ^= v;
        h *= 1099511628211ULL;
    };
    auto mixD = [&](double d) {
        uint64_t bits = 0;
        std::memcpy(&bits, &d, sizeof(uint64_t));
        mix(bits);
    };
    mix(ctx.topology_id);
    mix(ctx.topo ? ctx.topo->num_arcs : 0u);
    mix(ctx.has_arc_restrictions ? ctx.arc_restrictions.entries.size() : 0ULL);
    mix(p.height_cm);
    mix(p.gross_weight_100kg);
    mix(p.length_cm);
    mix(p.axles);
    mix((p.is_hgv ? 1u : 0u) | (p.is_hazmat ? 2u : 0u) | (p.avoid_tolls ? 4u : 0u) | (p.allow_dest_only ? 8u : 0u));
    mixD(p.cost_per_hour_usd);
    mixD(p.empty_fuel_l_per_km);
    mixD(p.fuel_price_per_l_usd);
    mixD(p.wear_cost_per_km_usd);
    mixD(p.dest_only_penalty_usd);
    mix(p.gantry_2axle_cents.size());
    for (uint32_t c : p.gantry_2axle_cents) mix(c);
    return h ? h : 1ULL;
}

static uint64_t computeProfileCacheKey(const CCHEngineContext& ctx,
                                       const RoutingVehicleProfile& p,
                                       const CCHMetric& time_metric)
{
    uint64_t h = computeProfileBaseKey(ctx, p);
    auto mix = [&](uint64_t v) {
        h ^= v;
        h *= 1099511628211ULL;
    };
    mix(time_metric.version);
    const size_t m = time_metric.mu.size();
    if (m > 0) {
        size_t step = std::max<size_t>(1, m / 64);
        for (size_t i = 0; i < m; i += step) {
            mix((static_cast<uint64_t>(time_metric.mu[i]) << 32) | time_metric.md[i]);
        }
    }
    return h ? h : 1ULL;
}

static std::shared_ptr<const std::vector<OrigWeatherArc>> ensureCachedOrigArcs(
    const CCHEngineContext& ctx,
    const CCHTopology& topo,
    const CCHMetric* base_met,
    bool has_ac,
    uint32_t threads)
{
    if (!base_met || base_met->mu.size() != topo.num_arcs) return nullptr;
    WeatherCacheState& wc = ensureWeatherCache(ctx);
    std::lock_guard<std::mutex> lk(wc.mtx);
    if (wc.orig_arcs && !wc.orig_arcs->empty() && wc.topology_id == ctx.topology_id && wc.has_arc_classes == has_ac) {
        return wc.orig_arcs;
    }
    const uint32_t m = topo.num_arcs;
    std::vector<std::vector<OrigWeatherArc>> parts(threads);
    auto build_part = [&](uint32_t tid) {
        uint32_t chunk = (m + threads - 1) / threads;
        uint32_t ab = tid * chunk;
        if (ab >= m) return;
        uint32_t ae = std::min<uint32_t>(m, ab + chunk);
        auto& local = parts[tid];
        local.reserve((ae - ab) / 3 + 16);
        for (uint32_t a = ab; a < ae; ++a) {
            bool orig_u = (base_met->mid_u[a] == CCH_NO_NODE && base_met->mu[a] < W_INF);
            bool orig_d = (base_met->mid_d[a] == CCH_NO_NODE && base_met->md[a] < W_INF);
            if (!orig_u && !orig_d) continue;
            uint32_t u_old = topo.order[topo.up_tail[a]];
            uint32_t v_old = topo.order[topo.up_head[a]];
            uint8_t cu = orig_u ? (has_ac && ctx.arc_class_u[a] < 4u ? ctx.arc_class_u[a] : 3u) : CCH_ARC_CLASS_NONE;
            uint8_t cd = orig_d ? (has_ac && ctx.arc_class_d[a] < 4u ? ctx.arc_class_d[a] : 3u) : CCH_ARC_CLASS_NONE;
            local.push_back(OrigWeatherArc{
                a,
                0u,
                orig_u ? base_met->mu[a] : W_INF,
                orig_d ? base_met->md[a] : W_INF,
                static_cast<float>(haversine(ctx.nodeLat(u_old), ctx.nodeLon(u_old), ctx.nodeLat(v_old), ctx.nodeLon(v_old))),
                cu,
                cd,
            });
        }
    };
    if (threads <= 1) build_part(0);
    else {
        std::vector<std::thread> bpool;
        for (uint32_t t = 0; t < threads; ++t) bpool.emplace_back(build_part, t);
        for (auto& th : bpool) th.join();
    }
    size_t total_orig = 0;
    for (const auto& p : parts) total_orig += p.size();
    auto rebuilt = std::make_shared<std::vector<OrigWeatherArc>>();
    rebuilt->reserve(total_orig);
    for (auto& p : parts) {
        rebuilt->insert(rebuilt->end(), p.begin(), p.end());
        std::vector<OrigWeatherArc>().swap(p);
    }
    wc.orig_arcs = rebuilt;
    wc.topology_id = ctx.topology_id;
    wc.grid_cells = 0; // Đánh dấu chưa gắn cell_id để applyWeatherGridOverrides gắn lại khi cần
    wc.has_arc_classes = has_ac;
    return wc.orig_arcs;
}

template <typename ArrayPairTarget>
static void populateProfileOriginalArcs(const CCHEngineContext& ctx,
                                        const CCHTopology& topo,
                                        const RoutingVehicleProfile& profile,
                                        const CCHMetric& time_metric,
                                        const CCHMetric* base_met,
                                        ArrayPairTarget& target,
                                        uint32_t threads)
{
    const uint32_t m = topo.num_arcs;
    const bool has_ac = (ctx.has_arc_classes && ctx.arc_class_u.size() == m && ctx.arc_class_d.size() == m);
    const double time_mdollars_per_ds = 0.1 * (profile.cost_per_hour_usd / 3600.0) * 1000.0;

    auto evalWithEntryGamma = [&](const ArcRestrictionEntry* r, double dist_m, uint32_t t_ds, uint8_t rc, double gamma) -> uint32_t {
        if (!checkRestrictionEntryAllowed(r, profile)) return W_INF;
        double fuel_md = dist_m * (profile.empty_fuel_l_per_km * profile.fuel_price_per_l_usd * gamma + profile.wear_cost_per_km_usd);
        double time_md = static_cast<double>(t_ds) * time_mdollars_per_ds;
        uint32_t toll_c = computeEntryTollCents(r, profile);
        double toll_md = static_cast<double>(toll_c) * 10.0;
        double dest_md = ((r && (r->flags & ARC_RESTR_HGV_DEST)) && profile.is_hgv)
                         ? (profile.dest_only_penalty_usd * 1000.0) : 0.0;
        double tot = std::round(time_md + fuel_md + toll_md + dest_md);
        if (tot < 1.0) tot = 1.0;
        if (tot >= static_cast<double>(W_INF)) tot = static_cast<double>(W_INF - 1);
        return static_cast<uint32_t>(tot);
    };

    const auto& restr_entries = ctx.arc_restrictions.entries;
    const size_t n_ent = ctx.has_arc_restrictions ? restr_entries.size() : 0;
    auto lowerBoundEntry = [&](uint32_t start_arc) -> size_t {
        if (n_ent == 0) return 0;
        auto it = std::lower_bound(
            restr_entries.begin(), restr_entries.end(), start_arc,
            [](const ArcRestrictionEntry& e, uint32_t aid) { return e.arc_id < aid; });
        return static_cast<size_t>(it - restr_entries.begin());
    };

    const bool has_cong = time_metric.hasCongestionRatios();
    bool used_cached_orig = false;
    std::shared_ptr<const std::vector<OrigWeatherArc>> orig_arcs_sp;
    if (ctx.weather_cache) {
        std::lock_guard<std::mutex> lk(ctx.weather_cache->mtx);
        if (ctx.weather_cache->orig_arcs && !ctx.weather_cache->orig_arcs->empty() &&
            ctx.weather_cache->topology_id == ctx.topology_id &&
            ctx.weather_cache->has_arc_classes == has_ac) {
            orig_arcs_sp = ctx.weather_cache->orig_arcs;
        }
    }
    if (!orig_arcs_sp && isOrigArcCacheEnabled() && base_met && !base_met->pages_evicted && base_met->mu.size() == m) {
        orig_arcs_sp = ensureCachedOrigArcs(ctx, topo, base_met, has_ac, threads);
    }
    if (orig_arcs_sp && !orig_arcs_sp->empty()) {
        used_cached_orig = true;
        const auto& orig_arcs = *orig_arcs_sp;
        uint32_t n_orig = static_cast<uint32_t>(orig_arcs.size());
        auto ow = [&](uint32_t beg, uint32_t end) {
            if (beg >= end) return;
            size_t e_idx = lowerBoundEntry(orig_arcs[beg].arc_id);
            for (uint32_t i = beg; i < end; ++i) {
                const OrigWeatherArc& oa = orig_arcs[i];
                uint32_t a = oa.arc_id;
                const ArcRestrictionEntry* r_down = nullptr;
                const ArcRestrictionEntry* r_up = nullptr;
                while (e_idx < n_ent && restr_entries[e_idx].arc_id < a) ++e_idx;
                if (e_idx < n_ent && restr_entries[e_idx].arc_id == a) {
                    if (restr_entries[e_idx].is_upward == 0) {
                        r_down = &restr_entries[e_idx];
                        if (e_idx + 1 < n_ent && restr_entries[e_idx + 1].arc_id == a && restr_entries[e_idx + 1].is_upward == 1) {
                            r_up = &restr_entries[e_idx + 1];
                        }
                    } else {
                        r_up = &restr_entries[e_idx];
                    }
                }
                if (oa.base_mu < W_INF && time_metric.mu[a] < W_INF) {
                    uint8_t rc = (has_ac && ctx.arc_class_u[a] < 4u) ? ctx.arc_class_u[a] : oa.class_u;
                    uint8_t norm_rc = (rc < 4u) ? rc : 3u;
                    double gamma = has_cong
                        ? computeRoadFuelGammaFromCode(norm_rc, time_metric.cong_u[a])
                        : computeRoadFuelGamma(norm_rc, time_metric.mu[a], oa.base_mu);
                    target.mu[a] = evalWithEntryGamma(r_up, static_cast<double>(oa.dist_m), time_metric.mu[a], norm_rc, gamma);
                }
                if (oa.base_md < W_INF && time_metric.md[a] < W_INF) {
                    uint8_t rc = (has_ac && ctx.arc_class_d[a] < 4u) ? ctx.arc_class_d[a] : oa.class_d;
                    uint8_t norm_rc = (rc < 4u) ? rc : 3u;
                    double gamma = has_cong
                        ? computeRoadFuelGammaFromCode(norm_rc, time_metric.cong_d[a])
                        : computeRoadFuelGamma(norm_rc, time_metric.md[a], oa.base_md);
                    target.md[a] = evalWithEntryGamma(r_down, static_cast<double>(oa.dist_m), time_metric.md[a], norm_rc, gamma);
                }
            }
        };
        if (threads <= 1) ow(0, n_orig);
        else {
            std::vector<std::thread> pool;
            uint32_t chunk = (n_orig + threads - 1) / threads;
            for (uint32_t t = 0; t < threads; ++t) {
                uint32_t beg = t * chunk;
                if (beg >= n_orig) break;
                pool.emplace_back(ow, beg, std::min<uint32_t>(n_orig, beg + chunk));
            }
            for (auto& th : pool) th.join();
        }
    }

    if (!used_cached_orig) {
        const bool use_base_live = (base_met && !base_met->pages_evicted && base_met->mu.size() == m && base_met->md.size() == m);
        auto worker = [&](uint32_t beg, uint32_t end) {
            if (beg >= end) return;
            size_t e_idx = lowerBoundEntry(beg);
            for (uint32_t a = beg; a < end; ++a) {
                bool orig_u = false;
                bool orig_d = false;
                if (use_base_live) {
                    orig_u = (base_met->mid_u[a] == CCH_NO_NODE && base_met->mu[a] < W_INF && time_metric.mu[a] < W_INF);
                    orig_d = (base_met->mid_d[a] == CCH_NO_NODE && base_met->md[a] < W_INF && time_metric.md[a] < W_INF);
                } else if (has_ac) {
                    orig_u = (ctx.arc_class_u[a] != CCH_ARC_CLASS_NONE && time_metric.mu[a] < W_INF);
                    orig_d = (ctx.arc_class_d[a] != CCH_ARC_CLASS_NONE && time_metric.md[a] < W_INF);
                } else {
                    orig_u = (time_metric.mid_u[a] == CCH_NO_NODE && time_metric.mu[a] < W_INF);
                    orig_d = (time_metric.mid_d[a] == CCH_NO_NODE && time_metric.md[a] < W_INF);
                }
                if (!orig_u && !orig_d) continue;
                const ArcRestrictionEntry* r_down = nullptr;
                const ArcRestrictionEntry* r_up = nullptr;
                while (e_idx < n_ent && restr_entries[e_idx].arc_id < a) ++e_idx;
                if (e_idx < n_ent && restr_entries[e_idx].arc_id == a) {
                    if (restr_entries[e_idx].is_upward == 0) {
                        r_down = &restr_entries[e_idx];
                        if (e_idx + 1 < n_ent && restr_entries[e_idx + 1].arc_id == a && restr_entries[e_idx + 1].is_upward == 1) {
                            r_up = &restr_entries[e_idx + 1];
                        }
                    } else {
                        r_up = &restr_entries[e_idx];
                    }
                }
                uint32_t u_old = topo.order[topo.up_tail[a]];
                uint32_t v_old = topo.order[topo.up_head[a]];
                double dist_m = static_cast<double>(static_cast<float>(
                    haversine(ctx.nodeLat(u_old), ctx.nodeLon(u_old), ctx.nodeLat(v_old), ctx.nodeLon(v_old))));
                if (orig_u) {
                    uint8_t rc = (has_ac && ctx.arc_class_u[a] < 4u) ? ctx.arc_class_u[a] : 3u;
                    double gamma = computeMetricFuelGamma(time_metric, use_base_live ? base_met : nullptr, a, true, rc);
                    target.mu[a] = evalWithEntryGamma(r_up, dist_m, time_metric.mu[a], rc, gamma);
                }
                if (orig_d) {
                    uint8_t rc = (has_ac && ctx.arc_class_d[a] < 4u) ? ctx.arc_class_d[a] : 3u;
                    double gamma = computeMetricFuelGamma(time_metric, use_base_live ? base_met : nullptr, a, false, rc);
                    target.md[a] = evalWithEntryGamma(r_down, dist_m, time_metric.md[a], rc, gamma);
                }
            }
        };
        if (threads <= 1) worker(0, m);
        else {
            std::vector<std::thread> pool;
            uint32_t chunk = (m + threads - 1) / threads;
            for (uint32_t t = 0; t < threads; ++t) {
                uint32_t beg = t * chunk;
                if (beg >= m) break;
                pool.emplace_back(worker, beg, std::min<uint32_t>(m, beg + chunk));
            }
            for (auto& th : pool) th.join();
        }
    }
}

static uint32_t evalOriginalProfileArcCost(
    const CCHEngineContext& ctx,
    const CCHTopology& topo,
    const CCHMetric& time_metric,
    const CCHMetric* base_met,
    const RoutingVehicleProfile& profile,
    uint32_t arc,
    bool is_up)
{
    if (arc >= topo.num_arcs) return W_INF;
    const uint32_t m = topo.num_arcs;
    bool is_orig = false;
    const bool has_ac = (ctx.has_arc_classes && ctx.arc_class_u.size() == m && ctx.arc_class_d.size() == m);
    if (base_met && !base_met->pages_evicted && base_met->mu.size() == m && base_met->md.size() == m) {
        is_orig = is_up
            ? (base_met->mid_u[arc] == CCH_NO_NODE && base_met->mu[arc] < W_INF)
            : (base_met->mid_d[arc] == CCH_NO_NODE && base_met->md[arc] < W_INF);
    } else if (has_ac) {
        is_orig = ((is_up ? ctx.arc_class_u[arc] : ctx.arc_class_d[arc]) != CCH_ARC_CLASS_NONE);
    } else {
        is_orig = is_up
            ? (time_metric.mid_u[arc] == CCH_NO_NODE && time_metric.mu[arc] < W_INF)
            : (time_metric.mid_d[arc] == CCH_NO_NODE && time_metric.md[arc] < W_INF);
    }
    if (!is_orig) return W_INF;
    uint32_t t_ds = is_up ? time_metric.mu[arc] : time_metric.md[arc];
    if (t_ds >= W_INF) return W_INF;

    const ArcRestrictionEntry* r = ctx.has_arc_restrictions
        ? ctx.arc_restrictions.find(arc, is_up)
        : nullptr;
    if (!checkRestrictionEntryAllowed(r, profile)) return W_INF;

    uint32_t u_old = topo.order[topo.up_tail[arc]];
    uint32_t v_old = topo.order[topo.up_head[arc]];
    double dist_m = static_cast<double>(static_cast<float>(
        haversine(ctx.nodeLat(u_old), ctx.nodeLon(u_old), ctx.nodeLat(v_old), ctx.nodeLon(v_old))));

    uint8_t rc = 3u;
    if (has_ac) {
        uint8_t c = is_up ? ctx.arc_class_u[arc] : ctx.arc_class_d[arc];
        if (c < 4u) rc = c;
    }

    const double time_mdollars_per_ds = 0.1 * (profile.cost_per_hour_usd / 3600.0) * 1000.0;
    double gamma = computeMetricFuelGamma(time_metric, base_met, arc, is_up, rc);
    double fuel_md = dist_m * (profile.empty_fuel_l_per_km * profile.fuel_price_per_l_usd * gamma + profile.wear_cost_per_km_usd);
    double time_md = static_cast<double>(t_ds) * time_mdollars_per_ds;
    uint32_t toll_c = computeEntryTollCents(r, profile);
    double toll_md = static_cast<double>(toll_c) * 10.0;
    double dest_md = ((r && (r->flags & ARC_RESTR_HGV_DEST)) && profile.is_hgv)
                     ? (profile.dest_only_penalty_usd * 1000.0) : 0.0;
    double tot = std::round(time_md + fuel_md + toll_md + dest_md);
    if (tot < 1.0) tot = 1.0;
    if (tot >= static_cast<double>(W_INF)) tot = static_cast<double>(W_INF - 1);
    return static_cast<uint32_t>(tot);
}

bool findCompactWitness(
    const CCHEngineContext& ctx,
    const CCHTopology& topo,
    const CCHCompactProfileMetric& cost_metric,
    const CCHMetric& time_metric,
    const CCHMetric* base_met,
    const RoutingVehicleProfile& profile,
    uint32_t arc,
    bool is_up,
    uint32_t& out_arc1,
    bool& out_up1,
    uint32_t& out_arc2,
    bool& out_up2)
{
    if (arc >= topo.num_arcs) return false;
    uint32_t w = is_up ? cost_metric.mu[arc] : cost_metric.md[arc];
    if (w >= W_INF) return false;

    // 1. Kiểm tra cạnh đường gốc trước: nếu chi phí gốc đúng bằng w thì cung này không qua đỉnh trung gian
    uint32_t orig_w = evalOriginalProfileArcCost(ctx, topo, time_metric, base_met, profile, arc, is_up);
    if (orig_w == w) {
        return false;
    }

    // 2. Quét tam giác dưới theo đúng thứ tự của customizeSingleCompactArc -> khớp bit-exact với mid_u/mid_d
    uint32_t x = topo.up_tail[arc];
    uint32_t y = topo.up_head[arc];

    auto matchTriangle = [&](uint32_t arc_zx, uint32_t arc_zy) -> bool {
        if (is_up) {
            if (sat_add(cost_metric.md[arc_zx], cost_metric.mu[arc_zy]) == w) {
                out_arc1 = arc_zx;
                out_up1 = false; // x -> z (z < x)
                out_arc2 = arc_zy;
                out_up2 = true;  // z -> y (z < y)
                return true;
            }
        } else {
            if (sat_add(cost_metric.md[arc_zy], cost_metric.mu[arc_zx]) == w) {
                out_arc1 = arc_zy;
                out_up1 = false; // y -> z (z < y)
                out_arc2 = arc_zx;
                out_up2 = true;  // z -> x (z < x)
                return true;
            }
        }
        return false;
    };

    if (topo.level[x] < topo.level_threshold && arc + 1 < topo.pre_tri_offsets.size()) {
        uint32_t ts = topo.pre_tri_offsets[arc];
        uint32_t te = topo.pre_tri_offsets[arc + 1];
        for (uint32_t t = ts; t < te; ++t) {
            const auto& tri = topo.pre_triangles[t];
            if (matchTriangle(tri.arc_zx, tri.arc_zy)) return true;
        }
    } else {
        // Quét ngược từ rank cao xuống rank thấp: ở tầng separator đỉnh (>= level_threshold),
        // đỉnh trung gian z của các cung tắt đường trục hầu hết nằm ở nhóm rank cao cuối mảng down_entries,
        // giúp tìm thấy witness chỉ sau vài phép so sánh thay vì duyệt hàng nghìn đỉnh bậc thấp.
        uint32_t bx = topo.down_offsets[x], ix = topo.down_offsets[x + 1];
        uint32_t by = topo.down_offsets[y], iy = topo.down_offsets[y + 1];
        while (ix > bx && iy > by) {
            uint32_t zx = topo.down_entries[ix - 1].tail;
            uint32_t zy = topo.down_entries[iy - 1].tail;
            if (zx == zy) {
                if (matchTriangle(topo.down_entries[ix - 1].arc_id, topo.down_entries[iy - 1].arc_id)) {
                    return true;
                }
                --ix;
                --iy;
            } else if (zx > zy) {
                --ix;
            } else {
                --iy;
            }
        }
    }
    return false;
}

bool customizeProfileMetric(const CCHEngineContext& ctx,
                            const RoutingVehicleProfile& profile,
                            const CCHMetric& time_metric,
                            CCHMetric& out_cost_metric,
                            uint32_t num_threads)
{
    if (!ctx.topo || time_metric.num_arcs != ctx.topo->num_arcs) return false;
    const CCHTopology& topo = *ctx.topo;
    const uint32_t m = topo.num_arcs;
    const CCHMetric* base_met = (ctx.base_snapshot && ctx.base_snapshot->metric) ? ctx.base_snapshot->metric.get() : nullptr;

    if (out_cost_metric.mu.size() != m) {
        out_cost_metric.num_arcs = m;
        out_cost_metric.mu.resize(m);
        out_cost_metric.md.resize(m);
        out_cost_metric.mid_u.resize(m);
        out_cost_metric.mid_d.resize(m);
        out_cost_metric.keep_u.clear();
        out_cost_metric.keep_d.clear();
    }
    out_cost_metric.pruned = false;
    out_cost_metric.version = time_metric.version;

    uint32_t hw = std::max(1u, std::thread::hardware_concurrency());
    uint32_t threads = (num_threads == 0) ? hw : std::max(num_threads, std::min(16u, hw));
    threads = std::min<uint32_t>(threads, std::max<uint32_t>(1u, m / 4096u + 1u));

    auto reset_worker = [&](uint32_t t_idx) {
        uint32_t chunk_m = (m + threads - 1) / threads;
        uint32_t mb = t_idx * chunk_m;
        if (mb < m) {
            uint32_t me = std::min<uint32_t>(m, mb + chunk_m);
            std::fill(out_cost_metric.mu.mutBegin() + mb, out_cost_metric.mu.mutBegin() + me, W_INF);
            std::fill(out_cost_metric.md.mutBegin() + mb, out_cost_metric.md.mutBegin() + me, W_INF);
            std::fill(out_cost_metric.mid_u.mutBegin() + mb, out_cost_metric.mid_u.mutBegin() + me, CCH_NO_NODE);
            std::fill(out_cost_metric.mid_d.mutBegin() + mb, out_cost_metric.mid_d.mutBegin() + me, CCH_NO_NODE);
        }
    };
    if (threads <= 1) reset_worker(0);
    else {
        std::vector<std::thread> pool;
        pool.reserve(threads);
        for (uint32_t t = 0; t < threads; ++t) pool.emplace_back(reset_worker, t);
        for (auto& th : pool) th.join();
    }

    populateProfileOriginalArcs(ctx, topo, profile, time_metric, base_met, out_cost_metric, threads);
    ensureCCHLevelSchedule(topo);
    customizeBasicParallel(topo, out_cost_metric, threads);
    return true;
}

static bool customizeCompactProfileMetric(const CCHEngineContext& ctx,
                                          const RoutingVehicleProfile& profile,
                                          const CCHMetric& time_metric,
                                          CCHCompactProfileMetric& out_compact,
                                          uint32_t num_threads)
{
    if (!ctx.topo || time_metric.num_arcs != ctx.topo->num_arcs) return false;
    const CCHTopology& topo = *ctx.topo;
    const uint32_t m = topo.num_arcs;
    const CCHMetric* base_met = (ctx.base_snapshot && ctx.base_snapshot->metric) ? ctx.base_snapshot->metric.get() : nullptr;

    if (out_compact.mu.size() != m) {
        out_compact.num_arcs = m;
        out_compact.mu.resize(m);
        out_compact.md.resize(m);
    }
    out_compact.version = time_metric.version;
    {
        std::unique_lock<std::shared_mutex> aux_lk(out_compact.aux_mtx);
        out_compact.aux_cache.clear();
    }

    uint32_t hw = std::max(1u, std::thread::hardware_concurrency());
    uint32_t threads = (num_threads == 0) ? hw : std::max(num_threads, std::min(16u, hw));
    threads = std::min<uint32_t>(threads, std::max<uint32_t>(1u, m / 4096u + 1u));

    auto reset_worker = [&](uint32_t t_idx) {
        uint32_t chunk_m = (m + threads - 1) / threads;
        uint32_t mb = t_idx * chunk_m;
        if (mb < m) {
            uint32_t me = std::min<uint32_t>(m, mb + chunk_m);
            std::fill(out_compact.mu.begin() + mb, out_compact.mu.begin() + me, W_INF);
            std::fill(out_compact.md.begin() + mb, out_compact.md.begin() + me, W_INF);
        }
    };
    if (threads <= 1) reset_worker(0);
    else {
        std::vector<std::thread> pool;
        pool.reserve(threads);
        for (uint32_t t = 0; t < threads; ++t) pool.emplace_back(reset_worker, t);
        for (auto& th : pool) th.join();
    }

    populateProfileOriginalArcs(ctx, topo, profile, time_metric, base_met, out_compact, threads);
    ensureCCHLevelSchedule(topo);
    customizeCompactBasicParallel(topo, out_compact, threads);
    return true;
}

static std::shared_ptr<const CCHCompactProfileMetric> acquireCompactProfileMetricInternal(
    const CCHEngineContext& ctx,
    const RoutingVehicleProfile& profile,
    const CCHMetric& time_metric,
    uint32_t num_threads,
    bool* out_cache_hit,
    bool is_warm_refresh)
{
    if (out_cache_hit) *out_cache_hit = false;
    if (!ctx.topo || time_metric.num_arcs != ctx.topo->num_arcs) return nullptr;
    WeatherCacheState& wc = ensureWeatherCache(ctx);

    const uint64_t base_key = computeProfileBaseKey(ctx, profile);
    const uint64_t full_key = computeProfileCacheKey(ctx, profile, time_metric);
    uint64_t my_score = 0;

    {
        std::unique_lock<std::mutex> lk(wc.profile_mtx);
        while (true) {
            // Dọn các bản hết hạn do đổi phiên bản thời tiết
            wc.ram_profiles.erase(
                std::remove_if(wc.ram_profiles.begin(), wc.ram_profiles.end(),
                               [&](const CachedCompactProfileEntry& e) {
                                   return e.weather_version != time_metric.version;
                               }),
                wc.ram_profiles.end());

            // Kiểm tra RAM HIT (O(K), K <= 3..6)
            for (const auto& e : wc.ram_profiles) {
                if (e.full_key == full_key && e.metric) {
                    if (!is_warm_refresh) {
                        auto& fm = wc.freq_table[base_key];
                        fm.base_key = base_key;
                        fm.profile = profile;
                        fm.hit_count += 1;
                        fm.active_units = std::max(1u, profile.active_units_hint);
                        fm.last_access_seq = ++wc.access_seq;
                        if ((wc.access_seq & 63ULL) == 0ULL) {
                            for (auto& kv : wc.freq_table) kv.second.hit_count >>= 1;
                        }
                        wc.stat_hits += 1;
                    }
                    if (out_cache_hit) *out_cache_hit = true;
                    return e.metric;
                }
            }

            // Nếu một luồng khác đang customize đúng hồ sơ full_key này -> chờ dùng chung kết quả
            if (wc.building_keys.count(full_key) > 0) {
                wc.build_cv.wait(lk);
                continue;
            }

            // Ghi nhận lượt gọi vào bảng tần suất Aging-LFU
            auto& fm = wc.freq_table[base_key];
            fm.base_key = base_key;
            fm.profile = profile;
            fm.active_units = std::max(1u, profile.active_units_hint);
            if (!is_warm_refresh) {
                fm.hit_count += 1;
                fm.last_access_seq = ++wc.access_seq;
                if ((wc.access_seq & 63ULL) == 0ULL) {
                    for (auto& kv : wc.freq_table) kv.second.hit_count >>= 1;
                }
                wc.stat_misses += 1;
            } else {
                wc.stat_warm_refreshes += 1;
            }
            my_score = fm.score();
            wc.building_keys.insert(full_key);
            break;
        }
    }

    // Bảo vệ hoàn trả trạng thái building_keys kể cả khi có ngoại lệ
    struct BuildKeyGuard {
        WeatherCacheState& wc;
        uint64_t key;
        ~BuildKeyGuard() {
            std::lock_guard<std::mutex> lk(wc.profile_mtx);
            wc.building_keys.erase(key);
            wc.build_cv.notify_all();
        }
    } guard{wc, full_key};

    // Tuần tự hóa việc cấp phát & customize 406.5 MiB để không bao giờ vọt đỉnh RAM đa luồng;
    // các luồng RAM HIT ở trên hoàn toàn KHÔNG đi qua customize_mtx này.
    std::lock_guard<std::mutex> cust_lk(wc.customize_mtx);

    // Nếu bể RAM đã đầy và điểm LFU của hồ sơ này đủ thăng hạng (>= nạn nhân điểm thấp nhất),
    // giải phóng nạn nhân TRƯỚC khi cấp phát 406.5 MiB mới để giữ trần RAM phẳng.
    bool pre_evicted = false;
    {
        std::lock_guard<std::mutex> lk(wc.profile_mtx);
        if (wc.max_ram_profiles > 0 && wc.ram_profiles.size() >= wc.max_ram_profiles) {
            size_t victim_idx = 0;
            uint64_t victim_score = UINT64_MAX;
            uint64_t victim_seq = UINT64_MAX;
            for (size_t i = 0; i < wc.ram_profiles.size(); ++i) {
                uint64_t sc = 0, sq = 0;
                auto fit = wc.freq_table.find(wc.ram_profiles[i].base_key);
                if (fit != wc.freq_table.end()) {
                    sc = fit->second.score();
                    sq = fit->second.last_access_seq;
                }
                if (sc < victim_score || (sc == victim_score && sq < victim_seq)) {
                    victim_score = sc;
                    victim_seq = sq;
                    victim_idx = i;
                }
            }
            // Chỉ thăng hạng vào bể RAM chính khi điểm vượt trội (hoặc bằng điểm ở ca nhỏ / warm-refresh).
            // Ngược lại (xe đặc thù điểm thấp hơn cả 3 xe chủ lực đang ghim) -> chạy trên ô nháp tạm, không đá xe chủ lực!
            if (my_score > victim_score || (is_warm_refresh && my_score == victim_score)) {
                wc.ram_profiles.erase(wc.ram_profiles.begin() + static_cast<std::ptrdiff_t>(victim_idx));
                wc.stat_evictions += 1;
                pre_evicted = true;
            }
        }
    }
    if (pre_evicted) trimProcessHeap();

    auto built = std::make_shared<CCHCompactProfileMetric>();
    built->cache_key = full_key;
    built->base_key = base_key;
    if (!customizeCompactProfileMetric(ctx, profile, time_metric, *built, num_threads)) {
        return nullptr;
    }
    if (!is_warm_refresh && ctx.topo) {
        bool other_building = false;
        {
            std::lock_guard<std::mutex> lk(wc.profile_mtx);
            other_building = (wc.building_keys.size() > 1);
        }
        if (!other_building) {
            ctx.topo->releaseColdPages();
        }
    }

    {
        std::lock_guard<std::mutex> lk(wc.profile_mtx);
        if (wc.max_ram_profiles > 0 && wc.ram_profiles.size() < wc.max_ram_profiles) {
            wc.ram_profiles.push_back(CachedCompactProfileEntry{
                full_key, base_key, time_metric.version, built
            });
        } else if (wc.max_ram_profiles > 0) {
            // Re-check sau khi customize xong phòng trường hợp slot vừa trống hoặc điểm vượt lên
            size_t victim_idx = 0;
            uint64_t victim_score = UINT64_MAX;
            uint64_t victim_seq = UINT64_MAX;
            for (size_t i = 0; i < wc.ram_profiles.size(); ++i) {
                uint64_t sc = 0, sq = 0;
                auto fit = wc.freq_table.find(wc.ram_profiles[i].base_key);
                if (fit != wc.freq_table.end()) {
                    sc = fit->second.score();
                    sq = fit->second.last_access_seq;
                }
                if (sc < victim_score || (sc == victim_score && sq < victim_seq)) {
                    victim_score = sc;
                    victim_seq = sq;
                    victim_idx = i;
                }
            }
            if (my_score > victim_score) {
                wc.ram_profiles[victim_idx] = CachedCompactProfileEntry{
                    full_key, base_key, time_metric.version, built
                };
                wc.stat_evictions += 1;
            } else {
                // Chạy trên Transient Scratch Slot: trả về cho caller trích ma trận rồi tự thu hồi 406.5 MiB!
                wc.stat_scratch_runs += 1;
            }
        } else {
            wc.stat_scratch_runs += 1;
        }
    }
    return built;
}

std::shared_ptr<const CCHCompactProfileMetric> acquireCompactProfileMetric(
    const CCHEngineContext& ctx,
    const RoutingVehicleProfile& profile,
    const CCHMetric& time_metric,
    uint32_t num_threads,
    bool* out_cache_hit)
{
    return acquireCompactProfileMetricInternal(ctx, profile, time_metric, num_threads, out_cache_hit, false);
}

bool isProfileCached(const CCHEngineContext& ctx,
                     const RoutingVehicleProfile& profile,
                     bool use_base_metric)
{
    if (!ctx.topo || !ctx.weather_cache) return false;
    auto snap = (use_base_metric && ctx.base_snapshot) ? ctx.base_snapshot : ctx.store.acquire();
    if (!snap || !snap->metric) return false;
    const uint64_t full_key = computeProfileCacheKey(ctx, profile, *snap->metric);
    WeatherCacheState& wc = *ctx.weather_cache;
    std::lock_guard<std::mutex> lk(wc.profile_mtx);
    for (const auto& e : wc.ram_profiles) {
        if (e.full_key == full_key && e.weather_version == snap->metric->version && e.metric) {
            return true;
        }
    }
    return false;
}

ProfileCacheStats getProfileCacheStats(const CCHEngineContext& ctx) {
    ProfileCacheStats st;
    if (!ctx.weather_cache) return st;
    WeatherCacheState& wc = *ctx.weather_cache;
    std::lock_guard<std::mutex> lk(wc.profile_mtx);
    st.max_ram_slots = wc.max_ram_profiles;
    st.resident_profiles = wc.ram_profiles.size();
    st.hits = wc.stat_hits;
    st.misses = wc.stat_misses;
    st.scratch_runs = wc.stat_scratch_runs;
    st.evictions = wc.stat_evictions;
    st.warm_refreshes = wc.stat_warm_refreshes;
    return st;
}

void clearProfileRamCache(const CCHEngineContext& ctx, bool reset_frequencies) {
    if (!ctx.weather_cache) return;
    WeatherCacheState& wc = *ctx.weather_cache;
    {
        std::lock_guard<std::mutex> lk(wc.profile_mtx);
        wc.ram_profiles.clear();
        if (reset_frequencies) {
            wc.freq_table.clear();
            wc.access_seq = 0;
            wc.stat_hits = 0;
            wc.stat_misses = 0;
            wc.stat_scratch_runs = 0;
            wc.stat_evictions = 0;
            wc.stat_warm_refreshes = 0;
        }
    }
    trimProcessHeap();
}

void setMaxProfileRamSlots(const CCHEngineContext& ctx, size_t max_slots) {
    WeatherCacheState& wc = ensureWeatherCache(ctx);
    {
        std::lock_guard<std::mutex> lk(wc.profile_mtx);
        wc.max_ram_profiles = max_slots;
        while (wc.ram_profiles.size() > max_slots) {
            size_t victim_idx = 0;
            uint64_t victim_score = UINT64_MAX;
            for (size_t i = 0; i < wc.ram_profiles.size(); ++i) {
                uint64_t sc = 0;
                auto fit = wc.freq_table.find(wc.ram_profiles[i].base_key);
                if (fit != wc.freq_table.end()) sc = fit->second.score();
                if (sc < victim_score) {
                    victim_score = sc;
                    victim_idx = i;
                }
            }
            wc.ram_profiles.erase(wc.ram_profiles.begin() + static_cast<std::ptrdiff_t>(victim_idx));
            wc.stat_evictions += 1;
        }
    }
    trimProcessHeap();
}

namespace {

// Bảng băm phẳng O(1) (~256 KB thay vì 208 MiB) phục vụ truy vấn điểm-tới-điểm trên CCHCompactProfileMetric
struct CompactETreeMap {
    struct Slot {
        uint32_t key = 0;
        uint32_t dist = W_INF;
        uint32_t pred = CCH_NO_NODE;
        uint32_t gen = 0;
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
            if (s.gen == old_gen) {
                set(s.key, s.dist, s.pred);
            }
        }
    }

    inline uint32_t getDist(uint32_t k) const {
        uint32_t idx = (k * 2654435761u) & mask;
        while (table[idx].gen == cur_gen) {
            if (table[idx].key == k) return table[idx].dist;
            idx = (idx + 1) & mask;
        }
        return W_INF;
    }

    inline uint32_t getPred(uint32_t k) const {
        uint32_t idx = (k * 2654435761u) & mask;
        while (table[idx].gen == cur_gen) {
            if (table[idx].key == k) return table[idx].pred;
            idx = (idx + 1) & mask;
        }
        return CCH_NO_NODE;
    }

    inline void set(uint32_t k, uint32_t d, uint32_t p) {
        if ((used + 1) * 2 > table.size()) rehash();
        uint32_t idx = (k * 2654435761u) & mask;
        while (table[idx].gen == cur_gen) {
            if (table[idx].key == k) {
                table[idx].dist = d;
                table[idx].pred = p;
                return;
            }
            idx = (idx + 1) & mask;
        }
        table[idx] = Slot{k, d, p, cur_gen};
        ++used;
    }
};

struct CompactETreePair {
    CompactETreeMap fwd;
    CompactETreeMap bwd;
};

struct CompactETreePool {
    std::mutex mtx;
    std::vector<std::unique_ptr<CompactETreePair>> items;

    std::unique_ptr<CompactETreePair> acquire() {
        {
            std::lock_guard<std::mutex> lk(mtx);
            if (!items.empty()) {
                auto ptr = std::move(items.back());
                items.pop_back();
                return ptr;
            }
        }
        return std::make_unique<CompactETreePair>();
    }

    void release(std::unique_ptr<CompactETreePair> ptr) {
        if (!ptr) return;
        std::lock_guard<std::mutex> lk(mtx);
        if (items.size() < 16) {
            items.push_back(std::move(ptr));
        }
    }
};

static CompactETreePool g_compact_etree_pool;

struct CompactETreeGuard {
    std::unique_ptr<CompactETreePair> ptr;
    CompactETreeGuard() : ptr(g_compact_etree_pool.acquire()) {}
    ~CompactETreeGuard() { g_compact_etree_pool.release(std::move(ptr)); }
};

static void unpackCompactCCHSegment(
    const CCHEngineContext& ctx,
    const CCHTopology& topo,
    const CCHCompactProfileMetric& cm,
    const CCHMetric& time_metric,
    const CCHMetric* base_met,
    const RoutingVehicleProfile& profile,
    uint32_t u_rank,
    uint32_t v_rank,
    std::vector<uint32_t>& out_rank_path)
{
    if (u_rank == v_rank) return;
    bool init_up = (u_rank < v_rank);
    uint32_t init_arc = init_up ? topo.findArc(u_rank, v_rank) : topo.findArc(v_rank, u_rank);
    if (init_arc == CCH_NO_ARC) {
        if (out_rank_path.empty() || out_rank_path.back() != v_rank) out_rank_path.push_back(v_rank);
        return;
    }

    std::vector<std::pair<uint32_t, bool>> stk;
    stk.reserve(64);
    stk.emplace_back(init_arc, init_up);

    while (!stk.empty()) {
        auto [a, up] = stk.back();
        stk.pop_back();

        uint32_t arc1 = CCH_NO_ARC, arc2 = CCH_NO_ARC;
        bool up1 = false, up2 = false;
        if (!findCompactWitness(ctx, topo, cm, time_metric, base_met, profile, a, up, arc1, up1, arc2, up2)) {
            uint32_t to_r = up ? topo.up_head[a] : topo.up_tail[a];
            if (out_rank_path.empty() || out_rank_path.back() != to_r) {
                out_rank_path.push_back(to_r);
            }
        } else {
            stk.emplace_back(arc2, up2);
            stk.emplace_back(arc1, up1);
        }
    }
}

static BackendRouteResult routeNodesCompact(
    const CCHEngineContext& ctx,
    const CCHTopology& topo,
    const CCHCompactProfileMetric& cm,
    const CCHMetric& time_metric,
    const CCHMetric* base_met,
    const RoutingVehicleProfile& profile,
    uint32_t source,
    uint32_t target)
{
    BackendRouteResult res;
    res.metric_version = cm.version;
    if (source >= topo.num_nodes || target >= topo.num_nodes) return res;
    if (source == target) {
        res.valid = true;
        res.dist_ds = 0;
        res.path_nodes = {source};
        return res;
    }

    uint32_t rs = topo.rank[source];
    uint32_t rt = topo.rank[target];
    uint32_t u = rs, v = rt;
    while (u != v) {
        if (u < v) {
            u = topo.parent[u];
            if (u == CCH_NO_NODE) return res;
        } else {
            v = topo.parent[v];
            if (v == CCH_NO_NODE) return res;
        }
    }
    uint32_t lca = u;

    CompactETreeGuard ws_guard;
    auto& tl_fwd = ws_guard.ptr->fwd;
    auto& tl_bwd = ws_guard.ptr->bwd;
    tl_fwd.reset();
    tl_bwd.reset();

    tl_fwd.set(rs, 0u, CCH_NO_NODE);
    for (uint32_t cur = rs; cur != lca; cur = topo.parent[cur]) {
        uint32_t d = tl_fwd.getDist(cur);
        if (d >= W_INF) continue;
        uint32_t as = topo.up_offsets[cur], ae = topo.up_offsets[cur + 1];
        for (uint32_t a = as; a < ae; ++a) {
            uint32_t w = cm.mu[a];
            if (w >= W_INF) continue;
            uint32_t nd = sat_add(d, w);
            uint32_t head = topo.up_head[a];
            if (nd < tl_fwd.getDist(head)) {
                tl_fwd.set(head, nd, cur);
            }
        }
    }

    tl_bwd.set(rt, 0u, CCH_NO_NODE);
    for (uint32_t cur = rt; cur != lca; cur = topo.parent[cur]) {
        uint32_t d = tl_bwd.getDist(cur);
        if (d >= W_INF) continue;
        uint32_t as = topo.up_offsets[cur], ae = topo.up_offsets[cur + 1];
        for (uint32_t a = as; a < ae; ++a) {
            uint32_t w = cm.md[a];
            if (w >= W_INF) continue;
            uint32_t nd = sat_add(d, w);
            uint32_t head = topo.up_head[a];
            if (nd < tl_bwd.getDist(head)) {
                tl_bwd.set(head, nd, cur);
            }
        }
    }

    uint32_t best_dist = W_INF;
    uint32_t meeting = CCH_NO_NODE;
    for (uint32_t cur = lca; cur != CCH_NO_NODE; cur = topo.parent[cur]) {
        uint32_t df = tl_fwd.getDist(cur);
        uint32_t db = tl_bwd.getDist(cur);
        if (df < W_INF && db < W_INF) {
            uint32_t total = sat_add(df, db);
            if (total < best_dist) {
                best_dist = total;
                meeting = cur;
            }
        }
        uint32_t as = topo.up_offsets[cur], ae = topo.up_offsets[cur + 1];
        if (df < best_dist) {
            for (uint32_t a = as; a < ae; ++a) {
                uint32_t w = cm.mu[a];
                if (w >= W_INF) continue;
                uint32_t nd = sat_add(df, w);
                uint32_t head = topo.up_head[a];
                if (nd < tl_fwd.getDist(head)) {
                    tl_fwd.set(head, nd, cur);
                }
            }
        }
        if (db < best_dist) {
            for (uint32_t a = as; a < ae; ++a) {
                uint32_t w = cm.md[a];
                if (w >= W_INF) continue;
                uint32_t nd = sat_add(db, w);
                uint32_t head = topo.up_head[a];
                if (nd < tl_bwd.getDist(head)) {
                    tl_bwd.set(head, nd, cur);
                }
            }
        }
    }

    if (best_dist < W_INF && meeting != CCH_NO_NODE) {
        res.valid = true;
        res.dist_ds = best_dist;

        std::vector<uint32_t> up_chain;
        for (uint32_t cur = meeting; cur != CCH_NO_NODE; cur = tl_fwd.getPred(cur)) {
            up_chain.push_back(cur);
            if (cur == rs) break;
        }
        std::reverse(up_chain.begin(), up_chain.end());

        std::vector<uint32_t> down_chain;
        for (uint32_t cur = meeting; cur != CCH_NO_NODE; cur = tl_bwd.getPred(cur)) {
            down_chain.push_back(cur);
            if (cur == rt) break;
        }

        std::vector<uint32_t> rank_path;
        rank_path.push_back(rs);
        for (size_t i = 0; i + 1 < up_chain.size(); ++i) {
            unpackCompactCCHSegment(ctx, topo, cm, time_metric, base_met, profile, up_chain[i], up_chain[i + 1], rank_path);
        }
        for (size_t i = 0; i + 1 < down_chain.size(); ++i) {
            unpackCompactCCHSegment(ctx, topo, cm, time_metric, base_met, profile, down_chain[i], down_chain[i + 1], rank_path);
        }

        res.path_nodes.reserve(rank_path.size());
        for (uint32_t rk : rank_path) {
            res.path_nodes.push_back(topo.order[rk]);
        }
    }
    return res;
}

} // namespace

CCHRouteResult findShortestPathCCHProfile(const CCHEngineContext& ctx,
                                          const SnapResult& snap_from,
                                          const SnapResult& snap_to,
                                          const RoutingVehicleProfile& profile,
                                          bool use_base_metric)
{
    CCHRouteResult result;
    if (!ctx.topo || !snap_from.valid || !snap_to.valid) return result;
    auto snap = use_base_metric && ctx.base_snapshot ? ctx.base_snapshot : ctx.store.acquire();
    if (!snap || !snap->metric) return result;
    result.metric_version = snap->version;

    const CCHTopology& topo = *ctx.topo;
    const CCHMetric& time_metric = *snap->metric;
    const CCHMetric* base_met = (ctx.base_snapshot && ctx.base_snapshot->metric) ? ctx.base_snapshot->metric.get() : nullptr;

    auto cost_metric = acquireCompactProfileMetric(ctx, profile, time_metric, 0, nullptr);
    if (!cost_metric) {
        return result;
    }

    uint32_t u_s = snap_from.edge_u, v_s = snap_from.edge_v;
    uint32_t u_t = snap_to.edge_u,   v_t = snap_to.edge_v;
    double t_s = snap_from.t, t_t = snap_to.t;

    uint32_t cw_s_fwd = lookupCompactEdgeWeightDS(topo, *cost_metric, time_metric, u_s, v_s, &ctx, &profile);
    uint32_t cw_s_rev = lookupCompactEdgeWeightDS(topo, *cost_metric, time_metric, v_s, u_s, &ctx, &profile);
    uint32_t cw_t_fwd = lookupCompactEdgeWeightDS(topo, *cost_metric, time_metric, u_t, v_t, &ctx, &profile);
    uint32_t cw_t_rev = lookupCompactEdgeWeightDS(topo, *cost_metric, time_metric, v_t, u_t, &ctx, &profile);

    if (u_s == u_t && v_s == v_t) {
        if (t_s <= t_t && cw_s_fwd < W_INF) {
            uint32_t tw = lookupEdgeWeightDS(topo, time_metric, u_s, v_s);
            result.valid = true;
            result.time_s = ds_to_seconds(static_cast<uint32_t>(std::round((t_t - t_s) * tw)));
            result.distance_m = haversine(snap_from.proj_lat, snap_from.proj_lon, snap_to.proj_lat, snap_to.proj_lon);
            result.estimated_fuel_usd = (result.distance_m / 1000.0) * profile.empty_fuel_l_per_km * profile.fuel_price_per_l_usd;
            result.generalized_cost_usd = result.time_s * (profile.cost_per_hour_usd / 3600.0) + result.estimated_fuel_usd;
            result.path_coords = {{snap_from.proj_lat, snap_from.proj_lon}, {snap_to.proj_lat, snap_to.proj_lon}};
            result.path_nodes = {u_s, v_s};
            return result;
        }
        if (t_s > t_t && cw_s_rev < W_INF) {
            uint32_t tw = lookupEdgeWeightDS(topo, time_metric, v_s, u_s);
            result.valid = true;
            result.time_s = ds_to_seconds(static_cast<uint32_t>(std::round((t_s - t_t) * tw)));
            result.distance_m = haversine(snap_from.proj_lat, snap_from.proj_lon, snap_to.proj_lat, snap_to.proj_lon);
            result.estimated_fuel_usd = (result.distance_m / 1000.0) * profile.empty_fuel_l_per_km * profile.fuel_price_per_l_usd;
            result.generalized_cost_usd = result.time_s * (profile.cost_per_hour_usd / 3600.0) + result.estimated_fuel_usd;
            result.path_coords = {{snap_from.proj_lat, snap_from.proj_lon}, {snap_to.proj_lat, snap_to.proj_lon}};
            result.path_nodes = {v_s, u_s};
            return result;
        }
    }

    struct Cand { uint32_t node; uint32_t cost_off; uint32_t time_off; };
    std::vector<Cand> sources, targets;
    uint32_t tw_s_fwd = lookupEdgeWeightDS(topo, time_metric, u_s, v_s, &ctx);
    uint32_t tw_s_rev = lookupEdgeWeightDS(topo, time_metric, v_s, u_s, &ctx);
    uint32_t tw_t_fwd = lookupEdgeWeightDS(topo, time_metric, u_t, v_t, &ctx);
    uint32_t tw_t_rev = lookupEdgeWeightDS(topo, time_metric, v_t, u_t, &ctx);

    if (t_s <= 1e-6) {
        sources.push_back({u_s, 0u, 0u});
    } else if (t_s >= 1.0 - 1e-6) {
        sources.push_back({v_s, 0u, 0u});
    } else {
        if (cw_s_rev < W_INF) {
            sources.push_back({u_s, static_cast<uint32_t>(std::round(t_s * cw_s_rev)), static_cast<uint32_t>(std::round(t_s * tw_s_rev))});
        }
        if (cw_s_fwd < W_INF) {
            sources.push_back({v_s, static_cast<uint32_t>(std::round((1.0 - t_s) * cw_s_fwd)), static_cast<uint32_t>(std::round((1.0 - t_s) * tw_s_fwd))});
        }
    }
    if (sources.empty()) sources.push_back({(t_s < 0.5 ? u_s : v_s), 0u, 0u});

    if (t_t <= 1e-6) {
        targets.push_back({u_t, 0u, 0u});
    } else if (t_t >= 1.0 - 1e-6) {
        targets.push_back({v_t, 0u, 0u});
    } else {
        if (cw_t_fwd < W_INF) {
            targets.push_back({u_t, static_cast<uint32_t>(std::round(t_t * cw_t_fwd)), static_cast<uint32_t>(std::round(t_t * tw_t_fwd))});
        }
        if (cw_t_rev < W_INF) {
            targets.push_back({v_t, static_cast<uint32_t>(std::round((1.0 - t_t) * cw_t_rev)), static_cast<uint32_t>(std::round((1.0 - t_t) * tw_t_rev))});
        }
    }
    if (targets.empty()) targets.push_back({(t_t < 0.5 ? u_t : v_t), 0u, 0u});

    uint32_t best_cost = W_INF;
    uint32_t best_time_off = 0;
    BackendRouteResult best_core;

    for (const auto& s : sources) {
        for (const auto& t : targets) {
            BackendRouteResult r = routeNodesCompact(ctx, topo, *cost_metric, time_metric, base_met, profile, s.node, t.node);
            if (!r.valid) continue;
            uint32_t total_c = sat_add(sat_add(s.cost_off, r.dist_ds), t.cost_off);
            if (total_c < best_cost) {
                best_cost = total_c;
                best_time_off = s.time_off + t.time_off;
                best_core = std::move(r);
            }
        }
    }
    if (!best_core.valid) return result;

    result.valid = true;
    result.path_nodes = std::move(best_core.path_nodes);
    result.path_coords.reserve(result.path_nodes.size() + 2);
    result.path_coords.push_back({snap_from.proj_lat, snap_from.proj_lon});
    for (uint32_t nid : result.path_nodes) {
        result.path_coords.push_back({ctx.nodeLat(nid), ctx.nodeLon(nid)});
    }
    result.path_coords.push_back({snap_to.proj_lat, snap_to.proj_lon});

    // Giải nén chính xác time_s, distance_m, toll_usd, fuel_usd dọc theo các cạnh gốc trên path_nodes
    uint32_t sum_time_ds = best_time_off;
    uint32_t sum_toll_cents = 0;
    double sum_dist_m = haversine(snap_from.proj_lat, snap_from.proj_lon,
                                  ctx.nodeLat(result.path_nodes.front()), ctx.nodeLon(result.path_nodes.front()))
                      + haversine(ctx.nodeLat(result.path_nodes.back()), ctx.nodeLon(result.path_nodes.back()),
                                  snap_to.proj_lat, snap_to.proj_lon);
    double sum_fuel_usd = (sum_dist_m / 1000.0) * profile.empty_fuel_l_per_km * profile.fuel_price_per_l_usd;
    const bool has_ac = (ctx.has_arc_classes && ctx.arc_class_u.size() == topo.num_arcs && ctx.arc_class_d.size() == topo.num_arcs);

    for (size_t i = 1; i < result.path_nodes.size(); ++i) {
        uint32_t u = result.path_nodes[i - 1];
        uint32_t v = result.path_nodes[i];
        double seg_d = haversine(ctx.nodeLat(u), ctx.nodeLon(u), ctx.nodeLat(v), ctx.nodeLon(v));
        sum_dist_m += seg_d;

        uint32_t ru = topo.rank[u], rv = topo.rank[v];
        bool is_up = (ru < rv);
        uint32_t arc = is_up ? topo.findArc(ru, rv) : topo.findArc(rv, u < topo.num_nodes ? topo.rank[u] : 0);
        if (arc != CCH_NO_ARC) {
            uint32_t t_ds = is_up ? time_metric.mu[arc] : time_metric.md[arc];
            if (t_ds < W_INF) sum_time_ds += t_ds;
            uint8_t rc = (has_ac && (is_up ? ctx.arc_class_u[arc] : ctx.arc_class_d[arc]) < 4u)
                ? (is_up ? ctx.arc_class_u[arc] : ctx.arc_class_d[arc]) : 3u;
            double gamma = computeMetricFuelGamma(time_metric, base_met, arc, is_up, rc);
            sum_fuel_usd += (seg_d / 1000.0) * profile.empty_fuel_l_per_km * profile.fuel_price_per_l_usd * gamma;
            if (ctx.has_arc_restrictions) {
                const ArcRestrictionEntry* r = ctx.arc_restrictions.find(arc, is_up);
                uint32_t tc = computeEntryTollCents(r, profile);
                if (tc > 0) {
                    sum_toll_cents += tc;
                    result.gantries_crossed.push_back(r->gantry_id);
                }
            }
        }
    }

    result.time_s = ds_to_seconds(sum_time_ds);
    result.distance_m = sum_dist_m;
    result.toll_usd = static_cast<double>(sum_toll_cents) / 100.0;
    result.estimated_fuel_usd = sum_fuel_usd;
    result.generalized_cost_usd = result.time_s * (profile.cost_per_hour_usd / 3600.0)
                                + (result.distance_m / 1000.0) * profile.wear_cost_per_km_usd
                                + result.estimated_fuel_usd
                                + result.toll_usd;
    return result;
}
