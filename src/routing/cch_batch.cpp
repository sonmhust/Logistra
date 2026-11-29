#include "routing/cch_batch.h"
#include "routing/polyline.h"
#include <algorithm>
#include <cmath>
#include <numeric>
#include <thread>
#include <unordered_map>

namespace {

struct BatchKey {
    int32_t la, lo_a, lb, lo_b;
    uint8_t mode;
    bool use_base;
    bool operator==(const BatchKey& o) const {
        return la == o.la && lo_a == o.lo_a && lb == o.lb && lo_b == o.lo_b &&
               mode == o.mode && use_base == o.use_base;
    }
};

struct BatchKeyHash {
    size_t operator()(const BatchKey& k) const {
        size_t h = static_cast<size_t>(static_cast<uint32_t>(k.la)) * 73856093u;
        h ^= static_cast<size_t>(static_cast<uint32_t>(k.lo_a)) * 19349663u;
        h ^= static_cast<size_t>(static_cast<uint32_t>(k.lb)) * 83492791u;
        h ^= static_cast<size_t>(static_cast<uint32_t>(k.lo_b)) * 2971215073u;
        h ^= static_cast<size_t>(k.mode) ^ (static_cast<size_t>(k.use_base) << 8);
        return h;
    }
};

static int32_t quant5(double deg) {
    return static_cast<int32_t>(std::llround(deg * 100000.0));
}

static BatchRouteItemResult solveOne(
    const CCHEngineContext& ctx,
    const SnapTree& tree,
    const BatchRouteReq& req,
    uint64_t metric_ver,
    double max_snap_dist_m)
{
    BatchRouteItemResult item;
    item.metric_version = metric_ver;

    // Lớp 1: Kiểm tra Bounding Box bản đồ
    if (!ctx.isWithinBounds(req.lat_a, req.lon_a) || !ctx.isWithinBounds(req.lat_b, req.lon_b)) {
        item.error_code = "out_of_bounds";
        return item;
    }

    SnapResult sf = snapNearestCCHCached(tree, ctx, req.lat_a, req.lon_a);
    SnapResult st = snapNearestCCHCached(tree, ctx, req.lat_b, req.lon_b);

    // Lớp 2: Kiểm tra khoảng cách snap tối đa
    if (!sf.valid || !st.valid || sf.dist_m > max_snap_dist_m || st.dist_m > max_snap_dist_m) {
        item.error_code = "snap_too_far";
        return item;
    }

    CCHRouteResult r = findShortestPathCCHEndpoints(ctx, sf, st, req.use_base_metric);
    if (!r.valid) {
        item.error_code = "no_path";
        return item;
    }

    item.valid = true;
    item.error_code = "ok";
    item.distance_m = r.distance_m;
    item.time_s = r.time_s;
    item.metric_version = r.metric_version;

    item.snap_from_lat = sf.proj_lat;
    item.snap_from_lon = sf.proj_lon;
    item.snap_from_dist_m = sf.dist_m;
    item.snap_from_t = sf.t;

    item.snap_to_lat = st.proj_lat;
    item.snap_to_lon = st.proj_lon;
    item.snap_to_dist_m = st.dist_m;
    item.snap_to_t = st.t;

    if (req.include_polyline) {
        item.polyline = encodePolyline(r.path_coords);
    }
    if (req.include_coords) {
        item.path_coords = std::move(r.path_coords);
    }
    return item;
}

} // namespace

std::vector<BatchRouteItemResult> routeBatchCCH(
    const CCHEngineContext& ctx,
    const SnapTree& tree,
    const std::vector<BatchRouteReq>& reqs,
    uint32_t num_threads,
    double max_snap_dist_m)
{
    size_t n = reqs.size();
    std::vector<BatchRouteItemResult> results(n);
    if (n == 0) return results;

    auto snap = ctx.store.acquire();
    if (!ctx.topo || !snap || !snap->metric) {
        for (auto& r : results) r.error_code = "engine_not_ready";
        return results;
    }
    uint64_t ver = snap->version;

    // 1. Singleflight: gộp các request trùng (cell_s, cell_t, mode)
    std::unordered_map<BatchKey, size_t, BatchKeyHash> unique_map;
    unique_map.reserve(n);
    std::vector<size_t> req_to_unique(n);
    std::vector<size_t> unique_rep_idx;
    unique_rep_idx.reserve(n);

    for (size_t i = 0; i < n; ++i) {
        BatchKey key{
            quant5(reqs[i].lat_a), quant5(reqs[i].lon_a),
            quant5(reqs[i].lat_b), quant5(reqs[i].lon_b),
            reqs[i].mode,
            reqs[i].use_base_metric
        };
        auto [it, inserted] = unique_map.emplace(key, unique_rep_idx.size());
        if (inserted) {
            unique_rep_idx.push_back(i);
        }
        req_to_unique[i] = it->second;
    }

    size_t u_cnt = unique_rep_idx.size();
    std::vector<BatchRouteItemResult> unique_res(u_cnt);

    // 2. Sắp xếp theo ô nguồn để tăng CPU cache locality (không đổi thứ tự trả về)
    std::vector<size_t> exec_order(u_cnt);
    std::iota(exec_order.begin(), exec_order.end(), 0);
    if (u_cnt > 4) {
        std::sort(exec_order.begin(), exec_order.end(), [&](size_t a, size_t b) {
            const auto& ra = reqs[unique_rep_idx[a]];
            const auto& rb = reqs[unique_rep_idx[b]];
            if (ra.lat_a != rb.lat_a) return ra.lat_a < rb.lat_a;
            return ra.lon_a < rb.lon_a;
        });
    }

    // 3. Thực thi song song trên C++ threads (đã nhả GIL ở tầng binding)
    if (num_threads <= 1 || u_cnt < 4) {
        for (size_t k = 0; k < u_cnt; ++k) {
            size_t uid = exec_order[k];
            unique_res[uid] = solveOne(ctx, tree, reqs[unique_rep_idx[uid]], ver, max_snap_dist_m);
        }
    } else {
        uint32_t n_thr = std::min<uint32_t>(num_threads, static_cast<uint32_t>(u_cnt));
        std::vector<std::thread> workers;
        workers.reserve(n_thr);
        size_t chunk = (u_cnt + n_thr - 1) / n_thr;
        for (uint32_t t = 0; t < n_thr; ++t) {
            size_t s = t * chunk;
            size_t e = std::min(u_cnt, s + chunk);
            if (s >= e) break;
            workers.emplace_back([&, s, e]() {
                for (size_t k = s; k < e; ++k) {
                    size_t uid = exec_order[k];
                    unique_res[uid] = solveOne(ctx, tree, reqs[unique_rep_idx[uid]], ver, max_snap_dist_m);
                }
            });
        }
        for (auto& w : workers) w.join();
    }

    // 4. Phân phối kết quả về đúng vị trí ban đầu (kèm sinh polyline/coords nếu request trùng khác format)
    for (size_t i = 0; i < n; ++i) {
        size_t uid = req_to_unique[i];
        results[i] = unique_res[uid];
        if (results[i].valid) {
            if (reqs[i].include_polyline && results[i].polyline.empty() && !results[i].path_coords.empty()) {
                results[i].polyline = encodePolyline(results[i].path_coords);
            }
            if (!reqs[i].include_coords) {
                results[i].path_coords.clear();
            }
        }
    }
    return results;
}
