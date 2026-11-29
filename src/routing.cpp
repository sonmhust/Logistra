#include "routing.h"
#include "haversine.h"
#include "snap_tree.h"
#include <queue>
#include <limits>
#include <algorithm>
#include <iostream>
#include <unordered_map>
#include <list>
#include <cmath>
#include <cstdint>
#include <mutex>
#include <array>
#include <atomic>

// Cấu trúc trạng thái cho Priority Queue (P1.2: uint32_t deciseconds)
struct PQState {
    uint32_t dist;
    uint32_t node;
    bool operator>(const PQState& other) const {
        return dist > other.dist;
    }
};

// ===== Workspace tái sử dụng giữa các query (Amortized Allocation) =====
// Thay vì allocate ~30 MB (4 vector × 1.85M phần tử) mới cho mỗi query,
// workspace allocate 1 lần duy nhất khi query đầu tiên chạy.
// Sau mỗi query, chỉ reset các node đã chạm (~1000 node) — O(visited) thay vì O(N).
// P1.3: Sử dụng thread_local để đảm bảo thread-safety tuyệt đối, không data-race giữa các luồng.

struct QueryWorkspace {
    std::vector<uint32_t> dist_f, dist_b; // P1.2: deciseconds uint32_t
    std::vector<uint32_t> parent_f, parent_b;
    std::vector<uint32_t> touched;  // danh sách node đã bị sửa đổi
    uint32_t capacity = 0;

    // Allocate 1 lần duy nhất (hoặc khi graph đổi kích thước)
    void init(uint32_t n) {
        capacity = n;
        dist_f.assign(n, W_INF);
        dist_b.assign(n, W_INF);
        parent_f.assign(n, NO_EDGE);
        parent_b.assign(n, NO_EDGE);
        touched.reserve(8192);
    }

    // Reset chỉ các node đã chạm về trạng thái ban đầu — O(visited)
    void reset() {
        for (uint32_t u : touched) {
            dist_f[u] = W_INF;
            dist_b[u] = W_INF;
            parent_f[u] = NO_EDGE;
            parent_b[u] = NO_EDGE;
        }
        touched.clear();
    }

    // Đánh dấu node đã chạm (gọi TRƯỚC khi ghi dist/parent)
    // Chỉ thêm vào danh sách nếu node chưa từng bị chạm trong query này
    void touch(uint32_t u) {
        if (dist_f[u] >= W_INF && dist_b[u] >= W_INF) {
            touched.push_back(u);
        }
    }
};

// P1.3: Thread-local workspace — mỗi luồng sở hữu 1 workspace độc lập
static thread_local QueryWorkspace tl_workspace;

// ===== GPS Snap Sharded LRU Cache (P1.3) =====
// Key: GPS tọa độ được round đến ~1.1m precision (5 chữ số thập phân).
// Sharded Cache 16 phân vùng, mỗi phân vùng có std::mutex độc lập.
// Tránh lock contention khi nhiều luồng truy vấn API đồng thời.

static constexpr int SNAP_SHARDS = 16;
static constexpr int SNAP_PER_SHARD_CAPACITY = 16; // 16 * 16 = 256 entries

// Round tọa độ đến 5 chữ số thập phân (~1.1m precision)
inline int32_t quantize(double v) {
    return static_cast<int32_t>(std::round(v * 1e5));
}

struct SnapCacheKey {
    int32_t qlat;
    int32_t qlon;
    bool operator==(const SnapCacheKey& o) const {
        return qlat == o.qlat && qlon == o.qlon;
    }
};

struct SnapCacheKeyHash {
    size_t operator()(const SnapCacheKey& k) const noexcept {
        uint64_t combined = (static_cast<uint64_t>(static_cast<uint32_t>(k.qlat)) << 32)
                          | static_cast<uint32_t>(k.qlon);
        combined ^= combined >> 33;
        combined *= 0xff51afd7ed558ccdULL;
        combined ^= combined >> 33;
        return static_cast<size_t>(combined);
    }
};

struct SnapLRUShard {
    std::mutex mtx;
    using KeyList   = std::list<SnapCacheKey>;
    using CacheMap  = std::unordered_map<SnapCacheKey, std::pair<SnapResult, KeyList::iterator>, SnapCacheKeyHash>;

    KeyList  lru_list;
    CacheMap cache_map;

