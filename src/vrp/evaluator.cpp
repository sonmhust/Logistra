#include "vrp/evaluator.h"
#include <algorithm>
#include <cmath>
#include <unordered_map>

namespace vrp {

namespace {

constexpr double EPS = 1e-6;

inline SegDesc makeOrderStopSeg(const VrpOrder& o, bool is_pickup) {
    std::array<double, NUM_LOAD_DIMS> delta{};
    for (int d = 0; d < NUM_LOAD_DIMS; ++d) {
        delta[d] = is_pickup ? o.load[d] : -o.load[d];
    }
    if (is_pickup) {
        return makeNodeSeg(
            o.pickup_matrix_idx, o.pickup_tw_start_s, o.pickup_tw_end_s, o.service_pickup_s, delta,
            o.pickup_dock_fee_usd, o.handling_fee_usd);
    }
    return makeNodeSeg(
        o.delivery_matrix_idx, o.delivery_tw_start_s, o.delivery_tw_end_s, o.service_delivery_s, delta,
        o.delivery_dock_fee_usd, 0.0);
}

struct RouteCostParts {
    double total = 0.0;
    double time_cost = 0.0;
    double fuel_empty_cost = 0.0;
    double fuel_load_cost = 0.0;
    double toll_cost = 0.0;
    double dock_handling_cost = 0.0;
};

inline RouteCostParts computeRouteCostParts(
    const VrpVehicle& veh,
    size_t num_stops,
    double duration_s,
    double dist_m,
    double late_s,
    double toll_usd,
    double energy_dist_m,
    double weighted_energy_ton_m,
    double dock_handling_usd,
    const SolverConfig& cfg)
{
    RouteCostParts parts;
    if (num_stops == 0) return parts;
    double travel_hours = duration_s / 3600.0;
    double dist_km = dist_m / 1000.0;
    double late_min = late_s / 60.0;

    parts.time_cost = (veh.cost_per_hour + veh.reefer_cost_per_hour) * travel_hours;
    if (veh.fuel_price_per_l_usd > 0.0) {
        parts.fuel_empty_cost = veh.fuel_price_per_l_usd * veh.empty_fuel_l_per_km * (energy_dist_m / 1000.0);
        parts.fuel_load_cost  = veh.fuel_price_per_l_usd * veh.load_fuel_l_per_ton_km * (weighted_energy_ton_m / 1000.0);
        parts.total = veh.fixed_cost + parts.time_cost + veh.cost_per_km * dist_km
                    + parts.fuel_empty_cost + parts.fuel_load_cost
                    + toll_usd + dock_handling_usd + cfg.late_penalty_per_min * late_min;
    } else {
        parts.fuel_empty_cost = veh.cost_per_km * dist_km;
        parts.fuel_load_cost  = 0.0;
        parts.total = veh.fixed_cost + parts.time_cost + parts.fuel_empty_cost
                    + toll_usd + dock_handling_usd + cfg.late_penalty_per_min * late_min;
    }
    parts.toll_cost = toll_usd;
    parts.dock_handling_cost = dock_handling_usd;
    return parts;
}

inline double computeRouteMonetaryCost(
    const VrpVehicle& veh,
    size_t num_stops,
    double duration_s,
    double dist_m,
    double late_s,
    double toll_usd,
    double energy_dist_m,
    double weighted_energy_ton_m,
    double dock_handling_usd,
    const SolverConfig& cfg)
{
    return computeRouteCostParts(
        veh, num_stops, duration_s, dist_m, late_s,
        toll_usd, energy_dist_m, weighted_energy_ton_m, dock_handling_usd, cfg).total;
}

// Tính thời gian trễ tích lũy thực tế khi Soft TW được bật (nếu không cho time-warp lùi thời gian)
static bool computePropagatedSchedule(
    const VrpVehicle& veh,
    const std::vector<RouteStop>& stops,
    const std::vector<VrpOrder>& orders,
    const VrpMatrixView& mat,
    const SolverConfig& cfg,
    double& out_duration_s,
    double& out_dist_m,
    double& out_late_s,
    std::vector<double>* out_arr = nullptr,
    std::vector<double>* out_dep = nullptr,
    std::vector<double>* out_wait = nullptr,
    std::vector<double>* out_late = nullptr,
    double* out_toll_usd = nullptr,
    double* out_energy_dist_m = nullptr,
    double* out_weighted_ton_m = nullptr,
    double* out_dock_handling_usd = nullptr)
{
    const size_t k = stops.size();
    out_duration_s = 0.0;
    out_dist_m = 0.0;
    out_late_s = 0.0;
    if (out_toll_usd) *out_toll_usd = 0.0;
    if (out_energy_dist_m) *out_energy_dist_m = 0.0;
    if (out_weighted_ton_m) *out_weighted_ton_m = 0.0;
    if (out_dock_handling_usd) *out_dock_handling_usd = 0.0;
    if (k == 0) return true;

    int32_t prev_idx = veh.depot_matrix_idx;
    double t = veh.shift_start_s;
    double dist = 0.0;
    double late_sum = 0.0;
    double toll_sum = 0.0;
    double energy_sum = 0.0;
    double weighted_ton_m_sum = 0.0;
    double dock_handling_sum = 0.0;
    double cur_weight_kg = 0.0;
    int32_t prev_order_stop_idx = -1;
    double prev_order_dock = 0.0;

    if (out_arr) out_arr->assign(k, 0.0);
    if (out_dep) out_dep->assign(k, 0.0);
    if (out_wait) out_wait->assign(k, 0.0);
    if (out_late) out_late->assign(k, 0.0);

    for (size_t i = 0; i < k; ++i) {
        const auto& st = stops[i];
        const auto& o = orders[st.order_idx];
        int32_t cur_idx = st.is_pickup ? o.pickup_matrix_idx : o.delivery_matrix_idx;
        if (!mat.isReachable(prev_idx, cur_idx)) return false;

        double tt = mat.getTime(prev_idx, cur_idx);
        double dd = mat.getDist(prev_idx, cur_idx);
        double ed = mat.getEnergyDist(prev_idx, cur_idx);
        double tl = mat.getToll(prev_idx, cur_idx);
        dist += dd;
        energy_sum += ed;
        toll_sum += tl;
        weighted_ton_m_sum += ed * (cur_weight_kg / 1000.0);

        double dock_fee = st.is_pickup ? o.pickup_dock_fee_usd : o.delivery_dock_fee_usd;
        double h_fee = st.is_pickup ? o.handling_fee_usd : 0.0;
        if (prev_order_stop_idx == cur_idx && prev_order_dock > 0.0 && dock_fee > 0.0) {
            dock_handling_sum += std::max(0.0, dock_fee - prev_order_dock);
        } else {
            dock_handling_sum += dock_fee;
        }
        dock_handling_sum += h_fee;
        prev_order_stop_idx = cur_idx;
        prev_order_dock = dock_fee;

        double arr = t + tt;

        double tw_s = st.is_pickup ? o.pickup_tw_start_s : o.delivery_tw_start_s;
        double tw_e = st.is_pickup ? o.pickup_tw_end_s : o.delivery_tw_end_s;
        double srv  = st.is_pickup ? o.service_pickup_s : o.service_delivery_s;

        double wait = std::max(0.0, tw_s - arr);
        double start_srv = arr + wait;
        double late = std::max(0.0, start_srv - tw_e);
        if (late > cfg.max_late_s + EPS) return false;

        late_sum += late;
        double dep = start_srv + srv;
        cur_weight_kg += (st.is_pickup ? o.load[0] : -o.load[0]);

        if (out_arr) (*out_arr)[i] = arr;
        if (out_wait) (*out_wait)[i] = wait;
        if (out_late) (*out_late)[i] = late;
        if (out_dep) (*out_dep)[i] = dep;

        t = dep;
        prev_idx = cur_idx;
    }

    // Quay về kho
    if (!mat.isReachable(prev_idx, veh.depot_matrix_idx)) return false;
    double tt_ret = mat.getTime(prev_idx, veh.depot_matrix_idx);
    double dd_ret = mat.getDist(prev_idx, veh.depot_matrix_idx);
    double ed_ret = mat.getEnergyDist(prev_idx, veh.depot_matrix_idx);
    double tl_ret = mat.getToll(prev_idx, veh.depot_matrix_idx);
    dist += dd_ret;
    energy_sum += ed_ret;
    toll_sum += tl_ret;
    weighted_ton_m_sum += ed_ret * (cur_weight_kg / 1000.0);
    if (out_toll_usd) *out_toll_usd = toll_sum;
    if (out_energy_dist_m) *out_energy_dist_m = energy_sum;
    if (out_weighted_ton_m) *out_weighted_ton_m = weighted_ton_m_sum;
    if (out_dock_handling_usd) *out_dock_handling_usd = dock_handling_sum;
    double end_time = t + tt_ret;
    if (end_time > veh.shift_end_s + cfg.max_late_s + EPS) return false;
    if (dist > veh.max_distance_km * 1000.0 + EPS) return false;

    // ADW: Lùi giờ khởi hành khỏi kho (và giữ trễ = cũ) để giảm tổng thời gian ca thực tế nếu chờ sớm ở đầu tuyến
    double eff_start = veh.shift_start_s;
    if (out_wait && out_arr && out_dep && (*out_wait)[0] > EPS) {
        // Tính slack tối thiểu dọc tuyến trước khi đụng tw_end hoặc shift_end
        double max_push = (*out_wait)[0];
        double cum_wait = 0.0;
        for (size_t i = 0; i < k; ++i) {
            cum_wait += (*out_wait)[i];
            const auto& st = stops[i];
            const auto& o = orders[st.order_idx];
            double tw_e = st.is_pickup ? o.pickup_tw_end_s : o.delivery_tw_end_s;
            double start_i = (*out_arr)[i] + (*out_wait)[i];
            double slack_i = std::max(0.0, tw_e - start_i);
            max_push = std::min(max_push, cum_wait + slack_i);
        }
        max_push = std::min(max_push, std::max(0.0, veh.shift_end_s - end_time));
        if (max_push > EPS) {
            eff_start += max_push;
            double shift_left = max_push;
            for (size_t i = 0; i < k && shift_left > EPS; ++i) {
                (*out_arr)[i] += shift_left;
                double absorb = std::min((*out_wait)[i], shift_left);
                (*out_wait)[i] -= absorb;
                shift_left -= absorb;
                if (shift_left > EPS) {
                    (*out_dep)[i] += shift_left;
                }
            }
        }
    }

    out_duration_s = end_time - eff_start;
    out_dist_m = dist;
    out_late_s = late_sum;
    return true;
}

} // namespace

SegDesc makeNodeSeg(
    int32_t matrix_idx,
    double tw_open_s,
    double tw_close_s,
    double service_s,
    const std::array<double, NUM_LOAD_DIMS>& load_delta,
    double dock_fee_usd,
    double handling_fee_usd)
{
    SegDesc s;
    s.empty = false;
    s.reachable = true;
    s.first_idx = matrix_idx;
    s.last_idx = matrix_idx;
    s.duration = service_s;
    s.earliest = tw_open_s;
    s.latest = tw_close_s;
    s.time_warp = 0.0;
    s.dist_m = 0.0;
    s.toll_usd = 0.0;
    s.energy_dist_m = 0.0;
    s.weighted_energy_ton_m = 0.0;
    s.dock_handling_usd = dock_fee_usd + handling_fee_usd;
    s.first_dock_usd = dock_fee_usd;
    s.last_dock_usd = dock_fee_usd;
    s.q_net = load_delta;
    for (int d = 0; d < NUM_LOAD_DIMS; ++d) {
        s.q_max[d] = std::max(0.0, load_delta[d]);
    }
    return s;
}

SegDesc concatSeg(const SegDesc& a, const SegDesc& b, const VrpMatrixView& mat) {
    if (a.empty) return b;
    if (b.empty) return a;

    SegDesc res;
    res.empty = false;
    res.first_idx = a.first_idx;
    res.last_idx = b.last_idx;

    if (!a.reachable || !b.reachable || !mat.isReachable(a.last_idx, b.first_idx)) {
        res.reachable = false;
        return res;
    }

    res.reachable = true;
    double tau = mat.getTime(a.last_idx, b.first_idx);
    double d_m = mat.getDist(a.last_idx, b.first_idx);
    double e_m = mat.getEnergyDist(a.last_idx, b.first_idx);
    double tl  = mat.getToll(a.last_idx, b.first_idx);

    res.dist_m = a.dist_m + d_m + b.dist_m;
    res.toll_usd = a.toll_usd + tl + b.toll_usd;
    res.energy_dist_m = a.energy_dist_m + e_m + b.energy_dist_m;

    double load_ton_a = a.q_net[0] / 1000.0;
    res.weighted_energy_ton_m = a.weighted_energy_ton_m
                              + load_ton_a * e_m
                              + b.weighted_energy_ton_m
                              + load_ton_a * b.energy_dist_m;

    // Gộp phí vào cổng nếu hai điểm dừng đơn hàng liên tiếp trùng cùng một kho/địa điểm
    double dock_dedup = (a.last_idx == b.first_idx && a.last_dock_usd > 0.0 && b.first_dock_usd > 0.0)
                      ? std::min(a.last_dock_usd, b.first_dock_usd)
                      : 0.0;
    res.dock_handling_usd = a.dock_handling_usd + b.dock_handling_usd - dock_dedup;
    res.first_dock_usd = a.first_dock_usd;
    res.last_dock_usd = b.last_dock_usd;

    double delta = a.duration - a.time_warp + tau;
    double d_wt = std::max(0.0, b.earliest - delta - a.latest);
    double d_tw = std::max(0.0, a.earliest + delta - b.latest);

    res.duration = a.duration + b.duration + tau + d_wt;
    res.earliest = std::max(b.earliest - delta, a.earliest) - d_wt;
    res.latest = std::min(b.latest - delta, a.latest) + d_tw;
    res.time_warp = a.time_warp + b.time_warp + d_tw;

    for (int d = 0; d < NUM_LOAD_DIMS; ++d) {
        res.q_max[d] = std::max(a.q_max[d], a.q_net[d] + b.q_max[d]);
        res.q_net[d] = a.q_net[d] + b.q_net[d];
    }
    return res;
}

void buildRoutePrecomp(
    const VrpVehicle& veh,
    const std::vector<RouteStop>& stops,
    const std::vector<VrpOrder>& orders,
    const VrpMatrixView& mat,
    const SolverConfig& cfg,
    RoutePrecomp& out)
{
    const size_t k = stops.size();
    std::array<double, NUM_LOAD_DIMS> zero_load{};
    SegDesc dep_start = makeNodeSeg(veh.depot_matrix_idx, veh.shift_start_s, veh.shift_end_s, 0.0, zero_load);
    SegDesc dep_end   = makeNodeSeg(veh.depot_matrix_idx, veh.shift_start_s, veh.shift_end_s, 0.0, zero_load);

    out.pref.resize(k + 1);
    out.suff.resize(k + 1);

    out.pref[0] = dep_start;
    for (size_t i = 0; i < k; ++i) {
        SegDesc node = makeOrderStopSeg(orders[stops[i].order_idx], stops[i].is_pickup);
        out.pref[i + 1] = concatSeg(out.pref[i], node, mat);
    }

    out.suff[k] = dep_end;
    for (size_t i = k; i-- > 0;) {
        SegDesc node = makeOrderStopSeg(orders[stops[i].order_idx], stops[i].is_pickup);
        out.suff[i] = concatSeg(node, out.suff[i + 1], mat);
    }

    out.full = concatSeg(out.pref[k], dep_end, mat);

    if (k == 0) {
        out.feasible = true;
        out.current_cost = 0.0;
        out.current_dist_m = 0.0;
        out.current_duration_s = 0.0;
        out.current_late_s = 0.0;
        return;
    }

    bool cap_ok = true;
    for (int d = 0; d < NUM_LOAD_DIMS; ++d) {
        if (out.full.q_max[d] > veh.cap[d] + EPS) {
            cap_ok = false;
            break;
        }
    }

    if (!out.full.reachable || !cap_ok ||
        out.full.dist_m > veh.max_distance_km * 1000.0 + EPS ||
        out.full.time_warp > cfg.max_late_s + EPS) {
        out.feasible = false;
        out.current_cost = 1e18;
        return;
    }

    if (out.full.time_warp <= EPS) {
        out.feasible = true;
        out.current_duration_s = out.full.duration;
        out.current_dist_m = out.full.dist_m;
        out.current_late_s = 0.0;
        out.current_cost = computeRouteMonetaryCost(
            veh, k, out.current_duration_s, out.current_dist_m, 0.0,
            out.full.toll_usd, out.full.energy_dist_m, out.full.weighted_energy_ton_m,
            out.full.dock_handling_usd, cfg);
    } else {
        // Soft TW: tính trễ tích lũy chính xác O(k)
        double dur = 0.0, dist = 0.0, late = 0.0;
        double tl = 0.0, ed = 0.0, wt = 0.0, dh = 0.0;
        if (!computePropagatedSchedule(veh, stops, orders, mat, cfg, dur, dist, late,
                                       nullptr, nullptr, nullptr, nullptr, &tl, &ed, &wt, &dh)) {
            out.feasible = false;
            out.current_cost = 1e18;
        } else {
            out.feasible = true;
            out.current_duration_s = dur;
            out.current_dist_m = dist;
            out.current_late_s = late;
            out.current_cost = computeRouteMonetaryCost(veh, k, dur, dist, late, tl, ed, wt, dh, cfg);
        }
    }
}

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
    const SolverConfig& cfg)
{
    InsertEvalResult res;
    res.pos_p = pos_p;
    res.pos_d = pos_d;

    if ((order.required_features_mask & veh.features_mask) != order.required_features_mask) {
        res.fail_reason = UnservedReasonCode::NO_COMPATIBLE_VEHICLE;
        return res;
    }
    if (order.pinned_vehicle_idx >= 0 && order.pinned_vehicle_idx != veh.vehicle_idx) {
        res.fail_reason = UnservedReasonCode::NO_COMPATIBLE_VEHICLE;
        return res;
    }
    if (pos_p < frozen_prefix_len || pos_d < pos_p || pos_d > static_cast<int32_t>(stops.size())) {
        res.fail_reason = UnservedReasonCode::TIME_WINDOW_INFEASIBLE;
        return res;
    }

    // Kiểm tra nhanh 4D sức chứa của riêng đơn hàng trước khi concat
    for (int d = 0; d < NUM_LOAD_DIMS; ++d) {
        if (order.load[d] > veh.cap[d] + EPS) {
            res.fail_reason = UnservedReasonCode::CAPACITY_EXCEEDED;
            return res;
        }
    }

    SegDesc p_seg = makeOrderStopSeg(order, true);
    SegDesc d_seg = makeOrderStopSeg(order, false);

    // Ghép O(1): pref[pos_p] + p_seg + mid(pos_p..pos_d-1) + d_seg + suff[pos_d]
    SegDesc left = concatSeg(pre.pref[pos_p], p_seg, mat);
    if (!left.reachable) {
        res.fail_reason = UnservedReasonCode::UNREACHABLE_PAIR;
        return res;
    }

    SegDesc cur = left;
    // Đoạn giữa pos_p .. pos_d - 1
    for (int32_t idx = pos_p; idx < pos_d; ++idx) {
        SegDesc mid_node = makeOrderStopSeg(orders[stops[idx].order_idx], stops[idx].is_pickup);
        cur = concatSeg(cur, mid_node, mat);
        if (!cur.reachable) {
            res.fail_reason = UnservedReasonCode::UNREACHABLE_PAIR;
            return res;
        }
    }

    cur = concatSeg(cur, d_seg, mat);
    if (!cur.reachable) {
        res.fail_reason = UnservedReasonCode::UNREACHABLE_PAIR;
        return res;
    }

    SegDesc full = concatSeg(cur, pre.suff[pos_d], mat);
    if (!full.reachable) {
        res.fail_reason = UnservedReasonCode::UNREACHABLE_PAIR;
        return res;
    }

    for (int d = 0; d < NUM_LOAD_DIMS; ++d) {
        if (full.q_max[d] > veh.cap[d] + EPS) {
            res.fail_reason = UnservedReasonCode::CAPACITY_EXCEEDED;
            return res;
        }
    }

    if (full.dist_m > veh.max_distance_km * 1000.0 + EPS) {
        res.fail_reason = UnservedReasonCode::SHIFT_OR_MAX_DIST_EXCEEDED;
        return res;
    }

    if (full.time_warp > cfg.max_late_s + EPS) {
        res.fail_reason = UnservedReasonCode::TIME_WINDOW_INFEASIBLE;
        return res;
    }

    double new_dur = full.duration;
    double new_dist = full.dist_m;
    double new_late = 0.0;

    if (full.time_warp > EPS) {
        // Soft TW: kiểm tra chính xác tích lũy trễ bằng danh sách điểm tạm
        std::vector<RouteStop> tmp;
        tmp.reserve(stops.size() + 2);
        for (int32_t i = 0; i < pos_p; ++i) tmp.push_back(stops[i]);
        tmp.push_back(RouteStop{order.order_idx, order.pickup_matrix_idx, true, false, false});
        for (int32_t i = pos_p; i < pos_d; ++i) tmp.push_back(stops[i]);
        tmp.push_back(RouteStop{order.order_idx, order.delivery_matrix_idx, false, false, false});
        for (int32_t i = pos_d; i < static_cast<int32_t>(stops.size()); ++i) tmp.push_back(stops[i]);

        if (!computePropagatedSchedule(veh, tmp, orders, mat, cfg, new_dur, new_dist, new_late)) {
            res.fail_reason = UnservedReasonCode::TIME_WINDOW_INFEASIBLE;
            return res;
        }
    }

    double new_cost = computeRouteMonetaryCost(
        veh, stops.size() + 2, new_dur, new_dist, new_late,
        full.toll_usd, full.energy_dist_m, full.weighted_energy_ton_m,
        full.dock_handling_usd, cfg);
    double delta_cost = new_cost - pre.current_cost;

    // Double-Horizon lookahead: phạt nhẹ mức mất slack (L - E) ở vùng ngoài cam kết
    double old_slack = std::max(0.0, pre.full.latest - pre.full.earliest);
    double new_slack = std::max(0.0, full.latest - full.earliest);
    double slack_loss = std::max(0.0, old_slack - new_slack);
    bool outside_commit = (order.pickup_tw_start_s > cfg.current_time_s + cfg.freeze_horizon_s);
    double alpha = outside_commit ? cfg.dh_alpha_long_term : 0.0;
    double lookahead = delta_cost + alpha * (slack_loss / 60.0) * (veh.cost_per_hour / 60.0);

    res.feasible = true;
    res.fail_reason = UnservedReasonCode::NONE;
    res.new_route_cost = new_cost;
    res.delta_cost = delta_cost;
    res.lookahead_score = lookahead;
    return res;
}

