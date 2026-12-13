#pragma once
#include "routing/cch_topology.h"
#include "routing/cch_metric.h"
#include "routing/cch_restrictions.h"
#include "mmap_util.h"
#include <memory>
#include <string>
#include <vector>

// Serialize CCHTopology + tọa độ ra định dạng v2 (căn lề 4096 bytes, tách Vùng Nóng / Vùng Lạnh cho mmap)
bool saveCCHTopology(
    const CCHTopology& topo,
    const std::vector<double>& lat_by_old_id,
    const std::vector<double>& lon_by_old_id,
    const std::string& filepath);

// Serialize ra định dạng v1 cũ (dùng cho unit test kiểm tra tương thích ngược & công cụ repack v1 -> v2)
bool saveCCHTopologyV1(
    const CCHTopology& topo,
    const std::vector<double>& lat_by_old_id,
    const std::vector<double>& lon_by_old_id,
    const std::string& filepath);

// Deserialize CCHTopology (hỗ trợ cả v1 lẫn v2; trả về lat_by_rank & lon_by_rank cho caller truyền thống)
bool loadCCHTopology(
    CCHTopology& topo,
    std::vector<double>& lat_by_rank,
    std::vector<double>& lon_by_rank,
    const std::string& filepath);

// Deserialize CCHTopology Zero-Copy mmap (với v2: gắn thẳng out_coords_by_old_id vào MappedFile, 0 byte Heap;
// out_bounds6 nếu khác nullptr sẽ nhận [center_lat, center_lon, min_lat, max_lat, min_lon, max_lon]).
bool loadCCHTopologyMapped(
    CCHTopology& topo,
    VecOrSpan<LatLonPair>& out_coords_by_old_id,
    double* out_bounds6,
    const std::string& filepath,
    std::string* out_error = nullptr);

// Chuyển đổi trực tiếp tệp cch_topo.bin từ v1 sang v2 (gộp LatLon, tách Hot/Cold 4KB, tính sẵn level_arcs)
bool repackCCHTopologyV1ToV2(
    const std::string& src_filepath,
    const std::string& dst_filepath,
    std::string* out_error = nullptr);

// Serialize/Deserialize CCHMetric ra cch_metric.bin
bool saveCCHMetric(const CCHMetric& metric, const std::string& filepath);
bool loadCCHMetric(CCHMetric& metric, const std::string& filepath);
bool loadCCHMetricMapped(
    CCHMetric& metric,
    const std::string& filepath,
    std::string* out_error = nullptr);

// Shared Metric Directory (da nen tang POSIX + Windows) cho /dev/shm/routing_metrics:
// Ghi nguyen tu time_metric_v{N}.bin (+ sidecar .cong neu co), cap nhat current_metric.ptr (.tmp -> rename)
// va tren POSIX cap nhat symlink current_metric.bin -> time_metric_v{N}.bin, dong thoi unlink <= version - 2.
struct SharedMetricPointer {
    uint64_t version = 0;
    std::string bin_filename;
    std::string source;
    std::string cong_filename;
};

struct SharedMetricStaging {
    std::string shared_dir;
    uint64_t version = 0;
    std::string source;
    std::string suffix;
    std::string bin_name;
    std::string bin_path;
    std::string bin_tmp;
    std::string cong_name;
    std::string cong_path;
    std::string cong_tmp;
    bool has_cong = false;
    bool committed = false;
    std::shared_ptr<CCHMetric> metric;

    SharedMetricStaging() = default;
    ~SharedMetricStaging() { abort(); }
    SharedMetricStaging(const SharedMetricStaging&) = delete;
    SharedMetricStaging& operator=(const SharedMetricStaging&) = delete;

    void abort() noexcept;
};

bool saveSharedTimeMetric(
    const std::string& shared_dir,
    uint64_t version,
    const CCHMetric& metric,
    const std::string& source = "weather",
    std::string* out_error = nullptr);

bool beginSharedTimeMetricDirectMmap(
    const std::string& shared_dir,
    uint64_t version,
    uint32_t num_arcs,
    bool with_congestion,
    const std::string& source,
    SharedMetricStaging& out_staging,
    std::string* out_error = nullptr);

bool commitSharedTimeMetricDirectMmap(
    SharedMetricStaging& staging,
    std::string* out_error = nullptr);

bool readSharedMetricPointer(
    const std::string& shared_dir,
    SharedMetricPointer& out_ptr,
    std::string* out_error = nullptr);

bool loadSharedMetricCongestionMapped(
    CCHMetric& metric,
    const std::string& cong_filepath,
    std::string* out_error = nullptr);

// Tính mã kiểm tra FNV-1a 64-bit trên cấu trúc CCHTopology bất biến (đồng nhất 100% giữa v1 và v2)
uint64_t computeCCHTopologyChecksum(const CCHTopology& topo);

// Dựng mảng loại đường (0..3, hoặc 255 = cung tắt) cho từng cung CCH theo chiều lên (mu) và chiều xuống (md).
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

bool loadCCHArcClassesMapped(
    const CCHTopology& topo,
    VecOrSpan<uint8_t>& out_class_u,
    VecOrSpan<uint8_t>& out_class_d,
    const std::string& filepath,
    std::string* out_error = nullptr);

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
