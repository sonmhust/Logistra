#pragma once
#include "routing/cch_topology.h"
#include "graph.h"
#include <algorithm>
#include <cstdint>
#include <mutex>
#include <shared_mutex>
#include <vector>

// Metric đã được customize cho CCHTopology (tách hoàn toàn khỏi topology bất biến).
// Hỗ trợ đồ thị có hướng: mu (x->y), md (y->x) với x < y (Section 7.5, 1402.0402v5).
struct CCHMetric {
    uint64_t version = 1;
    uint32_t num_arcs = 0;

    std::vector<uint32_t> mu;    // upward weight   (rank x -> rank y, x < y)
    std::vector<uint32_t> md;    // downward weight (rank y -> rank x, x < y)
    std::vector<uint32_t> mid_u; // đỉnh trung gian cho mu (CCH_NO_NODE nếu là cạnh gốc)
    std::vector<uint32_t> mid_d; // đỉnh trung gian cho md (CCH_NO_NODE nếu là cạnh gốc)

    // Cờ cho Perfect Witness Search (Section 7.3 & 7.5):
    // Nếu false, cung có thể bị tỉa khỏi search space của Elimination Tree / Dijkstra
    std::vector<uint8_t> keep_u;
    std::vector<uint8_t> keep_d;
    bool pruned = false;

    void initEmpty(uint32_t m, bool alloc_keep = true) {
        num_arcs = m;
        mu.assign(m, W_INF);
        md.assign(m, W_INF);
        mid_u.assign(m, CCH_NO_NODE);
        mid_d.assign(m, CCH_NO_NODE);
        if (alloc_keep) {
            keep_u.assign(m, 1);
            keep_d.assign(m, 1);
        } else {
            keep_u.clear();
            keep_d.clear();
        }
        pruned = false;
    }
};

struct CCHCompactAuxEntry {
    uint32_t time_ds = 0;
    uint32_t dist_dm = 0;
    uint32_t toll_cents = 0;
    uint32_t energy_dm = 0;
};

// Bảng băm phẳng địa chỉ mở (20 bytes/slot, không cấp phát nút con trỏ heap)
// ưu tiên ghim các cung cha thắng cuộc (pred_arc) và các cung tắt tầng phân tách cao (>= level_threshold).
struct FlatAuxArcCache {
    static constexpr uint32_t EMPTY_KEY = 0xFFFFFFFFu;

    struct Slot {
        uint32_t key = EMPTY_KEY; // (arc << 1) | (is_up ? 1u : 0u)
        uint32_t time_ds = 0;
        uint32_t dist_dm = 0;
        uint32_t toll_cents = 0;
        uint32_t energy_dm = 0;
    };

    std::vector<Slot> slots;
    uint32_t mask = 0;
    uint32_t used = 0;

    void clear() {
        if (!slots.empty()) {
            std::fill(slots.begin(), slots.end(), Slot{});
        }
        used = 0;
    }

    void resetMemory() {
        std::vector<Slot>().swap(slots);
        mask = 0;
        used = 0;
    }

    size_t size() const { return used; }
    size_t capacity() const { return slots.size(); }
    size_t maxLoad() const { return (slots.size() * 65u) / 100u; }
    size_t softTrunkLimit() const { return (slots.size() * 55u) / 100u; }

    void ensureCap(uint32_t num_arcs) {
        if (!slots.empty()) return;
        // Đồ thị nhỏ (unit test): 4096 slot (~80 KB); đồ thị toàn bang (53.3M cung): 524288 slot (~10.0 MiB)
        uint32_t want = std::max<uint32_t>(4096u, std::min<uint32_t>(524288u, (num_arcs / 64u) + 4096u));
        uint32_t cap = 4096u;
        while (cap < want && cap < 524288u) cap <<= 1u;
        slots.assign(cap, Slot{});
        mask = cap - 1u;
        used = 0;
    }

    inline const Slot* find(uint32_t k) const {
        if (slots.empty() || k == EMPTY_KEY) return nullptr;
        uint32_t idx = (k * 2654435761u) & mask;
        while (slots[idx].key != EMPTY_KEY) {
            if (slots[idx].key == k) return &slots[idx];
            idx = (idx + 1u) & mask;
        }
        return nullptr;
    }

