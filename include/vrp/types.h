#pragma once
#include <array>
#include <cstdint>
#include <limits>
#include <string>
#include <vector>

namespace vrp {

constexpr int NUM_LOAD_DIMS = 4; // weight_kg, volume_m3, pallets, units

enum class UnservedReasonCode : uint8_t {
    NONE = 0,
    NO_VEHICLE_AVAILABLE = 1,
    NO_COMPATIBLE_VEHICLE = 2,
    CAPACITY_EXCEEDED = 3,
    TIME_WINDOW_INFEASIBLE = 4,
    SHIFT_OR_MAX_DIST_EXCEEDED = 5,
    UNREACHABLE_PAIR = 6,
    UNPROFITABLE_VS_PENALTY = 7
};

inline const char* unservedReasonToStr(UnservedReasonCode code) {
    switch (code) {
        case UnservedReasonCode::NONE: return "NONE";
        case UnservedReasonCode::NO_VEHICLE_AVAILABLE: return "NO_VEHICLE_AVAILABLE";
        case UnservedReasonCode::NO_COMPATIBLE_VEHICLE: return "NO_COMPATIBLE_VEHICLE";
        case UnservedReasonCode::CAPACITY_EXCEEDED: return "CAPACITY_EXCEEDED";
        case UnservedReasonCode::TIME_WINDOW_INFEASIBLE: return "TIME_WINDOW_INFEASIBLE";
        case UnservedReasonCode::SHIFT_OR_MAX_DIST_EXCEEDED: return "SHIFT_OR_MAX_DIST_EXCEEDED";
        case UnservedReasonCode::UNREACHABLE_PAIR: return "UNREACHABLE_PAIR";
        case UnservedReasonCode::UNPROFITABLE_VS_PENALTY: return "UNPROFITABLE_VS_PENALTY";
    }
    return "UNKNOWN";
}

struct VrpOrder {
    int32_t order_idx = 0;
    std::string order_id;
    int32_t pickup_matrix_idx = 0;
    int32_t delivery_matrix_idx = 0;
    std::array<double, NUM_LOAD_DIMS> load{}; // >= 0
    double pickup_tw_start_s = 0.0;
    double pickup_tw_end_s = 86400.0;
    double delivery_tw_start_s = 0.0;
    double delivery_tw_end_s = 86400.0;
    double service_pickup_s = 600.0;
    double service_delivery_s = 600.0;
    uint64_t required_features_mask = 0;
    int32_t priority = 1;
    double penalty_unserved = 500.0;
    bool must_go = false;
    // Nếu đơn đã được lấy hàng và đang nằm trong vùng đóng băng của một xe, pinned_vehicle_idx >= 0
    int32_t pinned_vehicle_idx = -1;
    // Stage 4: Phí bến bãi & bốc xếp
    double pickup_dock_fee_usd = 0.0;
    double delivery_dock_fee_usd = 0.0;
    double handling_fee_usd = 0.0;
};

struct VrpVehicle {
    int32_t vehicle_idx = 0;
    std::string vehicle_id;
    std::string type_id;
    int32_t type_group_id = 0; // Dùng cho Symmetry Breaking giữa các xe rỗng giống hệt nhau
    int32_t depot_matrix_idx = 0;
    std::array<double, NUM_LOAD_DIMS> cap{};
    uint64_t features_mask = 0;
    double shift_start_s = 0.0;
    double shift_end_s = 86400.0;
    double fixed_cost = 100.0;
    double cost_per_km = 1.2;
    double cost_per_hour = 35.0;
    double max_distance_km = 1e9;
    // Stage 4: Hồ sơ ma trận & nhiên liệu theo tải trọng
    int32_t routing_profile_idx = 0;
    double fuel_price_per_l_usd = 0.0;     // <= 0.0 -> dùng công thức phẳng cost_per_km
    double empty_fuel_l_per_km = 0.0;
    double load_fuel_l_per_ton_km = 0.0;
    double reefer_cost_per_hour = 0.0;
};

struct RouteStop {
    int32_t order_idx = -1;   // -1 nếu là depot
    int32_t matrix_idx = 0;
    bool is_pickup = false;
    bool is_depot = false;
    bool frozen = false;
    double arrival_s = 0.0;
    double departure_s = 0.0;
    double wait_s = 0.0;
    double late_s = 0.0;
    std::array<double, NUM_LOAD_DIMS> load_after{};
};

struct VehicleRoute {
    int32_t vehicle_idx = 0;
    // Chuỗi điểm dừng KHÔNG gồm 2 depot đầu/cuối (depot đầu/cuối tự gắn khi evaluate)
    std::vector<RouteStop> stops;
    int32_t frozen_prefix_len = 0; // Số điểm đầu của stops bị đóng băng (không được sửa/xóa)
    double total_time_s = 0.0;
    double total_dist_m = 0.0;
    double total_late_s = 0.0;
    double route_cost = 0.0;
    double time_cost = 0.0;
    double fuel_empty_cost = 0.0;
    double fuel_load_cost = 0.0;
    double toll_cost = 0.0;
    double dock_handling_cost = 0.0;
    double ton_km = 0.0;
    bool feasible = true;
};

struct UnassignedOrderInfo {
    int32_t order_idx = 0;
    std::string order_id;
    UnservedReasonCode reason = UnservedReasonCode::NO_VEHICLE_AVAILABLE;
    std::string detail;
};

struct SolverConfig {
    double late_penalty_per_min = 5.0;
    double max_late_s = 0.0; // 0 = Hard TW; >0 = Soft TW
    double stability_penalty_per_change = 20.0;
    int32_t max_changes_per_vehicle = 2;
    double dh_alpha_long_term = 0.25; // Double-Horizon lookahead weight (Mitrović-Minić et al. 2004)
    double freeze_horizon_s = 1800.0; // 30 phút
    double current_time_s = 0.0;
    int32_t alns_max_iterations = 600;
    double time_limit_s = 10.0;
    int32_t lahc_len = 2000;
    uint32_t random_seed = 42;
    int32_t num_starts = 1; // Multi-start parallel portfolio workers
    bool enable_symmetry_breaking = true;
    bool enable_alns = true;
    bool enable_local_search = true;
    bool enable_ages = true;
};

struct VrpMatrixView {
    size_t n = 0;
    const double* time_s = nullptr;
    const double* dist_m = nullptr;
    const uint8_t* reachable = nullptr;
    const double* toll_usd = nullptr;      // Optional (nullptr = 0)
    const double* energy_dist_m = nullptr; // Optional (nullptr = dist_m)

