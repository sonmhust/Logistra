from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from app.vrp.fleet_store import FleetTypeCatalogStore, VehicleOffOverride
from app.vrp.geocoder import WA5TierGeocoder
from app.vrp.schemas import GeocodedLocation, OrderRow, VehicleRow, WorkbookImportResult
from app.vrp.xlsx_importer import import_vrp_workbook


def _build_feature_bitmask_map(orders: List[OrderRow], vehicles: List[VehicleRow]) -> Dict[str, int]:
    all_tags = set()
    for o in orders:
        all_tags.update(t.strip().lower() for t in o.required_features if t.strip())
    for v in vehicles:
        all_tags.update(t.strip().lower() for t in v.features if t.strip())
    return {tag: (1 << idx) for idx, tag in enumerate(sorted(all_tags)) if idx < 63}


def _mask_for(tags: List[str], tag_map: Dict[str, int]) -> int:
    m = 0
    for t in tags:
        m |= tag_map.get(t.strip().lower(), 0)
    return m


def _sec_to_hhmm(sec: float) -> str:
    s = max(0, int(round(sec)))
    hh, rem = divmod(s, 3600)
    mm, ss = divmod(rem, 60)
    return f"{hh:02d}:{mm:02d}:{ss:02d}"


def plan_day_start_from_workbook(
    *,
    raw_xlsx: bytes,
    geocoder: WA5TierGeocoder,
    fleet_store: Optional[FleetTypeCatalogStore],
    routing_engine_mod: Any,
    cch_ctx: Any,
    snap_tree: Any,
    off_overrides: Optional[List[VehicleOffOverride]] = None,
    use_catalog_fleet: bool = True,
    alns_max_iterations: int = 350,
    time_limit_s: float = 8.0,
    max_snap_dist_m: float = 30000.0,
    matrix_threads: int = 4,
) -> Dict[str, Any]:
    """
    Cầu nối trọn luồng Giai đoạn A -> Giai đoạn B:
    1. Parse & Validate XLSX 6 sheet
    2. Geocode 5 tầng toàn bộ Locations
    3. Chọn đội xe từ Danh mục Loại xe (mặc định ra quân 100%, trừ off_count) hoặc từ sheet Vehicles
    4. Tính Ma trận CCH 2 kênh (time_s, dist_m)
    5. Chạy C++ Hybrid PDPTW Solver (k-Regret + ALNS + PD-LS M1-M4 + AGES + LAHC)
    """
    imp: WorkbookImportResult = import_vrp_workbook(raw_xlsx, require_order_items=True)
    if not imp.ok:
        return {
            "ok": False,
            "stage": "xlsx_validation",
            "issues": [iss.dict() for iss in imp.issues],
            "summary": imp.summary,
        }

    resolved_locs: List[GeocodedLocation] = geocoder.resolve_batch(imp.locations)
    loc_by_id: Dict[str, GeocodedLocation] = {r.location_id: r for r in resolved_locs}
    depot_loc_by_id: Dict[str, str] = {d.depot_id: d.location_id for d in imp.depots}
    default_depot_id = imp.depots[0].depot_id if imp.depots else "D1"

    # Chọn đội xe: ưu tiên Danh mục Loại xe (nếu có & use_catalog_fleet=True), fallback về sheet Vehicles của XLSX
    fleet_summary: Dict[str, Any] = {}
    vehicles_used: List[VehicleRow] = []
    if use_catalog_fleet and fleet_store is not None and fleet_store.list_types():
        vehicles_used, fleet_summary = fleet_store.expand_daily_fleet(
            off_overrides=off_overrides,
            fallback_depot_id=default_depot_id,
        )
    else:
        vehicles_used = list(imp.vehicles)
        fleet_summary = {
            "total_owned": len(vehicles_used),
            "total_off": 0,
            "total_active": len(vehicles_used),
            "source": "xlsx_vehicles_sheet",
        }

    # Lọc các location hợp lệ để đưa vào Ma trận CCH
    active_loc_ids: List[str] = []
    loc_to_mat_idx: Dict[str, int] = {}

    def _register_loc(lid: str) -> Optional[int]:
        if lid in loc_to_mat_idx:
            return loc_to_mat_idx[lid]
        gl = loc_by_id.get(lid)
        if gl is None or gl.rejected or gl.snapped_lat is None or gl.snapped_lon is None:
            return None
        idx = len(active_loc_ids)
        active_loc_ids.append(lid)
        loc_to_mat_idx[lid] = idx
        return idx

    for v in vehicles_used:
        dlid = depot_loc_by_id.get(v.depot_id)
        if dlid:
            _register_loc(dlid)

    pre_rejected_orders = []
    valid_orders: List[OrderRow] = []
    for o in imp.orders:
        pi = _register_loc(o.pickup_location_id)
        di = _register_loc(o.delivery_location_id)
        if pi is None or di is None:
            pre_rejected_orders.append({
                "order_id": o.order_id,
                "reason_code": "GEOCODING_REJECTED",
                "detail": f"Địa điểm lấy/giao chưa định vị được ({o.pickup_location_id} -> {o.delivery_location_id}).",
            })
        else:
            valid_orders.append(o)

    if not active_loc_ids:
        return {
            "ok": False,
            "stage": "geocoding",
            "detail": "Không có địa điểm hợp lệ nào để dựng ma trận đường.",
            "unassigned": pre_rejected_orders,
        }

    # Tính ma trận CCH 2 kênh
    stops_in = [
        routing_engine_mod.MatrixStopInput(
            float(loc_by_id[lid].snapped_lat),
            float(loc_by_id[lid].snapped_lon),
        )
        for lid in active_loc_ids
    ]
    mat_res = routing_engine_mod.compute_cch_matrix(
        cch_ctx, snap_tree, stops_in, matrix_threads, max_snap_dist_m, False
    )

    tag_map = _build_feature_bitmask_map(valid_orders, vehicles_used)
    type_group_map: Dict[Tuple[str, str, int, int], int] = {}

    cpp_vehicles = []
    for idx, v in enumerate(vehicles_used):
        dlid = depot_loc_by_id.get(v.depot_id, active_loc_ids[0])
        dep_mat_idx = loc_to_mat_idx.get(dlid, 0)
        # Xác định type_group_id cho Symmetry Breaking
        base_tid = v.vehicle_id.rsplit("_", 1)[0] if "_" in v.vehicle_id else v.vehicle_id
        gkey = (base_tid, v.depot_id, v.shift_start_s, v.shift_end_s)
        if gkey not in type_group_map:
            type_group_map[gkey] = len(type_group_map)

        cv = routing_engine_mod.VrpVehicle()
        cv.vehicle_idx = idx
        cv.vehicle_id = v.vehicle_id
        cv.type_id = base_tid
        cv.type_group_id = type_group_map[gkey]
        cv.depot_matrix_idx = dep_mat_idx
        cv.cap = [v.cap_weight_kg, v.cap_volume_m3, v.cap_pallets, v.cap_units]
        cv.features_mask = _mask_for(v.features, tag_map)
        cv.shift_start_s = float(v.shift_start_s)
        cv.shift_end_s = float(v.shift_end_s)
        cv.fixed_cost = v.fixed_cost
        cv.cost_per_km = v.cost_per_km
        cv.cost_per_hour = v.cost_per_hour
        cv.max_distance_km = float(v.max_distance_km) if v.max_distance_km is not None else 1e9
        cpp_vehicles.append(cv)

    cpp_orders = []
    for idx, o in enumerate(valid_orders):
        co = routing_engine_mod.VrpOrder()
        co.order_idx = idx
        co.order_id = o.order_id
        co.pickup_matrix_idx = loc_to_mat_idx[o.pickup_location_id]
        co.delivery_matrix_idx = loc_to_mat_idx[o.delivery_location_id]
        co.load = [o.weight_kg, o.volume_m3, o.pallets, o.units]
        co.pickup_tw_start_s = float(o.pickup_tw_start_s)
        co.pickup_tw_end_s = float(o.pickup_tw_end_s)
        co.delivery_tw_start_s = float(o.delivery_tw_start_s)
        co.delivery_tw_end_s = float(o.delivery_tw_end_s)
        co.service_pickup_s = float(o.service_pickup_min * 60.0)
        co.service_delivery_s = float(o.service_delivery_min * 60.0)
        co.required_features_mask = _mask_for(o.required_features, tag_map)
        co.priority = o.priority
        co.penalty_unserved = o.penalty_unserved
        co.must_go = False
        co.pinned_vehicle_idx = -1
        cpp_orders.append(co)

    cfg = routing_engine_mod.VrpSolverConfig()
    cfg.late_penalty_per_min = imp.rules.late_penalty_per_min
    cfg.max_changes_per_vehicle = imp.rules.max_changes_per_vehicle_k
    cfg.freeze_horizon_s = float(imp.rules.freeze_horizon_min * 60.0)
    cfg.alns_max_iterations = alns_max_iterations
    cfg.time_limit_s = time_limit_s

    sol = routing_engine_mod.solve_pdptw_hybrid(cpp_vehicles, cpp_orders, mat_res, cfg)

    routes_out = []
    used_vehicles = 0
    for v_idx, r in enumerate(sol.routes):
        if not r.stops:
            continue
        used_vehicles += 1
        veh_meta = vehicles_used[v_idx]
        stops_out = []
        for st in r.stops:
            ord_meta = valid_orders[st.order_idx]
            lid = ord_meta.pickup_location_id if st.is_pickup else ord_meta.delivery_location_id
            gl = loc_by_id[lid]
            stops_out.append({
                "order_id": ord_meta.order_id,
                "action": "PICKUP" if st.is_pickup else "DELIVERY",
                "location_id": lid,
                "location_name": gl.name or gl.raw_address,
                "lat": gl.snapped_lat,
                "lon": gl.snapped_lon,
                "arrival": _sec_to_hhmm(st.arrival_s),
                "departure": _sec_to_hhmm(st.departure_s),
                "wait_min": round(st.wait_s / 60.0, 1),
                "late_min": round(st.late_s / 60.0, 1),
                "load_after": {
                    "weight_kg": round(st.load_after[0], 2),
                    "volume_m3": round(st.load_after[1], 3),
                    "pallets": round(st.load_after[2], 2),
                    "units": round(st.load_after[3], 1),
                },
            })
        routes_out.append({
            "vehicle_id": veh_meta.vehicle_id,
            "license_plate": veh_meta.license_plate,
            "depot_id": veh_meta.depot_id,
            "features": veh_meta.features,
            "num_stops": len(stops_out),
            "total_dist_km": round(r.total_dist_m / 1000.0, 2),
            "total_time_min": round(r.total_time_s / 60.0, 1),
            "total_late_min": round(r.total_late_s / 60.0, 1),
            "route_cost": round(r.route_cost, 2),
            "stops": stops_out,
        })

    unassigned_out = list(pre_rejected_orders)
    for u in sol.unassigned:
        unassigned_out.append({
            "order_id": u.order_id,
            "reason_code": u.reason_code(),
            "detail": u.detail,
        })

    return {
        "ok": True,
        "metric_version": int(mat_res.metric_version),
        "matrix_compute_ms": round(float(mat_res.compute_ms), 2),
        "solve_ms": round(float(sol.solve_ms), 2),
        "alns_iterations_done": int(sol.alns_iterations_done),
        "fleet_summary": fleet_summary,
        "summary": {
            "total_orders": len(imp.orders),
            "served_orders": len(valid_orders) - len(sol.unassigned),
            "unassigned_orders": len(unassigned_out),
            "vehicles_used": used_vehicles,
            "vehicles_available": len(vehicles_used),
            "total_cost": round(float(sol.total_cost), 2),
            "fixed_cost_sum": round(float(sol.fixed_cost_sum), 2),
            "travel_cost_sum": round(float(sol.travel_cost_sum), 2),
            "late_penalty_sum": round(float(sol.late_penalty_sum), 2),
            "unserved_penalty_sum": round(float(sol.unserved_penalty_sum), 2),
        },
        "routes": routes_out,
        "unassigned": unassigned_out,
    }
