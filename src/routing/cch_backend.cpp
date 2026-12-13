#include "routing/cch_backend.h"
#include <algorithm>
#include <memory>
#include <mutex>
#include <vector>

namespace {

// Bảng băm phẳng theo thế hệ (generation-stamped open-addressing) cho truy vấn cây khử CCH:
// Mỗi truy vấn trên bản đồ 13.04M đỉnh chỉ chạm <= 3.395 tổ tiên, nên bảng 16.384 slot chỉ tốn 256 KB/chiều
// (512 KB/luồng cho cả fwd + bwd thay vì 199 MiB/luồng mảng dày df/db/pred_f/pred_b gây OOM khi chạy 8 luồng batch).
struct CompactBackendETreeMap {
    struct Slot {
        uint32_t key = 0;
        uint32_t gen = 0;
        uint32_t dist = W_INF;
        uint32_t pred = CCH_NO_NODE;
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
            if (s.gen == old_gen) set(s.key, s.dist, s.pred);
        }
    }

    inline const Slot* find(uint32_t k) const {
        uint32_t idx = (k * 2654435761u) & mask;
        while (table[idx].gen == cur_gen) {
            if (table[idx].key == k) return &table[idx];
            idx = (idx + 1u) & mask;
        }
        return nullptr;
    }

    inline uint32_t getDist(uint32_t k) const {
        const Slot* s = find(k);
        return s ? s->dist : W_INF;
    }

    inline uint32_t getPred(uint32_t k) const {
        const Slot* s = find(k);
        return s ? s->pred : CCH_NO_NODE;
    }

    inline void set(uint32_t k, uint32_t dist, uint32_t pred) {
        if ((used + 1u) * 2u > table.size()) rehash();
        uint32_t idx = (k * 2654435761u) & mask;
        while (table[idx].gen == cur_gen) {
            if (table[idx].key == k) {
                table[idx].dist = dist;
                table[idx].pred = pred;
                return;
            }
            idx = (idx + 1u) & mask;
        }
        table[idx] = Slot{k, cur_gen, dist, pred};
        ++used;
    }
};

struct BackendETreePair {
    CompactBackendETreeMap fwd;
    CompactBackendETreeMap bwd;
};

struct BackendETreePool {
    std::mutex mtx;
    std::vector<std::unique_ptr<BackendETreePair>> items;

    std::unique_ptr<BackendETreePair> acquire() {
        {
            std::lock_guard<std::mutex> lk(mtx);
            if (!items.empty()) {
                auto ptr = std::move(items.back());
                items.pop_back();
                return ptr;
            }
        }
        return std::make_unique<BackendETreePair>();
    }

    void release(std::unique_ptr<BackendETreePair> ptr) {
        if (!ptr) return;
        std::lock_guard<std::mutex> lk(mtx);
        if (items.size() < 16) {
            items.push_back(std::move(ptr));
        }
    }
};

static BackendETreePool g_backend_etree_pool;

struct BackendETreeGuard {
    std::unique_ptr<BackendETreePair> ptr;
    BackendETreeGuard() : ptr(g_backend_etree_pool.acquire()) {}
    ~BackendETreeGuard() { g_backend_etree_pool.release(std::move(ptr)); }
};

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
            if (u == CCH_NO_NODE) return res;
        } else {
            v = topo.parent[v];
            if (v == CCH_NO_NODE) return res;
        }
    }
    uint32_t lca = u;

    BackendETreeGuard ws_guard;
    auto& tl_cch_fwd = ws_guard.ptr->fwd;
    auto& tl_cch_bwd = ws_guard.ptr->bwd;
    tl_cch_fwd.reset();
    tl_cch_bwd.reset();
    const bool use_pruned = metric.pruned;

    // Bước 2: Relax nhánh s -> lca (chỉ đi lên theo G^+_pi dùng mu)
    tl_cch_fwd.set(rs, 0u, CCH_NO_NODE);
    for (uint32_t cur = rs; cur != lca; cur = topo.parent[cur]) {
        uint32_t d = tl_cch_fwd.getDist(cur);
        if (d >= W_INF) continue;
        uint32_t as = topo.up_offsets[cur];
        uint32_t ae = topo.up_offsets[cur + 1];
        for (uint32_t a = as; a < ae; ++a) {
            if (use_pruned && !metric.keep_u[a]) continue;
            uint32_t w = metric.mu[a];
            if (w >= W_INF) continue;
            uint32_t nd = sat_add(d, w);
            uint32_t head = topo.up_head[a];
            if (nd < tl_cch_fwd.getDist(head)) {
                tl_cch_fwd.set(head, nd, cur);
            }
        }
    }

    // Bước 3: Relax nhánh t -> lca (chỉ đi lên theo G^+_pi dùng md)
    tl_cch_bwd.set(rt, 0u, CCH_NO_NODE);
    for (uint32_t cur = rt; cur != lca; cur = topo.parent[cur]) {
        uint32_t d = tl_cch_bwd.getDist(cur);
        if (d >= W_INF) continue;
        uint32_t as = topo.up_offsets[cur];
        uint32_t ae = topo.up_offsets[cur + 1];
        for (uint32_t a = as; a < ae; ++a) {
            if (use_pruned && !metric.keep_d[a]) continue;
            uint32_t w = metric.md[a];
            if (w >= W_INF) continue;
            uint32_t nd = sat_add(d, w);
            uint32_t head = topo.up_head[a];
            if (nd < tl_cch_bwd.getDist(head)) {
                tl_cch_bwd.set(head, nd, cur);
            }
        }
    }

    // Bước 4: Duyệt từ lca -> root, relax cả hai phía và chọn meeting node tối ưu
    uint32_t best_dist = W_INF;
    uint32_t meeting = CCH_NO_NODE;
    for (uint32_t cur = lca; cur != CCH_NO_NODE; cur = topo.parent[cur]) {
        uint32_t d_f = tl_cch_fwd.getDist(cur);
        uint32_t d_b = tl_cch_bwd.getDist(cur);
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
                if (nd < tl_cch_fwd.getDist(head)) {
                    tl_cch_fwd.set(head, nd, cur);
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
                if (nd < tl_cch_bwd.getDist(head)) {
                    tl_cch_bwd.set(head, nd, cur);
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
            for (uint32_t cur = meeting; cur != CCH_NO_NODE; cur = tl_cch_fwd.getPred(cur)) {
                up_chain.push_back(cur);
                if (cur == rs) break;
            }
            std::reverse(up_chain.begin(), up_chain.end());

            // Truy vết nhánh xuống meeting -> rt
            std::vector<uint32_t> down_chain;
            for (uint32_t cur = meeting; cur != CCH_NO_NODE; cur = tl_cch_bwd.getPred(cur)) {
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

    return res;
}