    inline bool insert(uint32_t k, const CCHCompactAuxEntry& val) {
        if (slots.empty() || k == EMPTY_KEY) return false;
        uint32_t idx = (k * 2654435761u) & mask;
        while (slots[idx].key != EMPTY_KEY) {
            if (slots[idx].key == k) {
                return false;
            }
            idx = (idx + 1u) & mask;
        }
        if (used >= maxLoad()) return false;
        slots[idx] = Slot{k, val.time_ds, val.dist_dm, val.toll_cents, val.energy_dm};
        ++used;
        return true;
    }
};

// Metric rút gọn cho hồ sơ xe trên RAM (chỉ lưu mu + md = 50% RAM so với CCHMetric;
// đỉnh trung gian được khôi phục trực tiếp qua tam giác dưới theo Dibbelt et al. 2015 §3.4).
struct CCHCompactProfileMetric {
    uint64_t version = 1;
    uint64_t cache_key = 0;
    uint64_t base_key = 0;
    uint32_t num_arcs = 0;

    std::vector<uint32_t> mu; // upward weight   (rank x -> rank y, x < y)
    std::vector<uint32_t> md; // downward weight (rank y -> rank x, x < y)

    // Bảng băm phẳng (<= 10 MiB) ghim 4 kênh phụ của cung thắng cuộc pred_arc & cung trục tầng phân tách cao
    mutable std::shared_mutex aux_mtx;
    mutable FlatAuxArcCache aux_cache;

    void initEmpty(uint32_t m) {
        num_arcs = m;
        mu.assign(m, W_INF);
        md.assign(m, W_INF);
        std::unique_lock<std::shared_mutex> lk(aux_mtx);
        aux_cache.clear();
    }
};

// Nạp trọng số gốc vào CCHMetric (chưa customize):
// directed_edges[i] = (old_u, old_v), weights_ds[i] = weight_ds
void loadRespectingMetric(
    const CCHTopology& topo,
    const std::vector<OrigToCCHArc>& edge_map,
    const std::vector<uint32_t>& weights_ds,
    CCHMetric& metric);

// Basic Customization (Section 7.1 & 7.5) sử dụng cơ chế Hybrid lưu trữ tam giác dưới:
// - level[x] < level_threshold: đọc từ pre_triangles[]
// - level[x] >= level_threshold: giao N_d(x) ∩ N_d(y) on-the-fly
void customizeBasic(const CCHTopology& topo, CCHMetric& metric);

// Tạo trước (và cache) lịch trình theo DAG level trên CCHTopology bất biến.
void ensureCCHLevelSchedule(const CCHTopology& topo);

// Phiên bản song song theo từng DAG level (Section 7.4, 1402.0402v5):
// Các cung cùng level[x] hoàn toàn độc lập, không cần lock hay atomic.
// num_threads = 0 -> tự động dùng hardware_concurrency().
void customizeBasicParallel(const CCHTopology& topo, CCHMetric& metric, uint32_t num_threads = 0);

// Basic Customization cho bản rút gọn CCHCompactProfileMetric (chỉ ghi mu/md, giảm 50% băng thông bộ nhớ)
void customizeCompactBasic(const CCHTopology& topo, CCHCompactProfileMetric& metric);
void customizeCompactBasicParallel(const CCHTopology& topo, CCHCompactProfileMetric& metric, uint32_t num_threads = 0);

// Perfect Customization (Section 7.2 & 7.5) + tùy chọn tỉa cung thừa (Perfect Witness Search, Section 7.3)
// Yêu cầu metric đã chạy customizeBasic() trước đó.
void customizePerfect(const CCHTopology& topo, CCHMetric& metric, bool prune_redundant_arcs = true);

// Giải nén một đoạn đường (u_rank -> v_rank) thành chuỗi rank IDs (dùng stack tường minh, không đệ quy sâu).
// Nếu đường đi nối tiếp, chỉ push các đỉnh sau u_rank vào out_rank_path.
void unpackCCHSegment(
    const CCHTopology& topo,
    const CCHMetric& metric,
    uint32_t u_rank,
    uint32_t v_rank,
    std::vector<uint32_t>& out_rank_path);
