#pragma once
#include "routing/cch_topology.h"
#include "routing/cch_metric.h"
#include "routing/cch_restrictions.h"
#include "routing/metric_store.h"
#include "routing/weather_grid.h"
#include "snap_tree.h"
#include "routing.h"
#include <memory>
#include <string>
#include <vector>

// Trạng thái cache cho WeatherGrid (định nghĩa trong cch_endpoints.cpp)
struct WeatherCacheState;

// Ngữ cảnh đầy đủ của CCH Engine phục vụ API & MetricStore động
struct CCHEngineContext {
    std::shared_ptr<CCHTopology> topo;
    VecOrSpan<LatLonPair> coords; // Tọa độ gộp (lat, lon) theo old_id (mmap zero-copy trên cch_topo.bin v2)
    std::vector<double> lat;      // Fallback trên RAM cho unit test gán trực tiếp ctx.lat / ctx.lon
    std::vector<double> lon;
    double center_lat = 0.0;
    double center_lon = 0.0;
    double min_lat = 0.0, max_lat = 0.0;
    double min_lon = 0.0, max_lon = 0.0;
    MetricStore store;
    std::shared_ptr<const MetricSnapshot> base_snapshot; // Snapshot nền (khô) cho so sánh (P5.4)
    VecOrSpan<uint8_t> in_largest_scc; // Bitmask theo old_id: 1 nếu đỉnh thuộc Largest SCC của MODE_CAR
    uint32_t largest_scc_nodes = 0;
    uint64_t topology_id = 1;
    VecOrSpan<uint8_t> arc_class_u; // WeatherRoadClass (0..3) theo chiều lên, 255 = cung tắt
    VecOrSpan<uint8_t> arc_class_d; // WeatherRoadClass (0..3) theo chiều xuống, 255 = cung tắt
    bool has_arc_classes = false;
    std::string arc_class_error;
    CCHArcRestrictions arc_restrictions;
    bool has_arc_restrictions = false;
    std::string arc_restrictions_error;
    mutable std::shared_ptr<WeatherCacheState> weather_cache;

    inline size_t numCoords() const noexcept {
        return !coords.empty() ? coords.size() : std::min(lat.size(), lon.size());
    }

    inline bool hasCoordsFor(size_t n) const noexcept {
        return numCoords() >= n;
    }

    inline double nodeLat(uint32_t old_id) const noexcept {
        return !coords.empty() ? coords[old_id].lat : lat[old_id];
    }

    inline double nodeLon(uint32_t old_id) const noexcept {
        return !coords.empty() ? coords[old_id].lon : lon[old_id];
    }

    inline LatLonPair nodeLatLon(uint32_t old_id) const noexcept {
        return !coords.empty() ? coords[old_id] : LatLonPair{lat[old_id], lon[old_id]};
    }

    // Lớp 1 kiểm tra vùng bản đồ phục vụ (Dynamic Bounding Box)
    bool isWithinBounds(double q_lat, double q_lon, double margin_deg = 0.05) const {
        if (!topo || topo->num_nodes == 0) return false;
        return q_lat >= (min_lat - margin_deg) && q_lat <= (max_lat + margin_deg) &&
               q_lon >= (min_lon - margin_deg) && q_lon <= (max_lon + margin_deg);
    }
};

// Kết quả trả về kèm metric_version để truy vết (P3.4)
struct CCHRouteResult {
    bool valid = false;
    double distance_m = 0.0;
    double time_s = 0.0;
    double toll_usd = 0.0;
    double estimated_fuel_usd = 0.0;
    double generalized_cost_usd = 0.0;
    uint64_t metric_version = 0;
    std::vector<std::pair<double, double>> path_coords;
    std::vector<uint32_t> path_nodes;
    std::vector<uint8_t> gantries_crossed;
};

// Nạp cch_topo.bin + cch_metric.bin (+ cch_arc_class.bin + cch_arc_restrictions.bin nếu có) vào CCHEngineContext và publish snapshot đầu tiên.
bool loadCCHContext(CCHEngineContext& ctx,
                    const std::string& topo_path,
                    const std::string& metric_path,
                    const std::string& arc_class_path = "",
                    const std::string& arc_restr_path = "");