InsertEvalResult findBestInsertInRoute(
    const VrpVehicle& veh,
    const std::vector<RouteStop>& stops,
    int32_t frozen_prefix_len,
    const RoutePrecomp& pre,
    const VrpOrder& order,
    const std::vector<VrpOrder>& orders,
    const VrpMatrixView& mat,
    const SolverConfig& cfg)
{
    InsertEvalResult best;
    if ((order.required_features_mask & veh.features_mask) != order.required_features_mask ||
        (order.pinned_vehicle_idx >= 0 && order.pinned_vehicle_idx != veh.vehicle_idx)) {
        best.fail_reason = UnservedReasonCode::NO_COMPATIBLE_VEHICLE;
        return best;
    }
    for (int d = 0; d < NUM_LOAD_DIMS; ++d) {
        if (order.load[d] > veh.cap[d] + EPS) {
            best.fail_reason = UnservedReasonCode::CAPACITY_EXCEEDED;
            return best;
        }
    }

    const int32_t n_stops = static_cast<int32_t>(stops.size());
    UnservedReasonCode dominant_fail = UnservedReasonCode::TIME_WINDOW_INFEASIBLE;

    // Duyệt p từ frozen_prefix_len .. n_stops, giữ trạng thái prefix tích lũy để mỗi (p, d) đúng O(1) không lặp lại mid!
    SegDesc p_seg = makeOrderStopSeg(order, true);
    SegDesc d_seg = makeOrderStopSeg(order, false);

    for (int32_t pos_p = frozen_prefix_len; pos_p <= n_stops; ++pos_p) {
        SegDesc cur = concatSeg(pre.pref[pos_p], p_seg, mat);
        if (!cur.reachable) {
            dominant_fail = UnservedReasonCode::UNREACHABLE_PAIR;
            continue;
        }

        for (int32_t pos_d = pos_p; pos_d <= n_stops; ++pos_d) {
            if (pos_d > pos_p) {
                SegDesc mid_node = makeOrderStopSeg(orders[stops[pos_d - 1].order_idx], stops[pos_d - 1].is_pickup);
                cur = concatSeg(cur, mid_node, mat);
                if (!cur.reachable) {
                    dominant_fail = UnservedReasonCode::UNREACHABLE_PAIR;
                    break;
                }
            }

            SegDesc with_d = concatSeg(cur, d_seg, mat);
            if (!with_d.reachable) {
                dominant_fail = UnservedReasonCode::UNREACHABLE_PAIR;
                continue;
            }
            SegDesc full = concatSeg(with_d, pre.suff[pos_d], mat);
            if (!full.reachable) {
                dominant_fail = UnservedReasonCode::UNREACHABLE_PAIR;
                continue;
            }

            bool cap_ok = true;
            for (int d = 0; d < NUM_LOAD_DIMS; ++d) {
                if (full.q_max[d] > veh.cap[d] + EPS) {
                    cap_ok = false;
                    break;
                }
            }
            if (!cap_ok) {
                if (dominant_fail == UnservedReasonCode::TIME_WINDOW_INFEASIBLE) {
                    dominant_fail = UnservedReasonCode::CAPACITY_EXCEEDED;
                }
                continue;
            }
            if (full.dist_m > veh.max_distance_km * 1000.0 + EPS) {
                dominant_fail = UnservedReasonCode::SHIFT_OR_MAX_DIST_EXCEEDED;
                continue;
            }
            if (full.time_warp > cfg.max_late_s + EPS) {
                continue;
            }

            double new_dur = full.duration;
            double new_dist = full.dist_m;
            double new_late = 0.0;
            if (full.time_warp > EPS) {
                std::vector<RouteStop> tmp;
                tmp.reserve(stops.size() + 2);
                for (int32_t i = 0; i < pos_p; ++i) tmp.push_back(stops[i]);
                tmp.push_back(RouteStop{order.order_idx, order.pickup_matrix_idx, true, false, false});
                for (int32_t i = pos_p; i < pos_d; ++i) tmp.push_back(stops[i]);
                tmp.push_back(RouteStop{order.order_idx, order.delivery_matrix_idx, false, false, false});
                for (int32_t i = pos_d; i < n_stops; ++i) tmp.push_back(stops[i]);
                if (!computePropagatedSchedule(veh, tmp, orders, mat, cfg, new_dur, new_dist, new_late)) {
                    continue;
                }
            }

            double new_cost = computeRouteMonetaryCost(
                veh, stops.size() + 2, new_dur, new_dist, new_late,
                full.toll_usd, full.energy_dist_m, full.weighted_energy_ton_m,
                full.dock_handling_usd, cfg);
            double delta_cost = new_cost - pre.current_cost;

            double old_slack = std::max(0.0, pre.full.latest - pre.full.earliest);
            double new_slack = std::max(0.0, full.latest - full.earliest);
            double slack_loss = std::max(0.0, old_slack - new_slack);
            bool outside_commit = (order.pickup_tw_start_s > cfg.current_time_s + cfg.freeze_horizon_s);
            double alpha = outside_commit ? cfg.dh_alpha_long_term : 0.0;
            double lookahead = delta_cost + alpha * (slack_loss / 60.0) * (veh.cost_per_hour / 60.0);

            if (!best.feasible || lookahead < best.lookahead_score - EPS ||
                (std::abs(lookahead - best.lookahead_score) <= EPS && delta_cost < best.delta_cost)) {
                best.feasible = true;
                best.fail_reason = UnservedReasonCode::NONE;
                best.pos_p = pos_p;
                best.pos_d = pos_d;
                best.new_route_cost = new_cost;
                best.delta_cost = delta_cost;
                best.lookahead_score = lookahead;
            }
        }
    }

    if (!best.feasible) {
        best.fail_reason = dominant_fail;
    }
    return best;
}

