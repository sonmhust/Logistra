#include "routing/cch_backend.h"
#include <algorithm>

namespace {

struct CCHQueryWorkspace {
    std::vector<uint32_t> df;
    std::vector<uint32_t> db;
    std::vector<uint32_t> pred_f;
    std::vector<uint32_t> pred_b;

    void ensureSize(uint32_t n) {
        if (df.size() < n) {
            df.assign(n, W_INF);
            db.assign(n, W_INF);
            pred_f.assign(n, CCH_NO_NODE);
            pred_b.assign(n, CCH_NO_NODE);
        }
    }
};

static thread_local CCHQueryWorkspace tl_cch_ws;

} // namespace

uint32_t CchBackend::dist_nodes(uint32_t source, uint32_t target, uint8_t /*mode*/) {
    return queryInternal(source, target, false).dist_ds;
}

BackendRouteResult CchBackend::route_nodes(uint32_t source, uint32_t target, uint8_t /*mode*/) {
    return queryInternal(source, target, true);
}

BackendRouteResult CchBackend::queryInternal(uint32_t source, uint32_t target, bool need_path) const {
    BackendRouteResult res;
    if (!topo_ || !metric_) return res;
    res.metric_version = metric_->version;

    const CCHTopology& topo = *topo_;
    const CCHMetric& metric = *metric_;

    if (source >= topo.num_nodes || target >= topo.num_nodes) {
        return res;
    }
    if (source == target) {
        res.valid = true;
        res.dist_ds = 0;
        if (need_path) res.path_nodes = {source};
        return res;
    }

    uint32_t rs = topo.rank[source];
    uint32_t rt = topo.rank[target];

    // Bước 1: Tìm Lowest Common Ancestor (LCA) trên Elimination Tree (Section 8.3)
    uint32_t u = rs;
    uint32_t v = rt;
    while (u != v) {
        if (u < v) {
            u = topo.parent[u];
            if (u == CCH_NO_NODE) return res; // Khác thành phần liên thông -> không có đường
        } else {
            v = topo.parent[v];
            if (v == CCH_NO_NODE) return res;
        }
    }
    uint32_t lca = u;

    tl_cch_ws.ensureSize(topo.num_nodes);
    auto& df = tl_cch_ws.df;
    auto& db = tl_cch_ws.db;
    auto& pred_f = tl_cch_ws.pred_f;
    auto& pred_b = tl_cch_ws.pred_b;

    const bool use_pruned = metric.pruned;

    // Bước 2: Relax nhánh s -> lca (chỉ đi lên theo G^+_pi dùng mu)
    df[rs] = 0;
    for (uint32_t cur = rs; cur != lca; cur = topo.parent[cur]) {
        uint32_t d = df[cur];
        if (d >= W_INF) continue; // Bỏ qua đỉnh không tới được (bắt buộc khi pruned, Section 8.3)
        uint32_t as = topo.up_offsets[cur];
        uint32_t ae = topo.up_offsets[cur + 1];
        for (uint32_t a = as; a < ae; ++a) {
            if (use_pruned && !metric.keep_u[a]) continue;
            uint32_t w = metric.mu[a];
            if (w >= W_INF) continue;
            uint32_t nd = sat_add(d, w);
            uint32_t head = topo.up_head[a];
            if (nd < df[head]) {
                df[head] = nd;
                pred_f[head] = cur;
            }
        }
    }

    // Bước 3: Relax nhánh t -> lca (chỉ đi lên theo G^+_pi dùng md)
    db[rt] = 0;
    for (uint32_t cur = rt; cur != lca; cur = topo.parent[cur]) {
        uint32_t d = db[cur];
        if (d >= W_INF) continue;
        uint32_t as = topo.up_offsets[cur];
        uint32_t ae = topo.up_offsets[cur + 1];
        for (uint32_t a = as; a < ae; ++a) {
            if (use_pruned && !metric.keep_d[a]) continue;
            uint32_t w = metric.md[a];
            if (w >= W_INF) continue;
            uint32_t nd = sat_add(d, w);
            uint32_t head = topo.up_head[a];
            if (nd < db[head]) {
                db[head] = nd;
                pred_b[head] = cur;
            }
        }
    }

    // Bước 4: Duyệt từ lca -> root, relax cả hai phía và chọn meeting node tối ưu
    uint32_t best_dist = W_INF;
    uint32_t meeting = CCH_NO_NODE;
    for (uint32_t cur = lca; cur != CCH_NO_NODE; cur = topo.parent[cur]) {
        uint32_t d_f = df[cur];
        uint32_t d_b = db[cur];
        if (d_f < W_INF && d_b < W_INF) {
            uint32_t total = sat_add(d_f, d_b);
            if (total < best_dist) {
                best_dist = total;
                meeting = cur;
            }
        }
        uint32_t as = topo.up_offsets[cur];
        uint32_t ae = topo.up_offsets[cur + 1];
        if (d_f < best_dist) {
            for (uint32_t a = as; a < ae; ++a) {
                if (use_pruned && !metric.keep_u[a]) continue;
                uint32_t w = metric.mu[a];
                if (w >= W_INF) continue;
                uint32_t nd = sat_add(d_f, w);
                uint32_t head = topo.up_head[a];
                if (nd < df[head]) {
                    df[head] = nd;
                    pred_f[head] = cur;
                }
            }
        }
        if (d_b < best_dist) {
            for (uint32_t a = as; a < ae; ++a) {
                if (use_pruned && !metric.keep_d[a]) continue;
                uint32_t w = metric.md[a];
                if (w >= W_INF) continue;
                uint32_t nd = sat_add(d_b, w);
                uint32_t head = topo.up_head[a];
                if (nd < db[head]) {
                    db[head] = nd;
                    pred_b[head] = cur;
                }
            }
        }
    }

    if (best_dist < W_INF && meeting != CCH_NO_NODE) {
        res.valid = true;
        res.dist_ds = best_dist;

        if (need_path) {
            // Truy vết nhánh lên rs -> meeting
            std::vector<uint32_t> up_chain;
            for (uint32_t cur = meeting; cur != CCH_NO_NODE; cur = pred_f[cur]) {
                up_chain.push_back(cur);
                if (cur == rs) break;
            }
            std::reverse(up_chain.begin(), up_chain.end());

            // Truy vết nhánh xuống meeting -> rt
            std::vector<uint32_t> down_chain;
            for (uint32_t cur = meeting; cur != CCH_NO_NODE; cur = pred_b[cur]) {
                down_chain.push_back(cur);
                if (cur == rt) break;
            }

            std::vector<uint32_t> rank_path;
            rank_path.push_back(rs);
            for (size_t i = 0; i + 1 < up_chain.size(); ++i) {
                unpackCCHSegment(topo, metric, up_chain[i], up_chain[i + 1], rank_path);
            }
            for (size_t i = 0; i + 1 < down_chain.size(); ++i) {
                unpackCCHSegment(topo, metric, down_chain[i], down_chain[i + 1], rank_path);
            }

            res.path_nodes.reserve(rank_path.size());
            for (uint32_t rk : rank_path) {
                res.path_nodes.push_back(topo.order[rk]);
            }
        }
    }

    // Bước 5: Cleanup O(depth) chỉ trên các tổ tiên của rs và rt (Section 8.3)
    for (uint32_t cur = rs; cur != CCH_NO_NODE; cur = topo.parent[cur]) {
        df[cur] = W_INF;
        pred_f[cur] = CCH_NO_NODE;
    }
    for (uint32_t cur = rt; cur != CCH_NO_NODE; cur = topo.parent[cur]) {
        db[cur] = W_INF;
        pred_b[cur] = CCH_NO_NODE;
    }

    return res;
}
