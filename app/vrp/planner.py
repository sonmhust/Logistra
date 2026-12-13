from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone
import json
import math
import threading
import time
from types import SimpleNamespace
import uuid
from typing import Any, Dict, List, Optional, Set, Tuple

from app.routing.tolls import (
    WsdotTollSchedule,
    anchor_toll_datetime,
    build_cpp_routing_profile,
    infer_vehicle_defaults,
    profile_signature_for_vehicle,
)
from app.vrp.address_verifier import verify_and_resolve_address
from app.vrp.fleet_store import FleetTypeCatalogStore, VehicleOffOverride
from app.vrp.geocoder import WA5TierGeocoder
from app.vrp.schemas import GeocodedLocation, OrderRow, VehicleRow, WorkbookImportResult
from app.vrp.session_store import BucketedDeferredQueue, DeferredOrderEntry, DispatchSession, DispatchSessionManager
from app.vrp.xlsx_importer import import_vrp_workbook, parse_time_to_seconds


def _get_weather_service_for_ctx(cch_ctx: Any) -> Any:
    if cch_ctx is None:
        return None
    from app.weather.service import get_weather_service_for_ctx

    return get_weather_service_for_ctx(cch_ctx)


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


def _sync_vehicle_route_versions(
    session: DispatchSession,
    extra_bump_vids: Optional[Set[str]] = None,
) -> List[Dict[str, Any]]:
    """So sánh chữ ký tuyến trong RAM (zero-hash) để tăng route_seq chỉ cho các xe thực sự đổi lộ trình/metric."""
    changed: List[Dict[str, Any]] = []
    epoch = int(getattr(session, "route_epoch", 1))
    bump_set = extra_bump_vids or set()
    poly_cache = getattr(session, "cached_vehicle_polylines", None)
    for v_idx, r in enumerate(session.cpp_routes):
        vid = session.vehicles[v_idx].vehicle_id
        if not r.stops:
            if isinstance(poly_cache, dict):
                poly_cache.pop(vid, None)
            continue
        sig = tuple((int(st.matrix_idx), bool(st.is_pickup)) for st in r.stops)
        prev_sig = session.vehicle_route_sigs.get(vid)
        cur_seq = int(session.vehicle_route_seq.get(vid, 0))
        if cur_seq <= 0 or prev_sig != sig or vid in bump_set:
            cur_seq += 1
            session.vehicle_route_seq[vid] = cur_seq
            session.vehicle_route_sigs[vid] = sig
            if isinstance(poly_cache, dict):
                poly_cache.pop(vid, None)
            changed.append({
                "vehicle_id": vid,
                "route_epoch": epoch,
                "route_seq": cur_seq,
                "route_version": f"{epoch}.{cur_seq}",
            })
    session.last_changed_vehicles = changed
    return changed


def _serialize_routes_and_summary(
    session: DispatchSession,
    sol: Any,
    pre_rejected: Optional[List[Dict[str, Any]]] = None,
    extra_bump_vids: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    changed_vehicles = _sync_vehicle_route_versions(session, extra_bump_vids=extra_bump_vids)
    epoch = int(getattr(session, "route_epoch", 1))
    routes_out = []
    used_vehicles = 0
    for v_idx, r in enumerate(sol.routes):
        if not r.stops:
            continue
        used_vehicles += 1
        veh_meta = session.vehicles[v_idx]
        r_seq = int(session.vehicle_route_seq.get(veh_meta.vehicle_id, 1))
        stops_out = []
        peak_kg = 0.0
        peak_m3 = 0.0
        for st_i, st in enumerate(r.stops):
            ord_meta = session.orders[st.order_idx]
            lid = ord_meta.pickup_location_id if st.is_pickup else ord_meta.delivery_location_id
            gl = session.loc_by_id[lid]
            peak_kg = max(peak_kg, st.load_after[0])
            peak_m3 = max(peak_m3, st.load_after[1])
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
                "frozen": bool(st_i < r.frozen_prefix_len or st.frozen),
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
            "route_epoch": epoch,
            "route_seq": r_seq,
            "route_version": f"{epoch}.{r_seq}",
            "impact": session.last_per_vehicle_impact.get(
                veh_meta.vehicle_id,
                {"status": "UNAFFECTED", "drift_min": 0.0, "new_tw_violations": 0},
            ),
            "frozen_prefix_len": int(r.frozen_prefix_len),
            "num_stops": len(stops_out),
            "total_dist_km": round(r.total_dist_m / 1000.0, 2),
            "total_time_min": round(r.total_time_s / 60.0, 1),
            "total_late_min": round(r.total_late_s / 60.0, 1),
            "peak_load_pct": round(100.0 * max(peak_kg / max(1e-6, veh_meta.cap_weight_kg), peak_m3 / max(1e-6, veh_meta.cap_volume_m3)), 1),
            "route_cost": round(r.route_cost, 2),
            "cost_breakdown": {
                "fixed_cost": round(float(veh_meta.fixed_cost), 2),
                "time_cost": round(float(getattr(r, "time_cost", 0.0)), 2),
                "fuel_empty_cost": round(float(getattr(r, "fuel_empty_cost", 0.0)), 2),
                "fuel_load_cost": round(float(getattr(r, "fuel_load_cost", 0.0)), 2),
                "toll_cost": round(float(getattr(r, "toll_cost", 0.0)), 2),
                "dock_handling_cost": round(float(getattr(r, "dock_handling_cost", 0.0)), 2),
                "ton_km": round(float(getattr(r, "ton_km", 0.0)), 2),
            },
            "stops": stops_out,
        })

    deferred_ids = {d.order.order_id for d in session.deferred_queue}
    unassigned_out = list(pre_rejected or session.rejected_orders)
    for u in sol.unassigned:
        if u.order_id in deferred_ids:
            continue
        unassigned_out.append({
            "order_id": u.order_id,
            "reason_code": u.reason_code(),
            "detail": u.detail,
        })

    served_count = sum(1 for r in sol.routes for s in r.stops if s.is_pickup)
    deferred_out = [
        {
            "order_id": d.order.order_id,
            "pickup_location_id": d.order.pickup_location_id,
            "delivery_location_id": d.order.delivery_location_id,
            "reason_code": d.reason_code,
            "detail": d.detail,
            "retry_count": d.retry_count,
            "ttl_remaining": d.ttl_remaining,
            "max_ttl": d.max_ttl,
            "carryover_days": d.carryover_days,
            "critical_sla": d.ttl_remaining <= 1,
            "next_retry_at": _sec_to_hhmm(d.next_retry_at_s),
        }
        for d in session.deferred_queue
    ]

    return {
        "ok": True,
        "session_id": session.session_id,
        "route_epoch": epoch,
        "changed_vehicles": changed_vehicles,
        "current_time": _sec_to_hhmm(session.current_time_s),
        "freeze_until": _sec_to_hhmm(session.current_time_s + session.freeze_horizon_s),
        "time_to_wait_min": round(session.time_to_wait_s / 60.0, 1),
        "metric_version": int(session.mat_res.metric_version),
        "matrix_compute_ms": round(float(session.mat_res.compute_ms), 2),
        "solve_ms": round(float(sol.solve_ms), 2),
        "alns_iterations_done": int(sol.alns_iterations_done),
        "fleet_summary": session.fleet_summary,
        "summary": {
            "total_orders": len(session.orders) + len(session.rejected_orders),
            "served_orders": served_count,
            "deferred_orders": len(session.deferred_queue),
            "next_day_backlog": len(session.next_day_backlog),
            "unassigned_orders": len(unassigned_out),
            "vehicles_used": used_vehicles,
            "vehicles_available": len(session.vehicles),
            "total_cost": round(float(sol.total_cost), 2),
            "fixed_cost_sum": round(float(sol.fixed_cost_sum), 2),
            "travel_cost_sum": round(float(sol.travel_cost_sum), 2),
            "toll_cost_sum": round(float(getattr(sol, "toll_cost_sum", 0.0)), 2),
            "fuel_empty_cost_sum": round(float(getattr(sol, "fuel_empty_cost_sum", 0.0)), 2),
            "fuel_load_cost_sum": round(float(getattr(sol, "fuel_load_cost_sum", 0.0)), 2),
            "dock_handling_cost_sum": round(float(getattr(sol, "dock_handling_cost_sum", 0.0)), 2),
            "late_penalty_sum": round(float(sol.late_penalty_sum), 2),
            "unserved_penalty_sum": round(float(sol.unserved_penalty_sum), 2),
        },
        "routes": routes_out,
        "deferred_queue": deferred_out,
        "next_day_backlog": session.next_day_backlog,
        "unassigned": unassigned_out,
    }


# ── Bộ đệm LRU Ma trận Phiên Đa Hồ sơ Xe (Session Matrix Memoization, <= 12 bản ≈ 16–20 MB RAM) ──
MAX_CACHED_PROFILE_MATRICES = 12
MAX_CACHEABLE_MATRIX_STOPS = 600
_PROFILE_MATRIX_LRU_LOCK = threading.Lock()
# Key: (prof_env_key, coords_tup) -> (metric_ver, prof_env_key, coords_tup, CCHMatrixResult)
_PROFILE_MATRIX_LRU: "OrderedDict[Tuple[Any, ...], Tuple[int, Tuple[Any, ...], Tuple[Tuple[int, int], ...], Any]]" = OrderedDict()


def clear_profile_matrix_cache() -> None:
    with _PROFILE_MATRIX_LRU_LOCK:
        _PROFILE_MATRIX_LRU.clear()


def get_profile_matrix_cache_size() -> int:
    with _PROFILE_MATRIX_LRU_LOCK:
        return len(_PROFILE_MATRIX_LRU)


def _profile_exact_cache_tuple(prof: Any) -> Tuple[Any, ...]:
    return (
        int(getattr(prof, "height_cm", 0)),
        int(getattr(prof, "gross_weight_100kg", 0)),
        int(getattr(prof, "length_cm", 0)),
        int(getattr(prof, "axles", 2)),
        bool(getattr(prof, "is_hgv", False)),
        bool(getattr(prof, "is_hazmat", False)),
        bool(getattr(prof, "avoid_tolls", False)),
        bool(getattr(prof, "allow_dest_only", True)),
        round(float(getattr(prof, "cost_per_hour_usd", 0.0)), 4),
        round(float(getattr(prof, "empty_fuel_l_per_km", 0.0)), 5),
        round(float(getattr(prof, "fuel_price_per_l_usd", 0.0)), 4),
        round(float(getattr(prof, "wear_cost_per_km_usd", 0.0)), 5),
        round(float(getattr(prof, "dest_only_penalty_usd", 0.0)), 4),
        tuple(int(c) for c in getattr(prof, "gantry_2axle_cents", [])),
    )


def _quantize_matrix_stops(stops_in: List[Any]) -> Tuple[Tuple[int, int], ...]:
    return tuple(
        (int(round(float(s.lat) * 1_000_000)), int(round(float(s.lon) * 1_000_000)))
        for s in stops_in
    )


def _lookup_cached_or_prefix_matrix(
    prof_env_key: Tuple[Any, ...],
    coords_tup: Tuple[Tuple[int, int], ...],
    live_ver: int,
) -> Tuple[Optional[Any], int]:
    """Trả về (exact_mat, -1) nếu khớp 100% điểm dừng, hoặc (prefix_mat, prefix_len) nếu khớp tiền tố >= 70%."""
    n_req = len(coords_tup)
    if n_req == 0 or n_req > MAX_CACHEABLE_MATRIX_STOPS:
        return None, 0
    full_key = (prof_env_key, coords_tup)
    with _PROFILE_MATRIX_LRU_LOCK:
        if live_ver > 0:
            stale_keys = [k for k, v in _PROFILE_MATRIX_LRU.items() if v[0] != live_ver]
            for sk in stale_keys:
                _PROFILE_MATRIX_LRU.pop(sk, None)

        exact = _PROFILE_MATRIX_LRU.get(full_key)
        if exact is not None:
            _PROFILE_MATRIX_LRU.move_to_end(full_key)
            return exact[3], -1

        best_mat = None
        best_len = 0
        min_prefix = max(4, int(n_req * 0.7))
        for _k, (ver_e, pkey_e, prev_coords, mat_e) in reversed(list(_PROFILE_MATRIX_LRU.items())):
            if pkey_e != prof_env_key or (live_ver > 0 and ver_e != live_ver):
                continue
            plen = len(prev_coords)
            if min_prefix <= plen < n_req and plen > best_len and coords_tup[:plen] == prev_coords:
                best_mat = mat_e
                best_len = plen
        return best_mat, best_len


def _store_cached_profile_matrix(
    prof_env_key: Tuple[Any, ...],
    coords_tup: Tuple[Tuple[int, int], ...],
    live_ver: int,
    mat_obj: Any,
) -> None:
    n_req = len(coords_tup)
    if n_req == 0 or n_req > MAX_CACHEABLE_MATRIX_STOPS or not bool(getattr(mat_obj, "valid", False)):
        return
    eff_ver = int(getattr(mat_obj, "metric_version", live_ver) or live_ver)
    full_key = (prof_env_key, coords_tup)
    with _PROFILE_MATRIX_LRU_LOCK:
        _PROFILE_MATRIX_LRU[full_key] = (eff_ver, prof_env_key, coords_tup, mat_obj)
        _PROFILE_MATRIX_LRU.move_to_end(full_key)
        while len(_PROFILE_MATRIX_LRU) > MAX_CACHED_PROFILE_MATRICES:
            _PROFILE_MATRIX_LRU.popitem(last=False)


def _build_grouped_profiles(
    routing_engine_mod: Any,
    vehicles: List[VehicleRow],
    rules: Any,
    shift_time_s: Optional[float] = None,
) -> Tuple[List[Any], List[int], List[List[str]], List[int]]:
    """Gom xe theo chữ ký vật lý/cầu đường và tạo danh sách RoutingVehicleProfile."""
    fuel_price = float(getattr(rules, "fuel_price_per_l_usd", 1.15))
    pay_method = str(getattr(rules, "toll_payment_method", "good_to_go"))
    toll_sched = WsdotTollSchedule()
    toll_when = anchor_toll_datetime(shift_time_s)

    sig_to_pidx: Dict[Tuple[Any, ...], int] = {}
    profiles: List[Any] = []
    prof_unit_counts: List[int] = []
    prof_type_names: List[List[str]] = []
    veh_pidx: List[int] = []

    for v in vehicles:
        sig = profile_signature_for_vehicle(v, fuel_price_per_l_usd=fuel_price)
        base_tid = v.vehicle_id.rsplit("_", 1)[0] if "_" in v.vehicle_id else v.vehicle_id
        if sig not in sig_to_pidx:
            pidx = len(profiles)
            sig_to_pidx[sig] = pidx
            defaults = infer_vehicle_defaults(v.cap_weight_kg, v.features)
            h_m = float(v.height_m if v.height_m is not None else defaults["height_m"])
            l_m = float(v.length_m if v.length_m is not None else defaults["length_m"])
            empty_kg = float(v.empty_weight_kg if v.empty_weight_kg is not None else defaults["empty_weight_kg"])
            gross_kg = float(v.max_gross_weight_kg if v.max_gross_weight_kg is not None else (empty_kg + v.cap_weight_kg))
            axles = int(v.axles if v.axles is not None else defaults["axles"])
            empty_fuel = float(v.empty_fuel_l_per_km if v.empty_fuel_l_per_km is not None else defaults["empty_fuel_l_per_km"])
            prof = build_cpp_routing_profile(
                routing_engine_mod,
                toll_sched,
                height_m=h_m,
                gross_weight_kg=gross_kg,
                length_m=l_m,
                axles=axles,
                is_hgv=bool(defaults["is_hgv"] or gross_kg > 3500.0),
                is_hazmat=bool(defaults["is_hazmat"] or ("hazmat" in [f.lower() for f in v.features])),
                avoid_tolls=not bool(getattr(v, "allow_tolls", True)),
                cost_per_hour_usd=float(v.cost_per_hour),
                empty_fuel_l_per_km=empty_fuel,
                fuel_price_per_l_usd=fuel_price,
                wear_cost_per_km_usd=float(defaults["wear_cost_per_km_usd"]),
                payment_method=pay_method,
                when=toll_when,
                profile_id=pidx,
            )
            profiles.append(prof)
            prof_unit_counts.append(0)
            prof_type_names.append([])
        pidx = sig_to_pidx[sig]
        prof_unit_counts[pidx] += 1
        if base_tid not in prof_type_names[pidx]:
            prof_type_names[pidx].append(base_tid)
        veh_pidx.append(pidx)

    for pidx, prof in enumerate(profiles):
        if hasattr(prof, "active_units_hint"):
            prof.active_units_hint = max(1, int(prof_unit_counts[pidx]))

    return profiles, prof_unit_counts, prof_type_names, veh_pidx


