#pragma once
#include "vrp/types.h"
#include <vector>

namespace vrp {

// Giải bài toán PDPTW Hybrid (k-Regret + ALNS + PD-LS M1-M4 + AGES + LAHC) cho đội xe đa loại.
// Hỗ trợ cả lập lịch đầu ngày (frozen_prefix_len = 0) và tái tối ưu động giữ vùng đóng băng.
VrpSolution solvePdptwHybrid(
    const std::vector<VrpVehicle>& vehicles,
    const std::vector<VrpOrder>& orders,
    const VrpMatrixView& mat,
    const SolverConfig& cfg,
    const std::vector<VehicleRoute>* initial_routes = nullptr);

VrpSolution solvePdptwHybridMulti(
    const std::vector<VrpVehicle>& vehicles,
    const std::vector<VrpOrder>& orders,
    const std::vector<VrpMatrixView>& mats,
    const SolverConfig& cfg,
    const std::vector<VehicleRoute>* initial_routes = nullptr);

// Chèn nhanh tập đơn mới (|U|=1 hoặc mini-batch) vào lộ trình hiện có (< 50ms), không chạy ALNS nặng.
VrpSolution insertOrdersFast(
    const std::vector<VrpVehicle>& vehicles,
    const std::vector<VrpOrder>& orders,
    const VrpMatrixView& mat,
    const SolverConfig& cfg,
    const std::vector<VehicleRoute>& current_routes,
    const std::vector<int32_t>& new_order_indices);

VrpSolution insertOrdersFastMulti(
    const std::vector<VrpVehicle>& vehicles,
    const std::vector<VrpOrder>& orders,
    const std::vector<VrpMatrixView>& mats,
    const SolverConfig& cfg,
    const std::vector<VehicleRoute>& current_routes,
    const std::vector<int32_t>& new_order_indices);

} // namespace vrp