    bool get(int32_t qlat, int32_t qlon, SnapResult& out) {
        std::lock_guard<std::mutex> lock(mtx);
        SnapCacheKey key{qlat, qlon};
        auto it = cache_map.find(key);
        if (it == cache_map.end()) return false;
        lru_list.splice(lru_list.begin(), lru_list, it->second.second);
        out = it->second.first;
        return true;
    }

    void put(int32_t qlat, int32_t qlon, const SnapResult& result) {
        std::lock_guard<std::mutex> lock(mtx);
        SnapCacheKey key{qlat, qlon};
        auto it = cache_map.find(key);
        if (it != cache_map.end()) {
            it->second.first = result;
            lru_list.splice(lru_list.begin(), lru_list, it->second.second);
            return;
        }
        if (static_cast<int>(cache_map.size()) >= SNAP_PER_SHARD_CAPACITY) {
            cache_map.erase(lru_list.back());
            lru_list.pop_back();
        }
        lru_list.push_front(key);
        cache_map[key] = {result, lru_list.begin()};
    }
};

struct ShardedSnapCache {
    std::array<SnapLRUShard, SNAP_SHARDS> shards;
    std::atomic<uint64_t> hits{0};
    std::atomic<uint64_t> misses{0};

    SnapLRUShard& get_shard(int32_t qlat, int32_t qlon) {
        SnapCacheKey key{qlat, qlon};
        size_t h = SnapCacheKeyHash{}(key);
        return shards[h & (SNAP_SHARDS - 1)];
    }

    bool get(int32_t qlat, int32_t qlon, SnapResult& out) {
        return get_shard(qlat, qlon).get(qlat, qlon, out);
    }

    void put(int32_t qlat, int32_t qlon, const SnapResult& result) {
        get_shard(qlat, qlon).put(qlat, qlon, result);
    }
};

static ShardedSnapCache g_sharded_snap_cache;

// Public wrapper: snap với Sharded LRU cache thread-safe (P1.3, P1.5)
SnapResult snapNearestCached(const SnapTree& tree, const CHGraphQuery& graph,
                              double lat, double lon) {
    int32_t qlat = quantize(lat);
    int32_t qlon = quantize(lon);

    SnapResult cached;
    if (g_sharded_snap_cache.get(qlat, qlon, cached)) {
        g_sharded_snap_cache.hits.fetch_add(1, std::memory_order_relaxed);
        return cached;
    }

    g_sharded_snap_cache.misses.fetch_add(1, std::memory_order_relaxed);
    SnapResult result = snapNearestQuery(tree, graph, lat, lon);
    g_sharded_snap_cache.put(qlat, qlon, result);
    return result;
}

SnapCacheStats getSnapCacheStats() {
    return {
        g_sharded_snap_cache.hits.load(std::memory_order_relaxed),
        g_sharded_snap_cache.misses.load(std::memory_order_relaxed)
    };
}

// Hàm đệ quy giải nén các shortcut tiến (Forward)
static void unpackForwardEdge(const CHGraphQuery& graph, uint32_t u, uint32_t v, uint8_t mode, std::vector<uint32_t>& path_nodes) {
    uint32_t start = graph.fwd_offset[u];
    uint32_t end   = graph.fwd_offset[u + 1];
    
    uint32_t best_edge   = NO_EDGE;
    uint32_t best_weight = W_INF; // P1.2: uint32_t ds

    for (uint32_t e = start; e < end; e++) {
        const auto& edge = graph.fwd_hot[e];
        if (edge.target == v && (edge.transport_mode & mode)) {
            if (edge.weight_ds < best_weight) {
                best_weight = edge.weight_ds;
                best_edge = e;
            }
        }
    }

    if (best_edge == NO_EDGE) {
        if (path_nodes.empty() || path_nodes.back() != v) {
            path_nodes.push_back(v);
        }
        return;
    }

    uint32_t mid = graph.fwd_cold[best_edge].mid_node;
    if (mid == NO_SHORTCUT) {
        if (path_nodes.empty() || path_nodes.back() != v) {
            path_nodes.push_back(v);
        }
    } else {
        unpackForwardEdge(graph, u, mid, mode, path_nodes);
        unpackForwardEdge(graph, mid, v, mode, path_nodes);
    }
}

