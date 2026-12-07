#pragma once
#include "routing/cch_endpoints.h"
#include "snap_tree.h"
#include <cstdint>
#include <string>
#include <vector>

struct MatrixStopInput {
    double lat = 0.0;
    double lon = 0.0;
};

struct MatrixSnapMeta {
    bool valid = false;
    std::string error_code; // "ok" | "out_of_bounds" | "snap_too_far"
    double proj_lat = 0.0;
    double proj_lon = 0.0;
    double snap_dist_m = 0.0;
    uint32_t edge_u = 0;
    uint32_t edge_v = 0;
    double t = 0.0;
};

struct CCHMatrixBlock {
    size_t rows = 0;
    size_t cols = 0;
    uint64_t metric_version = 0;
    std::vector<double> time_s;        // rows * cols, -1.0 nếu không có đường
    std::vector<double> dist_m;        // rows * cols, -1.0 nếu không có đường
    std::vector<double> toll_usd;      // rows * cols, phí cầu đường USD
    std::vector<double> energy_dist_m; // rows * cols, quãng đường quy đổi nhiên liệu (nhân hệ số đường/kẹt xe)
    std::vector<uint8_t> reachable;    // rows * cols (0/1)
};

struct MatrixNodeTraceEntry {
    uint32_t node = 0;
    uint32_t primary_w = 0; // Trọng số tối ưu chính (time_ds hoặc millidollars)
    uint32_t time_ds = 0;
    uint32_t dist_dm = 0;
    uint32_t toll_cents = 0;
    uint32_t energy_dm = 0;
};

struct CCHMatrixResult {
    size_t n = 0;
    uint64_t metric_version = 0;
    bool valid = false;
    bool recomputed_full = false; // true nếu version đổi buộc phải tính lại từ đầu
    bool profile_cache_hit = false; // true nếu hồ sơ xe đã nằm sẵn trên bể RAM Aging-LFU
    std::vector<MatrixSnapMeta> stops; // size n
    std::vector<double> time_s;        // n * n, -1.0 nếu không có đường
    std::vector<double> dist_m;        // n * n, -1.0 nếu không có đường
    std::vector<double> toll_usd;      // n * n
    std::vector<double> energy_dist_m; // n * n
    std::vector<uint8_t> reachable;    // n * n (0/1)
    double compute_ms = 0.0;

    // Cache vết cây khử (chỉ ~3-12MB cho N=1000) để mở rộng (N+m)x(N+m) chỉ cần O(m) bước đi đồ thị
    std::vector<std::vector<MatrixNodeTraceEntry>> fwd_traces;
    std::vector<std::vector<MatrixNodeTraceEntry>> bwd_traces;
};

// Dựng (hoặc lấy từ cache trong MetricSnapshot) Dual-Channel CCH distance (dist_u_dm, dist_d_dm).
std::shared_ptr<const CCHDistanceChannel> getOrBuildDistanceChannel(
    const CCHEngineContext& ctx,
    const MetricSnapshot& snap);

// Tính ma trận bất đối xứng R x C cho các điểm đã snap (tách lõi để unit test và mở rộng (N+m)x(N+m)).
CCHMatrixBlock computeCCHMatrixSnapsBlock(
    const CCHEngineContext& ctx,
    const std::vector<MatrixSnapMeta>& src_snaps,
    const std::vector<MatrixSnapMeta>& dst_snaps,
    uint32_t num_threads = 4,
    bool use_base_metric = false);

// Tính ma trận N x N đầu ngày từ tọa độ GPS.
CCHMatrixResult computeCCHMatrix(
    const CCHEngineContext& ctx,
    const SnapTree& tree,
    const std::vector<MatrixStopInput>& stops,
    uint32_t num_threads = 4,
    double max_snap_dist_m = 5000.0,
    bool use_base_metric = false);

// Tính ma trận N x N theo hồ sơ xe (chi phí tổng quát: giới hạn vật lý + cầu đường + nhiên liệu + thời gian)
CCHMatrixResult computeCCHMatrixForProfile(
    const CCHEngineContext& ctx,
    const SnapTree& tree,
    const std::vector<MatrixStopInput>& stops,
    const RoutingVehicleProfile& profile,
    uint32_t num_threads = 4,
    double max_snap_dist_m = 5000.0,
    bool use_base_metric = false);

// Mở rộng động ma trận N x N -> (N + m) x (N + m) mà không tính lại khối N x N cũ khi metric_version chưa đổi.
CCHMatrixResult expandCCHMatrix(
    const CCHEngineContext& ctx,
    const SnapTree& tree,
    const CCHMatrixResult& prev_matrix,
    const std::vector<MatrixStopInput>& new_stops,
    uint32_t num_threads = 4,
    double max_snap_dist_m = 5000.0,
    bool use_base_metric = false);

// Mở rộng động ma trận 4 kênh theo hồ sơ xe N x N -> (N + m) x (N + m) dùng bể RAM CCHCompactProfileMetric
// và vết cây khử đã lưu (chỉ leo đồ thị cho m điểm mới). Tự động fallback tính lại nếu metric_version đã đổi.
CCHMatrixResult expandCCHMatrixForProfile(
    const CCHEngineContext& ctx,
    const SnapTree& tree,
    const CCHMatrixResult& prev_matrix,
    const std::vector<MatrixStopInput>& new_stops,
    const RoutingVehicleProfile& profile,
    uint32_t num_threads = 4,
    double max_snap_dist_m = 5000.0,
    bool use_base_metric = false);
