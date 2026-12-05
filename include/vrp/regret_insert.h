#pragma once
#include "vrp/evaluator.h"
#include "vrp/types.h"
#include <random>
#include <vector>

namespace vrp {

// Chèn một danh sách đơn chưa phục vụ (|U|=1 -> Constrained Best Insertion; |U|>=2 -> k-Regret Insertion).
// Hỗ trợ Symmetry Breaking cho các xe rỗng giống hệt nhau (cùng type_group_id, depot, shift) và noise cho ALNS Repair.
void runRegretInsertion(
    const std::vector<VrpVehicle>& vehicles,
    const std::vector<VrpOrder>& orders,
    const VrpMatrixView& mat,
    const SolverConfig& cfg,
    std::vector<VehicleRoute>& routes,
    std::vector<RoutePrecomp>& precomps,
    std::vector<int32_t>& unassigned_indices,
    std::vector<UnassignedOrderInfo>& out_failed,
    int k_regret,
    double noise_eta,
    std::mt19937& rng);

void runRegretInsertionMulti(
    const std::vector<VrpVehicle>& vehicles,
    const std::vector<VrpOrder>& orders,
    const std::vector<VrpMatrixView>& mats,
    const SolverConfig& cfg,
    std::vector<VehicleRoute>& routes,
    std::vector<RoutePrecomp>& precomps,
    std::vector<int32_t>& unassigned_indices,
    std::vector<UnassignedOrderInfo>& out_failed,
    int k_regret,
    double noise_eta,
    std::mt19937& rng);

} // namespace vrp