// Hàm đệ quy giải nén các shortcut lùi (Backward)
static void unpackBackwardEdge(const CHGraphQuery& graph, uint32_t w, uint32_t u, uint8_t mode, std::vector<uint32_t>& path_nodes) {
    uint32_t start = graph.bwd_offset[w];
    uint32_t end   = graph.bwd_offset[w + 1];
    
    uint32_t best_edge   = NO_EDGE;
    uint32_t best_weight = W_INF; // P1.2: uint32_t ds

    for (uint32_t e = start; e < end; e++) {
        const auto& edge = graph.bwd_hot[e];
        if (edge.target == u && (edge.transport_mode & mode)) {
            if (edge.weight_ds < best_weight) {
                best_weight = edge.weight_ds;
                best_edge = e;
            }
        }
    }

    if (best_edge == NO_EDGE) {
        if (path_nodes.empty() || path_nodes.back() != w) {
            path_nodes.push_back(w);
        }
        return;
    }

    uint32_t mid = graph.bwd_cold[best_edge].mid_node;
    if (mid == NO_SHORTCUT) {
        if (path_nodes.empty() || path_nodes.back() != w) {
            path_nodes.push_back(w);
        }
    } else {
        unpackBackwardEdge(graph, mid, u, mode, path_nodes);
        unpackBackwardEdge(graph, w, mid, mode, path_nodes);
    }
}

RouteResult findShortestPathCH(const CHGraphQuery& graph, uint32_t source, uint32_t target, uint8_t transport_mode) {
    RouteResult result;
    if (source >= graph.num_nodes || target >= graph.num_nodes) return result;

    if (source == target) {
        result.valid = true;
        result.path_coords.push_back({graph.lat[source], graph.lon[source]});
        result.path_nodes.push_back(source);
        return result;
    }

    // Lazy init thread_local workspace (P1.3: Thread-safe)
    if (tl_workspace.capacity < graph.num_nodes) {
        tl_workspace.init(graph.num_nodes);
    }
    tl_workspace.reset();  // Reset chỉ các node đã chạm từ query trước — O(visited)

    // Reference aliases
    auto& dist_f   = tl_workspace.dist_f;
    auto& dist_b   = tl_workspace.dist_b;
    auto& parent_f = tl_workspace.parent_f;
    auto& parent_b = tl_workspace.parent_b;

    std::priority_queue<PQState, std::vector<PQState>, std::greater<PQState>> pq_f;
    std::priority_queue<PQState, std::vector<PQState>, std::greater<PQState>> pq_b;

    tl_workspace.touch(source);
    dist_f[source] = 0u;
    pq_f.push({0u, source});

    tl_workspace.touch(target);
    dist_b[target] = 0u;
    pq_b.push({0u, target});

    uint32_t best_weight = W_INF;
    uint32_t meet_node   = NO_EDGE;

    while (!pq_f.empty() || !pq_b.empty()) {
        uint32_t min_f = pq_f.empty() ? W_INF : pq_f.top().dist;
        uint32_t min_b = pq_b.empty() ? W_INF : pq_b.top().dist;

        if (sat_add(min_f, min_b) >= best_weight) {
            break; // Gặp nhau và không thể có đường ngắn hơn
        }

        if (!pq_f.empty() && (pq_b.empty() || min_f <= min_b)) {
            auto [d, u] = pq_f.top();
            pq_f.pop();

            if (d > dist_f[u]) continue;

            if (dist_b[u] != W_INF && sat_add(d, dist_b[u]) < best_weight) {
                best_weight = sat_add(d, dist_b[u]);
                meet_node = u;
            }

            uint32_t start = graph.fwd_offset[u];
            uint32_t end   = graph.fwd_offset[u + 1];
            for (uint32_t i = start; i < end; i++) {
                const auto& edge = graph.fwd_hot[i];
                if ((edge.transport_mode & transport_mode) == 0) continue;
                
                uint32_t v = edge.target;
                if (graph.rank[v] < graph.rank[u]) continue;

                uint32_t new_dist = sat_add(d, edge.weight_ds);
                if (new_dist < dist_f[v]) {
                    tl_workspace.touch(v);
                    dist_f[v] = new_dist;
                    parent_f[v] = u;
                    pq_f.push({new_dist, v});
                }
            }
        } else {
            auto [d, u] = pq_b.top();
            pq_b.pop();

            if (d > dist_b[u]) continue;

            if (dist_f[u] != W_INF && sat_add(dist_f[u], d) < best_weight) {
                best_weight = sat_add(dist_f[u], d);
                meet_node = u;
            }

            uint32_t start = graph.bwd_offset[u];
            uint32_t end   = graph.bwd_offset[u + 1];
            for (uint32_t i = start; i < end; i++) {
                const auto& edge = graph.bwd_hot[i];
                if ((edge.transport_mode & transport_mode) == 0) continue;

                uint32_t v = edge.target;
                if (graph.rank[v] < graph.rank[u]) continue;

                uint32_t new_dist = sat_add(d, edge.weight_ds);
                if (new_dist < dist_b[v]) {
                    tl_workspace.touch(v);
                    dist_b[v] = new_dist;
                    parent_b[v] = u;
                    pq_b.push({new_dist, v});
                }
            }
        }
    }

    if (meet_node == NO_EDGE) {
        return result;
    }

    result.valid  = true;
    result.time_s = ds_to_seconds(best_weight); // P1.2: chuyển deciseconds sang giây thực

    // Unpack nửa forward (từ source đến meet_node)
    std::vector<uint32_t> fwd_path;
    uint32_t curr = meet_node;
    while (curr != source) {
        fwd_path.push_back(curr);
        curr = parent_f[curr];
    }
    fwd_path.push_back(source);
    std::reverse(fwd_path.begin(), fwd_path.end());

    result.path_nodes.push_back(source);
    for (size_t i = 0; i + 1 < fwd_path.size(); i++) {
        unpackForwardEdge(graph, fwd_path[i], fwd_path[i+1], transport_mode, result.path_nodes);
    }

    // Unpack nửa backward (từ meet_node đến target)
    std::vector<uint32_t> bwd_path;
    curr = meet_node;
    while (curr != target) {
        bwd_path.push_back(curr);
        curr = parent_b[curr];
    }
    bwd_path.push_back(target);

    for (size_t i = 0; i + 1 < bwd_path.size(); i++) {
        unpackBackwardEdge(graph, bwd_path[i+1], bwd_path[i], transport_mode, result.path_nodes);
    }

    // Tính tổng distance (Haversine) và ghi tọa độ
    double total_dist = 0.0;
    for (size_t i = 0; i < result.path_nodes.size(); i++) {
        uint32_t node = result.path_nodes[i];
        result.path_coords.push_back({graph.lat[node], graph.lon[node]});
        
        if (i > 0) {
            uint32_t prev = result.path_nodes[i - 1];
            total_dist += haversine(graph.lat[prev], graph.lon[prev], graph.lat[node], graph.lon[node]);
        }
    }
    
    result.distance_m = total_dist;
    return result;
}