void finalizeRouteSchedule(
    const VrpVehicle& veh,
    VehicleRoute& route,
    const std::vector<VrpOrder>& orders,
    const VrpMatrixView& mat,
    const SolverConfig& cfg)
{
    if (route.stops.empty()) {
        route.total_time_s = 0.0;
        route.total_dist_m = 0.0;
        route.total_late_s = 0.0;
        route.route_cost = 0.0;
        route.time_cost = 0.0;
        route.fuel_empty_cost = 0.0;
        route.fuel_load_cost = 0.0;
        route.toll_cost = 0.0;
        route.dock_handling_cost = 0.0;
        route.ton_km = 0.0;
        route.feasible = true;
        return;
    }

    std::vector<double> arr, dep, wait, late;
    double dur = 0.0, dist = 0.0, late_sum = 0.0;
    double tl = 0.0, ed = 0.0, wt = 0.0, dh = 0.0;
    bool ok = computePropagatedSchedule(
        veh, route.stops, orders, mat, cfg, dur, dist, late_sum,
        &arr, &dep, &wait, &late, &tl, &ed, &wt, &dh);
    route.feasible = ok;
    route.total_time_s = dur;
    route.total_dist_m = dist;
    route.total_late_s = late_sum;
    if (ok) {
        RouteCostParts parts = computeRouteCostParts(
            veh, route.stops.size(), dur, dist, late_sum, tl, ed, wt, dh, cfg);
        route.route_cost = parts.total;
        route.time_cost = parts.time_cost;
        route.fuel_empty_cost = parts.fuel_empty_cost;
        route.fuel_load_cost = parts.fuel_load_cost;
        route.toll_cost = parts.toll_cost;
        route.dock_handling_cost = parts.dock_handling_cost;
        route.ton_km = wt / 1000.0;
    } else {
        route.route_cost = 1e18;
    }

    std::array<double, NUM_LOAD_DIMS> cur_load{};
    for (size_t i = 0; i < route.stops.size(); ++i) {
        const auto& o = orders[route.stops[i].order_idx];
        route.stops[i].matrix_idx = route.stops[i].is_pickup ? o.pickup_matrix_idx : o.delivery_matrix_idx;
        if (ok) {
            route.stops[i].arrival_s = arr[i];
            route.stops[i].departure_s = dep[i];
            route.stops[i].wait_s = wait[i];
            route.stops[i].late_s = late[i];
        }
        double sign = route.stops[i].is_pickup ? 1.0 : -1.0;
        for (int d = 0; d < NUM_LOAD_DIMS; ++d) {
            cur_load[d] += sign * o.load[d];
            route.stops[i].load_after[d] = cur_load[d];
        }
    }
}

