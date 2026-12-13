#pragma once
#include "mmap_util.h"
#include <algorithm>
#include <cstdint>
#include <memory>
#include <vector>

// Cờ hạn chế vật lý & pháp lý trên cung đường (OSM + WSDOT)
enum ArcRestrictionFlags : uint16_t {
    ARC_RESTR_NONE       = 0,
    ARC_RESTR_HGV_NO     = 1 << 0, // hgv=no / access=no (với xe tải)
    ARC_RESTR_HGV_DEST   = 1 << 1, // hgv=destination / delivery (chỉ vào giao hàng nội bộ)
    ARC_RESTR_HAZMAT_NO  = 1 << 2, // hazmat=no (ví dụ hầm SR-99)
    ARC_RESTR_TOLL       = 1 << 3, // Đường/cầu có thu phí (toll=yes hoặc cổng WSDOT)
    ARC_RESTR_ETL_10K_LB = 1 << 4, // Làn thu phí nhanh cấm xe > 10.000 lbs (4.536 kg)
    ARC_RESTR_BRIDGE     = 1 << 5,
    ARC_RESTR_TUNNEL     = 1 << 6,
};

// Mã cổng thu phí WSDOT (khớp config/wsdot_tolls.yaml)
enum WsdotGantryId : uint8_t {
    GANTRY_NONE              = 0,
    GANTRY_SR520             = 1,
    GANTRY_SR99_TUNNEL       = 2,
    GANTRY_TACOMA_NARROWS_EB = 3,
    GANTRY_I405_ETL          = 4,
    GANTRY_SR167_HOT         = 5,
    GANTRY_GENERIC_OSM_TOLL  = 255,
};

// Thông số hạn chế cho 1 cạnh có hướng trong đồ thị gốc
struct EdgeRestrictionMeta {
    uint16_t max_height_cm = 0;    // 0 = không giới hạn
    uint16_t max_weight_100kg = 0; // 0 = không giới hạn (đơn vị 100 kg)
    uint16_t max_length_cm = 0;    // 0 = không giới hạn
    uint16_t flags = 0;            // ArcRestrictionFlags
    uint8_t  gantry_id = 0;        // WsdotGantryId

    bool empty() const {
        return max_height_cm == 0 && max_weight_100kg == 0 && max_length_cm == 0
            && flags == 0 && gantry_id == 0;
    }
};

// Bản ghi lưu thưa theo (arc_id, is_upward) trong cch_arc_restrictions.bin
struct ArcRestrictionEntry {
    uint32_t arc_id = 0;
    uint16_t max_height_cm = 0;
    uint16_t max_weight_100kg = 0;
    uint16_t max_length_cm = 0;
    uint16_t flags = 0;     // Bit 15 dùng làm cờ is_upward khi lưu trữ
    uint8_t  gantry_id = 0;
    uint8_t  is_upward = 0; // 1 = chiều lên (mu), 0 = chiều xuống (md)
};

// Bảng tra cứu siêu nhẹ (~12–67 MB cho toàn bang Washington, hỗ trợ mmap zero-copy)
struct CCHArcRestrictions {
    uint32_t num_arcs = 0;
    VecOrSpan<uint64_t> has_attr_bitset;       // 1 bit / arc (~6.6 MB)
    VecOrSpan<ArcRestrictionEntry> entries;    // Sắp xếp theo (arc_id, is_upward)
    std::shared_ptr<MappedFile> mapped_file;

    bool isMapped() const noexcept { return entries.isMapped() || has_attr_bitset.isMapped(); }

    void clear() {
        num_arcs = 0;
        has_attr_bitset.clear();
        entries.clear();
        mapped_file.reset();
    }

    bool empty() const { return entries.empty(); }

    inline bool hasAny(uint32_t arc_id) const {
        if (arc_id >= num_arcs || has_attr_bitset.empty()) return false;
        return ((has_attr_bitset[arc_id >> 6] >> (arc_id & 63)) & 1ULL) != 0ULL;
    }

    inline const ArcRestrictionEntry* find(uint32_t arc_id, bool is_upward) const {
        if (!hasAny(arc_id)) return nullptr;
        uint8_t up_val = is_upward ? 1 : 0;
        auto it = std::lower_bound(
            entries.begin(), entries.end(), std::pair<uint32_t, uint8_t>{arc_id, up_val},
            [](const ArcRestrictionEntry& e, const std::pair<uint32_t, uint8_t>& key) {
                if (e.arc_id != key.first) return e.arc_id < key.first;
                return e.is_upward < key.second;
            });
        if (it != entries.end() && it->arc_id == arc_id && it->is_upward == up_val) {
            return &(*it);
        }
        return nullptr;
    }
};

// Hồ sơ xe dùng cho tìm đường chi phí tổng quát và kiểm tra ràng buộc trên CCH
struct RoutingVehicleProfile {
    uint32_t profile_id = 0;
    uint16_t height_cm = 240;         // Mặc định van 2.4 m
    uint16_t gross_weight_100kg = 35; // Mặc định 3.5 tấn (35 * 100 kg)
    uint16_t length_cm = 550;         // Mặc định 5.5 m
    uint8_t  axles = 2;
    bool     is_hgv = false;          // Xe tải thương mại (> 3.5 tấn hoặc gắn cờ xe tải)
    bool     is_hazmat = false;
    bool     avoid_tolls = false;
    bool     allow_dest_only = true;  // Cho phép vào đường hgv=destination với phí phạt chống đi tắt

    // Hệ số chi phí trên cung đường (đơn vị quy đổi nội bộ: xu USD / giây & xu USD / mét)
    double   cost_per_hour_usd = 35.0;
    double   empty_fuel_l_per_km = 0.11;
    double   fuel_price_per_l_usd = 1.15;
    double   wear_cost_per_km_usd = 0.15;
    double   dest_only_penalty_usd = 25.0; // Phạt ảo chống cắt ngang phố dân cư hgv=destination

    // Bảng giá hiện hành (cents) cho từng WsdotGantryId (0..255) ứng với 2 trục tại thời điểm t
    std::vector<uint32_t> gantry_2axle_cents;

    // Gợi ý số lượng đầu xe hoạt động dùng hồ sơ này (phục vụ chấm điểm ưu tiên Aging-LFU trên RAM, không ảnh hưởng trọng số đường)
    uint32_t active_units_hint = 1;
};
