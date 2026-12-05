#include "vrp/regret_insert.h"
#include <algorithm>
#include <cmath>
#include <limits>
#include <tuple>

namespace vrp {

namespace {

struct SymmetryKey {
    int32_t type_group_id;
    int32_t depot_idx;
    double shift_start_s;
    double shift_end_s;

    bool operator==(const SymmetryKey& o) const {
        return type_group_id == o.type_group_id &&
               depot_idx == o.depot_idx &&
               std::abs(shift_start_s - o.shift_start_s) < 1e-6 &&
               std::abs(shift_end_s - o.shift_end_s) < 1e-6;
    }
};

// Chọn ra các xe hợp lệ để đánh giá ở bước hiện tại (áp dụng Symmetry Breaking cho xe rỗng cùng nhóm)
static void computeActiveVehicles(
    const std::vector<VrpVehicle>& vehicles,
    const std::vector<VehicleRoute>& routes,
    const SolverConfig& cfg,
    std::vector<uint8_t>& out_active)
{
    const size_t V = vehicles.size();
    out_active.assign(V, 1);
    if (!cfg.enable_symmetry_breaking) return;

    std::vector<SymmetryKey> seen_empty;
    seen_empty.reserve(V);

    for (size_t v = 0; v < V; ++v) {
        if (!routes[v].stops.empty()) continue;
        SymmetryKey key{
            vehicles[v].type_group_id,
            vehicles[v].depot_matrix_idx,
            vehicles[v].shift_start_s,
            vehicles[v].shift_end_s
        };
        bool found = false;
        for (const auto& sk : seen_empty) {
            if (sk == key) {
                found = true;
                break;
            }
        }
        if (found) {
            out_active[v] = 0; // Bỏ qua xe rỗng trùng lặp hoàn toàn
        } else {
            seen_empty.push_back(key);
        }
    }
}

static void applyInsertionToRoute(
    const VrpVehicle& veh,
    VehicleRoute& route,
    RoutePrecomp& pre,
    const VrpOrder& order,
    int32_t pos_p,
    int32_t pos_d,
    const std::vector<VrpOrder>& orders,
    const VrpMatrixView& mat,
    const SolverConfig& cfg)
{
    RouteStop p_stop;
    p_stop.order_idx = order.order_idx;
    p_stop.matrix_idx = order.pickup_matrix_idx;
    p_stop.is_pickup = true;

    RouteStop d_stop;
    d_stop.order_idx = order.order_idx;
    d_stop.matrix_idx = order.delivery_matrix_idx;
    d_stop.is_pickup = false;

    std::vector<RouteStop> next_stops;
    next_stops.reserve(route.stops.size() + 2);
    for (int32_t i = 0; i < pos_p; ++i) next_stops.push_back(route.stops[i]);
    next_stops.push_back(p_stop);
    for (int32_t i = pos_p; i < pos_d; ++i) next_stops.push_back(route.stops[i]);
    next_stops.push_back(d_stop);
    for (int32_t i = pos_d; i < static_cast<int32_t>(route.stops.size()); ++i) next_stops.push_back(route.stops[i]);

    route.stops = std::move(next_stops);
    buildRoutePrecomp(veh, route.stops, orders, mat, cfg, pre);
    route.route_cost = pre.current_cost;
    route.total_dist_m = pre.current_dist_m;
    route.total_time_s = pre.current_duration_s;
    route.total_late_s = pre.current_late_s;
    route.feasible = pre.feasible;
}

} // namespace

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
    std::mt19937& rng)
{
    out_failed.clear();
    if (unassigned_indices.empty()) return;

    const size_t V = vehicles.size();
    if (V == 0) {
        for (int32_t oidx : unassigned_indices) {
            out_failed.push_back({oidx, orders[oidx].order_id, UnservedReasonCode::NO_VEHICLE_AVAILABLE, "No vehicles available"});
        }
        return;
    }

    const size_t U = unassigned_indices.size();
    // Cache đánh giá chèn [u_pos * V + v]
    std::vector<InsertEvalResult> cache(U * V);
    std::vector<uint8_t> dirty_v(V, 1);
    std::vector<uint8_t> is_assigned(U, 0);
    std::vector<uint8_t> active_v(V, 1);
    std::vector<uint8_t> prev_active_v(V, 0);

    std::uniform_real_distribution<double> noise_dist(1.0 - noise_eta, 1.0 + noise_eta);
    const int eff_k = std::max(1, std::min<int>(k_regret, static_cast<int>(V)));

    size_t remaining = U;
    while (remaining > 0) {
        computeActiveVehicles(vehicles, routes, cfg, active_v);
        for (size_t v = 0; v < V; ++v) {
            if (active_v[v] && !prev_active_v[v]) {
                dirty_v[v] = 1; // Xe rỗng mới được kích hoạt làm đại diện -> cần tính lại
            }
        }
        prev_active_v = active_v;

        // Cập nhật cache chỉ cho các tuyến dirty & active
        for (size_t v = 0; v < V; ++v) {
            if (!active_v[v] || !dirty_v[v]) continue;
            for (size_t u = 0; u < U; ++u) {
                if (is_assigned[u]) continue;
                cache[u * V + v] = findBestInsertInRoute(
                    vehicles[v],
                    routes[v].stops,
                    routes[v].frozen_prefix_len,
                    precomps[v],
                    orders[unassigned_indices[u]],
                    orders,
                    selectVehicleMatrix(mats, vehicles[v]),
                    cfg);
            }
            dirty_v[v] = 0;
        }

        // Chọn đơn tốt nhất theo k-Regret (hoặc Best Insertion khi remaining == 1 / eff_k == 1)
        int32_t best_u = -1;
        int32_t best_v = -1;
        InsertEvalResult best_eval;
        double best_score = -1e18;
        int32_t best_feas_count = std::numeric_limits<int32_t>::max();

        std::vector<std::pair<double, int32_t>> cands;
        cands.reserve(V);

        for (size_t u = 0; u < U; ++u) {
            if (is_assigned[u]) continue;
            const auto& ord = orders[unassigned_indices[u]];
            cands.clear();

            for (size_t v = 0; v < V; ++v) {
                if (!active_v[v]) continue;
                const auto& ev = cache[u * V + v];
                if (!ev.feasible) continue;
                if (!ord.must_go && ev.delta_cost >= ord.penalty_unserved) continue;
                double sc = ev.lookahead_score;
                if (noise_eta > 1e-9) {
                    sc *= noise_dist(rng);
                }
                cands.emplace_back(sc, static_cast<int32_t>(v));
            }

            if (cands.empty()) continue;
            std::sort(cands.begin(), cands.end(),
                      [](const auto& a, const auto& b) { return a.first < b.first; });

            const int32_t feas_cnt = static_cast<int32_t>(cands.size());
            int32_t chosen_v = cands[0].second;
            const auto& chosen_ev = cache[u * V + chosen_v];

            double score = 0.0;
            if (remaining == 1 || eff_k == 1) {
                // Single-order / Greedy: chi phí thấp nhất là tốt nhất (score càng lớn càng ưu tiên)
                score = -cands[0].first;
            } else {
                // k-Regret (Ropke & Pisinger 2006): ưu tiên đơn có ít xe khả thi (< k) rồi tới regret lớn nhất
                double regret = 0.0;
                int limit = std::min<int>(eff_k, feas_cnt);
                for (int m = 1; m < limit; ++m) {
                    regret += (cands[m].first - cands[0].first);
                }
                // Phạt nhẹ nếu cands[0] đắt để phá hòa khi regret bằng 0
                score = regret - 1e-6 * cands[0].first;
                if (ord.must_go) score += 1e9;
            }

            bool take = false;
            if (remaining > 1 && eff_k > 1) {
                int eff_cnt = std::min(feas_cnt, eff_k);
                int best_eff_cnt = std::min(best_feas_count, eff_k);
                if (ord.must_go && (best_u < 0 || !orders[unassigned_indices[best_u]].must_go)) {
                    take = true;
                } else if (best_u >= 0 && orders[unassigned_indices[best_u]].must_go && !ord.must_go) {
                    take = false;
                } else if (eff_cnt < best_eff_cnt) {
                    take = true; // Ít xe phục vụ được hơn -> chèn trước ngay!
                } else if (eff_cnt == best_eff_cnt && score > best_score) {
                    take = true;
                }
            } else {
                if (best_u < 0 || score > best_score) take = true;
            }

            if (take) {
                best_u = static_cast<int32_t>(u);
                best_v = chosen_v;
                best_eval = chosen_ev;
                best_score = score;
                best_feas_count = feas_cnt;
            }
        }

        if (best_u < 0) break; // Không còn đơn nào chèn khả thi/có lợi

        applyInsertionToRoute(
            vehicles[best_v],
            routes[best_v],
            precomps[best_v],
            orders[unassigned_indices[best_u]],
            best_eval.pos_p,
            best_eval.pos_d,
            orders,
            selectVehicleMatrix(mats, vehicles[best_v]),
            cfg);

        is_assigned[best_u] = 1;
        dirty_v[best_v] = 1;
        --remaining;
    }

    // Thu thập danh sách đơn còn rớt kèm mã lý do cụ thể
    std::vector<int32_t> still_unassigned;
    still_unassigned.reserve(remaining);
    for (size_t u = 0; u < U; ++u) {
        if (is_assigned[u]) continue;
        int32_t oidx = unassigned_indices[u];
        const auto& ord = orders[oidx];
        still_unassigned.push_back(oidx);

        // Xác định lý do chính xác từ kết quả cache
        bool any_compat = false;
        bool any_cap = false;
        bool any_reach = false;
        bool any_dist_shift = false;
        bool any_unprofitable = false;

        for (size_t v = 0; v < V; ++v) {
            if (!active_v[v]) continue;
            const auto& ev = cache[u * V + v];
            if (ev.feasible) {
                any_compat = true;
                any_unprofitable = true;
                continue;
            }
            if (ev.fail_reason != UnservedReasonCode::NO_COMPATIBLE_VEHICLE) any_compat = true;
            if (ev.fail_reason == UnservedReasonCode::CAPACITY_EXCEEDED) any_cap = true;
            else if (ev.fail_reason == UnservedReasonCode::UNREACHABLE_PAIR) any_reach = true;
            else if (ev.fail_reason == UnservedReasonCode::SHIFT_OR_MAX_DIST_EXCEEDED) any_dist_shift = true;
        }

        UnservedReasonCode reason = UnservedReasonCode::TIME_WINDOW_INFEASIBLE;
        if (!any_compat) reason = UnservedReasonCode::NO_COMPATIBLE_VEHICLE;
        else if (any_unprofitable) reason = UnservedReasonCode::UNPROFITABLE_VS_PENALTY;
        else if (any_reach) reason = UnservedReasonCode::UNREACHABLE_PAIR;
        else if (any_cap) reason = UnservedReasonCode::CAPACITY_EXCEEDED;
        else if (any_dist_shift) reason = UnservedReasonCode::SHIFT_OR_MAX_DIST_EXCEEDED;

        out_failed.push_back({oidx, ord.order_id, reason, unservedReasonToStr(reason)});
    }
    unassigned_indices.swap(still_unassigned);
}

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
    std::mt19937& rng)
{
    std::vector<VrpMatrixView> mats{mat};
    runRegretInsertionMulti(vehicles, orders, mats, cfg, routes, precomps, unassigned_indices, out_failed, k_regret, noise_eta, rng);
}

} // namespace vrp