// Gắn trực tiếp bảng ràng buộc xe tải & cổng thu phí vào CCHEngineContext (dùng cho unit test)
bool setCCHArcRestrictions(CCHEngineContext& ctx, const CCHArcRestrictions& restr);
bool loadCCHArcRestrictionsContext(CCHEngineContext& ctx, const std::string& arc_restr_path);

// Kiểm tra 1 cạnh gốc có hợp lệ cho hồ sơ xe hay không
bool isEdgeAllowedForProfile(const CCHEngineContext& ctx,
                             uint32_t old_u, uint32_t old_v,
                             const RoutingVehicleProfile& profile);

// Snap có lọc theo hồ sơ xe (tránh bắt nhầm vào đường cấm tải/gầm thấp)
SnapResult snapNearestCCHForProfile(const SnapTree& tree,
                                    const CCHEngineContext& ctx,
                                    const RoutingVehicleProfile& profile,
                                    double lat, double lon);

// Customize CCHMetric theo chi phí tổng quát (thời gian + nhiên liệu rỗng + cầu đường + cấm tải) cho 1 hồ sơ xe
bool customizeProfileMetric(const CCHEngineContext& ctx,
                            const RoutingVehicleProfile& profile,
                            const CCHMetric& time_metric,
                            CCHMetric& out_cost_metric,
                            uint32_t num_threads = 4);

// Thống kê bể cache RAM đa hồ sơ xe (Aging-LFU + Transient Scratch Slot)
struct ProfileCacheStats {
    size_t max_ram_slots = 3;
    size_t resident_profiles = 0;
    uint64_t hits = 0;
    uint64_t misses = 0;
    uint64_t scratch_runs = 0;
    uint64_t evictions = 0;
    uint64_t warm_refreshes = 0;
};

// Lấy hoặc dựng bản đồ rút gọn CCHCompactProfileMetric (406.5 MiB) trên RAM theo thuật toán Aging-LFU + Scratch Slot.
// Không ghi đĩa /tmp; an toàn đa luồng (dedup các luồng gọi trùng cùng 1 hồ sơ đang build).
std::shared_ptr<const CCHCompactProfileMetric> acquireCompactProfileMetric(
    const CCHEngineContext& ctx,
    const RoutingVehicleProfile& profile,
    const CCHMetric& time_metric,
    uint32_t num_threads = 4,
    bool* out_cache_hit = nullptr);

// Kiểm tra nhanh 1 hồ sơ xe đã nằm sẵn trên RAM với phiên bản thời tiết hiện tại chưa (O(1), không customize)
bool isProfileCached(const CCHEngineContext& ctx,
                     const RoutingVehicleProfile& profile,
                     bool use_base_metric = false);

ProfileCacheStats getProfileCacheStats(const CCHEngineContext& ctx);
void clearProfileRamCache(const CCHEngineContext& ctx, bool reset_frequencies = true);
void setMaxProfileRamSlots(const CCHEngineContext& ctx, size_t max_slots);

// Khôi phục cặp cung con (arc1, up1) + (arc2, up2) cho cung tắt (arc, is_up) trên CCHCompactProfileMetric
// mà không cần lưu mảng mid_u / mid_d (trả false nếu cung là cạnh đường gốc trực tiếp hoặc W_INF).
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
    bool& out_up2);

// Tìm đường tối ưu chi phí tổng quát giữa 2 điểm snap theo hồ sơ xe
CCHRouteResult findShortestPathCCHProfile(const CCHEngineContext& ctx,
                                          const SnapResult& snap_from,
                                          const SnapResult& snap_to,
                                          const RoutingVehicleProfile& profile,
                                          bool use_base_metric = false);

// Gắn trực tiếp mảng loại đường vào CCHEngineContext (dùng cho unit test trên RAM)
bool setCCHArcClasses(CCHEngineContext& ctx,
                      const std::vector<uint8_t>& class_u,
                      const std::vector<uint8_t>& class_d);

