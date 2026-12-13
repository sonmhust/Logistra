#pragma once
#include "routing/cch_topology.h"
#include "graph.h"
#include "mmap_util.h"
#include <algorithm>
#include <cstdint>
#include <memory>
#include <mutex>
#include <shared_mutex>
#include <vector>

// Giá trị đặc biệt đánh dấu cung tắt / không có cạnh gốc MODE_CAR trong cch_arc_class.bin
static constexpr uint8_t CCH_ARC_CLASS_NONE = 255u;

// Lát cắt mmap chỉ-đọc hoặc vector sở hữu cho CCHMetric:
// - Đọc qua operator[] (const hoặc non-const) đọc trực tiếp trên con trỏ phẳng (0 Copy-on-Write).
// - Ghi qua metric.mu[a] = val kích hoạt Copy-on-Write tường minh khi đang mmap, giữ 100% tương thích
//   với cch_customizer.cpp / metric_manager.cpp mà không cần sửa code gọi cũ.
template <typename T>
class MetricVecOrSpan : public VecOrSpan<T> {
public:
    using VecOrSpan<T>::VecOrSpan;
    using VecOrSpan<T>::operator=;
    using VecOrSpan<T>::operator[];

    struct MutProxy {
        VecOrSpan<T>* owner_vec;
        size_t index;

        inline operator T() const noexcept {
            return static_cast<const VecOrSpan<T>&>(*owner_vec)[index];
        }

        inline MutProxy& operator=(const T& val) {
            owner_vec->mut(index) = val;
            return *this;
        }

        inline MutProxy& operator=(const MutProxy& other) {
            return (*this = static_cast<T>(other));
        }
    };

    inline MutProxy operator[](size_t i) noexcept {
        return MutProxy{this, i};
    }

    inline const T& operator[](size_t i) const noexcept {
        return VecOrSpan<T>::operator[](i);
    }
};

// Lượng tử hóa tỉ số chậm do ùn tắc cho computeRoadFuelGamma (1 byte/cung thay vì giữ 813 MiB base metric):
// 0 = không chậm (alpha <= 1.25 -> mult = 1.0); 1..255 = hệ số (1.0 .. 1.45].
inline uint8_t encodeFuelCongestionCode(uint32_t cur_ds, uint32_t base_ds) noexcept {
    if (base_ds == 0u || base_ds >= W_INF || cur_ds >= W_INF || cur_ds <= base_ds) {
        return 0u;
    }
    const double alpha = static_cast<double>(cur_ds) / static_cast<double>(base_ds);
    if (alpha <= 1.25) {
        return 0u;
    }
    const double mult = 1.0 + 0.25 * (alpha - 1.25);
    if (mult >= 1.45) {
        return 255u;
    }
    long code = static_cast<long>(((mult - 1.0) / 0.45) * 255.0 + 0.5);
    if (code < 1L) code = 1L;
    if (code > 255L) code = 255L;
    return static_cast<uint8_t>(code);
}

inline double decodeFuelCongestionMult(uint8_t code) noexcept {
    if (code == 0u) return 1.0;
    return 1.0 + (static_cast<double>(code) / 255.0) * 0.45;
}

inline double computeRoadFuelGamma(uint8_t road_class, uint32_t cur_ds, uint32_t base_ds) noexcept {
    // Đường phố nhiều giao lộ (secondary/residential) tốn nhiên liệu hơn cao tốc
    double gamma = (road_class >= 2u && road_class != CCH_ARC_CLASS_NONE) ? 1.15 : 1.0;
    if (base_ds > 0 && base_ds < W_INF && cur_ds < W_INF && cur_ds > base_ds) {
        const double alpha = static_cast<double>(cur_ds) / static_cast<double>(base_ds);
        if (alpha > 1.25) {
            gamma *= std::min(1.45, 1.0 + 0.25 * (alpha - 1.25));
        }
    }
    return gamma;
}

inline double computeRoadFuelGammaFromCode(uint8_t road_class, uint8_t cong_code) noexcept {
    double gamma = (road_class >= 2u && road_class != CCH_ARC_CLASS_NONE) ? 1.15 : 1.0;
    return gamma * decodeFuelCongestionMult(cong_code);
}

