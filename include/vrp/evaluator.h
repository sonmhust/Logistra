#pragma once
#include "vrp/types.h"
#include <vector>

namespace vrp {

// Mô tả đoạn chuỗi O(1) theo Vidal et al. (2014) + tải đa chiều 4D cho PDPTW
struct SegDesc {
    bool empty = true;
    bool reachable = true;
    int32_t first_idx = -1;
    int32_t last_idx = -1;
    double duration = 0.0;   // T(\sigma)
    double earliest = 0.0;   // E(\sigma)
    double latest = 86400.0; // L(\sigma)
    double time_warp = 0.0;  // TW(\sigma) (>= 0)
    double dist_m = 0.0;
    double toll_usd = 0.0;
    double energy_dist_m = 0.0;
    double weighted_energy_ton_m = 0.0;
    double dock_handling_usd = 0.0;
    double first_dock_usd = 0.0;
    double last_dock_usd = 0.0;
    std::array<double, NUM_LOAD_DIMS> q_net{};
    std::array<double, NUM_LOAD_DIMS> q_max{};
};

struct RoutePrecomp {
    std::vector<SegDesc> pref; // pref[k] = đoạn [depot_start .. stops[k-1]], size = stops.size() + 1
    std::vector<SegDesc> suff; // suff[k] = đoạn [stops[k] .. depot_end], size = stops.size() + 1
    SegDesc full;
    double current_cost = 0.0;
    double current_dist_m = 0.0;
    double current_duration_s = 0.0;
    double current_late_s = 0.0;
    bool feasible = true;
};

struct InsertEvalResult {
    bool feasible = false;
    UnservedReasonCode fail_reason = UnservedReasonCode::NONE;
    int32_t pos_p = -1; // Chèn pickup trước stops[pos_p] (0..stops.size())
    int32_t pos_d = -1; // Chèn delivery trước stops[pos_d] trong tuyến gốc (pos_p <= pos_d <= stops.size())
    double delta_cost = 1e18;
    double lookahead_score = 1e18; // Có xét Double-Horizon slack khi so sánh ứng viên
    double new_route_cost = 1e18;
};

// Tạo SegDesc cho 1 điểm dừng đơn lẻ
SegDesc makeNodeSeg(
    int32_t matrix_idx,
    double tw_open_s,
    double tw_close_s,
    double service_s,
    const std::array<double, NUM_LOAD_DIMS>& load_delta,
    double dock_fee_usd = 0.0,
    double handling_fee_usd = 0.0);

// Ghép O(1) hai đoạn liên tiếp a (+) b qua ma trận CCH
SegDesc concatSeg(const SegDesc& a, const SegDesc& b, const VrpMatrixView& mat);

// Tính trước pref/suff cho một tuyến xe (O(len)) để các lần thử chèn sau đạt O(1) mỗi cặp (pos_p, pos_d)
void buildRoutePrecomp(
    const VrpVehicle& veh,
    const std::vector<RouteStop>& stops,
    const std::vector<VrpOrder>& orders,
    const VrpMatrixView& mat,
    const SolverConfig& cfg,
    RoutePrecomp& out);

// Đánh giá trực tiếp 1 phép chèn (p tại pos_p, d tại pos_d với pos_p <= pos_d) trong O(1)
InsertEvalResult evalInsertAt(
    const VrpVehicle& veh,
    const std::vector<RouteStop>& stops,
    int32_t frozen_prefix_len,
    const RoutePrecomp& pre,
    const VrpOrder& order,
    int32_t pos_p,
    int32_t pos_d,
    const std::vector<VrpOrder>& orders,
    const VrpMatrixView& mat,
    const SolverConfig& cfg);

// Tìm vị trí chèn (pos_p, pos_d) tốt nhất cho 1 đơn vào 1 xe
InsertEvalResult findBestInsertInRoute(
    const VrpVehicle& veh,
    const std::vector<RouteStop>& stops,
    int32_t frozen_prefix_len,
    const RoutePrecomp& pre,
    const VrpOrder& order,
    const std::vector<VrpOrder>& orders,
    const VrpMatrixView& mat,
    const SolverConfig& cfg);

// Đánh giá tuyến hoàn chỉnh + điền arrival/departure/wait/late/load_after (ADW scheduling)
void finalizeRouteSchedule(
    const VrpVehicle& veh,
    VehicleRoute& route,
    const std::vector<VrpOrder>& orders,
    const VrpMatrixView& mat,
    const SolverConfig& cfg);

// Oracle Teacher O(N) chạy tuần tự từ đầu tới cuối để đối chứng B1 trong unit test
struct NaiveCheckResult {
    bool feasible = false;
    UnservedReasonCode fail_reason = UnservedReasonCode::NONE;
    double total_duration_s = 0.0;
    double total_dist_m = 0.0;
    double total_late_s = 0.0;
    double total_toll_usd = 0.0;
    double total_fuel_empty_usd = 0.0;
    double total_fuel_load_usd = 0.0;
    double total_dock_handling_usd = 0.0;
    double total_cost = 0.0;
    double max_peak_load[NUM_LOAD_DIMS]{};
};

NaiveCheckResult naiveEvaluateRoute(
    const VrpVehicle& veh,
    const std::vector<RouteStop>& stops,
    const std::vector<VrpOrder>& orders,
    const VrpMatrixView& mat,
    const SolverConfig& cfg);

} // namespace vrp
