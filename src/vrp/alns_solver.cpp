#include "vrp/alns_solver.h"
#include "vrp/evaluator.h"
#include "vrp/regret_insert.h"
#include <algorithm>
#include <chrono>
#include <cmath>
#include <future>
#include <numeric>
#include <random>
#include <thread>
#include <unordered_set>

namespace vrp {

namespace {

struct PlanState {
    std::vector<VehicleRoute> routes;
    std::vector<RoutePrecomp> precomps;
    std::vector<int32_t> unassigned;
    double objective = 1e18;
};

static double computeObjective(
    const std::vector<VrpOrder>& orders,
    const std::vector<VehicleRoute>& routes,
    const std::vector<int32_t>& unassigned)
{
    double sum = 0.0;
    for (const auto& r : routes) sum += r.route_cost;
    for (int32_t oidx : unassigned) sum += orders[oidx].penalty_unserved;
    return sum;
}

static void rebuildAllPrecomps(
    const std::vector<VrpVehicle>& vehicles,
    const std::vector<VrpOrder>& orders,
    const std::vector<VrpMatrixView>& mats,
    const SolverConfig& cfg,
    PlanState& st)
{
    st.precomps.resize(vehicles.size());
    for (size_t v = 0; v < vehicles.size(); ++v) {
        buildRoutePrecomp(vehicles[v], st.routes[v].stops, orders, selectVehicleMatrix(mats, vehicles[v]), cfg, st.precomps[v]);
        st.routes[v].route_cost = st.precomps[v].current_cost;
        st.routes[v].total_dist_m = st.precomps[v].current_dist_m;
        st.routes[v].total_time_s = st.precomps[v].current_duration_s;
        st.routes[v].total_late_s = st.precomps[v].current_late_s;
        st.routes[v].feasible = st.precomps[v].feasible;
    }
    st.objective = computeObjective(orders, st.routes, st.unassigned);
}

// Danh sách đơn có thể tháo khỏi tuyến v (chỉ đơn có cả pickup và delivery nằm sau frozen_prefix_len)
static std::vector<std::pair<int32_t, int32_t>> getRemovableOrders(const PlanState& st) {
    std::vector<std::pair<int32_t, int32_t>> out; // (order_idx, vehicle_idx)
    for (size_t v = 0; v < st.routes.size(); ++v) {
        const auto& r = st.routes[v];
        std::unordered_set<int32_t> frozen_orders;
        for (int32_t i = 0; i < r.frozen_prefix_len && i < static_cast<int32_t>(r.stops.size()); ++i) {
            frozen_orders.insert(r.stops[i].order_idx);
        }
        for (size_t i = static_cast<size_t>(std::max(0, r.frozen_prefix_len)); i < r.stops.size(); ++i) {
            if (r.stops[i].is_pickup) {
                int32_t oidx = r.stops[i].order_idx;
                if (frozen_orders.find(oidx) == frozen_orders.end()) {
                    out.emplace_back(oidx, static_cast<int32_t>(v));
                }
            }
        }
    }
    return out;
}

static void removeOrdersFromRoutes(
    const std::vector<VrpVehicle>& vehicles,
    const std::vector<VrpOrder>& orders,
    const std::vector<VrpMatrixView>& mats,
    const SolverConfig& cfg,
    PlanState& st,
    const std::unordered_set<int32_t>& to_remove)
{
    if (to_remove.empty()) return;
    for (size_t v = 0; v < st.routes.size(); ++v) {
        auto& r = st.routes[v];
        bool changed = false;
        std::vector<RouteStop> kept;
        kept.reserve(r.stops.size());
        for (size_t i = 0; i < r.stops.size(); ++i) {
            if (static_cast<int32_t>(i) >= r.frozen_prefix_len &&
                to_remove.count(r.stops[i].order_idx)) {
                changed = true;
                continue;
            }
            kept.push_back(r.stops[i]);
        }
        if (changed) {
            r.stops = std::move(kept);
            buildRoutePrecomp(vehicles[v], r.stops, orders, selectVehicleMatrix(mats, vehicles[v]), cfg, st.precomps[v]);
            r.route_cost = st.precomps[v].current_cost;
            r.total_dist_m = st.precomps[v].current_dist_m;
            r.total_time_s = st.precomps[v].current_duration_s;
            r.total_late_s = st.precomps[v].current_late_s;
            r.feasible = st.precomps[v].feasible;
        }
    }
    for (int32_t oidx : to_remove) {
        st.unassigned.push_back(oidx);
    }
    st.objective = computeObjective(orders, st.routes, st.unassigned);
}

// 4 Destroy Operators (Ropke & Pisinger 2006)
static void destroySolution(
    int op_idx,
    int target_q,
    const std::vector<VrpVehicle>& vehicles,
    const std::vector<VrpOrder>& orders,
    const std::vector<VrpMatrixView>& mats,
    const SolverConfig& cfg,
    PlanState& st,
    std::mt19937& rng)
{
    const VrpMatrixView& mat = mats[0];
    auto removable = getRemovableOrders(st);
    if (removable.empty() || target_q <= 0) return;
    int q = std::min<int>(target_q, static_cast<int>(removable.size()));

    std::unordered_set<int32_t> removed_set;
    removed_set.reserve(q);

    if (op_idx == 0) {
        // Shaw Removal (không gian + thời gian + tải 4D + tương thích bitmask)
        std::uniform_int_distribution<size_t> dist0(0, removable.size() - 1);
        int32_t seed_ord = removable[dist0(rng)].first;
        removed_set.insert(seed_ord);
        std::vector<int32_t> pool;
        pool.push_back(seed_ord);

        while (static_cast<int>(removed_set.size()) < q) {
            std::uniform_int_distribution<size_t> pdist(0, pool.size() - 1);
            const auto& ref = orders[pool[pdist(rng)]];

            std::vector<std::pair<double, int32_t>> rels;
            rels.reserve(removable.size());
            for (const auto& pr : removable) {
                int32_t oidx = pr.first;
                if (removed_set.count(oidx)) continue;
                const auto& cand = orders[oidx];
                double d_km = 0.0;
                if (mat.isReachable(ref.pickup_matrix_idx, cand.pickup_matrix_idx)) {
                    d_km += mat.getDist(ref.pickup_matrix_idx, cand.pickup_matrix_idx) / 1000.0;
                } else {
                    d_km += 200.0;
                }
                if (mat.isReachable(ref.delivery_matrix_idx, cand.delivery_matrix_idx)) {
                    d_km += mat.getDist(ref.delivery_matrix_idx, cand.delivery_matrix_idx) / 1000.0;
                } else {
                    d_km += 200.0;
                }
                double dt_hr = std::abs(ref.pickup_tw_start_s - cand.pickup_tw_start_s) / 3600.0
                             + std::abs(ref.delivery_tw_end_s - cand.delivery_tw_end_s) / 3600.0;
                double d_load = std::abs(ref.load[0] - cand.load[0]) / 500.0
                              + std::abs(ref.load[1] - cand.load[1]) / 5.0;
                double compat_pen = (ref.required_features_mask == cand.required_features_mask) ? 0.0 : 5.0;
                double R = 0.5 * d_km + 4.0 * dt_hr + 2.0 * d_load + compat_pen;
                rels.emplace_back(R, oidx);
            }
            if (rels.empty()) break;
            std::sort(rels.begin(), rels.end(), [](const auto& a, const auto& b) { return a.first < b.first; });
            std::uniform_real_distribution<double> u01(0.0, 1.0);
            size_t pick = static_cast<size_t>(std::pow(u01(rng), 6.0) * rels.size());
            if (pick >= rels.size()) pick = rels.size() - 1;
            int32_t chosen = rels[pick].second;
            removed_set.insert(chosen);
            pool.push_back(chosen);
        }
    } else if (op_idx == 1) {
        // Worst Removal (chi phí biên giảm được khi rút đơn ra)
        std::vector<std::pair<double, int32_t>> savings;
        savings.reserve(removable.size());
        for (const auto& pr : removable) {
            int32_t oidx = pr.first;
            int32_t v = pr.second;
            std::vector<RouteStop> without;
            without.reserve(st.routes[v].stops.size());
            for (const auto& s : st.routes[v].stops) {
                if (s.order_idx != oidx) without.push_back(s);
            }
            RoutePrecomp tmp_pre;
            buildRoutePrecomp(vehicles[v], without, orders, mat, cfg, tmp_pre);
            double sav = st.routes[v].route_cost - tmp_pre.current_cost;
            savings.emplace_back(sav, oidx);
        }
        std::sort(savings.begin(), savings.end(), [](const auto& a, const auto& b) { return a.first > b.first; });
        std::uniform_real_distribution<double> u01(0.0, 1.0);
        while (static_cast<int>(removed_set.size()) < q && !savings.empty()) {
            size_t pick = static_cast<size_t>(std::pow(u01(rng), 3.0) * savings.size());
            if (pick >= savings.size()) pick = savings.size() - 1;
            removed_set.insert(savings[pick].second);
            savings.erase(savings.begin() + static_cast<ptrdiff_t>(pick));
        }
    } else if (op_idx == 2) {
        // Random Removal
        std::vector<int32_t> all_o;
        all_o.reserve(removable.size());
        for (const auto& pr : removable) all_o.push_back(pr.first);
        std::shuffle(all_o.begin(), all_o.end(), rng);
        for (int i = 0; i < q; ++i) removed_set.insert(all_o[i]);
    } else if (op_idx == 3) {
        // Weighted Route Removal: ưu tiên xóa tuyến có fixed_cost / num_orders cao nhất để cắt fixed_cost
        struct RouteScore {
            size_t v;
            double score;
        };
        std::vector<RouteScore> candidates;
        std::uniform_real_distribution<double> jit(0.85, 1.15);
        for (size_t v = 0; v < st.routes.size(); ++v) {
            if (!st.routes[v].stops.empty() && st.routes[v].frozen_prefix_len == 0) {
                int n_ord = std::max(1, static_cast<int>(st.routes[v].stops.size() / 2));
                double sc = (vehicles[v].fixed_cost / static_cast<double>(n_ord)) * jit(rng);
                candidates.push_back({v, sc});
            }
        }
        std::sort(candidates.begin(), candidates.end(), [](const RouteScore& a, const RouteScore& b) {
            return a.score > b.score;
        });
        for (const auto& c : candidates) {
            for (const auto& s : st.routes[c.v].stops) {
                if (s.is_pickup) removed_set.insert(s.order_idx);
            }
            if (static_cast<int>(removed_set.size()) >= q) break;
        }
        // Fallback random nếu không có tuyến không đóng băng
        if (removed_set.empty()) {
            std::uniform_int_distribution<size_t> d0(0, removable.size() - 1);
            removed_set.insert(removable[d0(rng)].first);
        }
    } else {
        // Cluster / Zone Removal: xóa cụm đơn gần nhau về địa lý trên nhiều xe để gỡ đan chéo vùng
        std::uniform_int_distribution<size_t> dist0(0, removable.size() - 1);
        const auto& seed = orders[removable[dist0(rng)].first];
        std::vector<std::pair<double, int32_t>> near_list;
        near_list.reserve(removable.size());
        for (const auto& pr : removable) {
            int32_t oidx = pr.first;
            const auto& cand = orders[oidx];
            double d_km = 0.0;
            d_km += mat.isReachable(seed.pickup_matrix_idx, cand.pickup_matrix_idx)
                        ? mat.getDist(seed.pickup_matrix_idx, cand.pickup_matrix_idx) / 1000.0
                        : 200.0;
            d_km += mat.isReachable(seed.delivery_matrix_idx, cand.delivery_matrix_idx)
                        ? mat.getDist(seed.delivery_matrix_idx, cand.delivery_matrix_idx) / 1000.0
                        : 200.0;
            near_list.emplace_back(d_km, oidx);
        }
        std::sort(near_list.begin(), near_list.end(), [](const auto& a, const auto& b) {
            return a.first < b.first;
        });
        std::uniform_real_distribution<double> u01(0.0, 1.0);
        while (static_cast<int>(removed_set.size()) < q && !near_list.empty()) {
            size_t pick = static_cast<size_t>(std::pow(u01(rng), 4.0) * near_list.size());
            if (pick >= near_list.size()) pick = near_list.size() - 1;
            removed_set.insert(near_list[pick].second);
            near_list.erase(near_list.begin() + static_cast<ptrdiff_t>(pick));
        }
    }

    removeOrdersFromRoutes(vehicles, orders, mats, cfg, st, removed_set);
}

// PD-Local Search M1 (Relocate liên tuyến) + M3 (Intra-route shift, hỗ trợ cả đơn pinned!)
static void runLocalSearchM1M3(
    const std::vector<VrpVehicle>& vehicles,
    const std::vector<VrpOrder>& orders,
    const std::vector<VrpMatrixView>& mats,
    const SolverConfig& cfg,
    PlanState& st)
{
    const size_t V = vehicles.size();
    bool improved = true;
    int pass = 0;

    while (improved && pass < 6) {
        improved = false;
        ++pass;

        // M3: Intra-route PD-Shift (tối ưu lại vị trí cặp (p,d) hoặc chỉ d nếu p đã đóng băng)
        for (size_t v = 0; v < V; ++v) {
            auto& r = st.routes[v];
            if (r.stops.size() < 4) continue;
            std::unordered_set<int32_t> seen;
            for (size_t idx = 0; idx < r.stops.size(); ++idx) {
                int32_t oidx = r.stops[idx].order_idx;
                if (!seen.insert(oidx).second) continue;

                // Kiểm tra pickup có nằm trong vùng đóng băng không
                int32_t p_pos = -1, d_pos = -1;
                for (int32_t k = 0; k < static_cast<int32_t>(r.stops.size()); ++k) {
                    if (r.stops[k].order_idx == oidx) {
                        if (r.stops[k].is_pickup) p_pos = k;
                        else d_pos = k;
                    }
                }
                if (p_pos < 0 || d_pos < 0 || d_pos < r.frozen_prefix_len) continue;
                if (p_pos < r.frozen_prefix_len) continue; // Giữ an toàn: bỏ qua khi pickup frozen (hoặc chỉ đổi d)

                std::vector<RouteStop> without;
                without.reserve(r.stops.size() - 2);
                for (const auto& s : r.stops) {
                    if (s.order_idx != oidx) without.push_back(s);
                }
                RoutePrecomp w_pre;
                const VrpMatrixView& mat_v = selectVehicleMatrix(mats, vehicles[v]);
                buildRoutePrecomp(vehicles[v], without, orders, mat_v, cfg, w_pre);
                auto ev = findBestInsertInRoute(vehicles[v], without, r.frozen_prefix_len, w_pre, orders[oidx], orders, mat_v, cfg);
                if (ev.feasible && ev.new_route_cost < r.route_cost - 1e-4) {
                    RouteStop ps{oidx, orders[oidx].pickup_matrix_idx, true, false, false};
                    RouteStop ds{oidx, orders[oidx].delivery_matrix_idx, false, false, false};
                    std::vector<RouteStop> ns;
                    ns.reserve(r.stops.size());
                    for (int32_t k = 0; k < ev.pos_p; ++k) ns.push_back(without[k]);
                    ns.push_back(ps);
                    for (int32_t k = ev.pos_p; k < ev.pos_d; ++k) ns.push_back(without[k]);
                    ns.push_back(ds);
                    for (int32_t k = ev.pos_d; k < static_cast<int32_t>(without.size()); ++k) ns.push_back(without[k]);
                    r.stops = std::move(ns);
                    buildRoutePrecomp(vehicles[v], r.stops, orders, mat_v, cfg, st.precomps[v]);
                    r.route_cost = st.precomps[v].current_cost;
                    r.total_dist_m = st.precomps[v].current_dist_m;
                    r.total_time_s = st.precomps[v].current_duration_s;
                    r.total_late_s = st.precomps[v].current_late_s;
                    improved = true;
                    break;
                }
            }
        }

        // M1: Inter-route PD-Relocate
        auto removable = getRemovableOrders(st);
        for (const auto& pr : removable) {
            int32_t oidx = pr.first;
            size_t v_from = static_cast<size_t>(pr.second);
            const auto& ord = orders[oidx];

            std::vector<RouteStop> without;
            without.reserve(st.routes[v_from].stops.size());
            for (const auto& s : st.routes[v_from].stops) {
                if (s.order_idx != oidx) without.push_back(s);
            }
            RoutePrecomp w_pre;
            const VrpMatrixView& mat_from = selectVehicleMatrix(mats, vehicles[v_from]);
            buildRoutePrecomp(vehicles[v_from], without, orders, mat_from, cfg, w_pre);
            double saving_from = st.routes[v_from].route_cost - w_pre.current_cost;

            size_t best_v_to = v_from;
            InsertEvalResult best_ev;
            double best_net = -1e-4;

            for (size_t v_to = 0; v_to < V; ++v_to) {
                if (v_to == v_from) continue;
                auto ev = findBestInsertInRoute(
                    vehicles[v_to], st.routes[v_to].stops, st.routes[v_to].frozen_prefix_len,
                    st.precomps[v_to], ord, orders, selectVehicleMatrix(mats, vehicles[v_to]), cfg);
                if (ev.feasible) {
                    double net = ev.delta_cost - saving_from;
                    if (net < best_net) {
                        best_net = net;
                        best_v_to = v_to;
                        best_ev = ev;
                    }
                }
            }

            if (best_v_to != v_from) {
                st.routes[v_from].stops = std::move(without);
                buildRoutePrecomp(vehicles[v_from], st.routes[v_from].stops, orders, mat_from, cfg, st.precomps[v_from]);
                st.routes[v_from].route_cost = st.precomps[v_from].current_cost;
                st.routes[v_from].total_dist_m = st.precomps[v_from].current_dist_m;
                st.routes[v_from].total_time_s = st.precomps[v_from].current_duration_s;
                st.routes[v_from].total_late_s = st.precomps[v_from].current_late_s;

                RouteStop ps{oidx, ord.pickup_matrix_idx, true, false, false};
                RouteStop ds{oidx, ord.delivery_matrix_idx, false, false, false};
                auto& r2 = st.routes[best_v_to];
                std::vector<RouteStop> ns;
                ns.reserve(r2.stops.size() + 2);
                for (int32_t k = 0; k < best_ev.pos_p; ++k) ns.push_back(r2.stops[k]);
                ns.push_back(ps);
                for (int32_t k = best_ev.pos_p; k < best_ev.pos_d; ++k) ns.push_back(r2.stops[k]);
                ns.push_back(ds);
                for (int32_t k = best_ev.pos_d; k < static_cast<int32_t>(r2.stops.size()); ++k) ns.push_back(r2.stops[k]);
                r2.stops = std::move(ns);
                buildRoutePrecomp(vehicles[best_v_to], r2.stops, orders, selectVehicleMatrix(mats, vehicles[best_v_to]), cfg, st.precomps[best_v_to]);
                r2.route_cost = st.precomps[best_v_to].current_cost;
                r2.total_dist_m = st.precomps[best_v_to].current_dist_m;
                r2.total_time_s = st.precomps[best_v_to].current_duration_s;
                r2.total_late_s = st.precomps[best_v_to].current_late_s;

                improved = true;
                break;
            }
        }
    }
    st.objective = computeObjective(orders, st.routes, st.unassigned);
}

// PD-Exchange M2 (trao đổi 1 cặp (p,d) giữa 2 xe khác nhau)
static void runLocalSearchM2(
    const std::vector<VrpVehicle>& vehicles,
    const std::vector<VrpOrder>& orders,
    const std::vector<VrpMatrixView>& mats,
    const SolverConfig& cfg,
    PlanState& st)
{
    auto removable = getRemovableOrders(st);
    const size_t R = removable.size();
    for (size_t a = 0; a < R; ++a) {
        int32_t o1 = removable[a].first;
        size_t v1 = static_cast<size_t>(removable[a].second);
        for (size_t b = a + 1; b < R; ++b) {
            int32_t o2 = removable[b].first;
            size_t v2 = static_cast<size_t>(removable[b].second);
            if (v1 == v2) continue;

            // Kiểm tra tương thích nhanh trước khi đánh giá
            if ((orders[o1].required_features_mask & vehicles[v2].features_mask) != orders[o1].required_features_mask) continue;
            if ((orders[o2].required_features_mask & vehicles[v1].features_mask) != orders[o2].required_features_mask) continue;

            std::vector<RouteStop> w1, w2;
            w1.reserve(st.routes[v1].stops.size());
            w2.reserve(st.routes[v2].stops.size());
            for (const auto& s : st.routes[v1].stops) if (s.order_idx != o1) w1.push_back(s);
            for (const auto& s : st.routes[v2].stops) if (s.order_idx != o2) w2.push_back(s);

            RoutePrecomp p1, p2;
            const VrpMatrixView& mat1 = selectVehicleMatrix(mats, vehicles[v1]);
            const VrpMatrixView& mat2 = selectVehicleMatrix(mats, vehicles[v2]);
            buildRoutePrecomp(vehicles[v1], w1, orders, mat1, cfg, p1);
            buildRoutePrecomp(vehicles[v2], w2, orders, mat2, cfg, p2);

            auto ev1 = findBestInsertInRoute(vehicles[v1], w1, st.routes[v1].frozen_prefix_len, p1, orders[o2], orders, mat1, cfg);
            if (!ev1.feasible) continue;
            auto ev2 = findBestInsertInRoute(vehicles[v2], w2, st.routes[v2].frozen_prefix_len, p2, orders[o1], orders, mat2, cfg);
            if (!ev2.feasible) continue;

            double old_pair = st.routes[v1].route_cost + st.routes[v2].route_cost;
            double new_pair = ev1.new_route_cost + ev2.new_route_cost;
            if (new_pair < old_pair - 1e-4) {
                auto rebuild = [&](size_t v, const std::vector<RouteStop>& base, int32_t oid, const InsertEvalResult& ev) {
                    RouteStop ps{oid, orders[oid].pickup_matrix_idx, true, false, false};
                    RouteStop ds{oid, orders[oid].delivery_matrix_idx, false, false, false};
                    std::vector<RouteStop> ns;
                    ns.reserve(base.size() + 2);
                    for (int32_t k = 0; k < ev.pos_p; ++k) ns.push_back(base[k]);
                    ns.push_back(ps);
                    for (int32_t k = ev.pos_p; k < ev.pos_d; ++k) ns.push_back(base[k]);
                    ns.push_back(ds);
                    for (int32_t k = ev.pos_d; k < static_cast<int32_t>(base.size()); ++k) ns.push_back(base[k]);
                    st.routes[v].stops = std::move(ns);
                    buildRoutePrecomp(vehicles[v], st.routes[v].stops, orders, selectVehicleMatrix(mats, vehicles[v]), cfg, st.precomps[v]);
                    st.routes[v].route_cost = st.precomps[v].current_cost;
                    st.routes[v].total_dist_m = st.precomps[v].current_dist_m;
                    st.routes[v].total_time_s = st.precomps[v].current_duration_s;
                    st.routes[v].total_late_s = st.precomps[v].current_late_s;
                };
                rebuild(v1, w1, o2, ev1);
                rebuild(v2, w2, o1, ev2);
                st.objective = computeObjective(orders, st.routes, st.unassigned);
                return; // First improvement
            }
        }
    }
}

// M4: Inter-route 2-opt* / Tail-Swap tại các điểm cắt có tải trọng = 0 (bảo toàn cặp P-D)
static void runLocalSearchM4TailSwap(
    const std::vector<VrpVehicle>& vehicles,
    const std::vector<VrpOrder>& orders,
    const std::vector<VrpMatrixView>& mats,
    const SolverConfig& cfg,
    PlanState& st)
{
    const size_t V = vehicles.size();
    auto isZeroLoad = [](const RouteStop& s) {
        return s.load_after[0] <= 1e-6 && s.load_after[1] <= 1e-6 &&
               s.load_after[2] <= 1e-6 && s.load_after[3] <= 1e-6;
    };
    auto collectSplitPts = [&](const VehicleRoute& r) {
        std::vector<size_t> pts;
        size_t start_k = static_cast<size_t>(std::max<int32_t>(0, r.frozen_prefix_len));
        for (size_t k = start_k; k < r.stops.size(); ++k) {
            if (k == 0 || isZeroLoad(r.stops[k - 1])) {
                pts.push_back(k);
            }
        }
        return pts;
    };

    for (size_t v1 = 0; v1 < V; ++v1) {
        if (st.routes[v1].stops.size() < 4) continue;
        auto pts1 = collectSplitPts(st.routes[v1]);
        if (pts1.empty()) continue;

        for (size_t v2 = v1 + 1; v2 < V; ++v2) {
            if (st.routes[v2].stops.size() < 4) continue;
            auto pts2 = collectSplitPts(st.routes[v2]);
            if (pts2.empty()) continue;

            for (size_t i : pts1) {
                for (size_t j : pts2) {
                    if (i == 0 && j == 0) continue;
                    // Kiểm tra tương thích feature cho phần đuôi
                    bool compat = true;
                    for (size_t k = i; k < st.routes[v1].stops.size(); ++k) {
                        int32_t oid = st.routes[v1].stops[k].order_idx;
                        if ((orders[oid].required_features_mask & vehicles[v2].features_mask) != orders[oid].required_features_mask) {
                            compat = false;
                            break;
                        }
                    }
                    if (!compat) continue;
                    for (size_t k = j; k < st.routes[v2].stops.size(); ++k) {
                        int32_t oid = st.routes[v2].stops[k].order_idx;
                        if ((orders[oid].required_features_mask & vehicles[v1].features_mask) != orders[oid].required_features_mask) {
                            compat = false;
                            break;
                        }
                    }
                    if (!compat) continue;

                    std::vector<RouteStop> n1, n2;
                    n1.reserve(i + (st.routes[v2].stops.size() - j));
                    n2.reserve(j + (st.routes[v1].stops.size() - i));
                    for (size_t k = 0; k < i; ++k) n1.push_back(st.routes[v1].stops[k]);
                    for (size_t k = j; k < st.routes[v2].stops.size(); ++k) n1.push_back(st.routes[v2].stops[k]);
                    for (size_t k = 0; k < j; ++k) n2.push_back(st.routes[v2].stops[k]);
                    for (size_t k = i; k < st.routes[v1].stops.size(); ++k) n2.push_back(st.routes[v1].stops[k]);

                    RoutePrecomp p1, p2;
                    buildRoutePrecomp(vehicles[v1], n1, orders, selectVehicleMatrix(mats, vehicles[v1]), cfg, p1);
                    if (!p1.feasible) continue;
                    buildRoutePrecomp(vehicles[v2], n2, orders, selectVehicleMatrix(mats, vehicles[v2]), cfg, p2);
                    if (!p2.feasible) continue;

                    double old_c = st.routes[v1].route_cost + st.routes[v2].route_cost;
                    double new_c = p1.current_cost + p2.current_cost;
                    if (new_c < old_c - 1e-4) {
                        auto applyRoute = [&](size_t v, std::vector<RouteStop>&& ns, RoutePrecomp&& pre) {
                            st.routes[v].stops = std::move(ns);
                            st.precomps[v] = std::move(pre);
                            st.routes[v].route_cost = st.precomps[v].current_cost;
                            st.routes[v].total_dist_m = st.precomps[v].current_dist_m;
                            st.routes[v].total_time_s = st.precomps[v].current_duration_s;
                            st.routes[v].total_late_s = st.precomps[v].current_late_s;
                        };
                        applyRoute(v1, std::move(n1), std::move(p1));
                        applyRoute(v2, std::move(n2), std::move(p2));
                        st.objective = computeObjective(orders, st.routes, st.unassigned);
                        return;
                    }
                }
            }
        }
    }
}

// Active Fleet Minimization: thử dỡ toàn bộ đơn của xe yếu nhất để cắt giảm fixed_cost
static void tryReduceFleet(
    const std::vector<VrpVehicle>& vehicles,
    const std::vector<VrpOrder>& orders,
    const std::vector<VrpMatrixView>& mats,
    const SolverConfig& cfg,
    PlanState& st,
    std::mt19937& rng)
{
    struct VehCand {
        size_t v;
        size_t n_stops;
        double fixed_cost;
    };
    std::vector<VehCand> cands;
    for (size_t v = 0; v < vehicles.size(); ++v) {
        if (!st.routes[v].stops.empty() && st.routes[v].frozen_prefix_len == 0) {
            cands.push_back({v, st.routes[v].stops.size(), vehicles[v].fixed_cost});
        }
    }
    if (cands.size() <= 1) return;

    std::sort(cands.begin(), cands.end(), [](const VehCand& a, const VehCand& b) {
        if (a.n_stops != b.n_stops) return a.n_stops < b.n_stops;
        return a.fixed_cost > b.fixed_cost;
    });

    size_t max_tries = std::min<size_t>(3, cands.size());
    for (size_t t = 0; t < max_tries; ++t) {
        size_t victim_v = cands[t].v;
        PlanState trial = st;
        std::unordered_set<int32_t> removed_set;
        for (const auto& s : trial.routes[victim_v].stops) {
            if (s.is_pickup) removed_set.insert(s.order_idx);
        }
        if (removed_set.empty()) continue;

        removeOrdersFromRoutes(vehicles, orders, mats, cfg, trial, removed_set);

        // Tạm khóa victim_v để buộc regret insertion dồn đơn sang các xe khác
        std::vector<VrpVehicle> veh_masked = vehicles;
        veh_masked[victim_v].cap = {0.0, 0.0, 0.0, 0.0};
        veh_masked[victim_v].shift_end_s = veh_masked[victim_v].shift_start_s - 1.0;

        std::vector<UnassignedOrderInfo> dummy;
        runRegretInsertionMulti(veh_masked, orders, mats, cfg, trial.routes, trial.precomps, trial.unassigned, dummy, 3, 0.0, rng);
        if (trial.unassigned.size() <= st.unassigned.size()) {
            if (cfg.enable_local_search) {
                runLocalSearchM1M3(veh_masked, orders, mats, cfg, trial);
            }
            trial.objective = computeObjective(orders, trial.routes, trial.unassigned);
            if (trial.objective < st.objective - 1e-4) {
                st = std::move(trial);
                return;
            }
        }
    }
}

// AGES: Cố gắng nhét đơn rớt (đặc biệt must_go hoặc penalty cao) bằng cách đẩy 1 đơn đang phục vụ ra để nhường chỗ
static void runAgesRecovery(
    const std::vector<VrpVehicle>& vehicles,
    const std::vector<VrpOrder>& orders,
    const std::vector<VrpMatrixView>& mats,
    const SolverConfig& cfg,
    PlanState& st,
    std::mt19937& rng)
{
    if (st.unassigned.empty() || vehicles.empty()) return;
    std::vector<int32_t> failure_counter(orders.size(), 1);

    // Sắp xếp đơn rớt theo must_go -> penalty_unserved giảm dần
    std::vector<int32_t> pool = st.unassigned;
    std::sort(pool.begin(), pool.end(), [&](int32_t a, int32_t b) {
        if (orders[a].must_go != orders[b].must_go) return orders[a].must_go > orders[b].must_go;
        return orders[a].penalty_unserved > orders[b].penalty_unserved;
    });

    for (int32_t target_o : pool) {
        if (std::find(st.unassigned.begin(), st.unassigned.end(), target_o) == st.unassigned.end()) continue;
        bool inserted = false;

        auto removable = getRemovableOrders(st);
        for (const auto& pr : removable) {
            int32_t victim_o = pr.first;
            size_t v = static_cast<size_t>(pr.second);
            if (!orders[target_o].must_go &&
                orders[victim_o].penalty_unserved >= orders[target_o].penalty_unserved) {
                continue;
            }
            if ((orders[target_o].required_features_mask & vehicles[v].features_mask) != orders[target_o].required_features_mask) {
                continue;
            }

            std::vector<RouteStop> without;
            without.reserve(st.routes[v].stops.size());
            for (const auto& s : st.routes[v].stops) if (s.order_idx != victim_o) without.push_back(s);

            RoutePrecomp w_pre;
            const VrpMatrixView& mat_v = selectVehicleMatrix(mats, vehicles[v]);
            buildRoutePrecomp(vehicles[v], without, orders, mat_v, cfg, w_pre);
            auto ev = findBestInsertInRoute(vehicles[v], without, st.routes[v].frozen_prefix_len, w_pre, orders[target_o], orders, mat_v, cfg);
            if (!ev.feasible) continue;

            // Thử nhét victim_o sang một xe khác
            PlanState trial = st;
            RouteStop ps{target_o, orders[target_o].pickup_matrix_idx, true, false, false};
            RouteStop ds{target_o, orders[target_o].delivery_matrix_idx, false, false, false};
            std::vector<RouteStop> ns;
            ns.reserve(without.size() + 2);
            for (int32_t k = 0; k < ev.pos_p; ++k) ns.push_back(without[k]);
            ns.push_back(ps);
            for (int32_t k = ev.pos_p; k < ev.pos_d; ++k) ns.push_back(without[k]);
            ns.push_back(ds);
            for (int32_t k = ev.pos_d; k < static_cast<int32_t>(without.size()); ++k) ns.push_back(without[k]);
            trial.routes[v].stops = std::move(ns);
            buildRoutePrecomp(vehicles[v], trial.routes[v].stops, orders, mat_v, cfg, trial.precomps[v]);
            trial.routes[v].route_cost = trial.precomps[v].current_cost;

            trial.unassigned.erase(
                std::remove(trial.unassigned.begin(), trial.unassigned.end(), target_o),
                trial.unassigned.end());
            std::vector<int32_t> reinsert = {victim_o};
            std::vector<UnassignedOrderInfo> dummy;
            runRegretInsertionMulti(vehicles, orders, mats, cfg, trial.routes, trial.precomps, reinsert, dummy, 1, 0.0, rng);
            if (!reinsert.empty()) trial.unassigned.push_back(victim_o);
            trial.objective = computeObjective(orders, trial.routes, trial.unassigned);

            if (trial.objective < st.objective - 1e-4) {
                st = std::move(trial);
                inserted = true;
                break;
            }
        }
        if (!inserted) failure_counter[target_o]++;
    }
}

static size_t rouletteSelect(const std::vector<double>& weights, std::mt19937& rng) {
    double tot = std::accumulate(weights.begin(), weights.end(), 0.0);
    if (tot <= 0.0) return 0;
    std::uniform_real_distribution<double> u(0.0, tot);
    double r = u(rng);
    double acc = 0.0;
    for (size_t i = 0; i < weights.size(); ++i) {
        acc += weights[i];
        if (r <= acc) return i;
    }
    return weights.size() - 1;
}

static VrpSolution buildFinalSolution(
    const std::vector<VrpVehicle>& vehicles,
    const std::vector<VrpOrder>& orders,
    const std::vector<VrpMatrixView>& mats,
    const SolverConfig& cfg,
    PlanState& st,
    const std::vector<UnassignedOrderInfo>& failed_info,
    int32_t iters_done,
    double solve_ms)
{
    VrpSolution sol;
    sol.routes = std::move(st.routes);
    sol.unassigned = failed_info;
    sol.alns_iterations_done = iters_done;
    sol.solve_ms = solve_ms;

    for (size_t v = 0; v < vehicles.size(); ++v) {
        finalizeRouteSchedule(vehicles[v], sol.routes[v], orders, selectVehicleMatrix(mats, vehicles[v]), cfg);
        if (!sol.routes[v].stops.empty()) {
            sol.fixed_cost_sum += vehicles[v].fixed_cost;
            sol.toll_cost_sum += sol.routes[v].toll_cost;
            sol.fuel_empty_cost_sum += sol.routes[v].fuel_empty_cost;
            sol.fuel_load_cost_sum += sol.routes[v].fuel_load_cost;
            sol.dock_handling_cost_sum += sol.routes[v].dock_handling_cost;
            double wear_c = (vehicles[v].fuel_price_per_l_usd > 0.0)
                          ? vehicles[v].cost_per_km * (sol.routes[v].total_dist_m / 1000.0)
                          : 0.0;
            sol.travel_cost_sum += sol.routes[v].time_cost + sol.routes[v].fuel_empty_cost + sol.routes[v].fuel_load_cost + wear_c;
            sol.late_penalty_sum += cfg.late_penalty_per_min * (sol.routes[v].total_late_s / 60.0);
        }
    }
    for (const auto& u : sol.unassigned) {
        sol.unserved_penalty_sum += orders[u.order_idx].penalty_unserved;
    }
    sol.total_cost = sol.fixed_cost_sum + sol.travel_cost_sum + sol.toll_cost_sum
                   + sol.dock_handling_cost_sum + sol.late_penalty_sum + sol.unserved_penalty_sum;
    sol.valid = true;
    return sol;
}

} // namespace

static VrpSolution solvePdptwSingleStart(
    const std::vector<VrpVehicle>& vehicles,
    const std::vector<VrpOrder>& orders,
    const std::vector<VrpMatrixView>& mats,
    const SolverConfig& cfg,
    const std::vector<VehicleRoute>* initial_routes,
    uint32_t seed,
    int k_init)
{
    auto t0 = std::chrono::steady_clock::now();
    std::mt19937 rng(seed);

    PlanState cur;
    cur.routes.resize(vehicles.size());
    std::unordered_set<int32_t> already_in_routes;
    for (size_t v = 0; v < vehicles.size(); ++v) {
        cur.routes[v].vehicle_idx = vehicles[v].vehicle_idx;
        if (initial_routes && v < initial_routes->size()) {
            cur.routes[v] = (*initial_routes)[v];
            for (const auto& s : cur.routes[v].stops) {
                already_in_routes.insert(s.order_idx);
            }
        }
    }

    for (size_t i = 0; i < orders.size(); ++i) {
        if (!already_in_routes.count(orders[i].order_idx)) {
            cur.unassigned.push_back(orders[i].order_idx);
        }
    }

    rebuildAllPrecomps(vehicles, orders, mats, cfg, cur);

    // Stage 1: Nghiệm khởi đầu bằng k-Regret
    std::vector<UnassignedOrderInfo> latest_failed;
    runRegretInsertionMulti(vehicles, orders, mats, cfg, cur.routes, cur.precomps, cur.unassigned, latest_failed, k_init, 0.0, rng);
    cur.objective = computeObjective(orders, cur.routes, cur.unassigned);

    if (cfg.enable_alns && !vehicles.empty()) {
        tryReduceFleet(vehicles, orders, mats, cfg, cur, rng);
    }

    PlanState best = cur;
    std::vector<UnassignedOrderInfo> best_failed = latest_failed;

    int32_t iters_done = 0;
    if (cfg.enable_alns && !orders.empty() && !vehicles.empty() && cfg.alns_max_iterations > 0) {
        const size_t L = static_cast<size_t>(std::max(10, cfg.lahc_len));
        std::vector<double> lahc_hist(L, cur.objective);

        std::vector<double> d_weights(5, 1.0), d_scores(5, 0.0);
        std::vector<int> d_uses(5, 0);
        std::vector<double> r_weights(4, 1.0), r_scores(4, 0.0);
        std::vector<int> r_uses(4, 0);
        const int k_map[4] = {2, 3, static_cast<int>(vehicles.size()), 1};
        const double noise_map[4] = {0.025, 0.025, 0.0, 0.025};

        const int seg_len = 50;
        const double r_decay = 0.1;

        for (int iter = 0; iter < cfg.alns_max_iterations; ++iter) {
            double elapsed_s = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();
            if (elapsed_s >= cfg.time_limit_s) break;
            ++iters_done;

            PlanState cand = cur;
            size_t d_op = rouletteSelect(d_weights, rng);
            size_t r_op = rouletteSelect(r_weights, rng);
            d_uses[d_op]++;
            r_uses[r_op]++;

            int total_served = static_cast<int>(orders.size() - cand.unassigned.size());
            int min_q = std::max(1, static_cast<int>(std::round(0.08 * total_served)));
            int max_q = std::max(min_q, std::min(80, static_cast<int>(std::round(0.30 * total_served))));
            std::uniform_int_distribution<int> q_dist(min_q, max_q);
            int q = q_dist(rng);

            destroySolution(static_cast<int>(d_op), q, vehicles, orders, mats, cfg, cand, rng);
            std::vector<UnassignedOrderInfo> cand_failed;
            runRegretInsertionMulti(
                vehicles, orders, mats, cfg, cand.routes, cand.precomps,
                cand.unassigned, cand_failed, k_map[r_op], noise_map[r_op], rng);

            if (cfg.enable_local_search && (iter % 4 == 0 || cand.objective < best.objective * 1.02)) {
                runLocalSearchM1M3(vehicles, orders, mats, cfg, cand);
                if (iter % 8 == 0) {
                    runLocalSearchM2(vehicles, orders, mats, cfg, cand);
                }
                if (iter % 12 == 0) {
                    runLocalSearchM4TailSwap(vehicles, orders, mats, cfg, cand);
                }
            }
            if (cfg.enable_ages && !cand.unassigned.empty() && (iter % 10 == 0)) {
                runAgesRecovery(vehicles, orders, mats, cfg, cand, rng);
            }
            if (iter > 0 && iter % 150 == 0) {
                tryReduceFleet(vehicles, orders, mats, cfg, cand, rng);
            }

            cand.objective = computeObjective(orders, cand.routes, cand.unassigned);

            // Chấp nhận LAHC (Late Acceptance Hill Climbing, Curtois et al. 2018)
            size_t h_idx = static_cast<size_t>(iter) % L;
            double reward = 0.0;
            if (cand.objective < best.objective - 1e-4) {
                best = cand;
                best_failed.clear();
                reward = 33.0;
                cur = std::move(cand);
            } else if (cand.objective < cur.objective - 1e-4) {
                reward = 13.0;
                cur = std::move(cand);
            } else if (cand.objective <= lahc_hist[h_idx] + 1e-4) {
                reward = 9.0;
                cur = std::move(cand);
            }
            if (cur.objective < lahc_hist[h_idx]) {
                lahc_hist[h_idx] = cur.objective;
            }
            d_scores[d_op] += reward;
            r_scores[r_op] += reward;

            if ((iter + 1) % seg_len == 0) {
                for (size_t i = 0; i < 5; ++i) {
                    if (d_uses[i] > 0) d_weights[i] = d_weights[i] * (1.0 - r_decay) + r_decay * (d_scores[i] / d_uses[i]);
                    d_scores[i] = 0.0; d_uses[i] = 0;
                }
                for (size_t i = 0; i < 4; ++i) {
                    if (r_uses[i] > 0) r_weights[i] = r_weights[i] * (1.0 - r_decay) + r_decay * (r_scores[i] / r_uses[i]);
                    r_scores[i] = 0.0; r_uses[i] = 0;
                }
            }
        }
    }

    // Chạy Local Search + Fleet Minimization + AGES lần cuối trên nghiệm tốt nhất
    if (cfg.enable_local_search && !vehicles.empty()) {
        runLocalSearchM1M3(vehicles, orders, mats, cfg, best);
        runLocalSearchM2(vehicles, orders, mats, cfg, best);
        runLocalSearchM4TailSwap(vehicles, orders, mats, cfg, best);
        if (cfg.enable_alns) {
            tryReduceFleet(vehicles, orders, mats, cfg, best, rng);
        }
    }
    if (cfg.enable_ages && !best.unassigned.empty()) {
        runAgesRecovery(vehicles, orders, mats, cfg, best, rng);
    }

    // Gọi lại regret pass trên remaining unassigned để điền đủ mã lý do thất bại cuối cùng
    std::vector<UnassignedOrderInfo> final_failed;
    if (!best.unassigned.empty()) {
        std::mt19937 dry_rng(seed);
        runRegretInsertionMulti(vehicles, orders, mats, cfg, best.routes, best.precomps, best.unassigned, final_failed, 1, 0.0, dry_rng);
    }

    double solve_ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t0).count();
    return buildFinalSolution(vehicles, orders, mats, cfg, best, final_failed, iters_done, solve_ms);
}