def _profile_to_dict(prof: Any) -> Dict[str, Any]:
    return {
        "profile_id": int(getattr(prof, "profile_id", 0)),
        "height_cm": int(getattr(prof, "height_cm", 240)),
        "gross_weight_100kg": int(getattr(prof, "gross_weight_100kg", 35)),
        "length_cm": int(getattr(prof, "length_cm", 550)),
        "axles": int(getattr(prof, "axles", 2)),
        "is_hgv": bool(getattr(prof, "is_hgv", False)),
        "is_hazmat": bool(getattr(prof, "is_hazmat", False)),
        "avoid_tolls": bool(getattr(prof, "avoid_tolls", False)),
        "allow_dest_only": bool(getattr(prof, "allow_dest_only", True)),
        "cost_per_hour_usd": float(getattr(prof, "cost_per_hour_usd", 30.0)),
        "empty_fuel_l_per_km": float(getattr(prof, "empty_fuel_l_per_km", 0.11)),
        "fuel_price_per_l_usd": float(getattr(prof, "fuel_price_per_l_usd", 1.15)),
        "wear_cost_per_km_usd": float(getattr(prof, "wear_cost_per_km_usd", 0.12)),
        "dest_only_penalty_usd": float(getattr(prof, "dest_only_penalty_usd", 0.0)),
        "gantry_2axle_cents": [int(c) for c in getattr(prof, "gantry_2axle_cents", [])],
        "active_units_hint": int(getattr(prof, "active_units_hint", 1)),
    }


def _dict_to_cch_matrix_result(
    routing_engine_mod: Any,
    mat_dict: Dict[str, Any],
    default_metric_version: int = 0,
) -> Any:
    mat = routing_engine_mod.CCHMatrixResult() if hasattr(routing_engine_mod, "CCHMatrixResult") else SimpleNamespace()
    n = int(mat_dict.get("n", 0))
    total = n * n
    mat.n = n
    mat.metric_version = int(mat_dict.get("metric_version", default_metric_version) or default_metric_version)
    mat.valid = bool(mat_dict.get("valid", True))
    mat.recomputed_full = bool(mat_dict.get("recomputed_full", True))
    mat.profile_cache_hit = bool(mat_dict.get("profile_cache_hit", False))
    mat.compute_ms = float(mat_dict.get("compute_ms", 0.0))

    raw_ts = [float(x) for x in (mat_dict.get("time_s") or [])]
    raw_dm = [float(x) for x in (mat_dict.get("dist_m") or [])]
    if len(raw_ts) != total:
        raw_ts = (raw_ts + [-1.0] * total)[:total]
    if len(raw_dm) != total:
        raw_dm = (raw_dm + [-1.0] * total)[:total]

    raw_tl = mat_dict.get("toll_usd")
    if raw_tl is None or len(raw_tl) != total:
        toll_list = [0.0] * total
    else:
        toll_list = [float(x) for x in raw_tl]

    raw_ed = mat_dict.get("energy_dist_m")
    if raw_ed is None or len(raw_ed) != total:
        energy_list = list(raw_dm)
    else:
        energy_list = [float(x) for x in raw_ed]

    raw_rc = mat_dict.get("reachable")
    if raw_rc is None or len(raw_rc) != total:
        reach_list = [1 if (math.isfinite(t) and t >= 0.0) else 0 for t in raw_ts]
    else:
        reach_list = [1 if int(r) else 0 for r in raw_rc]

    mat.time_s = raw_ts
    mat.dist_m = raw_dm
    mat.toll_usd = toll_list
    mat.energy_dist_m = energy_list
    mat.reachable = reach_list
    return mat


_CORRIDOR_MIN_LAT = 45.5343205
_CORRIDOR_MAX_LAT = 49.0725455
_CORRIDOR_MIN_LON = -124.7370417
_CORRIDOR_MAX_LON = -116.8549539
_CORRIDOR_STEP_DEG = 0.1
_CORRIDOR_ROWS = 36
_CORRIDOR_COLS = 79


def _corridor_coord_to_cell(lat: float, lon: float) -> Optional[int]:
    la = float(lat)
    lo = float(lon)
    if not (math.isfinite(la) and math.isfinite(lo)):
        return None
    if (
        la < _CORRIDOR_MIN_LAT - _CORRIDOR_STEP_DEG
        or la > _CORRIDOR_MAX_LAT + _CORRIDOR_STEP_DEG
        or lo < _CORRIDOR_MIN_LON - _CORRIDOR_STEP_DEG
        or lo > _CORRIDOR_MAX_LON + _CORRIDOR_STEP_DEG
    ):
        return None
    r = max(0, min(_CORRIDOR_ROWS - 1, int(math.floor((la - _CORRIDOR_MIN_LAT) / _CORRIDOR_STEP_DEG))))
    c = max(0, min(_CORRIDOR_COLS - 1, int(math.floor((lo - _CORRIDOR_MIN_LON) / _CORRIDOR_STEP_DEG))))
    return r * _CORRIDOR_COLS + c


def _corridor_mark_segment(cells: Set[int], lat_a: float, lon_a: float, lat_b: float, lon_b: float) -> None:
    ca = _corridor_coord_to_cell(lat_a, lon_a)
    cb = _corridor_coord_to_cell(lat_b, lon_b)
    if ca is not None:
        cells.add(ca)
    if cb is not None:
        cells.add(cb)
    step = 0.25 * _CORRIDOR_STEP_DEG
    span = max(abs(float(lat_b) - float(lat_a)), abs(float(lon_b) - float(lon_a)))
    steps = max(1, min(512, int(math.ceil(span / step))))
    if steps <= 1:
        return
    dlat = (float(lat_b) - float(lat_a)) / steps
    dlon = (float(lon_b) - float(lon_a)) / steps
    for k in range(1, steps):
        cid = _corridor_coord_to_cell(float(lat_a) + dlat * k, float(lon_a) + dlon * k)
        if cid is not None:
            cells.add(cid)


def _corridor_decode_polyline5(encoded: str) -> List[Tuple[float, float]]:
    pts: List[Tuple[float, float]] = []
    if not encoded:
        return pts
    idx = 0
    n = len(encoded)
    lat = 0
    lon = 0
    while idx < n:
        shift = 0
        result = 0
        while idx < n:
            b = ord(encoded[idx]) - 63
            idx += 1
            result |= (b & 0x1F) << shift
            shift += 5
            if b < 0x20:
                break
        lat += ~(result >> 1) if (result & 1) else (result >> 1)
        shift = 0
        result = 0
        while idx < n:
            b = ord(encoded[idx]) - 63
            idx += 1
            result |= (b & 0x1F) << shift
            shift += 5
            if b < 0x20:
                break
        lon += ~(result >> 1) if (result & 1) else (result >> 1)
        pts.append((lat * 1e-5, lon * 1e-5))
    return pts