NaiveCheckResult naiveEvaluateRoute(
    const VrpVehicle& veh,
    const std::vector<RouteStop>& stops,
    const std::vector<VrpOrder>& orders,
    const VrpMatrixView& mat,
    const SolverConfig& cfg)
{
    NaiveCheckResult out;
    if (stops.empty()) {
        out.feasible = true;
        return out;
    }

    // Kiểm tra ghép cặp pickup->delivery, tính tương thích và pinned vehicle
    std::unordered_map<int32_t, int> state_map; // 1 = picked up, 2 = delivered
    std::array<double, NUM_LOAD_DIMS> load{};
    for (const auto& st : stops) {
        if (st.order_idx < 0 || st.order_idx >= static_cast<int32_t>(orders.size())) {
            out.fail_reason = UnservedReasonCode::UNREACHABLE_PAIR;
            return out;
        }
        const auto& o = orders[st.order_idx];
        if ((o.required_features_mask & veh.features_mask) != o.required_features_mask) {
            out.fail_reason = UnservedReasonCode::NO_COMPATIBLE_VEHICLE;
            return out;
        }
        if (o.pinned_vehicle_idx >= 0 && o.pinned_vehicle_idx != veh.vehicle_idx) {
            out.fail_reason = UnservedReasonCode::NO_COMPATIBLE_VEHICLE;
            return out;
        }
        int cur_st = state_map[st.order_idx];
        if (st.is_pickup) {
            if (cur_st != 0) {
                out.fail_reason = UnservedReasonCode::TIME_WINDOW_INFEASIBLE;
                return out;
            }
            state_map[st.order_idx] = 1;
            for (int d = 0; d < NUM_LOAD_DIMS; ++d) {
                load[d] += o.load[d];
                out.max_peak_load[d] = std::max(out.max_peak_load[d], load[d]);
                if (load[d] > veh.cap[d] + EPS) {
                    out.fail_reason = UnservedReasonCode::CAPACITY_EXCEEDED;
                    return out;
                }
            }
        } else {
            if (cur_st != 1) {
                out.fail_reason = UnservedReasonCode::TIME_WINDOW_INFEASIBLE;
                return out;
            }
            state_map[st.order_idx] = 2;
            for (int d = 0; d < NUM_LOAD_DIMS; ++d) {
                load[d] -= o.load[d];
            }
        }
    }
    for (const auto& kv : state_map) {
        if (kv.second != 2) {
            out.fail_reason = UnservedReasonCode::TIME_WINDOW_INFEASIBLE;
            return out;
        }
    }

    double dur = 0.0, dist = 0.0, late = 0.0;
    double tl = 0.0, ed = 0.0, wt = 0.0, dh = 0.0;
    if (!computePropagatedSchedule(veh, stops, orders, mat, cfg, dur, dist, late,
                                   nullptr, nullptr, nullptr, nullptr, &tl, &ed, &wt, &dh)) {
        out.fail_reason = UnservedReasonCode::TIME_WINDOW_INFEASIBLE;
        return out;
    }

    RouteCostParts parts = computeRouteCostParts(veh, stops.size(), dur, dist, late, tl, ed, wt, dh, cfg);
    out.feasible = true;
    out.total_duration_s = dur;
    out.total_dist_m = dist;
    out.total_late_s = late;
    out.total_toll_usd = parts.toll_cost;
    out.total_fuel_empty_usd = parts.fuel_empty_cost;
    out.total_fuel_load_usd = parts.fuel_load_cost;
    out.total_dock_handling_usd = parts.dock_handling_cost;
    out.total_cost = parts.total;
    return out;
}

} // namespace vrp