VrpSolution solvePdptwHybridMulti(
    const std::vector<VrpVehicle>& vehicles,
    const std::vector<VrpOrder>& orders,
    const std::vector<VrpMatrixView>& mats,
    const SolverConfig& cfg,
    const std::vector<VehicleRoute>* initial_routes)
{
    if (mats.empty()) return VrpSolution{};
    if (cfg.num_starts <= 1 || !cfg.enable_alns || orders.empty() || vehicles.empty()) {
        return solvePdptwSingleStart(vehicles, orders, mats, cfg, initial_routes, cfg.random_seed, 3);
    }

    auto t0 = std::chrono::steady_clock::now();
    int hw = static_cast<int>(std::thread::hardware_concurrency());
    int workers = std::max(1, std::min<int>(cfg.num_starts, hw > 0 ? hw : 4));
    const int k_inits[4] = {3, 2, 4, 1};

    std::vector<std::future<VrpSolution>> futs;
    futs.reserve(static_cast<size_t>(workers));
    for (int s = 0; s < workers; ++s) {
        uint32_t seed_s = cfg.random_seed + static_cast<uint32_t>(s * 131);
        int k_s = k_inits[s % 4];
        futs.push_back(std::async(std::launch::async, [&, seed_s, k_s]() {
            return solvePdptwSingleStart(vehicles, orders, mats, cfg, initial_routes, seed_s, k_s);
        }));
    }

    VrpSolution best_sol = futs[0].get();
    int32_t total_iters = best_sol.alns_iterations_done;
    for (size_t s = 1; s < futs.size(); ++s) {
        VrpSolution cand = futs[s].get();
        total_iters += cand.alns_iterations_done;
        if (cand.total_cost < best_sol.total_cost - 1e-4) {
            best_sol = std::move(cand);
        }
    }
    best_sol.alns_iterations_done = total_iters;
    best_sol.solve_ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t0).count();
    return best_sol;
}

