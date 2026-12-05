#pragma once
#include "routing/cch_topology.h"
#include "routing/cch_metric.h"
#include "routing/cch_restrictions.h"
#include <string>
#include <vector>

// Serialize/Deserialize CCHTopology + tọa độ (lat, lon theo rank_id) ra cch_topo.bin
bool saveCCHTopology(
    const CCHTopology& topo,
    const std::vector<double>& lat_by_old_id,
    const std::vector<double>& lon_by_old_id,
    const std::string& filepath);

bool loadCCHTopology(
    CCHTopology& topo,
    std::vector<double>& lat_by_rank,
    std::vector<double>& lon_by_rank,
    const std::string& filepath);

// Serialize/Deserialize CCHMetric ra cch_metric.bin
bool saveCCHMetric(const CCHMetric& metric, const std::string& filepath);
bool loadCCHMetric(CCHMetric& metric, const std::string& filepath);

// Giá trị đặc biệt đánh dấu cung tắt / không có cạnh gốc MODE_CAR trong cch_arc_class.bin
static constexpr uint8_t CCH_ARC_CLASS_NONE = 255u;

// Tính mã kiểm tra FNV-1a 64-bit trên cấu trúc CCHTopology bất biến
uint64_t computeCCHTopologyChecksum(const CCHTopology& topo);

// Dựng mảng loại đường (0..3, hoặc 255 = cung tắt) cho từng cung CCH theo chiều lên (mu) và chiều xuống (md).
// Khớp chính xác quy tắc chọn cạnh nhỏ nhất của loadRespectingMetric + customizeBasic.
void buildCCHArcClasses(
    const CCHTopology& topo,
    const std::vector<OrigToCCHArc>& edge_map,
    const std::vector<uint32_t>& weights_ds,
    const std::vector<uint8_t>& road_classes,
    const CCHMetric& customized_metric,
    std::vector<uint8_t>& out_class_u,
    std::vector<uint8_t>& out_class_d);

// Serialize/Deserialize loại đường của các cung CCH (cch_arc_class.bin) kèm kiểm tra topology checksum
bool saveCCHArcClasses(
    const CCHTopology& topo,
    const std::vector<uint8_t>& class_u,
    const std::vector<uint8_t>& class_d,
    const std::string& filepath);

bool loadCCHArcClasses(
    const CCHTopology& topo,
    std::vector<uint8_t>& out_class_u,
    std::vector<uint8_t>& out_class_d,
    const std::string& filepath,
    std::string* out_error = nullptr);

// Dựng bảng tra cứu thưa các ràng buộc xe tải & cổng thu phí theo (arc_id, is_upward)
void buildCCHArcRestrictions(
    const CCHTopology& topo,
    const std::vector<OrigToCCHArc>& edge_map,
    const std::vector<uint32_t>& weights_ds,
    const std::vector<EdgeRestrictionMeta>& metas,
    const CCHMetric& customized_metric,
    CCHArcRestrictions& out_restr);

bool saveCCHArcRestrictions(
    const CCHTopology& topo,
    const CCHArcRestrictions& restr,
    const std::string& filepath);

bool loadCCHArcRestrictions(
    const CCHTopology& topo,
    CCHArcRestrictions& out_restr,
    const std::string& filepath,
    std::string* out_error = nullptr);
