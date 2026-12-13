"""
Phase 7.6 — Standalone `vrp-solver` FastAPI microservice (`app.services.vrp_app`).

Runs VRP scheduling (`solve_pdptw_hybrid*`, `insert_orders_fast*`), 5-tier WA geocoding
with SQLite (`database.sqlite`, `locations_confirmed.sqlite`), fleet catalog (`fleet_catalog.sqlite`),
and session management (`DispatchSessionManager`) with 0 MiB CCH topology / SnapTree RAM.

All map graph operations (road snapping, travel-time/cost matrices, route polylines)
are delegated over HTTP keepalive via `MapMatrixClient` to `map-matrix-service`.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import sys
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional, Set, Tuple

from fastapi import (
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

try:
    from fastapi.responses import ORJSONResponse as DefaultFastResponse
except Exception:
    DefaultFastResponse = JSONResponse

from app.clients.map_matrix_client import (
    MapMatrixClient,
    MapMatrixError,
    MapMatrixResponseError,
    MapMatrixTimeoutError,
    MapMatrixUnavailableError,
)
from app.vrp.address_verifier import suggest_locations, verify_and_resolve_address
from app.vrp.confirmation_store import DriverConfirmationStore
from app.vrp.event_hub import VehicleEventHub
from app.vrp.fleet_store import (
    FleetTypeCatalogStore,
    VehicleOffOverride,
    VehicleTypeSpec,
    build_vehicle_types_template_xlsx,
    import_vehicle_types_xlsx,
)
from app.vrp.geocoder import WA5TierGeocoder, export_locations_resolved_xlsx
from app.vrp.planner import (
    add_order_to_session,
    batch_update_orders,
    build_vehicle_route_geometry,
    build_vehicles_route_geometry_batch,
    end_of_day_rollover,
    get_session_order_detail,
    plan_day_start_from_workbook,
    reoptimize_session,
    retry_due_deferred,
    rolling_tick_session,
    sync_session_metric_and_check_drift,
)
from app.vrp.progress import plan_job_registry
from app.vrp.session_store import (
    DispatchSessionManager,
    export_next_day_backlog_xlsx,
    export_session_orders_xlsx,
)
from app.vrp.us_address import parse_us_address
from app.vrp.xlsx_importer import import_vrp_workbook

logger = logging.getLogger("sooslemap.vrp_app")
_UNSET = object()

_APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ROOT_DIR = os.path.dirname(_APP_DIR)
_STATIC_DIR = os.path.join(_APP_DIR, "static")

_CORRIDOR_MIN_LAT = 45.5343205
_CORRIDOR_MIN_LON = -124.7370417
_CORRIDOR_STEP_DEG = 0.1
_CORRIDOR_ROWS = 36
_CORRIDOR_COLS = 79


def _import_routing_engine() -> Any:
    for p in (os.path.join(_ROOT_DIR, "build"), os.path.join(_ROOT_DIR, "build", "Release")):
        if os.path.isdir(p) and p not in sys.path:
            sys.path.append(p)
    try:
        import routing_engine  # type: ignore

        return routing_engine
    except ImportError as exc:
        logger.warning("routing_engine not found (%s); VRP solver endpoints will return 503.", exc)
        return None


def _build_redis_client_from_env() -> Tuple[Any, bool]:
    redis_url = os.getenv("REDIS_URL", "").strip()
    if not redis_url:
        return None, False
    try:
        import redis  # type: ignore

        client = redis.from_url(
            redis_url,
            decode_responses=True,
            socket_connect_timeout=float(os.getenv("REDIS_CONNECT_TIMEOUT_S", "2.0")),
            socket_timeout=float(os.getenv("REDIS_SOCKET_TIMEOUT_S", "2.0")),
        )
        client.ping()
        return client, True
    except Exception as exc:
        logger.warning("Redis unavailable (%s): %s", redis_url, exc)
        return None, False


class LocationConfirmReq(BaseModel):
    lat: float
    lon: float
    driver_id: str = ""
    vehicle_id: str = ""
    notes: str = ""
    house_number: str = ""
    street: str = ""
    city: str = ""
    state: str = "WA"
    zip_code: str = ""


class LocationVerifyReq(BaseModel):
    raw_address: str = ""
    house_number: str = ""
    street: str = ""
    city: str = ""
    state: str = "WA"
    zip_code: str = ""
    location_id: str = ""
    name: str = ""
    lat: Optional[float] = None
    lon: Optional[float] = None
    persist_confirmed: bool = False


class WeatherWaveReq(BaseModel):
    wave: str = "light"
    current_time: Optional[str] = None
    target_cells: Optional[List[int]] = None
    target_vehicle_id: Optional[str] = None
    customize_cch: bool = True


class Phase7SpeedMultipliersReq(BaseModel):
    model_version: str = "phase7-admin-override"
    cell_multipliers: Dict[str, float] = {}
    location_multipliers: Dict[str, float] = {}
    global_multiplier: float = 1.0
    current_time: Optional[str] = None
    trigger_tick: bool = True


class GeometryBatchReq(BaseModel):
    vehicle_ids: List[str] = []


def _collect_wave_cells_for_session(
    sess: Any,
    target_cells: Optional[List[int]],
    target_vehicle_id: Optional[str],
) -> List[int]:
    if target_cells:
        return sorted({int(c) for c in target_cells})

    def _coord_cid(lat: float, lon: float) -> int:
        r = max(0, min(_CORRIDOR_ROWS - 1, int((float(lat) - _CORRIDOR_MIN_LAT) // _CORRIDOR_STEP_DEG)))
        c = max(0, min(_CORRIDOR_COLS - 1, int((float(lon) - _CORRIDOR_MIN_LON) // _CORRIDOR_STEP_DEG)))
        return r * _CORRIDOR_COLS + c

    seed_cids: List[int] = []
    if target_vehicle_id:
        for v_idx, r in enumerate(getattr(sess, "cpp_routes", []) or []):
            if sess.vehicles[v_idx].vehicle_id == target_vehicle_id:
                dep_lid = sess.depot_loc_by_id.get(sess.vehicles[v_idx].depot_id)
                if dep_lid and dep_lid in sess.loc_by_id:
                    dgl = sess.loc_by_id[dep_lid]
                    if dgl.snapped_lat is not None and dgl.snapped_lon is not None:
                        seed_cids.append(_coord_cid(float(dgl.snapped_lat), float(dgl.snapped_lon)))
                for st in r.stops:
                    ord_obj = sess.orders[st.order_idx]
                    lid = ord_obj.pickup_location_id if st.is_pickup else ord_obj.delivery_location_id
                    gl = sess.loc_by_id.get(lid)
                    if gl is not None and gl.snapped_lat is not None and gl.snapped_lon is not None:
                        seed_cids.append(_coord_cid(float(gl.snapped_lat), float(gl.snapped_lon)))
    if not seed_cids:
        for lid in getattr(sess, "active_loc_ids", []) or []:
            gl = sess.loc_by_id.get(lid)
            if gl is not None and gl.snapped_lat is not None and gl.snapped_lon is not None:
                seed_cids.append(_coord_cid(float(gl.snapped_lat), float(gl.snapped_lon)))
    if not seed_cids:
        return []

    rs = [c // _CORRIDOR_COLS for c in seed_cids]
    cs = [c % _CORRIDOR_COLS for c in seed_cids]
    r0, r1 = max(0, min(rs) - 1), min(_CORRIDOR_ROWS - 1, max(rs) + 1)
    c0, c1 = max(0, min(cs) - 1), min(_CORRIDOR_COLS - 1, max(cs) + 1)
    chosen: Set[int] = set()
    for rr in range(r0, r1 + 1):
        for cc in range(c0, c1 + 1):
            chosen.add(rr * _CORRIDOR_COLS + cc)
    return sorted(chosen)


def _call_weather_simulate_wave(
    *,
    weather_client: Any,
    weather_base_url: str,
    payload: Dict[str, Any],
    timeout_s: float = 15.0,
) -> Dict[str, Any]:
    if weather_client is not None:
        if callable(weather_client):
            return dict(weather_client(payload))
        if hasattr(weather_client, "post"):
            resp = weather_client.post("/internal/weather/simulate-wave", json=payload)
            if getattr(resp, "status_code", 500) >= 400:
                raise HTTPException(status_code=502, detail=f"weather-ml error HTTP {resp.status_code}")
            return dict(resp.json())

    if not weather_base_url:
        raise HTTPException(status_code=503, detail="WEATHER_ML_URL chưa được cấu hình.")

    url = f"{weather_base_url.rstrip('/')}/internal/weather/simulate-wave"
    try:
        import httpx  # type: ignore

        with httpx.Client(timeout=timeout_s) as client:
            resp = client.post(url, json=payload)
        if resp.status_code >= 400:
            raise HTTPException(status_code=502, detail=f"weather-ml HTTP {resp.status_code}: {resp.text[:200]}")
        return dict(resp.json())
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Không kết nối được weather-ml ({url}): {exc}") from exc


def create_vrp_app(
    *,
    data_dir: Optional[str] = None,
    routing_engine_mod: Any = _UNSET,
    map_matrix_client: Any = _UNSET,
    weather_client: Any = _UNSET,
    redis_client: Any = _UNSET,
    geocoder: Any = _UNSET,
    vrp_geocoder: Any = _UNSET,
    fleet_store: Any = _UNSET,
    session_manager: Any = _UNSET,
    confirm_store: Any = _UNSET,
    static_dir: Optional[str] = None,
) -> FastAPI:
    """Factory for standalone `vrp-solver-service` FastAPI app (no CCH/SnapTree loaded)."""

    eff_data_dir = data_dir or os.environ.get("DATA_DIR", "/app/data")
    eff_static_dir = static_dir or _STATIC_DIR
    matrix_threads = int(os.environ.get("MATRIX_THREADS", str(min(os.cpu_count() or 4, 8))))
    max_interior_snap_dist_m = float(os.environ.get("MAX_INTERIOR_SNAP_DIST_M", "30000.0"))

    vrp_event_hub = VehicleEventHub()

    def _init_state(app_inst: FastAPI) -> Dict[str, Any]:
        st = getattr(app_inst.state, "vrp_ctx", None)
        if st is not None:
            return st

        re_mod = _import_routing_engine() if routing_engine_mod is _UNSET else routing_engine_mod

        owned_redis = False
        if redis_client is _UNSET:
            r_client, owned_redis = _build_redis_client_from_env()
        else:
            r_client = redis_client

        owned_map_client = False
        if map_matrix_client is _UNSET:
            mm_url = os.environ.get("MAP_MATRIX_URL", "http://map-matrix:8001").strip()
            mm_timeout = float(os.environ.get("MAP_MATRIX_TIMEOUT_S", "180.0"))
            mm_client = MapMatrixClient(base_url=mm_url, timeout_s=mm_timeout) if mm_url else None
            owned_map_client = mm_client is not None
        else:
            mm_client = map_matrix_client

        w_client = None if weather_client is _UNSET else weather_client
        w_url = os.environ.get("WEATHER_ML_URL", "http://weather-ml:8003").strip()

        db_path = os.path.join(eff_data_dir, "database.sqlite")
        if geocoder is _UNSET:
            geo_db = None
            if re_mod is not None and hasattr(re_mod, "GeocodingDB") and os.path.isfile(db_path):
                try:
                    geo_db = re_mod.GeocodingDB(db_path)
                except Exception as exc:
                    logger.warning("Failed to open GeocodingDB (%s): %s", db_path, exc)
        else:
            geo_db = geocoder

        if confirm_store is _UNSET:
            conf_path = os.environ.get("CONFIRMED_DB_PATH", os.path.join(eff_data_dir, "locations_confirmed.sqlite"))
            c_store = DriverConfirmationStore(conf_path)
        else:
            c_store = confirm_store

        def _snap_batch_via_client(points: List[Tuple[float, float]], max_dist_m: float) -> List[Dict[str, Any]]:
            if mm_client is None:
                raise MapMatrixUnavailableError("MapMatrixClient is not configured", status_code=503)
            resp = mm_client.snap_batch(points, max_snap_dist_m=float(max_dist_m))
            return list(resp.get("results") or [])

        if vrp_geocoder is _UNSET:
            v_geo = WA5TierGeocoder(
                db_path=db_path if os.path.isfile(db_path) else None,
                confirmation_store=c_store,
                routing_engine_mod=None,
                cch_ctx=None,
                snap_tree=None,
                coverage_data=None,
                max_snap_dist_m=max_interior_snap_dist_m,
                snap_batch_fn=_snap_batch_via_client if mm_client is not None else None,
            )
        else:
            v_geo = vrp_geocoder

        if fleet_store is _UNSET:
            f_path = os.environ.get("FLEET_DB_PATH", os.path.join(eff_data_dir, "fleet_catalog.sqlite"))
            f_store = FleetTypeCatalogStore(f_path)
        else:
            f_store = fleet_store

        if session_manager is _UNSET:
            b_path = os.environ.get("VRP_BACKLOG_DB", os.path.join(eff_data_dir, "order_backlog.sqlite"))
            s_mgr = DispatchSessionManager(b_path)
        else:
            s_mgr = session_manager

        ctx = {
            "routing_engine": re_mod,
            "redis": r_client,
            "owned_redis": owned_redis,
            "map_client": mm_client,
            "owned_map_client": owned_map_client,
            "weather_client": w_client,
            "weather_url": w_url,
            "geocoder": geo_db,
            "confirm_store": c_store,
            "vrp_geocoder": v_geo,
            "fleet_store": f_store,
            "session_manager": s_mgr,
            "storm_active": False,
        }
        app_inst.state.vrp_ctx = ctx
        return ctx

    @asynccontextmanager
    async def lifespan(app_inst: FastAPI):
        ctx = _init_state(app_inst)
        try:
            yield
        finally:
            if ctx.get("owned_map_client") and ctx.get("map_client") is not None:
                try:
                    ctx["map_client"].close()
                except Exception:
                    pass
            if ctx.get("owned_redis") and ctx.get("redis") is not None:
                try:
                    ctx["redis"].close()
                except Exception:
                    pass

    app_inst = FastAPI(
        title="SoosleMap VRP Solver Service",
        description="Standalone VRP ALNS Solver + 5-Tier Geocoding + Dispatch Session Service (0 MiB CCH)",
        version="7.6.0",
        default_response_class=DefaultFastResponse,
        lifespan=lifespan,
    )
    app_inst.state.vrp_ctx = None

    app_inst.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    if os.path.isdir(eff_static_dir):
        app_inst.mount("/static", StaticFiles(directory=eff_static_dir), name="static")

    @app_inst.exception_handler(MapMatrixTimeoutError)
    async def _handle_mm_timeout(_req: Request, exc: MapMatrixTimeoutError):
        return JSONResponse(status_code=504, content={"detail": str(exc)})

    @app_inst.exception_handler(MapMatrixUnavailableError)
    async def _handle_mm_unavailable(_req: Request, exc: MapMatrixUnavailableError):
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @app_inst.exception_handler(MapMatrixResponseError)
    async def _handle_mm_response(_req: Request, exc: MapMatrixResponseError):
        return JSONResponse(status_code=502, content={"detail": str(exc)})

    @app_inst.exception_handler(MapMatrixError)
    async def _handle_mm_generic(_req: Request, exc: MapMatrixError):
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    def _ctx() -> Dict[str, Any]:
        return _init_state(app_inst)

    def _publish_changed_vehicles(session_id: str, res: Any, reason: str) -> None:
        if not isinstance(res, dict):
            return
        changed = res.get("changed_vehicles")
        if changed is None and isinstance(res.get("plan"), dict):
            changed = res["plan"].get("changed_vehicles")
        if changed:
            vrp_event_hub.publish_batch(session_id, changed, reason)

    @app_inst.get("/health", summary="Healthcheck của vrp-solver-service")
    def health(response: Response) -> Dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        ctx = _ctx()
        re_mod = ctx["routing_engine"]
        mm_client = ctx["map_client"]
        return {
            "status": "ok",
            "service": "vrp-solver",
            "backend": "vrp-alns",
            "cch_loaded": False,
            "snap_loaded": False,
            "geocoder_loaded": ctx["geocoder"] is not None,
            "solver_ready": bool(re_mod is not None and hasattr(re_mod, "solve_pdptw_hybrid")),
            "redis_connected": ctx["redis"] is not None,
            "map_matrix_configured": mm_client is not None,
            "map_matrix_url": getattr(mm_client, "base_url", None) if mm_client is not None else None,
        }

    @app_inst.get("/search", summary="Tìm kiếm địa điểm (FTS5 Fuzzy Search)")
    def search_poi(q: str, limit: int = 10):
        ctx = _ctx()
        geo = ctx["geocoder"]
        if geo is None:
            raise HTTPException(status_code=503, detail="GeocodingDB chưa sẵn sàng.")
        results = geo.search_poi(q, user_lat=47.6062, user_lon=-122.3321, limit=limit)
        return [{"name": r.name, "type": r.type, "lat": r.lat, "lon": r.lon, "score": r.score} for r in results]

    @app_inst.get("/fleet", summary="Trang quản lý Danh mục Loại xe & Chia lộ trình (Phase 6.1-B)")
    def fleet_page():
        fpath = os.path.join(eff_static_dir, "fleet.html") if os.path.isdir(eff_static_dir) else None
        if fpath and os.path.isfile(fpath):
            return FileResponse(fpath)
        raise HTTPException(status_code=404, detail="Không tìm thấy fleet.html.")

    @app_inst.get("/", summary="Frontend HTML fallback")
    def root():
        index_path = os.path.join(eff_static_dir, "index.html") if os.path.isdir(eff_static_dir) else None
        if index_path and os.path.isfile(index_path):
            return FileResponse(index_path)
        return {"message": "SoosleMap VRP Solver Service. Truy cap /docs de xem Swagger UI."}

    @app_inst.post("/vrp/import-xlsx", summary="Đọc & kiểm định XLSX 5 sheet + Geocoding 5 tầng Washington")
    async def vrp_import_xlsx(
        file: UploadFile = File(...),
        require_order_items: bool = Query(default=True),
        export_resolved: bool = Query(default=False),
    ):
        ctx = _ctx()
        raw_bytes = await file.read()
        imp = import_vrp_workbook(raw_bytes, require_order_items=require_order_items)
        resolved = ctx["vrp_geocoder"].resolve_batch(imp.locations) if imp.locations else []

        tier_counts: Dict[str, int] = {}
        needs_review_count = 0
        rejected_count = 0
        for loc in resolved:
            t = loc.tier.value
            tier_counts[t] = tier_counts.get(t, 0) + 1
            if loc.needs_review:
                needs_review_count += 1
            if loc.rejected:
                rejected_count += 1

        out: Dict[str, Any] = {
            "ok": imp.ok and rejected_count == 0,
            "xlsx_valid": imp.ok,
            "summary": imp.summary,
            "issues": [iss.dict() for iss in imp.issues],
            "geocoding_summary": {
                "total": len(resolved),
                "needs_review": needs_review_count,
                "rejected": rejected_count,
                "tiers": tier_counts,
            },
            "locations_resolved": [r.dict() for r in resolved],
            "depots": [d.dict() for d in imp.depots],
            "vehicles": [v.dict() for v in imp.vehicles],
            "orders": [o.dict() for o in imp.orders],
            "rules": imp.rules.dict(),
        }
        if export_resolved:
            xlsx_bytes = export_locations_resolved_xlsx(resolved)
            out["locations_resolved_xlsx_b64"] = base64.b64encode(xlsx_bytes).decode("ascii")
        return out

    @app_inst.post("/vrp/import-xlsx/download-resolved", summary="Xuất file Locations_resolved.xlsx")
    async def vrp_download_resolved(file: UploadFile = File(...)):
        ctx = _ctx()
        raw_bytes = await file.read()
        imp = import_vrp_workbook(raw_bytes, require_order_items=False)
        resolved = ctx["vrp_geocoder"].resolve_batch(imp.locations) if imp.locations else []
        xlsx_bytes = export_locations_resolved_xlsx(resolved)
        return Response(
            content=xlsx_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": 'attachment; filename="Locations_resolved.xlsx"'},
        )

    @app_inst.post("/vrp/locations/verify", summary="Bóc tách địa chỉ Mỹ + đối chiếu 5 tầng & SCC qua MapMatrixClient")
    def vrp_verify_location(req: LocationVerifyReq):
        ctx = _ctx()
        return verify_and_resolve_address(
            raw_address=req.raw_address,
            house_number=req.house_number,
            street=req.street,
            city=req.city,
            state=req.state,
            zip_code=req.zip_code,
            location_id=req.location_id,
            name=req.name,
            lat=req.lat,
            lon=req.lon,
            geocoder=ctx["vrp_geocoder"],
            persist_confirmed=req.persist_confirmed,
        )

    @app_inst.get("/vrp/locations/suggest", summary="Gợi ý địa điểm (Location Book: session -> confirmed -> places_fts)")
    def vrp_suggest_locations(
        q: str = Query(default=""),
        session_id: Optional[str] = Query(default=None),
        limit: int = Query(default=10, ge=1, le=30),
    ):
        ctx = _ctx()
        sess_locs = None
        if session_id:
            sess = ctx["session_manager"].get_session(session_id)
            if sess is not None:
                sess_locs = [
                    {
                        "location_id": gl.location_id,
                        "name": gl.name,
                        "raw_address": gl.raw_address,
                        "city": gl.city,
                        "snapped_lat": gl.snapped_lat,
                        "snapped_lon": gl.snapped_lon,
                        "resolved_lat": gl.resolved_lat,
                        "resolved_lon": gl.resolved_lon,
                    }
                    for gl in sess.loc_by_id.values()
                ]
        return {
            "query": q,
            "suggestions": suggest_locations(query=q, geocoder=ctx["vrp_geocoder"], session_locations=sess_locs, limit=limit),
        }

    @app_inst.post("/vrp/locations/{location_id}/confirm", summary="Lưu tọa độ tài xế/điều phối xác nhận (Tầng 2 WAL)")
    def vrp_confirm_location(location_id: str, req: LocationConfirmReq):
        ctx = _ctx()
        ok, s_lat, s_lon, s_dist, reason = ctx["vrp_geocoder"]._snap_point(req.lat, req.lon)
        if not ok:
            raise HTTPException(
                status_code=400,
                detail=f"Tọa độ xác nhận không nằm trong vùng phục vụ / không snap được ({reason}).",
            )
        canon = ""
        if req.street or req.city or req.zip_code:
            canon = parse_us_address(
                house_number=req.house_number,
                street=req.street,
                city=req.city,
                state=req.state,
                zip_code=req.zip_code,
            ).canonical_key
        rec = ctx["confirm_store"].confirm(
            location_id=location_id,
            lat=req.lat,
            lon=req.lon,
            canonical_addr=canon,
            snapped_lat=s_lat,
            snapped_lon=s_lon,
            snap_dist_m=s_dist,
            driver_id=req.driver_id,
            vehicle_id=req.vehicle_id,
            notes=req.notes,
        )
        return {
            "ok": True,
            "location_id": rec.location_id,
            "canonical_addr": rec.canonical_addr,
            "lat": rec.lat,
            "lon": rec.lon,
            "snapped_lat": rec.snapped_lat,
            "snapped_lon": rec.snapped_lon,
            "snap_dist_m": rec.snap_dist_m,
            "confirm_count": rec.confirm_count,
            "updated_at": rec.updated_at,
        }

    @app_inst.get("/vrp/locations/{location_id}", summary="Xem tọa độ Tầng 2 đã xác nhận cho location_id")
    def vrp_get_confirmed_location(location_id: str):
        ctx = _ctx()
        rec = ctx["confirm_store"].get_by_id(location_id)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"Chưa có xác nhận thực tế cho '{location_id}'.")
        return rec.__dict__

    @app_inst.get("/vrp/vehicle-types", summary="Tìm kiếm & liệt kê các loại xe trong Danh mục")
    def list_vehicle_types(q: str = ""):
        items = _ctx()["fleet_store"].list_types(q)
        return {"items": [it.dict() for it in items], "count": len(items)}

    @app_inst.post("/vrp/vehicle-types", summary="Thêm hoặc cập nhật 1 loại xe đặc thù")
    def upsert_vehicle_type(spec: VehicleTypeSpec):
        saved = _ctx()["fleet_store"].upsert(spec)
        return {"ok": True, "item": saved.dict()}

    @app_inst.delete("/vrp/vehicle-types/{type_id}", summary="Xóa 1 loại xe khỏi Danh mục")
    def delete_vehicle_type(type_id: str):
        deleted = _ctx()["fleet_store"].delete(type_id)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"Không tìm thấy type_id '{type_id}'.")
        return {"ok": True, "deleted": type_id}

    @app_inst.post("/vrp/vehicle-types/import-xlsx", summary="Import hàng loạt loại xe từ file XLSX")
    async def import_vehicle_types_from_xlsx(file: UploadFile = File(...)):
        raw = await file.read()
        ok, issues, items = import_vehicle_types_xlsx(_ctx()["fleet_store"], raw)
        return {
            "ok": ok,
            "count": len(items),
            "issues": [iss.dict() for iss in issues],
            "items": [it.dict() for it in items],
        }

    @app_inst.get("/vrp/templates/vehicle-types.xlsx", summary="Tải file XLSX mẫu Danh mục Loại xe")
    def download_vehicle_types_template():
        data = build_vehicle_types_template_xlsx()
        return Response(
            content=data,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": 'attachment; filename="VehicleTypes_template.xlsx"'},
        )

    @app_inst.get("/vrp/templates/orders.xlsx", summary="Tải file XLSX mẫu Đơn hàng 5 sheet")
    def download_orders_template():
        sample_path = os.path.join(_APP_DIR, "vrp", "fixtures", "wa_sample_day.xlsx")
        if not os.path.isfile(sample_path):
            raise HTTPException(status_code=404, detail="Không tìm thấy file mẫu wa_sample_day.xlsx.")
        with open(sample_path, "rb") as f:
            data = f.read()
        return Response(
            content=data,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": 'attachment; filename="Orders_5sheet_template.xlsx"'},
        )

    @app_inst.get("/vrp/templates/orders-stress.xlsx", summary="Tải file XLSX mẫu Phức tạp 200 đơn")
    def download_orders_stress_template():
        sample_path = os.path.join(_APP_DIR, "vrp", "fixtures", "wa_stress_200_orders.xlsx")
        if not os.path.isfile(sample_path):
            raise HTTPException(status_code=404, detail="Không tìm thấy file mẫu wa_stress_200_orders.xlsx.")
        with open(sample_path, "rb") as f:
            data = f.read()
        return Response(
            content=data,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": 'attachment; filename="Orders_200_stress_test.xlsx"'},
        )

    @app_inst.get("/vrp/plan/jobs/{job_id}", summary="Truy vấn trạng thái tiến trình tác vụ lập lịch")
    def vrp_get_plan_job_progress(job_id: str):
        tr = plan_job_registry.get(job_id)
        if tr is None:
            raise HTTPException(status_code=404, detail=f"Không tìm thấy job_id '{job_id}'.")
        return tr.snapshot()

    @app_inst.post("/vrp/plan/jobs/{job_id}/cancel", summary="Đánh dấu hủy theo dõi tiến trình tác vụ lập lịch")
    def vrp_cancel_plan_job(job_id: str):
        tr = plan_job_registry.get(job_id)
        if tr is None:
            return {"ok": True, "cancelled": False}
        tr.cancel()
        return {"ok": True, "cancelled": True}

    @app_inst.get("/vrp/plan/jobs/{job_id}/stream", summary="Luồng SSE thời gian thực cho Trace / TodoQueue lập lịch")
    async def vrp_stream_plan_job_progress(job_id: str, request: Request):
        tr = plan_job_registry.get_or_create(job_id)

        async def _gen():
            last_seq = -1
            while True:
                if await request.is_disconnected():
                    break
                snap_data = await asyncio.to_thread(tr.wait_next, last_seq, 2.0)
                if snap_data["seq"] != last_seq:
                    last_seq = int(snap_data["seq"])
                    yield f"data: {json.dumps(snap_data, ensure_ascii=False)}\n\n"
                else:
                    yield ": keep-alive\n\n"
                if snap_data["state"] in ("completed", "failed", "cancelled"):
                    break

        return StreamingResponse(
            _gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    def _require_solver(ctx: Dict[str, Any], attr: str = "solve_pdptw_hybrid") -> Any:
        re_mod = ctx["routing_engine"]
        if re_mod is None or not hasattr(re_mod, attr):
            raise HTTPException(status_code=503, detail="C++ VRP Solver chưa sẵn sàng.")
        if ctx["map_client"] is None:
            raise HTTPException(status_code=503, detail="MapMatrixClient chưa sẵn sàng.")
        return re_mod

    @app_inst.post("/vrp/plan/day-start", summary="Tiền xử lý XLSX + chọn xe khả dụng + chia lộ trình PDPTW Hybrid")
    async def vrp_plan_day_start(
        file: UploadFile = File(...),
        off_overrides_json: str = Form(default="[]"),
        use_catalog_fleet: bool = Form(default=True),
        alns_max_iterations: int = Form(default=20000),
        time_limit_s: float = Form(default=60.0),
        num_starts: int = Form(default=4),
        current_time: str = Form(default="07:00"),
        time_to_wait_min: float = Form(default=15.0),
        job_id: Optional[str] = Form(default=None),
    ):
        ctx = _ctx()
        re_mod = _require_solver(ctx, "solve_pdptw_hybrid")
        raw = await file.read()
        tracker = plan_job_registry.get_or_create(job_id) if (job_id and str(job_id).strip()) else None
        try:
            ovr_raw = json.loads(off_overrides_json or "[]")
            overrides = [VehicleOffOverride(**x) for x in ovr_raw]
        except Exception as exc:
            if tracker is not None:
                tracker.fail(f"Invalid off_overrides_json: {exc}")
            raise HTTPException(status_code=400, detail=f"off_overrides_json không hợp lệ: {exc}")

        try:
            res = await asyncio.to_thread(
                plan_day_start_from_workbook,
                raw_xlsx=raw,
                geocoder=ctx["vrp_geocoder"],
                fleet_store=ctx["fleet_store"],
                routing_engine_mod=re_mod,
                cch_ctx=None,
                snap_tree=None,
                off_overrides=overrides,
                use_catalog_fleet=use_catalog_fleet,
                alns_max_iterations=alns_max_iterations,
                time_limit_s=time_limit_s,
                num_starts=num_starts,
                max_snap_dist_m=max_interior_snap_dist_m,
                matrix_threads=matrix_threads,
                session_manager=ctx["session_manager"],
                current_time_str=current_time,
                time_to_wait_min=time_to_wait_min,
                redis_client=ctx["redis"],
                progress_tracker=tracker,
                map_matrix_client=ctx["map_client"],
            )
        except Exception as exc:
            if tracker is not None:
                tracker.fail(str(exc))
            raise
        if isinstance(res, dict) and res.get("ok") and res.get("session_id"):
            _publish_changed_vehicles(res["session_id"], res, "DAY_START")
        return res

    @app_inst.post("/vrp/plan/{session_id}/orders/add", summary="Thêm đơn hàng động tức thì")
    def vrp_add_order(session_id: str, payload: dict):
        ctx = _ctx()
        re_mod = _require_solver(ctx, "insert_orders_fast")
        sm = ctx["session_manager"]
        sess = sm.get_session(session_id)
        if sess is None:
            raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")
        res = add_order_to_session(
            session=sess,
            geocoder=ctx["vrp_geocoder"],
            routing_engine_mod=re_mod,
            cch_ctx=None,
            snap_tree=None,
            order_payload=payload,
            current_time_str=payload.get("current_time"),
            matrix_threads=matrix_threads,
            max_snap_dist_m=max_interior_snap_dist_m,
            map_matrix_client=ctx["map_client"],
            redis_client=ctx["redis"],
            session_manager=sm,
        )
        _publish_changed_vehicles(session_id, res, "ORDER_ADDED")
        return res

    @app_inst.post("/vrp/plan/{session_id}/deferred/retry-due", summary="Thử lại các đơn DEFERRED đã tới hạn")
    def vrp_retry_deferred(
        session_id: str,
        current_time: Optional[str] = Query(default=None),
        force_all: bool = Query(default=False),
    ):
        ctx = _ctx()
        re_mod = _require_solver(ctx, "insert_orders_fast")
        sess = ctx["session_manager"].get_session(session_id)
        if sess is None:
            raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")
        res = retry_due_deferred(
            session=sess,
            routing_engine_mod=re_mod,
            current_time_str=current_time,
            force_all=force_all,
            cch_ctx=None,
            snap_tree=None,
            matrix_threads=matrix_threads,
            max_snap_dist_m=max_interior_snap_dist_m,
            map_matrix_client=ctx["map_client"],
        )
        _publish_changed_vehicles(session_id, res, "RETRY_DEFERRED")
        return res

    @app_inst.post("/vrp/plan/{session_id}/reoptimize", summary="Tái tối ưu đội xe")
    def vrp_reoptimize_session(
        session_id: str,
        current_time: Optional[str] = Query(default=None),
        alns_max_iterations: int = Query(default=300, ge=20, le=2000),
        time_limit_s: float = Query(default=5.0, ge=0.5, le=30.0),
        mode: str = Query(default="live_freeze"),
    ):
        ctx = _ctx()
        re_mod = _require_solver(ctx, "solve_pdptw_hybrid")
        sm = ctx["session_manager"]
        sess = sm.get_session(session_id)
        if sess is None:
            raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")
        res = reoptimize_session(
            session=sess,
            routing_engine_mod=re_mod,
            current_time_str=current_time,
            alns_max_iterations=alns_max_iterations,
            time_limit_s=time_limit_s,
            cch_ctx=None,
            snap_tree=None,
            max_snap_dist_m=max_interior_snap_dist_m,
            matrix_threads=matrix_threads,
            redis_client=ctx["redis"],
            mode=mode,
            map_matrix_client=ctx["map_client"],
            session_manager=sm,
        )
        _publish_changed_vehicles(session_id, res, "MANUAL_REOPTIMIZE")
        return res

    @app_inst.post("/vrp/plan/{session_id}/orders/batch-update", summary="Áp dụng hàng loạt thay đổi đơn hàng")
    def vrp_batch_update_orders(session_id: str, payload: dict):
        ctx = _ctx()
        re_mod = _require_solver(ctx, "solve_pdptw_hybrid")
        sm = ctx["session_manager"]
        sess = sm.get_session(session_id)
        if sess is None:
            raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")
        res = batch_update_orders(
            session=sess,
            geocoder=ctx["vrp_geocoder"],
            routing_engine_mod=re_mod,
            cch_ctx=None,
            snap_tree=None,
            payload=payload,
            matrix_threads=matrix_threads,
            max_snap_dist_m=max_interior_snap_dist_m,
            map_matrix_client=ctx["map_client"],
            redis_client=ctx["redis"],
            session_manager=sm,
        )
        _publish_changed_vehicles(session_id, res, "BATCH_UPDATED")
        return res

    @app_inst.get("/vrp/plan/{session_id}/orders/export-xlsx", summary="Xuất file XLSX 5 sheet đơn hàng hiện hành")
    def vrp_export_orders_xlsx(session_id: str):
        sess = _ctx()["session_manager"].get_session(session_id)
        if sess is None:
            raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")
        xlsx_bytes = export_session_orders_xlsx(sess)
        return Response(
            content=xlsx_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": 'attachment; filename="Updated_Orders.xlsx"'},
        )

    @app_inst.get("/vrp/plan/{session_id}/orders/{order_id}", summary="Xem chi tiết 1 đơn hàng hiện hành trong session")
    def vrp_get_order_detail(session_id: str, order_id: str):
        sess = _ctx()["session_manager"].get_session(session_id)
        if sess is None:
            raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")
        det = get_session_order_detail(sess, order_id)
        if det is None:
            raise HTTPException(status_code=404, detail=f"Không tìm thấy đơn {order_id}")
        return det

    @app_inst.post("/vrp/plan/{session_id}/tick", summary="Chu kỳ Rolling-Horizon: đồng bộ metric, retry Deferred & Scoped Re-opt")
    def vrp_rolling_tick_session(
        session_id: str,
        current_time: Optional[str] = Query(default=None),
        force_reopt: bool = Query(default=False),
        alns_max_iterations: int = Query(default=200, ge=20, le=2000),
        time_limit_s: float = Query(default=3.0, ge=0.5, le=30.0),
    ):
        ctx = _ctx()
        re_mod = _require_solver(ctx, "solve_pdptw_hybrid")
        sm = ctx["session_manager"]
        sess = sm.get_session(session_id)
        if sess is None:
            raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")
        res = rolling_tick_session(
            session=sess,
            routing_engine_mod=re_mod,
            cch_ctx=None,
            snap_tree=None,
            weather_engine=None,
            weather_grid=None,
            current_time_str=current_time,
            force_reopt=force_reopt,
            alns_max_iterations=alns_max_iterations,
            time_limit_s=time_limit_s,
            max_snap_dist_m=max_interior_snap_dist_m,
            matrix_threads=matrix_threads,
            redis_client=ctx["redis"],
            map_matrix_client=ctx["map_client"],
            session_manager=sm,
        )
        _publish_changed_vehicles(session_id, res, "ROLLING_TICK")
        return res

    def _apply_weather_wave_via_service(
        *,
        ctx: Dict[str, Any],
        sess: Any,
        wave: str,
        current_time: Optional[str] = None,
        target_cells: Optional[List[int]] = None,
        target_vehicle_id: Optional[str] = None,
        bypass_improve_hysteresis: bool = False,
    ) -> Dict[str, Any]:
        import time as _tm

        re_mod = _require_solver(ctx, "solve_pdptw_hybrid")
        chosen_cells = _collect_wave_cells_for_session(sess, target_cells, target_vehicle_id)
        mm_client = ctx.get("map_client")
        prev_metric_ver: Optional[int] = None
        if mm_client is not None and hasattr(mm_client, "metric"):
            try:
                prev_metric_ver = int(mm_client.metric().get("version", 0))
            except Exception:
                prev_metric_ver = None

        wave_res = _call_weather_simulate_wave(
            weather_client=ctx["weather_client"],
            weather_base_url=ctx["weather_url"],
            payload={
                "wave": wave,
                "target_cells": chosen_cells,
                "current_time": current_time,
                "bypass_improve_hysteresis": bypass_improve_hysteresis,
            },
        )
        if (
            wave_res.get("cch_customized")
            and prev_metric_ver is not None
            and mm_client is not None
            and hasattr(mm_client, "metric")
        ):
            t_wait0 = _tm.perf_counter()
            while (_tm.perf_counter() - t_wait0) < 8.0:
                try:
                    cur_ver = int(mm_client.metric().get("version", 0))
                    if cur_ver > prev_metric_ver:
                        break
                except Exception:
                    break
                _tm.sleep(0.25)

        ctx["storm_active"] = bool(wave_res.get("storm_active", wave == "storm"))
        res = rolling_tick_session(
            session=sess,
            routing_engine_mod=re_mod,
            cch_ctx=None,
            snap_tree=None,
            current_time_str=current_time,
            force_reopt=False,
            max_snap_dist_m=max_interior_snap_dist_m,
            matrix_threads=matrix_threads,
            redis_client=ctx["redis"],
            map_matrix_client=ctx["map_client"],
            session_manager=ctx["session_manager"],
        )
        res["wave"] = wave
        res["storm_active"] = bool(wave_res.get("storm_active", ctx["storm_active"]))
        res["weather_cycle"] = wave_res
        _publish_changed_vehicles(sess.session_id, res, f"WEATHER_WAVE_{wave.upper()}")
        return res

    @app_inst.post("/vrp/plan/{session_id}/simulate-storm", summary="Bật/tắt bão mưa qua weather-ml + Rolling Tick")
    def vrp_simulate_storm(
        session_id: str,
        current_time: Optional[str] = Query(default=None),
        action: str = Query(default="toggle", pattern="^(toggle|storm|clear)$"),
        immediate: bool = Query(default=False),
    ):
        ctx = _ctx()
        _require_solver(ctx, "solve_pdptw_hybrid")
        sess = ctx["session_manager"].get_session(session_id)
        if sess is None:
            raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")
        currently_storm = bool(ctx["storm_active"])
        want_storm = (not currently_storm) if action == "toggle" else (action == "storm")
        return _apply_weather_wave_via_service(
            ctx=ctx,
            sess=sess,
            wave="storm" if want_storm else "clear",
            current_time=current_time,
            bypass_improve_hysteresis=immediate,
        )

    @app_inst.post("/vrp/plan/{session_id}/weather-wave", summary="Kích hoạt wave thời tiết qua weather-ml")
    def vrp_weather_wave(session_id: str, req: WeatherWaveReq):
        ctx = _ctx()
        _require_solver(ctx, "solve_pdptw_hybrid")
        sess = ctx["session_manager"].get_session(session_id)
        if sess is None:
            raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")
        allowed_waves = ("light", "moderate", "heavy", "storm", "snow_ice", "minor_shift", "clear")
        w_norm = req.wave.strip().lower()
        if w_norm not in allowed_waves:
            raise HTTPException(status_code=400, detail=f"wave phải là một trong: {', '.join(allowed_waves)}")
        return _apply_weather_wave_via_service(
            ctx=ctx,
            sess=sess,
            wave=w_norm,
            current_time=req.current_time,
            target_cells=req.target_cells,
            target_vehicle_id=req.target_vehicle_id,
        )

    @app_inst.post("/vrp/plan/{session_id}/apply-speed-multipliers", summary="Áp dụng hệ số tốc độ theo vị trí & kiểm tra drift")
    def vrp_apply_phase7_speed_multipliers(session_id: str, req: Phase7SpeedMultipliersReq):
        ctx = _ctx()
        re_mod = _require_solver(ctx, "solve_pdptw_hybrid")
        sm = ctx["session_manager"]
        sess = sm.get_session(session_id)
        if sess is None:
            raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")

        def _clamp_sp(val: float) -> float:
            return max(0.2, min(1.5, float(val)))

        loc_ov = {str(k): _clamp_sp(v) for k, v in req.location_multipliers.items()}
        prev_loc_ov = getattr(sess, "admin_location_multipliers", {}) or {}
        if loc_ov != prev_loc_ov:
            sess.admin_location_multipliers = loc_ov
            sess._force_admin_loc_sync = True

        if req.trigger_tick:
            res = rolling_tick_session(
                session=sess,
                routing_engine_mod=re_mod,
                cch_ctx=None,
                snap_tree=None,
                current_time_str=req.current_time,
                force_reopt=False,
                max_snap_dist_m=max_interior_snap_dist_m,
                matrix_threads=matrix_threads,
                redis_client=ctx["redis"],
                map_matrix_client=ctx["map_client"],
                session_manager=sm,
            )
        else:
            sync_info = sync_session_metric_and_check_drift(
                session=sess,
                routing_engine_mod=re_mod,
                cch_ctx=None,
                snap_tree=None,
                max_snap_dist_m=max_interior_snap_dist_m,
                matrix_threads=matrix_threads,
                map_matrix_client=ctx["map_client"],
            )
            res = {"ok": True, "metric_sync": sync_info, "reoptimized": False}

        res["model_version"] = req.model_version
        _publish_changed_vehicles(session_id, res, f"ADMIN_OVERRIDE_{req.model_version}")
        return res

    @app_inst.post("/vrp/plan/{session_id}/end-of-day", summary="Chốt ca: chuyển DEFERRED còn lại sang Công việc ngày mai")
    def vrp_end_of_day(session_id: str):
        sm = _ctx()["session_manager"]
        sess = sm.get_session(session_id)
        if sess is None:
            raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")
        return end_of_day_rollover(session=sess, session_manager=sm)

    @app_inst.get("/vrp/plan/{session_id}/backlog/export-xlsx", summary="Xuất file XLSX 5 sheet cho Công việc ngày mai")
    def vrp_export_backlog_xlsx(session_id: str):
        sess = _ctx()["session_manager"].get_session(session_id)
        if sess is None:
            raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")
        xlsx_bytes = export_next_day_backlog_xlsx(sess)
        return Response(
            content=xlsx_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": 'attachment; filename="NextDay_Backlog_orders.xlsx"'},
        )

    @app_inst.get("/vrp/plan/{session_id}/vehicles/{vehicle_id}/geometry", summary="Lấy Polyline5 & điểm dừng của 1 xe")
    def vrp_vehicle_geometry(session_id: str, vehicle_id: str, v: Optional[str] = Query(default=None)):
        ctx = _ctx()
        if ctx["map_client"] is None:
            raise HTTPException(status_code=503, detail="MapMatrixClient chưa sẵn sàng.")
        sess = ctx["session_manager"].get_session(session_id)
        if sess is None:
            raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")

        ep = int(getattr(sess, "route_epoch", 1))
        seq = int(sess.vehicle_route_seq.get(vehicle_id, 1))
        cache_key = f"vrp_geo:{session_id}:{vehicle_id}:{ep}:{seq}"

        if ctx["redis"] is not None:
            try:
                cached_raw = ctx["redis"].get(cache_key)
                if cached_raw:
                    data = json.loads(cached_raw)
                    data["cache_hit"] = True
                    return data
            except Exception:
                pass

        try:
            geo = build_vehicle_route_geometry(
                session=sess,
                vehicle_id=vehicle_id,
                routing_engine_mod=ctx["routing_engine"],
                cch_ctx=None,
                snap_tree=None,
                matrix_threads=matrix_threads,
                map_matrix_client=ctx["map_client"],
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

        geo["cache_hit"] = False
        if ctx["redis"] is not None and geo.get("ok"):
            try:
                ctx["redis"].setex(cache_key, 7200, json.dumps(geo))
            except Exception:
                pass
        return geo

    @app_inst.post("/vrp/plan/{session_id}/geometry-batch", summary="Lấy song song Polyline5 nhiều xe qua MapMatrixClient")
    def vrp_vehicle_geometry_batch(session_id: str, req: GeometryBatchReq):
        ctx = _ctx()
        if ctx["map_client"] is None:
            raise HTTPException(status_code=503, detail="MapMatrixClient chưa sẵn sàng.")
        sess = ctx["session_manager"].get_session(session_id)
        if sess is None:
            raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")
        return build_vehicles_route_geometry_batch(
            session=sess,
            vehicle_ids=req.vehicle_ids or None,
            routing_engine_mod=ctx["routing_engine"],
            cch_ctx=None,
            snap_tree=None,
            redis_client=ctx["redis"],
            matrix_threads=matrix_threads,
            map_matrix_client=ctx["map_client"],
        )

    def _current_vehicle_event_snapshot(sess: Any, vehicle_id: str) -> dict:
        ep = int(getattr(sess, "route_epoch", 1))
        seq = int(sess.vehicle_route_seq.get(vehicle_id, 1))
        return {
            "event": "ROUTE_STATE",
            "session_id": sess.session_id,
            "vehicle_id": vehicle_id,
            "route_epoch": ep,
            "route_seq": seq,
            "route_version": f"{ep}.{seq}",
            "reason": "INITIAL_SNAPSHOT",
        }

    @app_inst.get("/vrp/plan/{session_id}/vehicles/{vehicle_id}/events", summary="SSE stream đẩy thông báo khi lộ trình xe đổi")
    async def vrp_vehicle_sse_events(session_id: str, vehicle_id: str, request: Request):
        sess = _ctx()["session_manager"].get_session(session_id)
        if sess is None:
            raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")

        loop = asyncio.get_running_loop()
        q = vrp_event_hub.subscribe(session_id, vehicle_id, loop)

        async def event_stream():
            try:
                init_ev = _current_vehicle_event_snapshot(sess, vehicle_id)
                yield f"event: route_state\ndata: {json.dumps(init_ev)}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        ev = await asyncio.wait_for(q.get(), timeout=15.0)
                        yield f"event: route_updated\ndata: {json.dumps(ev)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                vrp_event_hub.unsubscribe(session_id, vehicle_id, q)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app_inst.websocket("/vrp/ws/{session_id}/{vehicle_id}")
    async def vrp_vehicle_websocket(websocket: WebSocket, session_id: str, vehicle_id: str):
        """WebSocket 2 chiều cho Driver App: nhận ROUTE_UPDATED push & nhận GPS/PING từ tài xế."""
        sess = _ctx()["session_manager"].get_session(session_id)
        if sess is None:
            await websocket.close(code=4404, reason="Session not found")
            return

        await websocket.accept()
        loop = asyncio.get_running_loop()
        q = vrp_event_hub.subscribe(session_id, vehicle_id, loop)
        try:
            await websocket.send_json(_current_vehicle_event_snapshot(sess, vehicle_id))

            async def _sender():
                while True:
                    ev = await q.get()
                    await websocket.send_json(ev)

            async def _receiver():
                while True:
                    txt = await websocket.receive_text()
                    if txt.strip().upper() == "PING":
                        await websocket.send_json({"event": "PONG", "vehicle_id": vehicle_id})

            t_send = asyncio.create_task(_sender())
            t_recv = asyncio.create_task(_receiver())
            done, pending = await asyncio.wait(
                {t_send, t_recv}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            for task in done:
                exc = task.exception()
                if exc and not isinstance(exc, WebSocketDisconnect):
                    raise exc
        except WebSocketDisconnect:
            pass
        finally:
            vrp_event_hub.unsubscribe(session_id, vehicle_id, q)

    return app_inst


app = create_vrp_app()