VrpSolution solvePdptwHybrid(
    const std::vector<VrpVehicle>& vehicles,
    const std::vector<VrpOrder>& orders,
    const VrpMatrixView& mat,
    const SolverConfig& cfg,
    const std::vector<VehicleRoute>* initial_routes)
{
    std::vector<VrpMatrixView> mats{mat};
    return solvePdptwHybridMulti(vehicles, orders, mats, cfg, initial_routes);
}

VrpSolution insertOrdersFastMulti(
    const std::vector<VrpVehicle>& vehicles,
    const std::vector<VrpOrder>& orders,
    const std::vector<VrpMatrixView>& mats,
    const SolverConfig& cfg,
    const std::vector<VehicleRoute>& current_routes,
    const std::vector<int32_t>& new_order_indices)
{
    if (mats.empty()) return VrpSolution{};
    auto t0 = std::chrono::steady_clock::now();
    std::mt19937 rng(cfg.random_seed);

    PlanState st;
    st.routes.resize(vehicles.size());
    for (size_t v = 0; v < vehicles.size(); ++v) {
        st.routes[v].vehicle_idx = vehicles[v].vehicle_idx;
        if (v < current_routes.size()) st.routes[v] = current_routes[v];
    }
    st.unassigned = new_order_indices;
    rebuildAllPrecomps(vehicles, orders, mats, cfg, st);

    std::vector<UnassignedOrderInfo> failed;
    int k = (new_order_indices.size() <= 1) ? 1 : 3;
    runRegretInsertionMulti(vehicles, orders, mats, cfg, st.routes, st.precomps, st.unassigned, failed, k, 0.0, rng);

    double solve_ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t0).count();
    return buildFinalSolution(vehicles, orders, mats, cfg, st, failed, 0, solve_ms);
}

VrpSolution insertOrdersFast(
    const std::vector<VrpVehicle>& vehicles,
    const std::vector<VrpOrder>& orders,
    const VrpMatrixView& mat,
    const SolverConfig& cfg,
    const std::vector<VehicleRoute>& current_routes,
    const std::vector<int32_t>& new_order_indices)
{
    std::vector<VrpMatrixView> mats{mat};
    return insertOrdersFastMulti(vehicles, orders, mats, cfg, current_routes, new_order_indices);
}

} // namespace vrp