// Metric đã được customize cho CCHTopology (tách hoàn toàn khỏi topology bất biến).
// Hỗ trợ đồ thị có hướng: mu (x->y), md (y->x) với x < y (Section 7.5, 1402.0402v5).
struct CCHMetric {
    uint64_t version = 1;
    uint32_t num_arcs = 0;

    MetricVecOrSpan<uint32_t> mu;    // upward weight   (rank x -> rank y, x < y)
    MetricVecOrSpan<uint32_t> md;    // downward weight (rank y -> rank x, x < y)
    MetricVecOrSpan<uint32_t> mid_u; // đỉnh trung gian cho mu (CCH_NO_NODE nếu là cạnh gốc)
    MetricVecOrSpan<uint32_t> mid_d; // đỉnh trung gian cho md (CCH_NO_NODE nếu là cạnh gốc)

    // Cờ cho Perfect Witness Search (Section 7.3 & 7.5):
    // Nếu false, cung có thể bị tỉa khỏi search space của Elimination Tree / Dijkstra
    std::vector<uint8_t> keep_u;
    std::vector<uint8_t> keep_d;
    bool pruned = false;

    // Sidecar tỉ số chậm nhẹ (1 byte/cung) cho computeRoadFuelGamma khi đã xả cch_metric.bin gốc khỏi RAM
    VecOrSpan<uint8_t> cong_u;
    VecOrSpan<uint8_t> cong_d;
    std::shared_ptr<MappedFile> cong_mapped_file;

    // Quản lý vùng ánh xạ tệp mmap (cch_metric.bin hoặc time_metric_v{N}.bin trong /dev/shm)
    std::shared_ptr<MappedFile> mapped_file;
    mutable bool pages_evicted = false;

    bool isMapped() const noexcept {
        return mapped_file != nullptr && mu.isMapped();
    }

    void adviseSequential() const noexcept {
        if (mapped_file && mapped_file->valid() && mapped_file->size() > 0) {
            mapped_file->adviseSequential(0, mapped_file->size());
        }
    }

    void adviseWillNeed() const noexcept {
        if (mapped_file && mapped_file->valid() && mapped_file->size() > 0) {
            mapped_file->adviseWillNeed(0, mapped_file->size());
        }
    }

    // Xả toàn bộ khung trang sạch của tệp metric đang ánh xạ khỏi RAM vật lý (MADV_DONTNEED / DiscardVirtualMemory)
    void evictPages() const noexcept {
        if (mapped_file && mapped_file->valid() && mapped_file->size() > 0) {
            mapped_file->adviseDontNeed(0, mapped_file->size());
            pages_evicted = true;
        }
    }

    bool hasCongestionRatios() const noexcept {
        return num_arcs > 0 && cong_u.size() == num_arcs && cong_d.size() == num_arcs;
    }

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
        cong_u.clear();
        cong_d.clear();
        cong_mapped_file.reset();
        mapped_file.reset();
        pages_evicted = false;
        pruned = false;
    }
};

inline double computeMetricFuelGamma(const CCHMetric& time_metric,
                                     const CCHMetric* base_met,
                                     uint32_t arc,
                                     bool is_up,
                                     uint8_t road_class) noexcept
{
    if (time_metric.hasCongestionRatios() && arc < time_metric.cong_u.size()) {
        uint8_t code = is_up ? time_metric.cong_u[arc] : time_metric.cong_d[arc];
        return computeRoadFuelGammaFromCode(road_class, code);
    }
    uint32_t t_ds = (arc < time_metric.mu.size()) ? (is_up ? time_metric.mu[arc] : time_metric.md[arc]) : W_INF;
    if (base_met && !base_met->pages_evicted && arc < base_met->mu.size()) {
        uint32_t b_ds = is_up ? base_met->mu[arc] : base_met->md[arc];
        return computeRoadFuelGamma(road_class, t_ds, b_ds);
    }
    return computeRoadFuelGamma(road_class, t_ds, t_ds);
}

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