def compute_active_corridor_cells(sessions: List[DispatchSession], halo_cells: int = 1) -> List[int]:
    """Tính tập cell_id hành lang hoạt động (cộng vành đai halo) để đồng bộ sang weather-ml qua Redis."""
    core: Set[int] = set()
    for sess in sessions:
        loc_by_id = getattr(sess, "loc_by_id", None) or {}
        for lid in getattr(sess, "active_loc_ids", []) or []:
            gl = loc_by_id.get(lid)
            if gl is None or gl.snapped_lat is None or gl.snapped_lon is None:
                continue
            cid = _corridor_coord_to_cell(float(gl.snapped_lat), float(gl.snapped_lon))
            if cid is not None:
                core.add(cid)

        poly_map = getattr(sess, "cached_vehicle_polylines", None) or {}
        traced_vids: Set[str] = set()
        if isinstance(poly_map, dict):
            for vid, polys in poly_map.items():
                pts_any = False
                for pstr in (polys if isinstance(polys, (list, tuple)) else [polys]):
                    pts = _corridor_decode_polyline5(str(pstr))
                    if len(pts) >= 2:
                        pts_any = True
                        stride = max(1, len(pts) // 128)
                        prev_p = pts[0]
                        for k in range(stride, len(pts), stride):
                            cur_p = pts[k]
                            _corridor_mark_segment(core, prev_p[0], prev_p[1], cur_p[0], cur_p[1])
                            prev_p = cur_p
                        if prev_p != pts[-1]:
                            _corridor_mark_segment(core, prev_p[0], prev_p[1], pts[-1][0], pts[-1][1])
                if pts_any:
                    traced_vids.add(str(vid))

        vehs = getattr(sess, "vehicles", None) or []
        orders = getattr(sess, "orders", None) or []
        depot_loc_by_id = getattr(sess, "depot_loc_by_id", None) or {}
        for v_idx, r_obj in enumerate(getattr(sess, "cpp_routes", []) or []):
            stops = getattr(r_obj, "stops", None) or []
            if not stops or v_idx >= len(vehs):
                continue
            veh = vehs[v_idx]
            if str(veh.vehicle_id) in traced_vids:
                continue
            leg_pts: List[Tuple[float, float]] = []
            dlid = depot_loc_by_id.get(veh.depot_id)
            dgl = loc_by_id.get(dlid) if dlid else None
            if dgl is not None and dgl.snapped_lat is not None and dgl.snapped_lon is not None:
                leg_pts.append((float(dgl.snapped_lat), float(dgl.snapped_lon)))
            for st in stops:
                oidx = int(st.order_idx)
                if 0 <= oidx < len(orders):
                    ord_obj = orders[oidx]
                    lid = ord_obj.pickup_location_id if st.is_pickup else ord_obj.delivery_location_id
                    gl = loc_by_id.get(lid)
                    if gl is not None and gl.snapped_lat is not None and gl.snapped_lon is not None:
                        leg_pts.append((float(gl.snapped_lat), float(gl.snapped_lon)))
            if dgl is not None and dgl.snapped_lat is not None and dgl.snapped_lon is not None:
                leg_pts.append((float(dgl.snapped_lat), float(dgl.snapped_lon)))
            for k in range(len(leg_pts) - 1):
                _corridor_mark_segment(core, leg_pts[k][0], leg_pts[k][1], leg_pts[k + 1][0], leg_pts[k + 1][1])

    if halo_cells <= 0 or not core:
        return sorted(core)
    dilated: Set[int] = set(core)
    for cid in core:
        rc, cc = divmod(cid, _CORRIDOR_COLS)
        for dr in range(-halo_cells, halo_cells + 1):
            nr = rc + dr
            if not (0 <= nr < _CORRIDOR_ROWS):
                continue
            for dc in range(-halo_cells, halo_cells + 1):
                nc = cc + dc
                if 0 <= nc < _CORRIDOR_COLS:
                    dilated.add(nr * _CORRIDOR_COLS + nc)
    return sorted(dilated)


def publish_active_corridor_cells(
    redis_client: Any,
    *,
    session: Optional[DispatchSession] = None,
    session_manager: Optional[DispatchSessionManager] = None,
    halo_cells: int = 1,
    ttl_s: int = 3600,
) -> List[int]:
    """Ghi danh sách ô hành lang hoạt động lên Redis (`vrp:active_corridor_cells`)."""
    if redis_client is None:
        return []
    sessions: List[DispatchSession] = []
    if session_manager is not None and hasattr(session_manager, "list_sessions"):
        sessions.extend(session_manager.list_sessions())
    if session is not None and session not in sessions:
        sessions.append(session)
    cells = compute_active_corridor_cells(sessions, halo_cells=halo_cells)
    try:
        payload = json.dumps({
            "cell_ids": cells,
            "updated_utc": datetime.now(timezone.utc).isoformat(),
        })
        if hasattr(redis_client, "setex"):
            redis_client.setex("vrp:active_corridor_cells", int(ttl_s), payload)
        else:
            redis_client.set("vrp:active_corridor_cells", payload, ex=int(ttl_s))
    except Exception:
        pass
    return cells


def _compute_profile_matrices(
    routing_engine_mod: Any,
    cch_ctx: Any,
    snap_tree: Any,
    stops_in: List[Any],
    vehicles: List[VehicleRow],
    rules: Any,
    matrix_threads: int,
    max_snap_dist_m: float,
    progress_tracker: Optional[Any] = None,
    solver_budget_s: float = 15.0,
    shift_time_s: Optional[float] = None,
    map_matrix_client: Any = None,
) -> Tuple[List[Any], List[Any], List[int]]:
    """Gom các xe có cùng giới hạn vật lý/cầu đường và tính ma trận N x N riêng theo từng hồ sơ."""
    if cch_ctx is None and map_matrix_client is not None:
        stop_coords = [[float(s.lat), float(s.lon)] for s in stops_in]
        n_stops = len(stop_coords)
        if n_stops == 0:
            empty_mat = _dict_to_cch_matrix_result(routing_engine_mod, {"n": 0, "valid": True})
            return [empty_mat], [], [0] * len(vehicles)

        legacy_mode = bool(getattr(rules, "legacy_cost_mode", False))
        if legacy_mode:
            if progress_tracker is not None:
                progress_tracker.update_todo(
                    "map_base",
                    status="in_progress",
                    description=f"Calculating driving times between {n_stops} stops...",
                    pct=20,
                    eta_s=solver_budget_s + 1.0,
                    phase="Calculating driving times between stops...",
                )
            resp = map_matrix_client.matrix_profiles(
                stops=stop_coords,
                profiles=[{}],
                max_snap_dist_m=float(max_snap_dist_m),
                threads=int(matrix_threads),
            )
            live_ver = int(resp.get("metric_version", 0))
            raw_mats = resp.get("matrices") or []
            if not raw_mats:
                raise RuntimeError("map-matrix returned empty matrices")
            mat_res = _dict_to_cch_matrix_result(routing_engine_mod, raw_mats[0], default_metric_version=live_ver)
            if progress_tracker is not None:
                ms = float(getattr(mat_res, "compute_ms", 0.0))
                progress_tracker.update_todo(
                    "map_base",
                    status="completed",
                    description=f"Driving times ready for {n_stops} stops in {ms/1000.0:.1f}s.",
                    cache_hit=False,
                    elapsed_ms=ms,
                    pct=54,
                )
            return [mat_res], [], [0] * len(vehicles)

        if not vehicles:
            fuel_price = float(getattr(rules, "fuel_price_per_l_usd", 1.15))
            pay_method = str(getattr(rules, "toll_payment_method", "good_to_go"))
            def_prof = build_cpp_routing_profile(
                routing_engine_mod,
                WsdotTollSchedule(),
                fuel_price_per_l_usd=fuel_price,
                payment_method=pay_method,
                when=anchor_toll_datetime(shift_time_s),
            )
            resp = map_matrix_client.matrix_profiles(
                stops=stop_coords,
                profiles=[_profile_to_dict(def_prof)],
                max_snap_dist_m=float(max_snap_dist_m),
                threads=int(matrix_threads),
            )
            live_ver = int(resp.get("metric_version", 0))
            raw_mats = resp.get("matrices") or []
            if not raw_mats:
                raise RuntimeError("map-matrix returned empty matrices")
            mat_res = _dict_to_cch_matrix_result(routing_engine_mod, raw_mats[0], default_metric_version=live_ver)
            return [mat_res], [def_prof], []

        profiles, prof_unit_counts, prof_type_names, veh_pidx = _build_grouped_profiles(
            routing_engine_mod, vehicles, rules, shift_time_s=shift_time_s
        )
        num_profs = len(profiles)
        if progress_tracker is not None:
            for pidx in range(num_profs):
                label = " / ".join(prof_type_names[pidx][:2]) or f"PROFILE_{pidx + 1}"
                units = prof_unit_counts[pidx]
                veh_word = "vehicle" if units == 1 else "vehicles"
                progress_tracker.update_todo(
                    f"map_prof_{pidx}",
                    status="in_progress",
                    title=f"Calculate travel times · {label}",
                    description=f"{units} {veh_word} · Requesting travel times for {n_stops} stops...",
                    pct=15 + int(round((39.0 * pidx) / max(1, num_profs))),
                    phase=f"Calculating travel times for {label}...",
                )

        resp = map_matrix_client.matrix_profiles(
            stops=stop_coords,
            profiles=[_profile_to_dict(p) for p in profiles],
            max_snap_dist_m=float(max_snap_dist_m),
            threads=int(matrix_threads),
        )
        live_ver = int(resp.get("metric_version", 0))
        raw_mats = resp.get("matrices") or []
        if len(raw_mats) != num_profs:
            raise RuntimeError(
                f"map-matrix returned {len(raw_mats)} matrices for {num_profs} profiles"
            )
        mats = [
            _dict_to_cch_matrix_result(routing_engine_mod, m_dict, default_metric_version=live_ver)
            for m_dict in raw_mats
        ]
        if progress_tracker is not None:
            for pidx, mat_k in enumerate(mats):
                label = " / ".join(prof_type_names[pidx][:2]) or f"PROFILE_{pidx + 1}"
                units = prof_unit_counts[pidx]
                veh_word = "vehicle" if units == 1 else "vehicles"
                ms = float(getattr(mat_k, "compute_ms", 0.0))
                progress_tracker.update_todo(
                    f"map_prof_{pidx}",
                    status="completed",
                    title=f"Calculate travel times · {label}",
                    description=f"{units} {veh_word} · Travel times ready for {n_stops} stops in {ms/1000.0:.1f}s.",
                    cache_hit=bool(getattr(mat_k, "profile_cache_hit", False)),
                    elapsed_ms=ms,
                    pct=15 + int(round((39.0 * (pidx + 1)) / max(1, num_profs))),
                )
        return mats, profiles, veh_pidx

    w_svc = _get_weather_service_for_ctx(cch_ctx)
    if w_svc is not None and stops_in:
        w_svc.ensure_fresh_for_coords([(float(s.lat), float(s.lon)) for s in stops_in], connect_segments=False)
    use_gen = (
        not bool(getattr(rules, "legacy_cost_mode", False))
        and bool(getattr(cch_ctx, "has_arc_restrictions", False))
        and hasattr(routing_engine_mod, "compute_cch_matrix_for_profile")
    )
    n_stops = len(stops_in)
    if not use_gen:
        if progress_tracker is not None:
            progress_tracker.update_todo(
                "map_base",
                status="in_progress",
                description=f"Calculating driving times between {n_stops} stops...",
                pct=20,
                eta_s=solver_budget_s + 1.0,
                phase="Calculating driving times between stops...",
            )
        mat_res = routing_engine_mod.compute_cch_matrix(
            cch_ctx, snap_tree, stops_in, matrix_threads, max_snap_dist_m, False
        )
        if progress_tracker is not None:
            ms = float(getattr(mat_res, "compute_ms", 0.0))
            progress_tracker.update_todo(
                "map_base",
                status="completed",
                description=f"Driving times ready for {n_stops} stops in {ms/1000.0:.1f}s.",
                cache_hit=True,
                elapsed_ms=ms,
                pct=54,
            )
        return [mat_res], [], [0] * len(vehicles)

    fuel_price = float(getattr(rules, "fuel_price_per_l_usd", 1.15))
    pay_method = str(getattr(rules, "toll_payment_method", "good_to_go"))
    toll_sched = WsdotTollSchedule()
    toll_when = anchor_toll_datetime(shift_time_s)
    if not vehicles:
        def_prof = build_cpp_routing_profile(
            routing_engine_mod, toll_sched, fuel_price_per_l_usd=fuel_price, payment_method=pay_method, when=toll_when
        )
        mat_res = routing_engine_mod.compute_cch_matrix_for_profile(
            cch_ctx, snap_tree, stops_in, def_prof, matrix_threads, max_snap_dist_m, False
        )
        return [mat_res], [def_prof], []

    # Bước 1: Gom chữ ký hồ sơ trước để biết số lượng xe hoạt động & nhãn loại xe cho Aging-LFU + UI Trace
    sig_to_pidx: Dict[Tuple[Any, ...], int] = {}
    profiles: List[Any] = []
    prof_unit_counts: List[int] = []
    prof_type_names: List[List[str]] = []
    veh_pidx: List[int] = []

    for v in vehicles:
        sig = profile_signature_for_vehicle(v, fuel_price_per_l_usd=fuel_price)
        base_tid = v.vehicle_id.rsplit("_", 1)[0] if "_" in v.vehicle_id else v.vehicle_id
        if sig not in sig_to_pidx:
            pidx = len(profiles)
            sig_to_pidx[sig] = pidx
            defaults = infer_vehicle_defaults(v.cap_weight_kg, v.features)
            h_m = float(v.height_m if v.height_m is not None else defaults["height_m"])
            l_m = float(v.length_m if v.length_m is not None else defaults["length_m"])
            empty_kg = float(v.empty_weight_kg if v.empty_weight_kg is not None else defaults["empty_weight_kg"])
            gross_kg = float(v.max_gross_weight_kg if v.max_gross_weight_kg is not None else (empty_kg + v.cap_weight_kg))
            axles = int(v.axles if v.axles is not None else defaults["axles"])
            empty_fuel = float(v.empty_fuel_l_per_km if v.empty_fuel_l_per_km is not None else defaults["empty_fuel_l_per_km"])
            prof = build_cpp_routing_profile(
                routing_engine_mod,
                toll_sched,
                height_m=h_m,
                gross_weight_kg=gross_kg,
                length_m=l_m,
                axles=axles,
                is_hgv=bool(defaults["is_hgv"] or gross_kg > 3500.0),
                is_hazmat=bool(defaults["is_hazmat"] or ("hazmat" in [f.lower() for f in v.features])),
                avoid_tolls=not bool(getattr(v, "allow_tolls", True)),
                cost_per_hour_usd=float(v.cost_per_hour),
                empty_fuel_l_per_km=empty_fuel,
                fuel_price_per_l_usd=fuel_price,
                wear_cost_per_km_usd=float(defaults["wear_cost_per_km_usd"]),
                payment_method=pay_method,
                when=toll_when,
                profile_id=pidx,
            )
            profiles.append(prof)
            prof_unit_counts.append(0)
            prof_type_names.append([])
        pidx = sig_to_pidx[sig]
        prof_unit_counts[pidx] += 1
        if base_tid not in prof_type_names[pidx]:
            prof_type_names[pidx].append(base_tid)
        veh_pidx.append(pidx)

    has_cache_probe = hasattr(routing_engine_mod, "is_profile_cached")
    has_expand_prof = hasattr(routing_engine_mod, "expand_cch_matrix_for_profile")
    live_ver = int(cch_ctx.metric_version()) if hasattr(cch_ctx, "metric_version") else 0
    coords_tup = _quantize_matrix_stops(stops_in)

    pre_cached_flags: List[bool] = []
    prof_env_keys: List[Tuple[Any, ...]] = []
    for pidx, prof in enumerate(profiles):
        if hasattr(prof, "active_units_hint"):
            prof.active_units_hint = max(1, int(prof_unit_counts[pidx]))
        pe_key = (id(cch_ctx), live_ver, round(float(max_snap_dist_m), 1), _profile_exact_cache_tuple(prof))
        prof_env_keys.append(pe_key)
        mat_probe, p_mode = _lookup_cached_or_prefix_matrix(pe_key, coords_tup, live_ver)
        is_hit = bool(
            (mat_probe is not None and p_mode == -1)
            or (has_cache_probe and routing_engine_mod.is_profile_cached(cch_ctx, prof, False))
        )
        pre_cached_flags.append(is_hit)

    num_profs = len(profiles)
    cold_remaining = sum(0 if fl else 1 for fl in pre_cached_flags)
    mats: List[Any] = []

    for pidx, prof in enumerate(profiles):
        label = " / ".join(prof_type_names[pidx][:2]) or f"PROFILE_{pidx + 1}"
        if len(prof_type_names[pidx]) > 2:
            label += f" (+{len(prof_type_names[pidx]) - 2})"
        units = prof_unit_counts[pidx]
        todo_id = f"map_prof_{pidx}"
        was_cached = pre_cached_flags[pidx]
        pe_key = prof_env_keys[pidx]
        cached_mat, prefix_mode = _lookup_cached_or_prefix_matrix(pe_key, coords_tup, live_ver)

        if progress_tracker is not None:
            pct_start = 15 + int(round((39.0 * pidx) / max(1, num_profs)))
            eta_est = solver_budget_s + (cold_remaining * 4.2) + (0.01 if prefix_mode == -1 else ((num_profs - pidx) * 0.35))
            veh_word = "vehicle" if units == 1 else "vehicles"
            step_title = f"Calculate travel times · {label}" if was_cached else f"Set up road rules · {label}"
            desc_in = (
                f"{units} {veh_word} · Reusing cached travel times for {n_stops} stops..."
                if prefix_mode == -1
                else (
                    f"{units} {veh_word} · Using saved road rules to calculate travel times and tolls across {n_stops} stops..."
                    if was_cached
                    else f"{units} {veh_word} · Checking bridge clearances, weight limits, and tolls ({pidx + 1} of {num_profs})..."
                )
            )
            progress_tracker.update_todo(
                todo_id,
                status="in_progress",
                title=step_title,
                description=desc_in,
                cache_hit=was_cached,
                pct=pct_start,
                eta_s=eta_est,
                phase=(
                    f"Calculating travel times for {label}..."
                    if was_cached
                    else f"Setting up road rules for {label} ({pidx + 1} of {num_profs})..."
                ),
            )

        t_mat0 = time.perf_counter()
        reused_full_matrix = False
        if cached_mat is not None and prefix_mode == -1:
            if has_expand_prof:
                # m=0 tạo bản sao độc lập O(1) trong C++ (~0.2 ms) và tự kiểm tra lại metric_version nguyên tử
                mat_k = routing_engine_mod.expand_cch_matrix_for_profile(
                    cch_ctx, snap_tree, cached_mat, [], prof, matrix_threads, max_snap_dist_m, False
                )
                reused_full_matrix = not bool(getattr(mat_k, "recomputed_full", False))
                if not reused_full_matrix:
                    _store_cached_profile_matrix(pe_key, coords_tup, int(getattr(mat_k, "metric_version", live_ver)), mat_k)
            else:
                mat_k = cached_mat
                reused_full_matrix = True
        elif cached_mat is not None and prefix_mode > 0 and has_expand_prof:
            mat_k = routing_engine_mod.expand_cch_matrix_for_profile(
                cch_ctx, snap_tree, cached_mat, stops_in[prefix_mode:], prof, matrix_threads, max_snap_dist_m, False
            )
            _store_cached_profile_matrix(pe_key, coords_tup, int(getattr(mat_k, "metric_version", live_ver)), mat_k)
        else:
            mat_k = routing_engine_mod.compute_cch_matrix_for_profile(
                cch_ctx, snap_tree, stops_in, prof, matrix_threads, max_snap_dist_m, False
            )
            _store_cached_profile_matrix(pe_key, coords_tup, int(getattr(mat_k, "metric_version", live_ver)), mat_k)
        wall_ms = (time.perf_counter() - t_mat0) * 1000.0
        mats.append(mat_k)

        if not was_cached and cold_remaining > 0:
            cold_remaining -= 1

        if progress_tracker is not None:
            actual_hit = bool(reused_full_matrix or getattr(mat_k, "profile_cache_hit", was_cached))
            ms = wall_ms if reused_full_matrix else float(getattr(mat_k, "compute_ms", wall_ms))
            pct_done = 15 + int(round((39.0 * (pidx + 1)) / max(1, num_profs)))
            eta_after = solver_budget_s + (cold_remaining * 4.2) + 0.3
            veh_word = "vehicle" if units == 1 else "vehicles"
            done_title = f"Calculate travel times · {label}" if actual_hit else f"Set up road rules · {label}"
            if reused_full_matrix:
                done_desc = f"{units} {veh_word} · Reused cached travel times for {n_stops} stops."
            elif actual_hit:
                done_desc = f"{units} {veh_word} · Used saved road rules for {n_stops} stops in {ms/1000.0:.1f}s."
            else:
                done_desc = f"{units} {veh_word} · Saved road rules and travel times for {n_stops} stops in {ms/1000.0:.1f}s."
            progress_tracker.update_todo(
                todo_id,
                status="completed",
                title=done_title,
                description=done_desc,
                cache_hit=actual_hit,
                elapsed_ms=ms,
                pct=pct_done,
                eta_s=eta_after,
            )

    return mats, profiles, veh_pidx


def _pad_profile_matrix_unreachable(routing_engine_mod: Any, base_mat: Any, target_n: int) -> Any:
    """Tạo bản đệm M x M nhẹ cho hồ sơ xe đặc thù chưa nạp RAM khi đơn mới không tương thích với loại xe đó."""
    old_n = int(base_mat.n)
    if old_n == target_n:
        return base_mat
    padded = routing_engine_mod.CCHMatrixResult()
    padded.n = target_n
    padded.metric_version = int(base_mat.metric_version)
    padded.valid = bool(base_mat.valid)
    padded.recomputed_full = False
    tot = target_n * target_n
    ts = [-1.0] * tot
    dm = [-1.0] * tot
    tl = [0.0] * tot
    ed = [-1.0] * tot
    rc = [0] * tot

    old_ts = list(base_mat.time_s)
    old_dm = list(base_mat.dist_m)
    old_tl = list(base_mat.toll_usd) if len(base_mat.toll_usd) == old_n * old_n else [0.0] * (old_n * old_n)
    old_ed = list(base_mat.energy_dist_m) if len(base_mat.energy_dist_m) == old_n * old_n else list(old_dm)
    old_rc = list(base_mat.reachable)

    for i in range(old_n):
        d_off = i * target_n
        s_off = i * old_n
        ts[d_off : d_off + old_n] = old_ts[s_off : s_off + old_n]
        dm[d_off : d_off + old_n] = old_dm[s_off : s_off + old_n]
        tl[d_off : d_off + old_n] = old_tl[s_off : s_off + old_n]
        ed[d_off : d_off + old_n] = old_ed[s_off : s_off + old_n]
        rc[d_off : d_off + old_n] = old_rc[s_off : s_off + old_n]

    padded.time_s = ts
    padded.dist_m = dm
    padded.toll_usd = tl
    padded.energy_dist_m = ed
    padded.reachable = rc
    return padded


def _expand_or_sync_session_profile_matrices(
    *,
    session: DispatchSession,
    routing_engine_mod: Any,
    cch_ctx: Any,
    snap_tree: Any,
    matrix_threads: int,
    max_snap_dist_m: float,
    compatible_profile_indices: Optional[Set[int]] = None,
    force_all_profiles: bool = False,
    map_matrix_client: Any = None,
) -> None:
    """
    Mở rộng tăng dần (N -> N+m) ma trận 4 kênh theo hồ sơ xe mà không tính lại từ đầu:
    - Nếu hồ sơ đã nằm sẵn trên RAM (`is_profile_cached == True`) hoặc tương thích với đơn hàng mới
      (ví dụ gặp đơn `hazmat` cần xe `HAZMAT` chưa nạp): gọi `expand_cch_matrix_for_profile` ngay lập tức.
    - Nếu hồ sơ đặc thù chưa nằm trên RAM VÀ không tương thích với đơn lẻ vừa chèn: chỉ pad nhẹ sang M x M,
      giữ nguyên vết gốc để tới khi thực sự có đơn đặc thù hoặc reoptimize toàn đội mới nạp on-demand.
    """
    target_m = len(session.active_loc_ids)
    if cch_ctx is None and map_matrix_client is not None:
        cur_n = int(session.mat_res.n) if session.mat_res is not None else 0
        if cur_n == target_m and not force_all_profiles and getattr(session, "profile_matrices", None):
            return
        all_stops_in = [
            (
                routing_engine_mod.MatrixStopInput(
                    float(session.loc_by_id[lid].snapped_lat),
                    float(session.loc_by_id[lid].snapped_lon),
                )
                if hasattr(routing_engine_mod, "MatrixStopInput")
                else SimpleNamespace(
                    lat=float(session.loc_by_id[lid].snapped_lat),
                    lon=float(session.loc_by_id[lid].snapped_lon),
                )
            )
            for lid in session.active_loc_ids
        ]
        new_pmats, new_profs, _ = _compute_profile_matrices(
            routing_engine_mod, None, None, all_stops_in,
            session.vehicles, session.rules, matrix_threads, max_snap_dist_m,
            shift_time_s=float(getattr(session, "current_time_s", 25200.0)),
            map_matrix_client=map_matrix_client,
        )
        session.profile_base_matrices = list(new_pmats)
        session.profile_matrices = list(new_pmats)
        if new_profs:
            session.routing_profiles = new_profs
        session.mat_res = new_pmats[0]
        session._applied_metric_ver = int(new_pmats[0].metric_version)
        return

    w_svc = _get_weather_service_for_ctx(cch_ctx)
    if w_svc is not None and target_m > 0:
        w_svc.ensure_fresh_for_coords(
            [
                (float(session.loc_by_id[lid].snapped_lat), float(session.loc_by_id[lid].snapped_lon))
                for lid in session.active_loc_ids
                if lid in session.loc_by_id
                and session.loc_by_id[lid].snapped_lat is not None
                and session.loc_by_id[lid].snapped_lon is not None
            ],
            connect_segments=False,
        )
    profiles = getattr(session, "routing_profiles", None) or []
    if not profiles or not hasattr(routing_engine_mod, "expand_cch_matrix_for_profile"):
        cur_n = int(session.mat_res.n)
        if cur_n < target_m:
            new_in = [
                routing_engine_mod.MatrixStopInput(
                    float(session.loc_by_id[lid].snapped_lat),
                    float(session.loc_by_id[lid].snapped_lon),
                )
                for lid in session.active_loc_ids[cur_n:target_m]
            ]
            session.mat_res = routing_engine_mod.expand_cch_matrix(
                cch_ctx, snap_tree, session.mat_res, new_in, matrix_threads, max_snap_dist_m, False
            )
            session.profile_matrices = [session.mat_res]
        return

    base_mats = getattr(session, "profile_base_matrices", None)
    if not base_mats or len(base_mats) != len(profiles):
        base_mats = list(getattr(session, "profile_matrices", None) or [])
    if len(base_mats) != len(profiles):
        all_stops_in = [
            routing_engine_mod.MatrixStopInput(
                float(session.loc_by_id[lid].snapped_lat),
                float(session.loc_by_id[lid].snapped_lon),
            )
            for lid in session.active_loc_ids
        ]
        new_pmats, _, _ = _compute_profile_matrices(
            routing_engine_mod, cch_ctx, snap_tree, all_stops_in,
            session.vehicles, session.rules, matrix_threads, max_snap_dist_m,
            shift_time_s=float(getattr(session, "current_time_s", 25200.0)),
        )
        session.profile_base_matrices = list(new_pmats)
        session.profile_matrices = list(new_pmats)
        session.mat_res = new_pmats[0]
        session._applied_metric_ver = int(new_pmats[0].metric_version)
        return

    live_ver = int(cch_ctx.metric_version()) if hasattr(cch_ctx, "metric_version") else int(base_mats[0].metric_version)
    has_probe = hasattr(routing_engine_mod, "is_profile_cached")
    new_base_mats = list(base_mats)
    new_view_mats = list(getattr(session, "profile_matrices", None) or base_mats)
    if len(new_view_mats) != len(profiles):
        new_view_mats = list(base_mats)

    active_route_pidxs: Set[int] = set()
    cpp_vehs = getattr(session, "cpp_vehicles", None) or []
    for r_idx, r_obj in enumerate(getattr(session, "cpp_routes", None) or []):
        if getattr(r_obj, "stops", None) and r_idx < len(cpp_vehs):
            active_route_pidxs.add(int(getattr(cpp_vehs[r_idx], "routing_profile_idx", 0)))

    for p_i, prof in enumerate(profiles):
        bmat = new_base_mats[p_i]
        cur_n = int(bmat.n)
        ver_stale = int(bmat.metric_version) != live_ver
        if cur_n == target_m and not ver_stale and int(new_view_mats[p_i].n) == target_m:
            continue

        is_hot = bool(has_probe and routing_engine_mod.is_profile_cached(cch_ctx, prof, False))
        is_needed = (
            force_all_profiles
            or compatible_profile_indices is None
            or (p_i in compatible_profile_indices)
            or is_hot
            or (ver_stale and p_i in active_route_pidxs)
        )
        if is_needed:
            delta_stops = [
                routing_engine_mod.MatrixStopInput(
                    float(session.loc_by_id[lid].snapped_lat),
                    float(session.loc_by_id[lid].snapped_lon),
                )
                for lid in session.active_loc_ids[cur_n:target_m]
            ]
            expanded = routing_engine_mod.expand_cch_matrix_for_profile(
                cch_ctx, snap_tree, bmat, delta_stops, prof, matrix_threads, max_snap_dist_m, False
            )
            new_base_mats[p_i] = expanded
            new_view_mats[p_i] = expanded
        else:
            new_view_mats[p_i] = _pad_profile_matrix_unreachable(routing_engine_mod, bmat, target_m)

    session.profile_base_matrices = new_base_mats
    session.profile_matrices = new_view_mats
    session.mat_res = new_view_mats[0]
    session._applied_metric_ver = live_ver


def _solve_hybrid_session(
    routing_engine_mod: Any,
    session_or_none: Optional[DispatchSession],
    cpp_vehicles: List[Any],
    cpp_orders: List[Any],
    profile_matrices: List[Any],
    mat_res: Any,
    cfg: Any,
    initial_routes: Optional[List[Any]] = None,
) -> Any:
    if len(profile_matrices) > 1 and hasattr(routing_engine_mod, "solve_pdptw_hybrid_multi"):
        return routing_engine_mod.solve_pdptw_hybrid_multi(
            cpp_vehicles, cpp_orders, profile_matrices, cfg, initial_routes
        )
    return routing_engine_mod.solve_pdptw_hybrid(
        cpp_vehicles, cpp_orders, profile_matrices[0] if profile_matrices else mat_res, cfg, initial_routes
    )


def _insert_fast_session(
    routing_engine_mod: Any,
    session: DispatchSession,
    cfg: Any,
    order_indices: List[int],
) -> Any:
    pmats = getattr(session, "profile_matrices", None) or [session.mat_res]
    if len(pmats) > 1 and hasattr(routing_engine_mod, "insert_orders_fast_multi"):
        return routing_engine_mod.insert_orders_fast_multi(
            session.cpp_vehicles, session.cpp_orders, pmats, cfg, session.cpp_routes, order_indices
        )
    return routing_engine_mod.insert_orders_fast(
        session.cpp_vehicles, session.cpp_orders, pmats[0], cfg, session.cpp_routes, order_indices
    )


def compute_frozen_prefixes(session: DispatchSession, current_time_s: float) -> None:
    """Khóa cứng các điểm đã chạy, đang chạy, và điểm nằm trong vùng cam kết 30 phút tới."""
    session.current_time_s = current_time_s
    t_freeze = current_time_s + session.freeze_horizon_s

    pinned_map: Dict[int, int] = {}
    new_routes = []
    for v_idx, r in enumerate(session.cpp_routes):
        # Đếm số điểm prefix có arrival_s <= t_freeze (đảm bảo luôn giữ monotonic với frozen_prefix_len cũ)
        f_len = int(r.frozen_prefix_len)
        while f_len < len(r.stops) and r.stops[f_len].arrival_s <= t_freeze:
            f_len += 1
        # Bảo đảm nếu delivery nằm trong f_len thì không vỡ cặp, và nếu pickup nằm trong f_len thì ghim vào xe v_idx
        for idx in range(f_len):
            st = r.stops[idx]
            st.frozen = True
            if st.is_pickup:
                pinned_map[st.order_idx] = v_idx
        r.frozen_prefix_len = f_len
        new_routes.append(r)

    session.cpp_routes = new_routes
    for co in session.cpp_orders:
        if co.order_idx in pinned_map:
            co.pinned_vehicle_idx = pinned_map[co.order_idx]
            co.must_go = True


def _build_solver_cfg(routing_engine_mod: Any, session: DispatchSession, alns_iters: int = 350, time_limit_s: float = 8.0) -> Any:
    cfg = routing_engine_mod.VrpSolverConfig()
    cfg.late_penalty_per_min = session.rules.late_penalty_per_min
    cfg.max_changes_per_vehicle = session.rules.max_changes_per_vehicle_k
    cfg.freeze_horizon_s = session.freeze_horizon_s
    cfg.current_time_s = session.current_time_s
    cfg.alns_max_iterations = alns_iters
    cfg.time_limit_s = time_limit_s
    return cfg


def plan_day_start_from_workbook(
    *,
    raw_xlsx: bytes,
    geocoder: WA5TierGeocoder,
    fleet_store: Optional[FleetTypeCatalogStore],
    routing_engine_mod: Any,
    cch_ctx: Any,
    snap_tree: Any,
    session_manager: Optional[DispatchSessionManager] = None,
    off_overrides: Optional[List[VehicleOffOverride]] = None,
    use_catalog_fleet: bool = True,
    current_time_str: str = "07:00",
    time_to_wait_min: float = 15.0,
    alns_max_iterations: int = 20000,
    time_limit_s: float = 60.0,
    num_starts: int = 4,
    max_snap_dist_m: float = 30000.0,
    matrix_threads: int = 4,
    redis_client: Any = None,
    progress_tracker: Optional[Any] = None,
    map_matrix_client: Any = None,
) -> Dict[str, Any]:
    t_plan_0 = time.perf_counter()
    if progress_tracker is not None:
        progress_tracker.set_todos(
            [
                {
                    "id": "validate_xlsx",
                    "title": "Check orders and fleet",
                    "description": "Reading your spreadsheet and checking available vehicles...",
                    "status": "in_progress",
                },
                {
                    "id": "snap_stops",
                    "title": "Match addresses to roads",
                    "description": "Finding depot and customer stops on the road map...",
                    "status": "pending",
                },
                {
                    "id": "alns_solve",
                    "title": "Assign orders to vehicles",
                    "description": "Balancing delivery windows, capacity, and driving costs.",
                    "status": "pending",
                },
                {
                    "id": "finalize_plan",
                    "title": "Save schedule and toll summary",
                    "description": "Calculating stop arrival times, bridge tolls, and fuel estimates.",
                    "status": "pending",
                },
            ],
            pct=3,
            phase="Checking orders and available vehicles...",
        )

    imp: WorkbookImportResult = import_vrp_workbook(raw_xlsx, require_order_items=True)
    if not imp.ok:
        if progress_tracker is not None:
            progress_tracker.fail("Workbook validation failed.")
        return {
            "ok": False,
            "stage": "xlsx_validation",
            "issues": [iss.dict() for iss in imp.issues],
            "summary": imp.summary,
        }

    cur_s, _, ok_t = parse_time_to_seconds(current_time_str)
    if not ok_t:
        cur_s = 25200

    t_val_ms = (time.perf_counter() - t_plan_0) * 1000.0
    t_geo_0 = time.perf_counter()
    if progress_tracker is not None:
        progress_tracker.update_todo(
            "validate_xlsx",
            status="completed",
            description=f"Checked {len(imp.orders)} orders and {len(imp.locations)} locations.",
            elapsed_ms=t_val_ms,
            pct=8,
        )
        progress_tracker.update_todo(
            "snap_stops",
            status="in_progress",
            description=f"Matching {len(imp.locations)} addresses to the Washington road map...",
            pct=9,
            phase="Matching addresses to roads...",
        )

    resolved_locs: List[GeocodedLocation] = geocoder.resolve_batch(imp.locations)
    loc_by_id: Dict[str, GeocodedLocation] = {r.location_id: r for r in resolved_locs}
    depot_loc_by_id: Dict[str, str] = {d.depot_id: d.location_id for d in imp.depots}
    default_depot_id = imp.depots[0].depot_id if imp.depots else "D1"

    fleet_summary: Dict[str, Any] = {}
    vehicles_used: List[VehicleRow] = []
    if use_catalog_fleet and fleet_store is not None and fleet_store.list_types():
        vehicles_used, fleet_summary = fleet_store.expand_daily_fleet(
            off_overrides=off_overrides,
            fallback_depot_id=default_depot_id,
        )
    elif imp.vehicles:
        vehicles_used = list(imp.vehicles)
        fleet_summary = {
            "total_owned": len(vehicles_used),
            "total_off": 0,
            "total_active": len(vehicles_used),
            "source": "xlsx_vehicles_sheet",
        }
    else:
        if progress_tracker is not None:
            progress_tracker.fail("No active vehicle types available.")
        return {
            "ok": False,
            "stage": "fleet_catalog",
            "issues": [{
                "sheet": "FleetCatalog",
                "error_code": "NO_VEHICLES_AVAILABLE",
                "message": "Chưa có danh mục loại xe nào. Vui lòng Import Trucks trước khi Run Planning.",
            }],
            "summary": imp.summary,
        }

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
        if progress_tracker is not None:
            progress_tracker.fail("No valid geocoded stops found.")
        return {
            "ok": False,
            "stage": "geocoding",
            "detail": "Không có địa điểm hợp lệ nào để dựng ma trận đường.",
            "unassigned": pre_rejected_orders,
        }

    t_geo_ms = (time.perf_counter() - t_geo_0) * 1000.0
    if progress_tracker is not None:
        # Dựng danh sách todo động cho từng hồ sơ xe riêng biệt trước khi bước vào tính ma trận
        use_gen = (
            not bool(getattr(imp.rules, "legacy_cost_mode", False))
            and (
                (cch_ctx is None and map_matrix_client is not None)
                or (
                    bool(getattr(cch_ctx, "has_arc_restrictions", False))
                    and hasattr(routing_engine_mod, "compute_cch_matrix_for_profile")
                )
            )
        )
        fuel_p = float(getattr(imp.rules, "fuel_price_per_l_usd", 1.15))
        map_todos: List[Dict[str, Any]] = []
        if use_gen and vehicles_used:
            seen_sigs: Dict[Tuple[Any, ...], int] = {}
            p_names: List[List[str]] = []
            p_counts: List[int] = []
            pay_m = str(getattr(imp.rules, "toll_payment_method", "good_to_go"))
            t_sched_probe = WsdotTollSchedule()
            toll_when_probe = anchor_toll_datetime(float(cur_s))
            has_probe = (cch_ctx is not None) and hasattr(routing_engine_mod, "is_profile_cached")
            p_sample_vehs: List[VehicleRow] = []
            for v in vehicles_used:
                sg = profile_signature_for_vehicle(v, fuel_price_per_l_usd=fuel_p)
                btid = v.vehicle_id.rsplit("_", 1)[0] if "_" in v.vehicle_id else v.vehicle_id
                if sg not in seen_sigs:
                    seen_sigs[sg] = len(p_names)
                    p_names.append([])
                    p_counts.append(0)
                    p_sample_vehs.append(v)
                pi_tmp = seen_sigs[sg]
                p_counts[pi_tmp] += 1
                if btid not in p_names[pi_tmp]:
                    p_names[pi_tmp].append(btid)
            for pi_tmp, names in enumerate(p_names):
                lbl = " / ".join(names[:2]) or f"PROFILE_{pi_tmp + 1}"
                if len(names) > 2:
                    lbl += f" (+{len(names) - 2})"
                uc = p_counts[pi_tmp]
                v_word = "vehicle" if uc == 1 else "vehicles"
                cached_now = False
                if has_probe:
                    sv = p_sample_vehs[pi_tmp]
                    defs_p = infer_vehicle_defaults(sv.cap_weight_kg, sv.features)
                    emp_p = float(sv.empty_weight_kg if sv.empty_weight_kg is not None else defs_p["empty_weight_kg"])
                    gr_p = float(sv.max_gross_weight_kg if sv.max_gross_weight_kg is not None else (emp_p + sv.cap_weight_kg))
                    probe_prof = build_cpp_routing_profile(
                        routing_engine_mod,
                        t_sched_probe,
                        height_m=float(sv.height_m if sv.height_m is not None else defs_p["height_m"]),
                        gross_weight_kg=gr_p,
                        length_m=float(sv.length_m if sv.length_m is not None else defs_p["length_m"]),
                        axles=int(sv.axles if sv.axles is not None else defs_p["axles"]),
                        is_hgv=bool(defs_p["is_hgv"] or gr_p > 3500.0),
                        is_hazmat=bool(defs_p["is_hazmat"] or ("hazmat" in [f.lower() for f in sv.features])),
                        avoid_tolls=not bool(getattr(sv, "allow_tolls", True)),
                        cost_per_hour_usd=float(sv.cost_per_hour),
                        empty_fuel_l_per_km=float(sv.empty_fuel_l_per_km if sv.empty_fuel_l_per_km is not None else defs_p["empty_fuel_l_per_km"]),
                        fuel_price_per_l_usd=fuel_p,
                        wear_cost_per_km_usd=float(defs_p["wear_cost_per_km_usd"]),
                        payment_method=pay_m,
                        when=toll_when_probe,
                        profile_id=pi_tmp,
                    )
                    cached_now = bool(routing_engine_mod.is_profile_cached(cch_ctx, probe_prof, False))
                map_todos.append({
                    "id": f"map_prof_{pi_tmp}",
                    "title": f"Calculate travel times · {lbl}" if cached_now else f"Set up road rules · {lbl}",
                    "description": (
                        f"{uc} {v_word} · Road rules already in memory."
                        if cached_now
                        else f"{uc} {v_word} · Waiting to check height, weight, and toll rules."
                    ),
                    "cache_hit": cached_now,
                    "status": "pending",
                })
        else:
            map_todos.append({
                "id": "map_base",
                "title": "Calculate driving times",
                "description": f"Queued for {len(active_loc_ids)} stops.",
                "status": "pending",
            })

        progress_tracker.set_todos(
            [
                {
                    "id": "validate_xlsx",
                    "title": "Check orders and fleet",
                    "description": f"{len(valid_orders)} valid orders, {len(vehicles_used)} vehicles available.",
                    "status": "completed",
                    "elapsed_ms": round(t_val_ms, 1),
                },
                {
                    "id": "snap_stops",
                    "title": f"Match {len(active_loc_ids)} stops to roads",
                    "description": f"Matched {len(active_loc_ids)} depots and customer stops.",
                    "status": "completed",
                    "elapsed_ms": round(t_geo_ms, 1),
                },
                *map_todos,
                {
                    "id": "alns_solve",
                    "title": f"Assign orders across {len(vehicles_used)} vehicles",
                    "description": f"Up to {time_limit_s:.0f}s to balance delivery windows, capacity, and driving costs.",
                    "status": "pending",
                },
                {
                    "id": "finalize_plan",
                    "title": "Save schedule and toll summary",
                    "description": "Calculating stop arrival times, bridge tolls, and fuel estimates.",
                    "status": "pending",
                },
            ],
            pct=15,
            phase="Calculating vehicle travel times...",
        )

    stops_in = [
        (
            routing_engine_mod.MatrixStopInput(
                float(loc_by_id[lid].snapped_lat),
                float(loc_by_id[lid].snapped_lon),
            )
            if hasattr(routing_engine_mod, "MatrixStopInput")
            else SimpleNamespace(
                lat=float(loc_by_id[lid].snapped_lat),
                lon=float(loc_by_id[lid].snapped_lon),
            )
        )
        for lid in active_loc_ids
    ]
    profile_matrices, routing_profiles, veh_pidx = _compute_profile_matrices(
        routing_engine_mod, cch_ctx, snap_tree, stops_in, vehicles_used, imp.rules,
        matrix_threads, max_snap_dist_m,
        progress_tracker=progress_tracker,
        solver_budget_s=float(time_limit_s),
        shift_time_s=float(cur_s),
        map_matrix_client=map_matrix_client,
    )
    mat_res = profile_matrices[0]

    tag_map = _build_feature_bitmask_map(valid_orders, vehicles_used)
    type_group_map: Dict[Tuple[str, str, int, int], int] = {}
    legacy_mode = bool(getattr(imp.rules, "legacy_cost_mode", False))
    fuel_price = float(getattr(imp.rules, "fuel_price_per_l_usd", 1.15))

    cpp_vehicles = []
    for idx, v in enumerate(vehicles_used):
        dlid = depot_loc_by_id.get(v.depot_id, active_loc_ids[0])
        dep_mat_idx = loc_to_mat_idx.get(dlid, 0)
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
        cv.cost_per_hour = v.cost_per_hour
        cv.max_distance_km = float(v.max_distance_km) if v.max_distance_km is not None else 1e9
        cv.routing_profile_idx = veh_pidx[idx] if idx < len(veh_pidx) else 0
        if legacy_mode:
            cv.cost_per_km = v.cost_per_km
            cv.fuel_price_per_l_usd = 0.0
        else:
            defaults = infer_vehicle_defaults(v.cap_weight_kg, v.features)
            cv.cost_per_km = float(defaults["wear_cost_per_km_usd"])
            cv.fuel_price_per_l_usd = fuel_price
            cv.empty_fuel_l_per_km = float(v.empty_fuel_l_per_km if v.empty_fuel_l_per_km is not None else defaults["empty_fuel_l_per_km"])
            cv.load_fuel_l_per_ton_km = float(v.load_fuel_l_per_ton_km if v.load_fuel_l_per_ton_km is not None else defaults["load_fuel_l_per_ton_km"])
            cv.reefer_cost_per_hour = float(getattr(v, "reefer_cost_per_hour", 0.0))
        cpp_vehicles.append(cv)

    cpp_orders = []
    for idx, o in enumerate(valid_orders):
        co = _build_cpp_order(routing_engine_mod, idx, o, loc_to_mat_idx, tag_map)
        cpp_orders.append(co)

    cfg = routing_engine_mod.VrpSolverConfig()
    cfg.late_penalty_per_min = imp.rules.late_penalty_per_min
    cfg.max_changes_per_vehicle = imp.rules.max_changes_per_vehicle_k
    cfg.freeze_horizon_s = float(imp.rules.freeze_horizon_min * 60.0)
    cfg.current_time_s = float(cur_s)
    cfg.alns_max_iterations = alns_max_iterations
    cfg.time_limit_s = time_limit_s
    cfg.num_starts = max(1, int(num_starts))

    if progress_tracker is not None:
        with progress_tracker.track_solver_budget(
            todo_id="alns_solve",
            start_pct=56,
            end_pct=93,
            budget_s=float(time_limit_s),
            num_orders=len(cpp_orders),
            num_vehicles=len(cpp_vehicles),
        ):
            sol = _solve_hybrid_session(routing_engine_mod, None, cpp_vehicles, cpp_orders, profile_matrices, mat_res, cfg, None)
        used_cnt = sum(1 for r in sol.routes if r.stops)
        served_cnt = sum(1 for r in sol.routes for s in r.stops if s.is_pickup)
        progress_tracker.update_todo(
            "alns_solve",
            status="completed",
            description=(
                f"Assigned {served_cnt} of {len(cpp_orders)} orders across {used_cnt} {'vehicle' if used_cnt == 1 else 'vehicles'} in "
                f"{float(sol.solve_ms)/1000.0:.1f}s."
            ),
            elapsed_ms=float(sol.solve_ms),
            pct=95,
            eta_s=0.3,
        )
        progress_tracker.update_todo(
            "finalize_plan",
            status="in_progress",
            description="Calculating stop arrival times, bridge tolls, and fuel estimates...",
            pct=96,
            phase="Saving schedule and toll estimates...",
        )
    else:
        sol = _solve_hybrid_session(routing_engine_mod, None, cpp_vehicles, cpp_orders, profile_matrices, mat_res, cfg, None)

    sess = DispatchSession(
        session_id=uuid.uuid4().hex[:12],
        current_time_s=float(cur_s),
        time_to_wait_s=float(time_to_wait_min * 60.0),
        freeze_horizon_s=float(imp.rules.freeze_horizon_min * 60.0),
        depots=imp.depots,
        depot_loc_by_id=depot_loc_by_id,
        vehicles=vehicles_used,
        orders=valid_orders,
        order_items=imp.order_items,
        rules=imp.rules,
        loc_by_id=loc_by_id,
        active_loc_ids=active_loc_ids,
        loc_to_mat_idx=loc_to_mat_idx,
        tag_map=tag_map,
        type_group_map=type_group_map,
        mat_res=mat_res,
        cpp_vehicles=cpp_vehicles,
        cpp_orders=cpp_orders,
        cpp_routes=list(sol.routes),
        last_solution=sol,
        profile_matrices=profile_matrices,
        profile_base_matrices=list(profile_matrices),
        routing_profiles=routing_profiles,
        baseline_dry_time_s={
            vehicles_used[i].vehicle_id: float(r.total_time_s)
            for i, r in enumerate(sol.routes) if r.stops
        },
        fleet_summary=fleet_summary,
        rejected_orders=pre_rejected_orders,
        order_id_set={o.order_id.strip().upper() for o in valid_orders},
    )

    # Nếu đầu ngày đã có đơn rớt: chỉ REJECTED cứng khi không có xe phù hợp / vượt tải max / bất khả kháng;
    # mọi trường hợp thiếu xe hoặc hết ca/kẹt lịch đều đưa vào DEFERRED với TTL.
    ttw_s = sess.time_to_wait_s
    for u in sol.unassigned:
        rc = u.reason_code()
        ord_obj = valid_orders[u.order_idx]
        fits_any_cap = any(
            ord_obj.weight_kg <= v.cap_weight_kg + 1e-6 and ord_obj.volume_m3 <= v.cap_volume_m3 + 1e-6
            for v in vehicles_used
        )
        hard_reject = (
            rc in ("NO_COMPATIBLE_VEHICLE", "UNREACHABLE_PAIR")
            or (rc == "CAPACITY_EXCEEDED" and not fits_any_cap)
        )
        if not hard_reject:
            est_rev = max(float(ord_obj.penalty_unserved) * 0.4, float(ord_obj.weight_kg) * 0.5, 25.0)
            sess.deferred_queue.push(
                DeferredOrderEntry(
                    order=ord_obj,
                    reason_code=rc,
                    detail=u.detail,
                    created_at_s=float(cur_s),
                    next_retry_at_s=float(cur_s) + ttw_s,
                    ttl_remaining=5,
                    max_ttl=5,
                    carryover_days=0,
                    expected_revenue=est_rev,
                )
            )

    if session_manager is not None:
        session_manager.create_session(sess, redis_client=redis_client)

    publish_active_corridor_cells(redis_client, session=sess, session_manager=session_manager)

    out_payload = _serialize_routes_and_summary(sess, sol, pre_rejected_orders)
    if progress_tracker is not None:
        progress_tracker.update_todo(
            "finalize_plan",
            status="completed",
            description=f"Ready to dispatch · {out_payload['summary']['served_orders']} orders scheduled.",
            pct=100,
            eta_s=0.0,
        )
        progress_tracker.complete("Schedule ready for dispatch.")
    return out_payload


def _resolve_order_stop(
    *,
    session: DispatchSession,
    geocoder: WA5TierGeocoder,
    location_id: str,
    raw_address: str,
    lat: Optional[float],
    lon: Optional[float],
    new_stops_to_append: List[Tuple[str, float, float]],
) -> Tuple[Optional[str], Optional[str]]:
    lid = (location_id or "").strip()
    if lid and lid in session.loc_by_id:
        gl = session.loc_by_id[lid]
        if gl.rejected or gl.snapped_lat is None or gl.snapped_lon is None:
            return None, gl.reject_reason or "GEOCODING_REJECTED"
        if lid not in session.loc_to_mat_idx:
            new_stops_to_append.append((lid, float(gl.snapped_lat), float(gl.snapped_lon)))
        return lid, None

    vr = verify_and_resolve_address(
        raw_address=raw_address,
        location_id=lid,
        lat=lat,
        lon=lon,
        geocoder=geocoder,
        persist_confirmed=False,
    )
    res = vr["resolved"]
    gl = GeocodedLocation(**res)
    if gl.rejected or gl.snapped_lat is None or gl.snapped_lon is None:
        return None, gl.reject_reason or "ADDRESS_VERIFY_FAILED"
    session.loc_by_id[gl.location_id] = gl
    if gl.location_id not in session.loc_to_mat_idx:
        new_stops_to_append.append((gl.location_id, float(gl.snapped_lat), float(gl.snapped_lon)))
    return gl.location_id, None


def add_order_to_session(
    *,
    session: DispatchSession,
    geocoder: WA5TierGeocoder,
    routing_engine_mod: Any,
    cch_ctx: Any,
    snap_tree: Any,
    order_payload: Dict[str, Any],
    current_time_str: Optional[str] = None,
    matrix_threads: int = 4,
    max_snap_dist_m: float = 30000.0,
    map_matrix_client: Any = None,
    redis_client: Any = None,
    session_manager: Optional[DispatchSessionManager] = None,
) -> Dict[str, Any]:
    """Thêm đơn mới trong ngày -> Verify 2 lớp -> Expand CCH Matrix (N+m) -> Insert tức thì hoặc đưa vào DEFERRED / REJECTED."""
    if current_time_str:
        cur_s, _, ok_t = parse_time_to_seconds(current_time_str)
        if ok_t:
            session.current_time_s = float(cur_s)

    p_obj = order_payload.get("pickup") or {}
    d_obj = order_payload.get("delivery") or {}
    new_stops: List[Tuple[str, float, float]] = []
    p_lid, p_err = _resolve_order_stop(
        session=session,
        geocoder=geocoder,
        location_id=order_payload.get("pickup_location_id") or p_obj.get("location_id", ""),
        raw_address=order_payload.get("pickup_address") or p_obj.get("raw_address", ""),
        lat=order_payload.get("pickup_lat") if order_payload.get("pickup_lat") is not None else p_obj.get("lat"),
        lon=order_payload.get("pickup_lon") if order_payload.get("pickup_lon") is not None else p_obj.get("lon"),
        new_stops_to_append=new_stops,
    )
    d_lid, d_err = _resolve_order_stop(
        session=session,
        geocoder=geocoder,
        location_id=order_payload.get("delivery_location_id") or d_obj.get("location_id", ""),
        raw_address=order_payload.get("delivery_address") or d_obj.get("raw_address", ""),
        lat=order_payload.get("delivery_lat") if order_payload.get("delivery_lat") is not None else d_obj.get("lat"),
        lon=order_payload.get("delivery_lon") if order_payload.get("delivery_lon") is not None else d_obj.get("lon"),
        new_stops_to_append=new_stops,
    )

    oid = (order_payload.get("order_id") or f"DYN_{len(session.orders) + 1:03d}").strip()
    oid_key = oid.upper()
    if oid_key in session.order_id_set:
        return {
            "ok": True,
            "decision": "REJECTED",
            "order_id": oid,
            "reason_code": "DUPLICATE_ORDER_ID",
            "plan": _serialize_routes_and_summary(session, session.last_solution),
        }
    if p_err or d_err or not p_lid or not d_lid:
        reason = p_err or d_err or "GEOCODING_REJECTED"
        rej = {"order_id": oid, "reason_code": reason, "detail": f"Pickup={p_err}, Delivery={d_err}"}
        session.rejected_orders.append(rej)
        return {"ok": True, "decision": "REJECTED", "order_id": oid, "reason_code": reason, "plan": _serialize_routes_and_summary(session, session.last_solution)}

    tw_p = (order_payload.get("tw_pickup") or "").split("-")
    tw_d = (order_payload.get("tw_delivery") or "").split("-")
    p_start_in = order_payload.get("pickup_tw_start") or (tw_p[0].strip() if len(tw_p) == 2 else "07:00")
    p_end_in = order_payload.get("pickup_tw_end") or (tw_p[1].strip() if len(tw_p) == 2 else "19:00")
    d_start_in = order_payload.get("delivery_tw_start") or (tw_d[0].strip() if len(tw_d) == 2 else "07:00")
    d_end_in = order_payload.get("delivery_tw_end") or (tw_d[1].strip() if len(tw_d) == 2 else "20:00")

    ps_s, ps_str, _ = parse_time_to_seconds(p_start_in)
    pe_s, pe_str, _ = parse_time_to_seconds(p_end_in)
    ds_s, ds_str, _ = parse_time_to_seconds(d_start_in)
    de_s, de_str, _ = parse_time_to_seconds(d_end_in)
    req_feats = [f.strip().lower() for f in (order_payload.get("required_features") or []) if f.strip()]

    new_order = OrderRow(
        order_id=oid,
        pickup_location_id=p_lid,
        delivery_location_id=d_lid,
        weight_kg=float(order_payload.get("weight_kg", 10.0)),
        volume_m3=float(order_payload.get("volume_m3", 0.1)),
        pallets=float(order_payload.get("pallets", 0.0)),
        units=float(order_payload.get("units", 1.0)),
        pickup_tw_start=ps_str, pickup_tw_end=pe_str,
        delivery_tw_start=ds_str, delivery_tw_end=de_str,
        pickup_tw_start_s=ps_s, pickup_tw_end_s=pe_s,
        delivery_tw_start_s=ds_s, delivery_tw_end_s=de_s,
        service_pickup_min=float(order_payload.get("service_pickup_min", 10.0)),
        service_delivery_min=float(order_payload.get("service_delivery_min", 10.0)),
        required_features=req_feats,
        priority=int(order_payload.get("priority", 1)),
        penalty_unserved=float(order_payload.get("penalty_unserved", 600.0)),
    )

    # Kiểm tra bất khả thi cứng trước khi gọi solver
    if de_s < ps_s or pe_s < ps_s or de_s < ds_s:
        rej = {"order_id": oid, "reason_code": "INFEASIBLE_TIME_WINDOW", "detail": "Khung giờ giao/lấy tự mâu thuẫn."}
        session.rejected_orders.append(rej)
        return {"ok": True, "decision": "REJECTED", "order_id": oid, "reason_code": "INFEASIBLE_TIME_WINDOW", "plan": _serialize_routes_and_summary(session, session.last_solution)}

    # Cập nhật tag_map nếu xuất hiện feature mới chưa có trong đội xe
    for f in req_feats:
        if f not in session.tag_map and len(session.tag_map) < 63:
            session.tag_map[f] = 1 << len(session.tag_map)
    req_mask = _mask_for(req_feats, session.tag_map)

    has_compat_veh = any((req_mask & cv.features_mask) == req_mask for cv in session.cpp_vehicles)
    if not has_compat_veh:
        rej = {"order_id": oid, "reason_code": "NO_COMPATIBLE_VEHICLE", "detail": f"Không có xe nào đáp ứng tính năng {req_feats}."}
        session.rejected_orders.append(rej)
        return {"ok": True, "decision": "REJECTED", "order_id": oid, "reason_code": "NO_COMPATIBLE_VEHICLE", "plan": _serialize_routes_and_summary(session, session.last_solution)}

    # Mở rộng ma trận CCH (N+m)x(N+m) chỉ với điểm mới (dùng in-RAM compact metric + vết cây khử)
    if new_stops:
        for lid, _la, _lo in new_stops:
            if lid not in session.loc_to_mat_idx:
                session.loc_to_mat_idx[lid] = len(session.active_loc_ids)
                session.active_loc_ids.append(lid)

    compat_pidxs: Set[int] = {
        int(getattr(cv, "routing_profile_idx", 0))
        for cv in session.cpp_vehicles
        if (req_mask & cv.features_mask) == req_mask
        and new_order.weight_kg <= cv.cap[0] + 1e-6
        and new_order.volume_m3 <= cv.cap[1] + 1e-6
        and new_order.pallets <= cv.cap[2] + 1e-6
        and new_order.units <= cv.cap[3] + 1e-6
    }
    if not compat_pidxs:
        compat_pidxs = {int(getattr(cv, "routing_profile_idx", 0)) for cv in session.cpp_vehicles if (req_mask & cv.features_mask) == req_mask}

    _expand_or_sync_session_profile_matrices(
        session=session,
        routing_engine_mod=routing_engine_mod,
        cch_ctx=cch_ctx,
        snap_tree=snap_tree,
        matrix_threads=matrix_threads,
        max_snap_dist_m=max_snap_dist_m,
        compatible_profile_indices=compat_pidxs,
        force_all_profiles=False,
        map_matrix_client=map_matrix_client,
    )

    new_idx = len(session.orders)
    session.orders.append(new_order)
    session.order_id_set.add(oid.upper())

    co = routing_engine_mod.VrpOrder()
    co.order_idx = new_idx
    co.order_id = oid
    co.pickup_matrix_idx = session.loc_to_mat_idx[p_lid]
    co.delivery_matrix_idx = session.loc_to_mat_idx[d_lid]
    co.load = [new_order.weight_kg, new_order.volume_m3, new_order.pallets, new_order.units]
    co.pickup_tw_start_s = float(ps_s)
    co.pickup_tw_end_s = float(pe_s)
    co.delivery_tw_start_s = float(ds_s)
    co.delivery_tw_end_s = float(de_s)
    co.service_pickup_s = float(new_order.service_pickup_min * 60.0)
    co.service_delivery_s = float(new_order.service_delivery_min * 60.0)
    co.required_features_mask = req_mask
    co.priority = new_order.priority
    co.penalty_unserved = new_order.penalty_unserved
    co.must_go = False
    co.pinned_vehicle_idx = -1
    co.pickup_dock_fee_usd = float(order_payload.get("pickup_dock_fee_usd", 0.0))
    co.delivery_dock_fee_usd = float(order_payload.get("delivery_dock_fee_usd", 0.0))
    co.handling_fee_usd = float(order_payload.get("handling_fee_usd", 0.0))
    session.cpp_orders.append(co)

    # Nghiệp vụ trong ngày: đơn thường đẩy sang Next-Day Backlog, chỉ đơn Urgent/Express mới chèn ngay
    is_urgent = bool(order_payload.get("is_urgent", True))
    express_fee_raw = order_payload.get("express_fee")
    express_fee = float(express_fee_raw) if express_fee_raw is not None else None

    if not is_urgent:
        session.deferred_queue.append(
            DeferredOrderEntry(
                order=new_order,
                reason_code="STANDARD_DEFERRED_TO_NEXT_DAY",
                detail="Đơn thường trong ngày mặc định chuyển sang Next-Day Backlog để giữ ổn định lộ trình.",
                created_at_s=session.current_time_s,
                next_retry_at_s=session.current_time_s + session.time_to_wait_s,
                retry_count=0,
            )
        )
        return {
            "ok": True,
            "decision": "DEFERRED",
            "order_id": oid,
            "reason_code": "STANDARD_DEFERRED_TO_NEXT_DAY",
            "plan": _serialize_routes_and_summary(session, session.last_solution),
        }

    # Khóa cam kết 30 phút trước khi chèn
    compute_frozen_prefixes(session, session.current_time_s)
    prev_routes_cost = sum(float(r.route_cost) for r in session.cpp_routes)
    cfg = _build_solver_cfg(routing_engine_mod, session, alns_iters=0, time_limit_s=1.0)
    sol = _insert_fast_session(routing_engine_mod, session, cfg, [new_idx])

    if len(sol.unassigned) == 0:
        new_routes_cost = sum(float(r.route_cost) for r in sol.routes)
        marginal_cost = round(new_routes_cost - prev_routes_cost, 2)
        if express_fee is not None and marginal_cost > express_fee + 1e-6:
            session.deferred_queue.append(
                DeferredOrderEntry(
                    order=new_order,
                    reason_code="MARGINAL_COST_EXCEEDS_EXPRESS_FEE",
                    detail=f"Chi phí biên chèn ngay ({marginal_cost:.2f}) vượt phụ phí Express ({express_fee:.2f}).",
                    created_at_s=session.current_time_s,
                    next_retry_at_s=session.current_time_s + session.time_to_wait_s,
                    retry_count=0,
                )
            )
            return {
                "ok": True,
                "decision": "DEFERRED",
                "order_id": oid,
                "reason_code": "MARGINAL_COST_EXCEEDS_EXPRESS_FEE",
                "marginal_cost": marginal_cost,
                "express_fee": express_fee,
                "plan": _serialize_routes_and_summary(session, session.last_solution),
            }

        session.cpp_routes = list(sol.routes)
        session.last_solution = sol
        publish_active_corridor_cells(redis_client, session=session, session_manager=session_manager)
        return {
            "ok": True,
            "decision": "ACCEPTED",
            "order_id": oid,
            "marginal_cost": marginal_cost,
            "plan": _serialize_routes_and_summary(session, sol),
        }

    u = sol.unassigned[0]
    rc = u.reason_code()
    if rc == "UNREACHABLE_PAIR":
        session.rejected_orders.append({"order_id": oid, "reason_code": rc, "detail": u.detail})
        return {"ok": True, "decision": "REJECTED", "order_id": oid, "reason_code": rc, "plan": _serialize_routes_and_summary(session, session.last_solution)}

    # Tạm thời không chèn được -> đưa vào CUỐI danh sách DEFERRED với time_to_wait
    session.deferred_queue.append(
        DeferredOrderEntry(
            order=new_order,
            reason_code=rc,
            detail=u.detail,
            created_at_s=session.current_time_s,
            next_retry_at_s=session.current_time_s + session.time_to_wait_s,
            retry_count=0,
        )
    )
    return {
        "ok": True,
        "decision": "DEFERRED",
        "order_id": oid,
        "reason_code": rc,
        "next_retry_at": _sec_to_hhmm(session.current_time_s + session.time_to_wait_s),
        "plan": _serialize_routes_and_summary(session, session.last_solution),
    }


def retry_due_deferred(
    *,
    session: DispatchSession,
    routing_engine_mod: Any,
    current_time_str: Optional[str] = None,
    force_all: bool = False,
    max_loss_cap: float = 100.0,
    cch_ctx: Any = None,
    snap_tree: Any = None,
    matrix_threads: int = 4,
    max_snap_dist_m: float = 30000.0,
    map_matrix_client: Any = None,
) -> Dict[str, Any]:
    """Truy vấn Bucketed Min-Heap theo TTL tăng dần: ưu tiên đơn sắp hết TTL + áp dụng ngưỡng bù lỗ."""
    if current_time_str:
        cur_s, _, ok_t = parse_time_to_seconds(current_time_str)
        if ok_t:
            session.current_time_s = float(cur_s)

    compute_frozen_prefixes(session, session.current_time_s)
    oid_to_idx = {o.order_id: i for i, o in enumerate(session.orders)}

    due = session.deferred_queue.pop_due(session.current_time_s, force_all=force_all)
    if due and ((cch_ctx is not None and snap_tree is not None) or map_matrix_client is not None):
        due_pidxs: Set[int] = set()
        for ent in due:
            req_m = _mask_for(ent.order.required_features, session.tag_map)
            for cv in session.cpp_vehicles:
                if (req_m & cv.features_mask) == req_m:
                    due_pidxs.add(int(getattr(cv, "routing_profile_idx", 0)))
        if due_pidxs:
            _expand_or_sync_session_profile_matrices(
                session=session,
                routing_engine_mod=routing_engine_mod,
                cch_ctx=cch_ctx,
                snap_tree=snap_tree,
                matrix_threads=matrix_threads,
                max_snap_dist_m=max_snap_dist_m,
                compatible_profile_indices=due_pidxs,
                force_all_profiles=False,
                map_matrix_client=map_matrix_client,
            )

    accepted_ids: List[str] = []
    still_deferred: List[DeferredOrderEntry] = []
    cfg = _build_solver_cfg(routing_engine_mod, session, alns_iters=0, time_limit_s=1.0)

    for ent in due:
        oidx = oid_to_idx.get(ent.order.order_id)
        if oidx is None:
            continue

        # Khi TTL <= 1: tự động leo thang must_go + penalty để ưu tiên giữ khách
        if ent.ttl_remaining <= 1:
            esc_factor = 1.0 + ((ent.max_ttl - ent.ttl_remaining) / float(max(1, ent.max_ttl))) * 2.0
            session.cpp_orders[oidx].must_go = True
            session.cpp_orders[oidx].penalty_unserved = float(ent.order.penalty_unserved) * esc_factor

        prev_cost = sum(float(r.route_cost) for r in session.cpp_routes)
        sol = _insert_fast_session(routing_engine_mod, session, cfg, [oidx])
        if len(sol.unassigned) == 0:
            new_cost = sum(float(r.route_cost) for r in sol.routes)
            marginal_cost = new_cost - prev_cost
            rev = ent.expected_revenue if ent.expected_revenue > 0 else max(float(ent.order.penalty_unserved) * 0.4, float(ent.order.weight_kg) * 0.5, 25.0)
            loss_pct = 0.25 if ent.ttl_remaining <= 0 else (0.15 if ent.ttl_remaining == 1 else 0.0)
            max_allowed = rev + min(rev * loss_pct, max_loss_cap)

            if ent.ttl_remaining <= 1 or marginal_cost <= max_allowed + 1e-6:
                session.cpp_routes = list(sol.routes)
                session.last_solution = sol
                accepted_ids.append(ent.order.order_id)
                continue

        ent.retry_count += 1
        ent.ttl_remaining = max(0, ent.ttl_remaining - 1)
        ent.next_retry_at_s = session.current_time_s + session.time_to_wait_s
        if len(sol.unassigned) > 0:
            ent.reason_code = sol.unassigned[0].reason_code()
        still_deferred.append(ent)
        session.deferred_queue.push(ent)

    return {
        "ok": True,
        "retried_count": len(due),
        "accepted_ids": accepted_ids,
        "requeued_to_tail": [e.order.order_id for e in still_deferred],
        "plan": _serialize_routes_and_summary(session, session.last_solution),
    }


def sync_session_metric_and_check_drift(
    *,
    session: DispatchSession,
    routing_engine_mod: Any,
    cch_ctx: Any,
    snap_tree: Any,
    weather_engine: Any = None,
    weather_grid: Any = None,
    max_snap_dist_m: float = 30000.0,
    matrix_threads: int = 4,
    redis_client: Any = None,
    allow_cch_customize: bool = True,
    map_matrix_client: Any = None,
) -> Dict[str, Any]:
    """
    Phase 7 Stage 3: Đồng bộ ma trận phiên khi `cch_ctx.metric_version()` toàn cục đổi
    (CCH đã được `Phase7WeatherService` cập nhật tập trung 1 lần cho toàn server — không tự gọi
    `apply_weather_grid_overrides`, không đọc bảng Phase 5, không co giãn phần dư theo điểm dừng).
    """
    if (cch_ctx is None or snap_tree is None) and map_matrix_client is None:
        return {
            "metric_changed": False,
            "metric_version": int(session.mat_res.metric_version),
            "max_eta_drift_min": 0.0,
            "tw_violations": 0,
            "needs_early_reopt": False,
            "cch_customized": False,
            "per_vehicle_impact": {},
            "impacted_vehicle_ids": [],
        }

    if cch_ctx is None and map_matrix_client is not None:
        health_info = map_matrix_client.health() or {}
        live_ver = int(health_info.get("metric_version", 0))
    else:
        live_ver = int(cch_ctx.metric_version())
    sess_ver = int(getattr(session, "_applied_metric_ver", session.mat_res.metric_version))
    force_admin_loc = bool(getattr(session, "_force_admin_loc_sync", False))
    if live_ver == sess_ver and not force_admin_loc:
        return {
            "metric_changed": False,
            "metric_version": sess_ver,
            "max_eta_drift_min": 0.0,
            "tw_violations": 0,
            "needs_early_reopt": False,
            "cch_customized": False,
            "per_vehicle_impact": dict(getattr(session, "last_per_vehicle_impact", {})),
            "impacted_vehicle_ids": [],
        }

    session._force_admin_loc_sync = False
    cch_customized = bool(live_ver != sess_ver)

    stops_in = [
        (
            routing_engine_mod.MatrixStopInput(
                float(session.loc_by_id[lid].snapped_lat),
                float(session.loc_by_id[lid].snapped_lon),
            )
            if hasattr(routing_engine_mod, "MatrixStopInput")
            else SimpleNamespace(
                lat=float(session.loc_by_id[lid].snapped_lat),
                lon=float(session.loc_by_id[lid].snapped_lon),
            )
        )
        for lid in session.active_loc_ids
    ]
    new_pmats, new_profs, _ = _compute_profile_matrices(
        routing_engine_mod, cch_ctx, snap_tree, stops_in,
        getattr(session, "vehicles", []), getattr(session, "rules", None),
        matrix_threads, max_snap_dist_m,
        shift_time_s=float(getattr(session, "current_time_s", 25200.0)),
        map_matrix_client=map_matrix_client,
    )
    new_mat = new_pmats[0]
    if cch_ctx is None and int(getattr(new_mat, "metric_version", 0)) > 0:
        live_ver = int(new_mat.metric_version)
        cch_customized = bool(live_ver != sess_ver)
    session.profile_matrices = new_pmats
    session.profile_base_matrices = list(new_pmats)
    if new_profs:
        session.routing_profiles = new_profs
    if cch_customized:
        session.weather_cch_updates = int(getattr(session, "weather_cch_updates", 0)) + 1
    n = int(new_mat.n)

    # Chỉ áp dụng khi admin gọi công cụ test thủ công `apply-speed-multipliers` với `location_multipliers`
    admin_loc = getattr(session, "admin_location_multipliers", None) or {}
    if admin_loc:
        loc_ratios = []
        any_loc = False
        for lid in session.active_loc_ids:
            sp = max(0.2, min(1.5, float(admin_loc.get(lid, 1.0))))
            r = max(0.2, min(5.0, 1.0 / sp))
            if abs(r - 1.0) > 1e-4:
                any_loc = True
            loc_ratios.append(r)
        if any_loc:
            for pm in new_pmats:
                scaled_times = list(pm.time_s)
                for i in range(n):
                    mi = loc_ratios[i]
                    for j in range(n):
                        m_avg = 0.5 * (mi + loc_ratios[j])
                        if abs(m_avg - 1.0) > 1e-4:
                            scaled_times[i * n + j] = scaled_times[i * n + j] * m_avg
                pm.time_s = scaled_times

    # Đo Per-Vehicle Impact trực tiếp từ new_mat.time_s
    old_mat = session.mat_res
    n_old = int(old_mat.n) if old_mat is not None else 0
    max_drift_s = 0.0
    tw_violations = 0
    per_vehicle_impact: Dict[str, Dict[str, Any]] = {}
    impacted_vids: List[str] = []

    for v_idx, rt in enumerate(session.cpp_routes):
        if not rt.stops:
            continue
        veh = session.vehicles[v_idx]
        vid = veh.vehicle_id
        dep_mat = session.cpp_vehicles[v_idx].depot_matrix_idx
        first_mat = int(rt.stops[0].matrix_idx)
        old_tt_0 = (
            float(old_mat.time_s[dep_mat * n_old + first_mat])
            if (old_mat is not None and 0 <= dep_mat < n_old and 0 <= first_mat < n_old)
            else 0.0
        )
        t_cur = max(float(veh.shift_start_s), float(rt.stops[0].arrival_s) - old_tt_0)
        prev_mat = dep_mat
        v_max_drift_s = 0.0
        v_tw_viol = 0
        for st_i, st in enumerate(rt.stops):
            cur_mat = int(st.matrix_idx)
            tt_new = float(new_mat.time_s[prev_mat * n + cur_mat]) if (0 <= prev_mat < n and 0 <= cur_mat < n) else 0.0
            arr_new = t_cur + tt_new
            ord_obj = session.orders[st.order_idx]
            tw_s = float(ord_obj.pickup_tw_start_s if st.is_pickup else ord_obj.delivery_tw_start_s)
            tw_e = float(ord_obj.pickup_tw_end_s if st.is_pickup else ord_obj.delivery_tw_end_s)
            srv_s = float(ord_obj.service_pickup_min if st.is_pickup else ord_obj.service_delivery_min) * 60.0
            if st_i < rt.frozen_prefix_len:
                t_cur = max(float(st.departure_s), max(arr_new, tw_s) + srv_s)
            else:
                drift = abs(arr_new - float(st.arrival_s))
                if drift > v_max_drift_s:
                    v_max_drift_s = drift
                if drift > max_drift_s:
                    max_drift_s = drift
                was_late = float(st.arrival_s) > (tw_e + 60.0)
                if arr_new > (tw_e + 60.0) and not was_late and arr_new > float(st.arrival_s) + 1.0:
                    v_tw_viol += 1
                    tw_violations += 1
                t_cur = max(arr_new, tw_s) + srv_s
            prev_mat = cur_mat

        v_drift_min = round(v_max_drift_s / 60.0, 2)
        if v_tw_viol > 0 or v_drift_min >= 10.0:
            v_status = "IMPACTED"
            impacted_vids.append(vid)
        elif v_drift_min >= 3.0:
            v_status = "SOFT_DRIFT"
        else:
            v_status = "UNAFFECTED"
        per_vehicle_impact[vid] = {
            "status": v_status,
            "drift_min": v_drift_min,
            "new_tw_violations": v_tw_viol,
        }

    session.mat_res = new_mat
    session._applied_metric_ver = live_ver
    session.last_per_vehicle_impact = per_vehicle_impact

    max_drift_min = round(max_drift_s / 60.0, 2)
    needs_early = bool(impacted_vids or tw_violations > 0 or max_drift_min >= 10.0)
    return {
        "metric_changed": True,
        "old_metric_version": sess_ver,
        "metric_version": live_ver,
        "cch_customized": cch_customized,
        "matrix_compute_ms": round(float(new_mat.compute_ms), 2),
        "max_eta_drift_min": max_drift_min,
        "tw_violations": tw_violations,
        "needs_early_reopt": needs_early,
        "per_vehicle_impact": per_vehicle_impact,
        "impacted_vehicle_ids": impacted_vids,
    }


def reoptimize_session(
    *,
    session: DispatchSession,
    routing_engine_mod: Any,
    current_time_str: Optional[str] = None,
    alns_max_iterations: int = 300,
    time_limit_s: float = 5.0,
    cch_ctx: Any = None,
    snap_tree: Any = None,
    max_snap_dist_m: float = 30000.0,
    matrix_threads: int = 4,
    redis_client: Any = None,
    scoped_vehicle_ids: Optional[List[str]] = None,
    extra_bump_vids: Optional[Set[str]] = None,
    mode: str = "live_freeze",
    map_matrix_client: Any = None,
    session_manager: Optional[DispatchSessionManager] = None,
) -> Dict[str, Any]:
    """Tái tối ưu đội xe: hỗ trợ live_freeze (30m cam kết) hoặc pre_shift (mở khóa toàn bộ đầu ngày)."""
    if current_time_str:
        cur_s, _, ok_t = parse_time_to_seconds(current_time_str)
        if ok_t:
            session.current_time_s = float(cur_s)

    sync_session_metric_and_check_drift(
        session=session,
        routing_engine_mod=routing_engine_mod,
        cch_ctx=cch_ctx,
        snap_tree=snap_tree,
        max_snap_dist_m=max_snap_dist_m,
        matrix_threads=matrix_threads,
        map_matrix_client=map_matrix_client,
    )
    if (cch_ctx is not None and snap_tree is not None) or map_matrix_client is not None:
        _expand_or_sync_session_profile_matrices(
            session=session,
            routing_engine_mod=routing_engine_mod,
            cch_ctx=cch_ctx,
            snap_tree=snap_tree,
            matrix_threads=matrix_threads,
            max_snap_dist_m=max_snap_dist_m,
            force_all_profiles=(cch_ctx is not None and snap_tree is not None),
            map_matrix_client=map_matrix_client,
        )
    is_pre_shift = (mode == "pre_shift")
    if is_pre_shift:
        for r in session.cpp_routes:
            r.frozen_prefix_len = 0
            for st in r.stops:
                st.frozen = False
        for co in session.cpp_orders:
            co.pinned_vehicle_idx = -1
            co.must_go = False
    else:
        compute_frozen_prefixes(session, session.current_time_s)
    cfg = _build_solver_cfg(routing_engine_mod, session, alns_iters=alns_max_iterations, time_limit_s=time_limit_s)

    # Scoped Re-optimization: khóa tạm toàn bộ stops của xe UNAFFECTED để không xáo trộn vùng không bị ảnh hưởng
    saved_frozen_lens: Dict[int, int] = {}
    saved_order_pins: Dict[int, Tuple[int, bool]] = {}
    if scoped_vehicle_ids and not is_pre_shift:
        scope_set = set(scoped_vehicle_ids)
        for v_idx, r in enumerate(session.cpp_routes):
            vid = session.vehicles[v_idx].vehicle_id
            if r.stops and vid not in scope_set:
                saved_frozen_lens[v_idx] = int(r.frozen_prefix_len)
                r.frozen_prefix_len = len(r.stops)
                for st in r.stops:
                    oidx = int(st.order_idx)
                    if oidx not in saved_order_pins:
                        co = session.cpp_orders[oidx]
                        saved_order_pins[oidx] = (int(co.pinned_vehicle_idx), bool(co.must_go))
                        co.pinned_vehicle_idx = v_idx
                        co.must_go = True

    init_routes = [] if is_pre_shift else session.cpp_routes
    sol = _solve_hybrid_session(
        routing_engine_mod, session, session.cpp_vehicles, session.cpp_orders,
        getattr(session, "profile_matrices", None) or [session.mat_res],
        session.mat_res, cfg, init_routes
    )
    if scoped_vehicle_ids is not None:
        session.weather_reopt_count = int(getattr(session, "weather_reopt_count", 0)) + 1
    session.cpp_routes = list(sol.routes)
    session.last_solution = sol

    # Khôi phục lại freeze theo đồng hồ 30 phút & pin thật cho các tick tiếp theo
    if saved_frozen_lens or saved_order_pins:
        for oidx, (old_pin, old_mg) in saved_order_pins.items():
            session.cpp_orders[oidx].pinned_vehicle_idx = old_pin
            session.cpp_orders[oidx].must_go = old_mg
        for v_idx, old_f in saved_frozen_lens.items():
            if v_idx < len(session.cpp_routes):
                session.cpp_routes[v_idx].frozen_prefix_len = old_f
        compute_frozen_prefixes(session, session.current_time_s)

    # Cập nhật lại BucketedDeferredQueue: xóa đơn đã được phục vụ, đẩy đơn mới rớt vào bucket TTL
    served_oids = {
        session.orders[s.order_idx].order_id
        for r in sol.routes for s in r.stops if s.is_pickup
    }
    session.deferred_queue.remove_by_order_ids(served_oids)
    old_def_map = {e.order.order_id: e for e in session.deferred_queue}
    oid_to_order = {o.order_id: o for o in session.orders}

    for u in sol.unassigned:
        oid = u.order_id
        if oid in old_def_map:
            session.deferred_queue.remove_by_order_ids({oid})
            ent = old_def_map[oid]
            ent.retry_count += 1
            ent.ttl_remaining = max(0, ent.ttl_remaining - 1)
            ent.next_retry_at_s = session.current_time_s + session.time_to_wait_s
            ent.reason_code = u.reason_code()
            session.deferred_queue.push(ent)
        elif oid in oid_to_order:
            ord_obj = oid_to_order[oid]
            est_rev = max(float(ord_obj.penalty_unserved) * 0.4, float(ord_obj.weight_kg) * 0.5, 25.0)
            session.deferred_queue.push(
                DeferredOrderEntry(
                    order=ord_obj,
                    reason_code=u.reason_code(),
                    detail=u.detail,
                    created_at_s=session.current_time_s,
                    next_retry_at_s=session.current_time_s + session.time_to_wait_s,
                    retry_count=1,
                    ttl_remaining=4,
                    max_ttl=5,
                    expected_revenue=est_rev,
                )
            )

    publish_active_corridor_cells(redis_client, session=session, session_manager=session_manager)

    return _serialize_routes_and_summary(session, sol, extra_bump_vids=extra_bump_vids)


def rolling_tick_session(
    *,
    session: DispatchSession,
    routing_engine_mod: Any,
    cch_ctx: Any = None,
    snap_tree: Any = None,
    weather_engine: Any = None,
    weather_grid: Any = None,
    current_time_str: Optional[str] = None,
    force_reopt: bool = False,
    alns_max_iterations: int = 200,
    time_limit_s: float = 3.0,
    max_snap_dist_m: float = 30000.0,
    matrix_threads: int = 4,
    redis_client: Any = None,
    allow_cch_customize: bool = True,
    map_matrix_client: Any = None,
    session_manager: Optional[DispatchSessionManager] = None,
) -> Dict[str, Any]:
    """Chu kỳ Rolling-Horizon: đồng bộ metric thời tiết -> khóa 30m freeze -> retry Deferred -> Scoped re-opt khi cần."""
    if current_time_str:
        cur_s, _, ok_t = parse_time_to_seconds(current_time_str)
        if ok_t:
            session.current_time_s = float(cur_s)

    metric_sync = sync_session_metric_and_check_drift(
        session=session,
        routing_engine_mod=routing_engine_mod,
        cch_ctx=cch_ctx,
        snap_tree=snap_tree,
        weather_engine=weather_engine,
        weather_grid=weather_grid,
        max_snap_dist_m=max_snap_dist_m,
        matrix_threads=matrix_threads,
        allow_cch_customize=allow_cch_customize,
        map_matrix_client=map_matrix_client,
    )
    compute_frozen_prefixes(session, session.current_time_s)
    retry_res = retry_due_deferred(
        session=session,
        routing_engine_mod=routing_engine_mod,
        cch_ctx=cch_ctx,
        snap_tree=snap_tree,
        matrix_threads=matrix_threads,
        max_snap_dist_m=max_snap_dist_m,
        map_matrix_client=map_matrix_client,
    )

    did_reopt = False
    cch_bump_vids = set(metric_sync.get("impacted_vehicle_ids", [])) if metric_sync.get("cch_customized") else None
    if force_reopt or metric_sync.get("needs_early_reopt"):
        scoped = None if force_reopt else (metric_sync.get("impacted_vehicle_ids") or None)
        plan_out = reoptimize_session(
            session=session,
            routing_engine_mod=routing_engine_mod,
            cch_ctx=cch_ctx,
            snap_tree=snap_tree,
            max_snap_dist_m=max_snap_dist_m,
            matrix_threads=matrix_threads,
            alns_max_iterations=alns_max_iterations,
            time_limit_s=time_limit_s,
            scoped_vehicle_ids=scoped,
            extra_bump_vids=cch_bump_vids,
            redis_client=redis_client,
            map_matrix_client=map_matrix_client,
            session_manager=session_manager,
        )
        did_reopt = True
    else:
        plan_out = retry_res["plan"]
        if retry_res.get("accepted_ids"):
            publish_active_corridor_cells(redis_client, session=session, session_manager=session_manager)

    return {
        "ok": True,
        "current_time": _sec_to_hhmm(session.current_time_s),
        "metric_sync": metric_sync,
        "retried_count": retry_res["retried_count"],
        "accepted_deferred_ids": retry_res["accepted_ids"],
        "reoptimized": did_reopt,
        "changed_vehicles": plan_out.get("changed_vehicles", []),
        "plan": plan_out,
    }


def end_of_day_rollover(
    *,
    session: DispatchSession,
    session_manager: DispatchSessionManager,
) -> Dict[str, Any]:
    """Chốt cuối ngày: đưa toàn bộ đơn còn trong DEFERRED vào Công việc ngày mai."""
    moved = session_manager.save_next_day_orders(session, list(session.deferred_queue))
    session.deferred_queue.clear()
    return {
        "ok": True,
        "moved_to_next_day": moved,
        "plan": _serialize_routes_and_summary(session, session.last_solution),
    }


def _build_vehicle_waypoints(session: DispatchSession, target_idx: int) -> Tuple[Optional[Any], Optional[Any], List[Dict[str, Any]], Optional[str]]:
    veh = session.vehicles[target_idx]
    route = session.cpp_routes[target_idx]
    depot_lid = session.depot_loc_by_id.get(veh.depot_id)
    depot_gl = session.loc_by_id.get(depot_lid) if depot_lid else None
    if depot_gl is None or depot_gl.snapped_lat is None or depot_gl.snapped_lon is None:
        return None, None, [], "Không có tọa độ kho xuất phát."

    waypoints: List[Dict[str, Any]] = [{
        "seq": 0,
        "action": "DEPOT_START",
        "location_id": depot_gl.location_id,
        "label": depot_gl.name or depot_gl.location_id,
        "lat": depot_gl.snapped_lat,
        "lon": depot_gl.snapped_lon,
        "arrival": _sec_to_hhmm(veh.shift_start_s),
        "departure": _sec_to_hhmm(veh.shift_start_s),
        "frozen": True,
    }]

    for idx_s, st in enumerate(route.stops):
        ord_meta = session.orders[st.order_idx]
        lid = ord_meta.pickup_location_id if st.is_pickup else ord_meta.delivery_location_id
        gl = session.loc_by_id[lid]
        waypoints.append({
            "seq": idx_s + 1,
            "order_id": ord_meta.order_id,
            "action": "PICKUP" if st.is_pickup else "DELIVERY",
            "location_id": lid,
            "label": gl.name or gl.raw_address or lid,
            "lat": gl.snapped_lat,
            "lon": gl.snapped_lon,
            "arrival": _sec_to_hhmm(st.arrival_s),
            "departure": _sec_to_hhmm(st.departure_s),
            "frozen": bool(idx_s < route.frozen_prefix_len or st.frozen),
        })

    if route.stops:
        end_s = float(veh.shift_start_s) + float(route.total_time_s)
        waypoints.append({
            "seq": len(route.stops) + 1,
            "action": "DEPOT_END",
            "location_id": depot_gl.location_id,
            "label": depot_gl.name or depot_gl.location_id,
            "lat": depot_gl.snapped_lat,
            "lon": depot_gl.snapped_lon,
            "arrival": _sec_to_hhmm(end_s),
            "departure": _sec_to_hhmm(end_s),
            "frozen": False,
        })
    return veh, route, waypoints, None


def build_vehicles_route_geometry_batch(
    *,
    session: DispatchSession,
    vehicle_ids: Optional[List[str]],
    routing_engine_mod: Any,
    cch_ctx: Any,
    snap_tree: Any,
    redis_client: Any = None,
    matrix_threads: int = 4,
    max_snap_dist_m: float = 1e9,
    map_matrix_client: Any = None,
) -> Dict[str, Any]:
    """Tính song song Polyline5 cho nhiều xe cùng lúc qua C++ route_batch_cch (hoặc MapMatrixClient) + Redis MGET/pipeline."""
    t0 = time.perf_counter()
    veh_idx_map = {v.vehicle_id: i for i, v in enumerate(session.vehicles)}
    if vehicle_ids:
        target_vids = []
        seen = set()
        for vid in vehicle_ids:
            if vid not in seen:
                seen.add(vid)
                target_vids.append(vid)
    else:
        target_vids = [v.vehicle_id for v in session.vehicles]

    ep = int(getattr(session, "route_epoch", 1))
    geometries: Dict[str, Dict[str, Any]] = {}
    valid_vids: List[str] = []
    for vid in target_vids:
        if vid not in veh_idx_map:
            geometries[vid] = {"ok": False, "detail": f"Không tìm thấy xe '{vid}' trong phiên."}
        else:
            valid_vids.append(vid)

    cache_keys = [
        f"vrp_geo:{session.session_id}:{vid}:{ep}:{int(session.vehicle_route_seq.get(vid, 1))}"
        for vid in valid_vids
    ]

    cache_hits = 0
    miss_vids: List[str] = []
    if redis_client is not None and valid_vids:
        try:
            raw_vals = redis_client.mget(cache_keys)
        except Exception:
            raw_vals = [None] * len(valid_vids)
        for vid, raw_val in zip(valid_vids, raw_vals):
            if raw_val:
                try:
                    data = json.loads(raw_val)
                    data["cache_hit"] = True
                    geometries[vid] = data
                    if isinstance(getattr(session, "cached_vehicle_polylines", None), dict):
                        session.cached_vehicle_polylines[vid] = [
                            str(lg["polyline"]) for lg in data.get("legs", []) if lg.get("polyline")
                        ]
                    cache_hits += 1
                    continue
                except Exception:
                    pass
            miss_vids.append(vid)
    else:
        miss_vids = list(valid_vids)

    use_remote = (cch_ctx is None and map_matrix_client is not None)
    use_batch = (not use_remote) and hasattr(routing_engine_mod, "route_batch_cch") and hasattr(routing_engine_mod, "BatchRouteReq")
    miss_meta: List[Tuple[str, Any, List[Dict[str, Any]], int, int]] = []
    flat_reqs: List[Any] = []

    for vid in miss_vids:
        t_idx = veh_idx_map[vid]
        _, route, waypoints, err = _build_vehicle_waypoints(session, t_idx)
        if err is not None:
            geometries[vid] = {"ok": False, "detail": err}
            continue
        start_req = len(flat_reqs)
        for k in range(len(waypoints) - 1):
            a = waypoints[k]
            b = waypoints[k + 1]
            if use_remote:
                flat_reqs.append({
                    "lat_a": float(a["lat"]),
                    "lon_a": float(a["lon"]),
                    "lat_b": float(b["lat"]),
                    "lon_b": float(b["lon"]),
                    "mode": 1,
                    "include_polyline": True,
                    "include_coords": False,
                    "use_base_metric": False,
                })
            elif use_batch:
                req = routing_engine_mod.BatchRouteReq()
                req.lat_a = float(a["lat"])
                req.lon_a = float(a["lon"])
                req.lat_b = float(b["lat"])
                req.lon_b = float(b["lon"])
                req.mode = 1
                req.include_polyline = True
                req.include_coords = False
                req.use_base_metric = False
                flat_reqs.append(req)
        n_legs = max(0, len(waypoints) - 1)
        miss_meta.append((vid, route, waypoints, start_req, n_legs))

    batch_results: List[Any] = []
    live_mver = int(cch_ctx.metric_version()) if cch_ctx is not None else int(session.mat_res.metric_version)
    if flat_reqs and use_remote:
        rb_resp = map_matrix_client.route_batch(
            requests=flat_reqs,
            threads=max(1, int(matrix_threads)),
            max_snap_dist_m=float(max_snap_dist_m),
        )
        live_mver = int(rb_resp.get("metric_version", live_mver) or live_mver)
        batch_results = list(rb_resp.get("results") or [])
    elif flat_reqs and use_batch:
        batch_results = routing_engine_mod.route_batch_cch(
            cch_ctx, snap_tree, flat_reqs, max(1, int(matrix_threads)), float(max_snap_dist_m)
        )

    redis_to_store: List[Tuple[str, str]] = []

    for vid, route, waypoints, start_req, n_legs in miss_meta:
        legs: List[Dict[str, Any]] = []
        for k in range(n_legs):
            a = waypoints[k]
            b = waypoints[k + 1]
            if use_remote:
                r = batch_results[start_req + k] if (start_req + k) < len(batch_results) else {}
                ok_r = bool(r.get("valid", False))
                poly = str(r.get("polyline", "")) if ok_r else ""
                dist_m = round(float(r.get("distance_m", 0.0)), 1) if ok_r else 0.0
                time_s = round(float(r.get("time_s", 0.0)), 1) if ok_r else 0.0
            elif use_batch:
                r = batch_results[start_req + k]
                poly = r.polyline if r.valid else ""
                dist_m = round(float(r.distance_m), 1) if r.valid else 0.0
                time_s = round(float(r.time_s), 1) if r.valid else 0.0
            else:
                sa = routing_engine_mod.snap_nearest_cch_cached(snap_tree, cch_ctx, float(a["lat"]), float(a["lon"]))
                sb = routing_engine_mod.snap_nearest_cch_cached(snap_tree, cch_ctx, float(b["lat"]), float(b["lon"]))
                r = routing_engine_mod.find_shortest_path_cch_endpoints(cch_ctx, sa, sb, False)
                poly = routing_engine_mod.encode_polyline(r.path_coords) if r.valid else ""
                dist_m = round(float(r.distance_m), 1) if r.valid else 0.0
                time_s = round(float(r.time_s), 1) if r.valid else 0.0
            legs.append({
                "from_seq": a["seq"],
                "to_seq": b["seq"],
                "polyline": poly,
                "distance_m": dist_m,
                "time_s": time_s,
            })

        seq = int(session.vehicle_route_seq.get(vid, 1))
        geo_obj = {
            "ok": True,
            "vehicle_id": vid,
            "route_epoch": ep,
            "route_seq": seq,
            "route_version": f"{ep}.{seq}",
            "metric_version": live_mver,
            "total_dist_km": round(route.total_dist_m / 1000.0, 2),
            "total_time_min": round(route.total_time_s / 60.0, 1),
            "waypoints": waypoints,
            "legs": legs,
            "cache_hit": False,
        }
        geometries[vid] = geo_obj
        if isinstance(getattr(session, "cached_vehicle_polylines", None), dict):
            session.cached_vehicle_polylines[vid] = [str(lg["polyline"]) for lg in legs if lg.get("polyline")]
        if redis_client is not None:
            ck = f"vrp_geo:{session.session_id}:{vid}:{ep}:{seq}"
            redis_to_store.append((ck, json.dumps(geo_obj)))

    if redis_client is not None and redis_to_store:
        try:
            pipe = redis_client.pipeline()
            for ck, payload in redis_to_store:
                pipe.setex(ck, 7200, payload)
            pipe.execute()
        except Exception:
            pass

    return {
        "ok": True,
        "session_id": session.session_id,
        "count": len(geometries),
        "cache_hits": cache_hits,
        "computed": len(miss_meta),
        "batch_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "geometries": geometries,
    }


def build_vehicle_route_geometry(
    *,
    session: DispatchSession,
    vehicle_id: str,
    routing_engine_mod: Any,
    cch_ctx: Any,
    snap_tree: Any,
    matrix_threads: int = 4,
    map_matrix_client: Any = None,
) -> Dict[str, Any]:
    """Tính Polyline5 từng chặng thực tế trên đường cho 1 xe được chọn trong bảng."""
    res = build_vehicles_route_geometry_batch(
        session=session,
        vehicle_ids=[vehicle_id],
        routing_engine_mod=routing_engine_mod,
        cch_ctx=cch_ctx,
        snap_tree=snap_tree,
        redis_client=None,
        matrix_threads=matrix_threads,
        map_matrix_client=map_matrix_client,
    )
    return res["geometries"][vehicle_id]


def _build_cpp_order(routing_engine_mod: Any, idx: int, o: OrderRow, loc_to_mat_idx: Dict[str, int], tag_map: Dict[str, int]) -> Any:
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
    co.pickup_dock_fee_usd = float(getattr(o, "pickup_dock_fee_usd", 0.0))
    co.delivery_dock_fee_usd = float(getattr(o, "delivery_dock_fee_usd", 0.0))
    co.handling_fee_usd = float(getattr(o, "handling_fee_usd", 0.0))
    return co


def get_session_order_detail(session: DispatchSession, order_id: str) -> Optional[Dict[str, Any]]:
    """Trả về thông số chi tiết hiện tại của 1 đơn trong session để phục vụ Edit modal."""
    ord_obj = next((o for o in session.orders if o.order_id == order_id), None)
    if ord_obj is None:
        return None
    p_loc = session.loc_by_id.get(ord_obj.pickup_location_id)
    d_loc = session.loc_by_id.get(ord_obj.delivery_location_id)
    is_frozen = False
    is_picked_up = False
    for r in session.cpp_routes:
        for st in r.stops:
            if int(st.order_idx) < len(session.orders) and session.orders[int(st.order_idx)].order_id == order_id:
                if getattr(st, "frozen", False):
                    is_frozen = True
                    if st.is_pickup:
                        is_picked_up = True
    return {
        "ok": True,
        "order_id": ord_obj.order_id,
        "weight_kg": ord_obj.weight_kg,
        "volume_m3": ord_obj.volume_m3,
        "pallets": ord_obj.pallets,
        "units": ord_obj.units,
        "tw_pickup": f"{ord_obj.pickup_tw_start[:5]}-{ord_obj.pickup_tw_end[:5]}",
        "tw_delivery": f"{ord_obj.delivery_tw_start[:5]}-{ord_obj.delivery_tw_end[:5]}",
        "pickup_location_id": ord_obj.pickup_location_id,
        "pickup_address": (p_loc.raw_address or p_loc.name or ord_obj.pickup_location_id) if p_loc else ord_obj.pickup_location_id,
        "delivery_location_id": ord_obj.delivery_location_id,
        "delivery_address": (d_loc.raw_address or d_loc.name or ord_obj.delivery_location_id) if d_loc else ord_obj.delivery_location_id,
        "required_features": list(ord_obj.required_features),
        "is_frozen": is_frozen,
        "is_picked_up": is_picked_up,
    }


def batch_update_orders(
    *,
    session: DispatchSession,
    geocoder: WA5TierGeocoder,
    routing_engine_mod: Any,
    cch_ctx: Any,
    snap_tree: Any,
    payload: Dict[str, Any],
    matrix_threads: int = 4,
    max_snap_dist_m: float = 30000.0,
    map_matrix_client: Any = None,
    redis_client: Any = None,
    session_manager: Optional[DispatchSessionManager] = None,
) -> Dict[str, Any]:
    """Áp dụng hàng loạt thay đổi (edits / deletes / adds) vào session rồi tái tối ưu 1 lần theo chế độ pre_shift hoặc live_freeze."""
    t0 = time.perf_counter()
    mode = str(payload.get("mode") or "live_freeze").strip()
    is_pre_shift = (mode == "pre_shift")
    if payload.get("current_time"):
        cur_s, _, ok_t = parse_time_to_seconds(str(payload["current_time"]))
        if ok_t:
            session.current_time_s = float(cur_s)

    time_limit_s = max(1.0, min(60.0, float(payload.get("time_limit_s") or 15.0)))
    alns_iters = max(300, int(time_limit_s * 60))

    locked_oids: Set[str] = set()
    if is_pre_shift:
        for r in session.cpp_routes:
            r.frozen_prefix_len = 0
            for st in r.stops:
                st.frozen = False
        for co in session.cpp_orders:
            co.pinned_vehicle_idx = -1
            co.must_go = False
    else:
        compute_frozen_prefixes(session, session.current_time_s)
        for r in session.cpp_routes:
            for st in r.stops[: int(r.frozen_prefix_len)]:
                oidx = int(st.order_idx)
                if 0 <= oidx < len(session.orders):
                    locked_oids.add(session.orders[oidx].order_id)

    deletes = [str(x).strip() for x in (payload.get("deletes") or []) if str(x).strip()]
    edits = list(payload.get("edits") or [])
    adds = list(payload.get("adds") or [])

    skipped_locked: List[str] = []
    errors: List[Dict[str, str]] = []
    applied_deletes: List[str] = []
    applied_edits: List[str] = []
    applied_adds: List[str] = []

    delete_set: Set[str] = set()
    for oid in deletes:
        if oid in locked_oids:
            skipped_locked.append(oid)
        else:
            delete_set.add(oid)
            applied_deletes.append(oid)

    new_stops: List[Tuple[str, float, float]] = []
    ord_by_id: Dict[str, OrderRow] = {o.order_id: o for o in session.orders}

    for ed in edits:
        oid = str(ed.get("order_id") or "").strip()
        if not oid or oid not in ord_by_id or oid in delete_set:
            continue
        if oid in locked_oids:
            skipped_locked.append(oid)
            continue
        cur = ord_by_id[oid]
        p_lid = cur.pickup_location_id
        d_lid = cur.delivery_location_id

        if ed.get("pickup"):
            p_obj = ed["pickup"]
            resolved_p, p_err = _resolve_order_stop(
                session=session, geocoder=geocoder,
                location_id=p_obj.get("location_id", ""),
                raw_address=p_obj.get("raw_address", ""),
                lat=p_obj.get("lat"), lon=p_obj.get("lon"),
                new_stops_to_append=new_stops,
            )
            if p_err or not resolved_p:
                errors.append({"order_id": oid, "detail": f"Pickup address invalid ({p_err})"})
                continue
            p_lid = resolved_p

        if ed.get("delivery"):
            d_obj = ed["delivery"]
            resolved_d, d_err = _resolve_order_stop(
                session=session, geocoder=geocoder,
                location_id=d_obj.get("location_id", ""),
                raw_address=d_obj.get("raw_address", ""),
                lat=d_obj.get("lat"), lon=d_obj.get("lon"),
                new_stops_to_append=new_stops,
            )
            if d_err or not resolved_d:
                errors.append({"order_id": oid, "detail": f"Delivery address invalid ({d_err})"})
                continue
            d_lid = resolved_d

        tw_p = str(ed.get("tw_pickup") or "").split("-")
        tw_d = str(ed.get("tw_delivery") or "").split("-")
        ps_in = tw_p[0].strip() if len(tw_p) == 2 else cur.pickup_tw_start
        pe_in = tw_p[1].strip() if len(tw_p) == 2 else cur.pickup_tw_end
        ds_in = tw_d[0].strip() if len(tw_d) == 2 else cur.delivery_tw_start
        de_in = tw_d[1].strip() if len(tw_d) == 2 else cur.delivery_tw_end
        ps_s, ps_str, _ = parse_time_to_seconds(ps_in)
        pe_s, pe_str, _ = parse_time_to_seconds(pe_in)
        ds_s, ds_str, _ = parse_time_to_seconds(ds_in)
        de_s, de_str, _ = parse_time_to_seconds(de_in)
        if de_s < ps_s or pe_s < ps_s or de_s < ds_s:
            errors.append({"order_id": oid, "detail": "Infeasible time window"})
            continue

        req_feats = (
            [str(f).strip().lower() for f in ed["required_features"] if str(f).strip()]
            if ed.get("required_features") is not None
            else list(cur.required_features)
        )
        for f in req_feats:
            if f not in session.tag_map and len(session.tag_map) < 63:
                session.tag_map[f] = 1 << len(session.tag_map)

        cur.pickup_location_id = p_lid
        cur.delivery_location_id = d_lid
        if ed.get("weight_kg") is not None:
            cur.weight_kg = max(0.0, float(ed["weight_kg"]))
        if ed.get("volume_m3") is not None:
            cur.volume_m3 = max(0.0, float(ed["volume_m3"]))
        if ed.get("pallets") is not None:
            cur.pallets = max(0.0, float(ed["pallets"]))
        cur.pickup_tw_start, cur.pickup_tw_end = ps_str, pe_str
        cur.delivery_tw_start, cur.delivery_tw_end = ds_str, de_str
        cur.pickup_tw_start_s, cur.pickup_tw_end_s = ps_s, pe_s
        cur.delivery_tw_start_s, cur.delivery_tw_end_s = ds_s, de_s
        cur.required_features = req_feats
        applied_edits.append(oid)

    for d_oid in delete_set:
        session.order_id_set.discard(d_oid.upper())

    added_orders: List[OrderRow] = []
    for ad in adds:
        oid = str(ad.get("order_id") or f"ORD_{len(session.orders) + len(added_orders) + 1:03d}").strip()
        oid_key = oid.upper()
        if oid_key in session.order_id_set:
            errors.append({"order_id": oid, "detail": "Duplicate order ID already exists"})
            continue
        p_obj = ad.get("pickup") or {}
        d_obj = ad.get("delivery") or {}
        p_lid, p_err = _resolve_order_stop(
            session=session, geocoder=geocoder,
            location_id=p_obj.get("location_id", ""),
            raw_address=p_obj.get("raw_address", ""),
            lat=p_obj.get("lat"), lon=p_obj.get("lon"),
            new_stops_to_append=new_stops,
        )
        d_lid, d_err = _resolve_order_stop(
            session=session, geocoder=geocoder,
            location_id=d_obj.get("location_id", ""),
            raw_address=d_obj.get("raw_address", ""),
            lat=d_obj.get("lat"), lon=d_obj.get("lon"),
            new_stops_to_append=new_stops,
        )
        if p_err or d_err or not p_lid or not d_lid:
            errors.append({"order_id": oid, "detail": f"Invalid address ({p_err or d_err})"})
            continue
        tw_p = str(ad.get("tw_pickup") or "08:00-18:00").split("-")
        tw_d = str(ad.get("tw_delivery") or "08:00-20:00").split("-")
        ps_s, ps_str, _ = parse_time_to_seconds(tw_p[0].strip() if len(tw_p) == 2 else "08:00")
        pe_s, pe_str, _ = parse_time_to_seconds(tw_p[1].strip() if len(tw_p) == 2 else "18:00")
        ds_s, ds_str, _ = parse_time_to_seconds(tw_d[0].strip() if len(tw_d) == 2 else "08:00")
        de_s, de_str, _ = parse_time_to_seconds(tw_d[1].strip() if len(tw_d) == 2 else "20:00")
        req_feats = [str(f).strip().lower() for f in (ad.get("required_features") or []) if str(f).strip()]
        for f in req_feats:
            if f not in session.tag_map and len(session.tag_map) < 63:
                session.tag_map[f] = 1 << len(session.tag_map)
        added_orders.append(
            OrderRow(
                order_id=oid,
                pickup_location_id=p_lid,
                delivery_location_id=d_lid,
                weight_kg=float(ad.get("weight_kg", 10.0)),
                volume_m3=float(ad.get("volume_m3", 0.1)),
                pallets=float(ad.get("pallets", 0.0)),
                units=float(ad.get("units", 1.0)),
                pickup_tw_start=ps_str, pickup_tw_end=pe_str,
                delivery_tw_start=ds_str, delivery_tw_end=de_str,
                pickup_tw_start_s=ps_s, pickup_tw_end_s=pe_s,
                delivery_tw_start_s=ds_s, delivery_tw_end_s=de_s,
                service_pickup_min=float(ad.get("service_pickup_min", 10.0)),
                service_delivery_min=float(ad.get("service_delivery_min", 10.0)),
                required_features=req_feats,
                priority=int(ad.get("priority", 1)),
                penalty_unserved=float(ad.get("penalty_unserved", 600.0)),
            )
        )
        session.order_id_set.add(oid.upper())
        applied_adds.append(oid)

    if new_stops:
        for lid, _la, _lo in new_stops:
            if lid not in session.loc_to_mat_idx:
                session.loc_to_mat_idx[lid] = len(session.active_loc_ids)
                session.active_loc_ids.append(lid)

    _expand_or_sync_session_profile_matrices(
        session=session,
        routing_engine_mod=routing_engine_mod,
        cch_ctx=cch_ctx,
        snap_tree=snap_tree,
        matrix_threads=matrix_threads,
        max_snap_dist_m=max_snap_dist_m,
        force_all_profiles=True,
        map_matrix_client=map_matrix_client,
    )

    old_orders = list(session.orders)
    kept_orders: List[OrderRow] = []
    old_to_new: Dict[int, int] = {}
    for old_idx, o in enumerate(old_orders):
        if o.order_id in delete_set:
            continue
        old_to_new[old_idx] = len(kept_orders)
        kept_orders.append(o)
    for o in added_orders:
        kept_orders.append(o)

    session.orders = kept_orders
    if delete_set:
        session.deferred_queue.remove_by_order_ids(delete_set)
        session.rejected_orders = [r for r in session.rejected_orders if r.get("order_id") not in delete_set]

    session.cpp_orders = [
        _build_cpp_order(routing_engine_mod, idx, o, session.loc_to_mat_idx, session.tag_map)
        for idx, o in enumerate(session.orders)
    ]

    if is_pre_shift:
        init_routes = []
    else:
        for r in session.cpp_routes:
            new_stops_list = []
            new_f_len = 0
            for i, st in enumerate(r.stops):
                old_idx = int(st.order_idx)
                if old_idx in old_to_new:
                    st.order_idx = old_to_new[old_idx]
                    new_stops_list.append(st)
                    if i < int(r.frozen_prefix_len):
                        new_f_len += 1
            r.stops = new_stops_list
            r.frozen_prefix_len = new_f_len
        compute_frozen_prefixes(session, session.current_time_s)
        init_routes = session.cpp_routes

    cfg = _build_solver_cfg(routing_engine_mod, session, alns_iters=alns_iters, time_limit_s=time_limit_s)
    sol = _solve_hybrid_session(
        routing_engine_mod, session, session.cpp_vehicles, session.cpp_orders,
        getattr(session, "profile_matrices", None) or [session.mat_res],
        session.mat_res, cfg, init_routes
    )
    session.cpp_routes = list(sol.routes)
    session.last_solution = sol

    served_oids = {
        session.orders[s.order_idx].order_id
        for r in sol.routes for s in r.stops if s.is_pickup and int(s.order_idx) < len(session.orders)
    }
    session.deferred_queue.remove_by_order_ids(served_oids)
    oid_to_order = {o.order_id: o for o in session.orders}
    old_def_map = {e.order.order_id: e for e in session.deferred_queue}
    for u in sol.unassigned:
        oid = u.order_id
        if oid in old_def_map or oid not in oid_to_order:
            continue
        ord_obj = oid_to_order[oid]
        est_rev = max(float(ord_obj.penalty_unserved) * 0.4, float(ord_obj.weight_kg) * 0.5, 25.0)
        session.deferred_queue.push(
            DeferredOrderEntry(
                order=ord_obj,
                reason_code=u.reason_code(),
                detail=u.detail,
                created_at_s=session.current_time_s,
                next_retry_at_s=session.current_time_s + session.time_to_wait_s,
                retry_count=1,
                ttl_remaining=4,
                max_ttl=5,
                expected_revenue=est_rev,
            )
        )

    extra_bump = {v.vehicle_id for v in session.vehicles}
    publish_active_corridor_cells(redis_client, session=session, session_manager=session_manager)
    return {
        "ok": True,
        "mode": mode,
        "applied": {"edits": applied_edits, "deletes": applied_deletes, "adds": applied_adds},
        "skipped_locked": skipped_locked,
        "errors": errors,
        "solve_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        "plan": _serialize_routes_and_summary(session, sol, extra_bump_vids=extra_bump),
    }