// Nạp riêng cch_arc_class.bin vào CCHEngineContext đã có topo
bool loadCCHArcClassesContext(CCHEngineContext& ctx,
                              const std::string& arc_class_path);

// Tính Largest Strongly Connected Component (Iterative Tarjan) cho các cạnh MODE_CAR (< W_INF).
// Trả về số đỉnh trong Largest SCC và ghi bitmask theo old_id vào out_in_largest_scc.
uint32_t computeLargestSCC(const CCHTopology& topo,
                           const CCHMetric& metric,
                           std::vector<uint8_t>& out_in_largest_scc);
uint32_t computeLargestSCC(const CCHTopology& topo,
                           const CCHMetric& metric,
                           VecOrSpan<uint8_t>& out_in_largest_scc);

// Lưu / nạp scc_mask.bin để tránh chạy lại Tarjan mỗi lần khởi động API
bool saveSCCMask(const std::string& mask_path, uint32_t num_nodes,
                 uint32_t largest_scc_nodes, const VecOrSpan<uint8_t>& mask);
bool loadSCCMaskMapped(const std::string& mask_path, uint32_t expected_num_nodes,
                       uint32_t& out_largest_scc_nodes, VecOrSpan<uint8_t>& out_mask);
bool loadSCCMask(const std::string& mask_path, uint32_t expected_num_nodes,
                 uint32_t& out_largest_scc_nodes, std::vector<uint8_t>& out_mask);

// Xóa cache snap CCH (hữu ích khi reload context hoặc chạy unit test)
void clearCCHSnapCache();

// Snap có cache dùng ShardedSnapCache trên tọa độ của CCHEngineContext
SnapResult snapNearestCCHCached(const SnapTree& tree,
                                const CCHEngineContext& ctx,
                                double lat, double lon);

// Tìm đường giữa 2 điểm snap (xét 2 đầu mút + offset + trường hợp cùng cạnh) trên CCH
CCHRouteResult findShortestPathCCHEndpoints(const CCHEngineContext& ctx,
                                            const SnapResult& snap_from,
                                            const SnapResult& snap_to,
                                            bool use_base_metric = false);

// Cập nhật trọng số cạnh đường thực tế theo từng ô WeatherGrid (hoặc từng cặp (ô, loại đường) kích thước numCells() * 4)
// và customize lại CCHMetric nguyên tử (RCU).
// Giá trị <= 0.0 -> đóng đường (W_INF); còn lại clamp [0.2, 1.5]. Nếu mọi mục đều 1.0 -> khôi phục nhanh từ base_snapshot.
uint64_t applyWeatherGridOverrides(CCHEngineContext& ctx,
                                   const WeatherGrid& grid,
                                   const std::vector<double>& cell_speed_mult,
                                   const std::string& source = "weather",
                                   uint32_t num_threads = 4);

// Đọc current_metric.ptr trong shared_dir; nếu version mới hơn snapshot hiện tại thì mmap
// time_metric_v{N}.bin (+ sidecar .cong nếu có) và publish MetricSnapshot mới vào ctx.store.
bool reloadSharedMetricIfChanged(CCHEngineContext& ctx,
                                 const std::string& shared_dir,
                                 std::string* out_error = nullptr);

// Pha 1.3: mmap cch_metric.bin gốc -> adviseSequential -> nhân speed_mult -> customizeBasicParallel
// -> saveSharedTimeMetric ra shared_dir -> evictPages() xả cch_metric.bin gốc khỏi RAM
// -> reloadSharedMetricIfChanged -> releaseColdPages().
// Nếu base_metric_path rỗng, fallback sang ctx.base_snapshot.
uint64_t applyWeatherGridOverridesToSharedDir(
    CCHEngineContext& ctx,
    const std::string& base_metric_path,
    const WeatherGrid& grid,
    const std::vector<double>& cell_speed_mult,
    const std::string& shared_dir,
    uint64_t version = 0,
    const std::string& source = "weather",
    uint32_t num_threads = 4);