    inline bool isReachable(int32_t i, int32_t j) const {
        if (i < 0 || j < 0 || static_cast<size_t>(i) >= n || static_cast<size_t>(j) >= n) return false;
        return reachable[static_cast<size_t>(i) * n + static_cast<size_t>(j)] != 0;
    }
    inline double getTime(int32_t i, int32_t j) const {
        return time_s[static_cast<size_t>(i) * n + static_cast<size_t>(j)];
    }
    inline double getDist(int32_t i, int32_t j) const {
        return dist_m[static_cast<size_t>(i) * n + static_cast<size_t>(j)];
    }
    inline double getToll(int32_t i, int32_t j) const {
        return toll_usd ? toll_usd[static_cast<size_t>(i) * n + static_cast<size_t>(j)] : 0.0;
    }
    inline double getEnergyDist(int32_t i, int32_t j) const {
        return energy_dist_m ? energy_dist_m[static_cast<size_t>(i) * n + static_cast<size_t>(j)]
                             : getDist(i, j);
    }
};

inline const VrpMatrixView& selectVehicleMatrix(
    const std::vector<VrpMatrixView>& mats,
    const VrpVehicle& veh)
{
    int32_t pidx = veh.routing_profile_idx;
    if (pidx >= 0 && static_cast<size_t>(pidx) < mats.size()) {
        return mats[static_cast<size_t>(pidx)];
    }
    return mats[0];
}

struct VrpSolution {
    std::vector<VehicleRoute> routes;
    std::vector<UnassignedOrderInfo> unassigned;
    double total_cost = 0.0;
    double fixed_cost_sum = 0.0;
    double travel_cost_sum = 0.0;
    double toll_cost_sum = 0.0;
    double fuel_empty_cost_sum = 0.0;
    double fuel_load_cost_sum = 0.0;
    double dock_handling_cost_sum = 0.0;
    double late_penalty_sum = 0.0;
    double unserved_penalty_sum = 0.0;
    double solve_ms = 0.0;
    int32_t alns_iterations_done = 0;
    bool valid = true;
};

} // namespace vrp