// Helper tìm cạnh gốc u -> v (non-shortcut)
static bool findOriginalEdge(const CHGraphQuery& graph, uint32_t u, uint32_t v, uint32_t& out_weight_ds, uint8_t& out_mode) {
    if (u >= graph.num_nodes || v >= graph.num_nodes) return false;
    uint32_t start = graph.fwd_offset[u];
    uint32_t end   = graph.fwd_offset[u + 1];
    for (uint32_t e = start; e < end; e++) {
        if (graph.fwd_hot[e].target == v && graph.fwd_cold[e].mid_node == NO_SHORTCUT) {
            out_weight_ds = graph.fwd_hot[e].weight_ds;
            out_mode      = graph.fwd_hot[e].transport_mode;
            return true;
        }
    }
    return false;
}

// P1.4: Routing giữa 2 điểm snap (xét 2 đầu mút + trường hợp cùng cạnh)
RouteResult findShortestPathCHEndpoints(const CHGraphQuery& graph,
                                       const SnapResult& snap_from,
                                       const SnapResult& snap_to,
                                       uint8_t transport_mode)
{
    RouteResult result;
    if (!snap_from.valid || !snap_to.valid) return result;

    uint32_t u_s = snap_from.edge_u, v_s = snap_from.edge_v;
    uint32_t u_t = snap_to.edge_u,   v_t = snap_to.edge_v;
    double t_s = snap_from.t;
    double t_t = snap_to.t;

    // Tìm trọng số gốc của 2 cạnh
    uint32_t w_s_fwd = W_INF, w_s_rev = W_INF;
    uint8_t mode_s_fwd = 0, mode_s_rev = 0;
    bool has_s_fwd = findOriginalEdge(graph, u_s, v_s, w_s_fwd, mode_s_fwd) && (mode_s_fwd & transport_mode);
    bool has_s_rev = findOriginalEdge(graph, v_s, u_s, w_s_rev, mode_s_rev) && (mode_s_rev & transport_mode);

    uint32_t w_t_fwd = W_INF, w_t_rev = W_INF;
    uint8_t mode_t_fwd = 0, mode_t_rev = 0;
    bool has_t_fwd = findOriginalEdge(graph, u_t, v_t, w_t_fwd, mode_t_fwd) && (mode_t_fwd & transport_mode);
    bool has_t_rev = findOriginalEdge(graph, v_t, u_t, w_t_rev, mode_t_rev) && (mode_t_rev & transport_mode);

    // 1. Kiểm tra trường hợp đặc biệt: CÙNG CẠNH (same edge)
    if (u_s == u_t && v_s == v_t) {
        if (t_s <= t_t && has_s_fwd) {
            result.valid = true;
            uint32_t seg_weight = static_cast<uint32_t>(std::round((t_t - t_s) * w_s_fwd));
            result.time_s = ds_to_seconds(seg_weight);
            result.distance_m = haversine(snap_from.proj_lat, snap_from.proj_lon, snap_to.proj_lat, snap_to.proj_lon);
            result.path_coords = {
                {snap_from.proj_lat, snap_from.proj_lon},
                {snap_to.proj_lat,   snap_to.proj_lon}
            };
            result.path_nodes = {u_s, v_s};
            return result;
        } else if (t_s > t_t && has_s_rev) {
            result.valid = true;
            uint32_t seg_weight = static_cast<uint32_t>(std::round((t_s - t_t) * w_s_rev));
            result.time_s = ds_to_seconds(seg_weight);
            result.distance_m = haversine(snap_from.proj_lat, snap_from.proj_lon, snap_to.proj_lat, snap_to.proj_lon);
            result.path_coords = {
                {snap_from.proj_lat, snap_from.proj_lon},
                {snap_to.proj_lat,   snap_to.proj_lon}
            };
            result.path_nodes = {v_s, u_s};
            return result;
        }
    }

    // 2. Tính offset chi phí 2 đầu mút
    uint32_t off_v_s = has_s_fwd ? static_cast<uint32_t>(std::round((1.0 - t_s) * w_s_fwd)) : W_INF;
    uint32_t off_u_s = has_s_rev ? static_cast<uint32_t>(std::round(t_s * w_s_rev)) : W_INF;

    uint32_t off_u_t = has_t_fwd ? static_cast<uint32_t>(std::round(t_t * w_t_fwd)) : W_INF;
    uint32_t off_v_t = has_t_rev ? static_cast<uint32_t>(std::round((1.0 - t_t) * w_t_rev)) : W_INF;

    struct CandSrc { uint32_t node; uint32_t off; };
    struct CandDst { uint32_t node; uint32_t off; };

    std::vector<CandSrc> sources;
    if (off_u_s < W_INF) sources.push_back({u_s, off_u_s});
    if (off_v_s < W_INF) sources.push_back({v_s, off_v_s});
    if (sources.empty()) {
        sources.push_back({(t_s < 0.5 ? u_s : v_s), 0u});
    }

    std::vector<CandDst> targets;
    if (off_u_t < W_INF) targets.push_back({u_t, off_u_t});
    if (off_v_t < W_INF) targets.push_back({v_t, off_v_t});
    if (targets.empty()) {
        targets.push_back({(t_t < 0.5 ? u_t : v_t), 0u});
    }

    uint32_t best_total_cost = W_INF;
    RouteResult best_route;

    for (const auto& s : sources) {
        for (const auto& t : targets) {
            RouteResult r = findShortestPathCH(graph, s.node, t.node, transport_mode);
            if (!r.valid) continue;

            uint32_t route_ds = static_cast<uint32_t>(std::round(r.time_s * 10.0));
            uint32_t total_ds = sat_add(sat_add(s.off, route_ds), t.off);

            if (total_ds < best_total_cost) {
                best_total_cost = total_ds;
                best_route = std::move(r);
                best_route.time_s = ds_to_seconds(total_ds);
            }
        }
    }

    if (!best_route.valid) return result;

    // Gắn thêm tọa độ điểm chiếu snap_from và snap_to
    std::vector<std::pair<double, double>> final_coords;
    final_coords.reserve(best_route.path_coords.size() + 2);
    final_coords.push_back({snap_from.proj_lat, snap_from.proj_lon});
    for (const auto& pt : best_route.path_coords) {
        final_coords.push_back(pt);
    }
    final_coords.push_back({snap_to.proj_lat, snap_to.proj_lon});
    best_route.path_coords = std::move(final_coords);

    double total_dist = 0.0;
    for (size_t i = 1; i < best_route.path_coords.size(); i++) {
        total_dist += haversine(best_route.path_coords[i - 1].first, best_route.path_coords[i - 1].second,
                                best_route.path_coords[i].first,     best_route.path_coords[i].second);
    }
    best_route.distance_m = total_dist;

    return best_route;
}
