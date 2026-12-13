# pyrefly: ignore [missing-import]
from fastapi import FastAPI, File, Form, Header, HTTPException, Query, Request, Response, UploadFile, WebSocket, WebSocketDisconnect
# pyrefly: ignore [missing-import]
from fastapi.staticfiles import StaticFiles
# pyrefly: ignore [missing-import]
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
try:
    # pyrefly: ignore [missing-import]
    from fastapi.responses import ORJSONResponse as DefaultFastResponse
except Exception:
    DefaultFastResponse = JSONResponse
# pyrefly: ignore [missing-import]
from fastapi.middleware.cors import CORSMiddleware
# pyrefly: ignore [missing-import]
from pydantic import BaseModel
from typing import Any, Optional, List, Set
import asyncio
import base64
import sys
import os
import json
import redis

from app.batcher import SelfClockingBatcher, QueueFullError
from app.coverage import build_or_load_coverage_mask, point_in_coverage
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
from app.vrp.session_store import DispatchSessionManager, export_next_day_backlog_xlsx, export_session_orders_xlsx
from app.vrp.us_address import parse_us_address
from app.vrp.xlsx_importer import import_vrp_workbook
from app.weather.provider import OpenMeteoProvider, FixtureProvider
from app.weather.service import Phase7WeatherService

DATA_DIR = os.environ.get("DATA_DIR", "/app/data")
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
DYNAMIC_METRIC = os.environ.get("DYNAMIC_METRIC", "1") != "0"
BATCHING_ENABLED = os.environ.get("BATCHING", "1") != "0"
ENGINE_THREADS = int(os.environ.get("ENGINE_THREADS", str(min(os.cpu_count() or 2, 2))))
MATRIX_THREADS = int(os.environ.get("MATRIX_THREADS", str(min(os.cpu_count() or 4, 8))))
MAX_SNAP_DIST_M = float(os.environ.get("MAX_SNAP_DIST_M", "5000.0"))
MAX_INTERIOR_SNAP_DIST_M = float(os.environ.get("MAX_INTERIOR_SNAP_DIST_M", "30000.0"))

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "build")))

try:
    # pyrefly: ignore [missing-import]
    import routing_engine
except ImportError as e:
    print(f"[Warning] routing_engine not found: {e}. OK nếu đang dev trên Windows.")
    routing_engine = None

app = FastAPI(
    title="Routing Engine API",
    description="C++ CCH Routing Engine wrapped via Pybind11 (GIL-free + Self-Clocking Batcher)",
    version="2.0.0",
    default_response_class=DefaultFastResponse,
)

# CORS cho phép local dev (browser gọi thẳng API không qua Nginx)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Serve frontend HTML tại /static/
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# Các biến toàn cục nạp lên RAM một lần duy nhất lúc startup
cch_ctx = None
coverage_data = None
snap = None
geocoder = None
vrp_confirm_store: Optional[DriverConfirmationStore] = None
vrp_geocoder: Optional[WA5TierGeocoder] = None
vrp_fleet_store: Optional[FleetTypeCatalogStore] = None
vrp_session_manager: Optional[DispatchSessionManager] = None
cache: redis.Redis = None
admin_overrides: dict = {}
next_override_id: int = 1
weather_grid = None
weather_service: Optional[Phase7WeatherService] = None
WEATHER_FIXTURE_PATH = os.environ.get(
    "WEATHER_FIXTURE",
    os.path.join(os.path.dirname(__file__), "weather", "fixtures", "seattle_heavy_rain.json"),
)
WEATHER_PROVIDER_MODE = os.environ.get("WEATHER_PROVIDER", "openmeteo")
PHASE7_BG_ENABLED = os.environ.get("PHASE7_BG_ENABLED", "1") != "0"


def _build_default_weather_provider(mode: Optional[str] = None):
    m = (mode or WEATHER_PROVIDER_MODE).strip().lower()
    if m == "fixture":
        return FixtureProvider(WEATHER_FIXTURE_PATH)
    return OpenMeteoProvider()


def _ensure_weather_service() -> Phase7WeatherService:
    global weather_service
    prewarm_on = os.environ.get("PREWARM_FLEET_PROFILES", "1") != "0"
    hib_env = os.environ.get("PHASE7_HIBERNATE_WHEN_IDLE")
    if hib_env is not None and hib_env.strip() != "":
        hib_idle = hib_env.strip().lower() not in ("0", "false", "no")
    else:
        # Khi bật PREWARM_FLEET_PROFILES, luồng nền luôn cập nhật sẵn thời tiết lúc rảnh
        # để giữ 3 bản đồ xe tải khớp metric_version mới nhất, tránh phạt ~30s ở lượt bấm Run đầu tiên.
        hib_idle = not prewarm_on
    if weather_service is None:
        weather_service = Phase7WeatherService(
            routing_engine_mod=routing_engine,
            cch_ctx=cch_ctx,
            weather_grid=weather_grid,
            snap_tree=snap,
            session_manager_getter=lambda: vrp_session_manager,
            provider=_build_default_weather_provider(),
            live_log_dir=os.path.join(DATA_DIR, "phase7", "live_log"),
            hibernate_when_idle=hib_idle,
        )
    else:
        weather_service.hibernate_when_idle = hib_idle
        weather_service.bind_engine(
            routing_engine_mod=routing_engine,
            cch_ctx=cch_ctx,
            weather_grid=weather_grid,
            snap_tree=snap,
            session_manager_getter=lambda: vrp_session_manager,
        )
    return weather_service


def _sync_lazy_weather_for_coords(coords, *, connect_segments: bool = True, use_base: bool = False) -> None:
    if use_base or weather_service is None or not weather_service.cch_lazy_dirty:
        return
    weather_service.ensure_fresh_for_coords(coords, connect_segments=connect_segments)


def _refresh_weather_internal(
    provider_mode: Optional[str] = None,
    force_lattice: bool = True,
    force_active: bool = True,
) -> dict:
    if weather_grid is None:
        return {"ok": False, "reason": "weather_grid_not_ready"}
    svc = _ensure_weather_service()
    prov_ovr = _build_default_weather_provider(provider_mode) if provider_mode else None
    try:
        return svc.run_cycle(
            force_lattice=force_lattice,
            force_active=force_active,
            provider_override=prov_ovr,
            customize_cch=True,
        )
    except Exception as exc:
        st = svc.status_dict()
        return {"ok": False, "error": str(exc), "stale": st.get("weather_stale", True)}


@app.on_event("startup")
def load_data():
    global cch_ctx, snap, geocoder, cache, weather_grid, coverage_data

    # --- Kết nối Redis (Application Cache) ---
    redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379")
    try:
        cache = redis.from_url(redis_url, decode_responses=True)
        cache.ping()
        print(f"[startup] Redis connected: {redis_url}")
    except Exception as e:
        print(f"[startup] Redis unavailable: {e}. Tiếp tục không có cache.")
        cache = None

    if routing_engine is None:
        print("[startup] routing_engine không có, bỏ qua nạp dữ liệu.")
        return

    # --- Nạp CCH Topology & Metric lên RAM (bỏ qua CH) ---
    try:
        cch_ctx = routing_engine.CCHEngineContext()
        topo_path = os.path.join(DATA_DIR, "cch_topo.bin")
        metric_path = os.path.join(DATA_DIR, "cch_metric.bin")
        if not routing_engine.load_cch_context(cch_ctx, topo_path, metric_path):
            raise RuntimeError(f"Không thể nạp {topo_path} / {metric_path}")
        print(f"[startup] CCH loaded (version={cch_ctx.metric_version()}, center=({cch_ctx.center_lat:.4f}, {cch_ctx.center_lon:.4f}))")
        if hasattr(routing_engine, "WeatherGrid"):
            weather_grid = routing_engine.WeatherGrid.build(
                cch_ctx.min_lat, cch_ctx.max_lat, cch_ctx.min_lon, cch_ctx.max_lon, 0.1
            )
            print(f"[startup] WeatherGrid built: {weather_grid.num_cells()} cells (0.1 deg)")
    except Exception as e:
        print(f"[startup] Lỗi nạp CCH: {e}")
        cch_ctx = None

    # --- Nạp STR-Tree lên RAM ---
    try:
        snap = routing_engine.SnapTree()
        snap_path = os.path.join(DATA_DIR, "snap_tree.bin")
        if not routing_engine.load_snap_tree(snap, snap_path):
            raise RuntimeError(f"Không thể nạp {snap_path}")
        print(f"[startup] Snap Tree loaded from {snap_path}")
    except Exception as e:
        print(f"[startup] Lỗi nạp snap tree: {e}")
        snap = None

    # --- Nạp hoặc tính vùng phủ Largest-SCC thực tế (coverage_mask.json) ---
    if cch_ctx is not None and snap is not None:
        try:
            cov_path = os.path.join(DATA_DIR, "coverage_mask.json")
            coverage_data = build_or_load_coverage_mask(
                routing_engine,
                cch_ctx,
                snap,
                cov_path,
                max_snap_dist_m=min(MAX_SNAP_DIST_M, 4800.0),
            )
            print(
                f"[startup] Coverage mask ready: {coverage_data.get('active_cells', 0)} active cells, "
                f"{len(coverage_data.get('rings', []))} rings"
            )
        except Exception as e:
            print(f"[startup] Lỗi tạo coverage mask: {e}")
            coverage_data = None

    # --- Mở kết nối GeocodingDB (SQLite, đọc từ ổ cứng khi cần) ---
    global vrp_confirm_store, vrp_geocoder
    db_path = os.path.join(DATA_DIR, "database.sqlite")
    try:
        geocoder = routing_engine.GeocodingDB(db_path)
        print(f"[startup] GeocodingDB connected: {db_path}")
    except Exception as e:
        print(f"[startup] Lỗi kết nối GeocodingDB: {e}")
        geocoder = None

    # --- Khởi tạo SQLite WAL DriverConfirmationStore & 5-Tier WA Geocoder (Phase 6.1-A) ---
    try:
        conf_path = os.environ.get("CONFIRMED_DB_PATH", os.path.join(DATA_DIR, "locations_confirmed.sqlite"))
        vrp_confirm_store = DriverConfirmationStore(conf_path)
        vrp_geocoder = WA5TierGeocoder(
            db_path=db_path,
            confirmation_store=vrp_confirm_store,
            routing_engine_mod=routing_engine,
            cch_ctx=cch_ctx,
            snap_tree=snap,
            coverage_data=coverage_data,
            max_snap_dist_m=MAX_INTERIOR_SNAP_DIST_M,
        )
        print(f"[startup] Phase 6.1-A 5-Tier Geocoder & WAL Store ready: {conf_path}")
    except Exception as e:
        print(f"[startup] Lỗi khởi tạo WA5TierGeocoder: {e}")
        vrp_geocoder = None

    # --- Khởi tạo dịch vụ thời tiết Phase 7 (mô hình LightGBM + 2 lớp Open-Meteo) ---
    try:
        svc = _ensure_weather_service()
        print(
            f"[startup] Phase7WeatherService ready: mode={svc.model.mode}, "
            f"model={svc.model.model_version}, has_arc_classes={getattr(cch_ctx, 'has_arc_classes', False)}",
            flush=True,
        )
        if PHASE7_BG_ENABLED and cch_ctx is not None and weather_grid is not None:
            svc.start_background()
    except Exception as e:
        print(f"[startup] Lỗi khởi tạo Phase7WeatherService: {e}")

    # --- Làm ấm trước (Pre-warm) tối đa 3 hồ sơ xe chủ lực lên RAM ngay sau khi container khởi động ---
    if (
        cch_ctx is not None
        and getattr(cch_ctx, "has_arc_restrictions", False)
        and hasattr(routing_engine, "prewarm_profile_metric")
        and os.environ.get("PREWARM_FLEET_PROFILES", "1") != "0"
    ):
        import threading as _th
        import time as _tm
        from app.routing.tolls import (
            WsdotTollSchedule as _TollSched,
            anchor_toll_datetime as _anchor_toll_dt,
            build_cpp_routing_profile as _build_prof,
            infer_vehicle_defaults as _infer_def,
            profile_signature_for_vehicle as _prof_sig,
        )

        def _bg_prewarm_fleet() -> None:
            try:
                # Đợi chu kỳ thời tiết đầu tiên hoàn tất (tối đa 45s trên ổ mount WSL2 9p) để nạp thẳng trên metric_version mới nhất, tránh bị xoá ngay khi v1 -> v2
                t_wait0 = _tm.perf_counter()
                if PHASE7_BG_ENABLED and weather_service is not None:
                    while (_tm.perf_counter() - t_wait0) < 45.0:
                        st_d = weather_service.status_dict()
                        cyc = st_d.get("cycles_total") if "cycles_total" in st_d else st_d.get("cycle_count", 0)
                        if int(cyc or 0) >= 1:
                            break
                        _tm.sleep(0.3)
                else:
                    _tm.sleep(1.0)
                fstore = _ensure_fleet_store()
                if not fstore.list_types():
                    return
                vehs, _ = fstore.expand_daily_fleet()
                if not vehs:
                    return
                sched = _TollSched()
                default_shift_when = _anchor_toll_dt(25200.0)
                grouped: dict = {}
                for order_idx, v in enumerate(vehs):
                    sg = _prof_sig(v, fuel_price_per_l_usd=1.15)
                    if sg not in grouped:
                        grouped[sg] = [0, order_idx, v]
                    grouped[sg][0] += 1
                # Chọn 3 loại xe nhiều đầu xe nhất, nhưng build theo đúng thứ tự danh mục để nếu user bấm Run ngay lúc đang làm ấm thì dùng chung build_cv tức thì
                top3 = sorted(grouped.values(), key=lambda item: item[0], reverse=True)[:3]
                ranked = [(cnt, v) for cnt, _oidx, v in sorted(top3, key=lambda item: item[1])]
                t0_pw = _tm.perf_counter()
                warmed = 0
                for pidx, (cnt, v) in enumerate(ranked):
                    defs = _infer_def(v.cap_weight_kg, v.features)
                    h_m = float(v.height_m if v.height_m is not None else defs["height_m"])
                    l_m = float(v.length_m if v.length_m is not None else defs["length_m"])
                    emp_kg = float(v.empty_weight_kg if v.empty_weight_kg is not None else defs["empty_weight_kg"])
                    gr_kg = float(v.max_gross_weight_kg if v.max_gross_weight_kg is not None else (emp_kg + v.cap_weight_kg))
                    ax = int(v.axles if v.axles is not None else defs["axles"])
                    ef = float(v.empty_fuel_l_per_km if v.empty_fuel_l_per_km is not None else defs["empty_fuel_l_per_km"])
                    prof = _build_prof(
                        routing_engine,
                        sched,
                        height_m=h_m,
                        gross_weight_kg=gr_kg,
                        length_m=l_m,
                        axles=ax,
                        is_hgv=bool(defs["is_hgv"] or gr_kg > 3500.0),
                        is_hazmat=bool(defs["is_hazmat"] or ("hazmat" in [f.lower() for f in v.features])),
                        avoid_tolls=not bool(getattr(v, "allow_tolls", True)),
                        cost_per_hour_usd=float(v.cost_per_hour),
                        empty_fuel_l_per_km=ef,
                        fuel_price_per_l_usd=1.15,
                        wear_cost_per_km_usd=float(defs["wear_cost_per_km_usd"]),
                        payment_method="good_to_go",
                        when=default_shift_when,
                        profile_id=pidx,
                    )
                    prof.active_units_hint = max(1, int(cnt))
                    if routing_engine.prewarm_profile_metric(cch_ctx, prof, MATRIX_THREADS, False):
                        warmed += 1
                print(
                    f"[startup] Pre-warmed {warmed} core fleet road maps in RAM in "
                    f"{_tm.perf_counter() - t0_pw:.2f}s (metric_version={cch_ctx.metric_version()})",
                    flush=True,
                )
            except Exception as pw_exc:
                print(f"[startup] Fleet profile pre-warm skipped: {pw_exc}", flush=True)

        _th.Thread(target=_bg_prewarm_fleet, name="fleet-profile-prewarm", daemon=True).start()


@app.on_event("shutdown")
def shutdown_services():
    if weather_service is not None:
        weather_service.stop_background()


# ──────────────────────────────────────────────
# Helper: Geocoding với Redis Cache & Center Bias
# ──────────────────────────────────────────────
def geocode_with_cache(query: str) -> dict | None:
    """Chuyển tên POI sang toạ độ. Ưu tiên gần tâm bản đồ đang nạp."""
    cache_key = f"poi:{query.lower().strip()}"

    if cache:
        cached = cache.get(cache_key)
        if cached:
            return json.loads(cached)

    if not geocoder:
        return None

    if cch_ctx is not None:
        results = geocoder.search_poi(query, user_lat=cch_ctx.center_lat, user_lon=cch_ctx.center_lon, limit=1)
    else:
        results = geocoder.search_poi(query, limit=1)
    if not results:
        return None

    top = results[0]
    data = {"lat": top.lat, "lon": top.lon, "name": top.name, "type": top.type}

    if cache:
        cache.setex(cache_key, 86400, json.dumps(data))

    return data


batcher: Optional[SelfClockingBatcher] = None


def _run_cch_batch(reqs: list) -> list:
    return routing_engine.route_batch_cch(cch_ctx, snap, reqs, ENGINE_THREADS, MAX_INTERIOR_SNAP_DIST_M)


def _format_batch_item(item, fmt: str, response: Optional[Response]) -> dict:
    if not item.valid:
        if item.error_code in ("out_of_bounds", "snap_too_far"):
            raise HTTPException(status_code=400, detail=f"Toạ độ không hợp lệ ({item.error_code}).")
        if item.error_code == "engine_not_ready":
            raise HTTPException(status_code=503, detail="CCH Engine chưa sẵn sàng.")
        raise HTTPException(status_code=404, detail="Không tìm thấy đường đi giữa 2 điểm.")

    if response is not None:
        response.headers["X-Metric-Version"] = str(item.metric_version)
        response.headers["Cache-Control"] = "no-store"

    out = {
        "success": True,
        "metric_version": item.metric_version,
        "distance_m": round(item.distance_m, 2),
        "distance_km": round(item.distance_m / 1000.0, 3),
        "time_s": round(item.time_s, 2),
        "time_min": round(item.time_s / 60.0, 2),
        "snap_from": {
            "lat": item.snap_from_lat,
            "lon": item.snap_from_lon,
            "dist_m": round(item.snap_from_dist_m, 1),
            "t": round(item.snap_from_t, 4),
        },
        "snap_to": {
            "lat": item.snap_to_lat,
            "lon": item.snap_to_lon,
            "dist_m": round(item.snap_to_dist_m, 1),
            "t": round(item.snap_to_t, 4),
        },
    }
    if fmt == "polyline":
        out["polyline"] = item.polyline
    else:
        out["path_coords"] = item.path_coords
    return out


async def compute_route(
    lat_a: float,
    lon_a: float,
    lat_b: float,
    lon_b: float,
    mode: int,
    fmt: str = "legacy",
    response: Optional[Response] = None,
    metric: str = "current",
) -> dict:
    global batcher
    use_base = (metric == "base")
    if not cch_ctx or not snap:
        raise HTTPException(status_code=503, detail="CCH Engine chưa sẵn sàng hoặc thiếu file data.")

    # Lớp 1: Kiểm tra Bounding Box nhanh trước khi đưa vào hàng đợi/C++
    if hasattr(cch_ctx, "is_within_bounds"):
        if not cch_ctx.is_within_bounds(lat_a, lon_a) or not cch_ctx.is_within_bounds(lat_b, lon_b):
            raise HTTPException(status_code=400, detail="Toạ độ nằm ngoài phạm vi bản đồ phục vụ.")

    rings = coverage_data.get("rings") if coverage_data else None
    in_cov_a = point_in_coverage(lat_a, lon_a, rings) if rings else True
    in_cov_b = point_in_coverage(lat_b, lon_b, rings) if rings else True

    if not use_base and weather_service is not None and weather_service.cch_lazy_dirty:
        await asyncio.to_thread(
            weather_service.ensure_fresh_for_coords,
            [(lat_a, lon_a), (lat_b, lon_b)],
            connect_segments=True,
        )

    if BATCHING_ENABLED and hasattr(routing_engine, "route_batch_cch"):
        if batcher is None:
            batcher = SelfClockingBatcher(_run_cch_batch, max_batch=64, max_queue=1024, deadline_s=2.0)
        req_obj = routing_engine.BatchRouteReq()
        req_obj.lat_a = lat_a
        req_obj.lon_a = lon_a
        req_obj.lat_b = lat_b
        req_obj.lon_b = lon_b
        req_obj.mode = mode
        req_obj.include_polyline = (fmt == "polyline")
        req_obj.include_coords = (fmt != "polyline")
        req_obj.use_base_metric = use_base
        try:
            item = await batcher.submit(req_obj)
        except QueueFullError:
            raise HTTPException(
                status_code=503,
                detail="Hệ thống quá tải, vui lòng thử lại.",
                headers={"Retry-After": "1"},
            )
        except asyncio.TimeoutError:
            raise HTTPException(status_code=504, detail="Hết thời gian chờ xử lý tuyến đường.")
        if item.valid and ((not in_cov_a and item.snap_from_dist_m > MAX_SNAP_DIST_M) or
                          (not in_cov_b and item.snap_to_dist_m > MAX_SNAP_DIST_M)):
            raise HTTPException(status_code=400, detail="Toạ độ không hợp lệ (snap_too_far).")
        return _format_batch_item(item, fmt, response)

    # Fallback trực tiếp (khi BATCHING=0) — đã nhả GIL ở tầng C++
    snap_from = routing_engine.snap_nearest_cch_cached(snap, cch_ctx, lat_a, lon_a)
    snap_to   = routing_engine.snap_nearest_cch_cached(snap, cch_ctx, lat_b, lon_b)

    limit_a = MAX_INTERIOR_SNAP_DIST_M if in_cov_a else MAX_SNAP_DIST_M
    limit_b = MAX_INTERIOR_SNAP_DIST_M if in_cov_b else MAX_SNAP_DIST_M
    if not snap_from.valid or not snap_to.valid or snap_from.dist_m > limit_a or snap_to.dist_m > limit_b:
        raise HTTPException(status_code=400, detail="Toạ độ không nằm trên bản đồ hoặc quá xa đường đi.")

    route = routing_engine.find_shortest_path_cch_endpoints(cch_ctx, snap_from, snap_to, use_base)

    if not route.valid:
        raise HTTPException(status_code=404, detail="Không tìm thấy đường đi giữa 2 điểm.")

    if response is not None:
        response.headers["X-Metric-Version"] = str(route.metric_version)
        response.headers["Cache-Control"] = "no-store"

    out = {
        "success": True,
        "metric_version": route.metric_version,
        "distance_m": round(route.distance_m, 2),
        "distance_km": round(route.distance_m / 1000.0, 3),
        "time_s": round(route.time_s, 2),
        "time_min": round(route.time_s / 60.0, 2),
        "snap_from": {
            "lat": snap_from.proj_lat,
            "lon": snap_from.proj_lon,
            "dist_m": round(snap_from.dist_m, 1),
            "t": round(snap_from.t, 4)
        },
        "snap_to": {
            "lat": snap_to.proj_lat,
            "lon": snap_to.proj_lon,
            "dist_m": round(snap_to.dist_m, 1),
            "t": round(snap_to.t, 4)
        },
    }
    if fmt == "polyline" and hasattr(routing_engine, "encode_polyline"):
        out["polyline"] = routing_engine.encode_polyline(route.path_coords)
    else:
        out["path_coords"] = route.path_coords
    return out


from app.routing.tolls import WsdotTollSchedule, build_cpp_routing_profile
class CoordsRouteRequest(BaseModel):
    lat_a: float
    lon_a: float
    lat_b: float
    lon_b: float
    mode: int = 1  # 1 = MODE_CAR
    profile: Optional[str] = None
    weight_kg: Optional[float] = None
    height_m: Optional[float] = None
    length_m: Optional[float] = None
    axles: Optional[int] = None
    hazmat: bool = False
    avoid_tolls: bool = False
    payment_method: Optional[str] = None

@app.post("/route/coords", summary="Tìm đường từ toạ độ GPS")
async def route_from_coords(req: CoordsRouteRequest, response: Response, format: str = "legacy", metric: str = "current"):
    has_prof_ovr = any([
        req.profile is not None,
        req.weight_kg is not None,
        req.height_m is not None,
        req.length_m is not None,
        req.axles is not None,
        req.hazmat,
        req.avoid_tolls,
        req.payment_method is not None,
    ])
    if not has_prof_ovr:
        return await compute_route(req.lat_a, req.lon_a, req.lat_b, req.lon_b, req.mode, format, response, metric)

    if not cch_ctx or not snap:
        raise HTTPException(status_code=503, detail="CCH Routing engine chưa sẵn sàng")
    use_base = (metric or "current").lower() == "base"
    if not use_base and weather_service is not None and weather_service.cch_lazy_dirty:
        await asyncio.to_thread(
            weather_service.ensure_fresh_for_coords,
            [(req.lat_a, req.lon_a), (req.lat_b, req.lon_b)],
            connect_segments=True,
        )
    sched = WsdotTollSchedule()
    prof = build_cpp_routing_profile(
        routing_engine,
        sched,
        profile_name=req.profile,
        height_m=req.height_m,
        gross_weight_kg=req.weight_kg,
        length_m=req.length_m,
        axles=req.axles,
        is_hazmat=req.hazmat,
        avoid_tolls=req.avoid_tolls,
        payment_method=req.payment_method,
    )
    snap_from = routing_engine.snap_nearest_cch_for_profile(snap, cch_ctx, prof, req.lat_a, req.lon_a)
    snap_to = routing_engine.snap_nearest_cch_for_profile(snap, cch_ctx, prof, req.lat_b, req.lon_b)
    if not snap_from.valid or not snap_to.valid or snap_from.dist_m > MAX_SNAP_DIST_M or snap_to.dist_m > MAX_SNAP_DIST_M:
        raise HTTPException(status_code=400, detail="Toạ độ không hợp lệ hoặc nằm ngoài mạng đường cho loại xe này.")
    route = routing_engine.find_shortest_path_cch_profile(cch_ctx, snap_from, snap_to, prof, use_base)
    if not route.valid:
        raise HTTPException(status_code=404, detail="Không tìm thấy đường đi hợp lệ cho loại xe này.")
    if response is not None:
        response.headers["X-Metric-Version"] = str(route.metric_version)
        response.headers["Cache-Control"] = "no-store"
    out = {
        "success": True,
        "metric_version": route.metric_version,
        "distance_m": round(route.distance_m, 2),
        "distance_km": round(route.distance_m / 1000.0, 3),
        "time_s": round(route.time_s, 2),
        "time_min": round(route.time_s / 60.0, 2),
        "toll_usd": round(float(route.toll_usd), 2),
        "tolls_crossed": sched.describe_gantries(list(route.gantries_crossed), axles=prof.axles, payment_method=req.payment_method),
        "estimated_fuel_usd": round(float(route.estimated_fuel_usd), 2),
        "generalized_cost_usd": round(float(route.generalized_cost_usd), 2),
        "snap_from": {"lat": snap_from.proj_lat, "lon": snap_from.proj_lon, "dist_m": round(snap_from.dist_m, 1), "t": round(snap_from.t, 4)},
        "snap_to": {"lat": snap_to.proj_lat, "lon": snap_to.proj_lon, "dist_m": round(snap_to.dist_m, 1), "t": round(snap_to.t, 4)},
    }
    if (format or "legacy").lower() == "polyline" and hasattr(routing_engine, "encode_polyline"):
        out["polyline"] = routing_engine.encode_polyline(route.path_coords)
    else:
        out["path_coords"] = route.path_coords
    return out


# ──────────────────────────────────────────────
# Endpoint 2: Nhận tên địa điểm (POI) — dùng cho thanh tìm kiếm
# ──────────────────────────────────────────────
class PoiRouteRequest(BaseModel):
    from_poi: str
    to_poi: str
    mode: int = 1

@app.post("/route/poi", summary="Tìm đường từ tên địa điểm (Geocoding + Routing)")
async def route_from_poi(req: PoiRouteRequest, response: Response, format: str = "legacy", metric: str = "current"):
    origin = geocode_with_cache(req.from_poi)
    if not origin:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy địa điểm: '{req.from_poi}'")

    destination = geocode_with_cache(req.to_poi)
    if not destination:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy địa điểm: '{req.to_poi}'")

    result = await compute_route(origin["lat"], origin["lon"], destination["lat"], destination["lon"], req.mode, format, response, metric)
    result["from"] = origin
    result["to"] = destination
    return result


# ──────────────────────────────────────────────
# Endpoint 3: Tìm kiếm địa điểm (Autocomplete / Suggestion)
# ──────────────────────────────────────────────
@app.get("/search", summary="Tìm kiếm địa điểm (FTS5 Fuzzy Search)")
def search_poi(q: str, limit: int = 10):
    if not geocoder:
        raise HTTPException(status_code=503, detail="GeocodingDB chưa sẵn sàng.")
    if cch_ctx is not None:
        results = geocoder.search_poi(q, user_lat=cch_ctx.center_lat, user_lon=cch_ctx.center_lon, limit=limit)
    else:
        results = geocoder.search_poi(q, limit=limit)
    return [{"name": r.name, "type": r.type, "lat": r.lat, "lon": r.lon, "score": r.score} for r in results]


# ──────────────────────────────────────────────
# Endpoint 4: Quản lý & Giám sát Metric Động (P3.3)
# ──────────────────────────────────────────────
def _verify_admin(authorization: Optional[str]):
    if not ADMIN_TOKEN:
        return  # Cho phép trong môi trường dev khi chưa cấu hình ADMIN_TOKEN
    if not authorization or authorization != f"Bearer {ADMIN_TOKEN}":
        raise HTTPException(status_code=401, detail="Unauthorized admin token.")


class MetricOverrideReq(BaseModel):
    bbox: Optional[List[float]] = None  # [min_lat, min_lon, max_lat, max_lon]
    edge_ids: Optional[List[int]] = None
    speed_mult: float = 1.0
    closed: bool = False
    ttl_s: int = 3600  # Mặc định 1 giờ (tránh hết hạn sớm do độ trễ mạng/rebuild; 0 = vĩnh viễn)
    reason: str = ""


class MetricBatchReq(BaseModel):
    overrides: List[MetricOverrideReq]


@app.get("/metric", summary="Trạng thái Metric Snapshot hiện hành")
def get_metric_status():
    return {
        "backend": "cch",
        "dynamic_metric_enabled": DYNAMIC_METRIC,
        "version": cch_ctx.metric_version() if cch_ctx else 0,
        "source": cch_ctx.metric_source() if cch_ctx else "none",
        "created_unix_ms": cch_ctx.metric_created_unix_ms() if cch_ctx else 0,
        "overrides_active": len(admin_overrides),
    }


@app.post("/admin/metric/override", summary="Thêm override trọng số (nội bộ)")
def add_metric_override(req: MetricOverrideReq, authorization: Optional[str] = Header(default=None)):
    global next_override_id
    _verify_admin(authorization)
    if not DYNAMIC_METRIC:
        raise HTTPException(status_code=400, detail="DYNAMIC_METRIC đang tắt (DYNAMIC_METRIC=0).")
    oid = next_override_id
    next_override_id += 1
    data = req.dict()
    if data["ttl_s"] > 0 and data["ttl_s"] < 30:
        data["ttl_s"] = 30  # Ngưỡng an toàn tối thiểu 30s để kịp qua debounce + rebuild
    admin_overrides[oid] = data
    return {"override_id": oid, "queued_for_batch": True, "overrides_active": len(admin_overrides)}


@app.post("/admin/metric/batch", summary="Nạp hàng loạt overrides từ UI/AI model (1 lần rebuild)")
def add_metric_batch(req: MetricBatchReq, authorization: Optional[str] = Header(default=None)):
    global next_override_id
    _verify_admin(authorization)
    if not DYNAMIC_METRIC:
        raise HTTPException(status_code=400, detail="DYNAMIC_METRIC đang tắt (DYNAMIC_METRIC=0).")
    ids = []
    for ov in req.overrides:
        oid = next_override_id
        next_override_id += 1
        admin_overrides[oid] = ov.dict()
        ids.append(oid)
    return {"override_ids": ids, "count": len(ids), "overrides_active": len(admin_overrides)}


@app.delete("/admin/metric/override/{override_id}", summary="Gỡ override theo ID")
def delete_metric_override(override_id: int, authorization: Optional[str] = Header(default=None)):
    _verify_admin(authorization)
    if override_id not in admin_overrides:
        raise HTTPException(status_code=404, detail="Không tìm thấy override_id.")
    del admin_overrides[override_id]
    return {"deleted": override_id, "overrides_active": len(admin_overrides)}


@app.post("/admin/metric/rebuild", summary="Ép rebuild metric thủ công")
def force_metric_rebuild(authorization: Optional[str] = Header(default=None)):
    _verify_admin(authorization)
    return {"status": "scheduled", "version": cch_ctx.metric_version() if cch_ctx else 0}


@app.get("/weather/status", summary="Trạng thái dịch vụ thời tiết & mô hình Phase 7")
def get_weather_status(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return _ensure_weather_service().status_dict()


@app.get("/weather/cells", summary="GeoJSON lưới ô thời tiết, nguồn dữ liệu, alpha theo 4 loại đường & hệ số đã áp")
def get_weather_cells(response: Response, active_only: bool = Query(default=False)):
    response.headers["Cache-Control"] = "no-store"
    if weather_grid is None:
        return {"type": "FeatureCollection", "features": []}
    return _ensure_weather_service().to_geojson(weather_grid, active_only=active_only)


@app.post("/admin/weather/refresh", summary="Chạy ngay 1 chu kỳ lấy thời tiết & cập nhật hệ số Phase 7")
def refresh_weather(
    provider: Optional[str] = None,
    force_lattice: bool = Query(default=True),
    force_active: bool = Query(default=True),
    authorization: Optional[str] = Header(default=None),
):
    _verify_admin(authorization)
    return _refresh_weather_internal(provider, force_lattice=force_lattice, force_active=force_active)


from collections import OrderedDict
import uuid

matrix_sessions: "OrderedDict[str, object]" = OrderedDict()
MAX_MATRIX_SESSIONS = 4


class MatrixPoint(BaseModel):
    lat: float
    lon: float
    id: Optional[str] = None


class MatrixRequest(BaseModel):
    points: List[MatrixPoint] = []
    matrix_id: Optional[str] = None
    new_points: List[MatrixPoint] = []
    metric: str = "current"
    flat: bool = False
    store_session: bool = True
    profile: Optional[str] = None
    weight_kg: Optional[float] = None
    height_m: Optional[float] = None
    length_m: Optional[float] = None
    axles: Optional[int] = None
    hazmat: bool = False
    avoid_tolls: bool = False
    payment_method: Optional[str] = None


def _serialize_matrix_result(mat, point_ids: List[Optional[str]], matrix_id: Optional[str], flat: bool) -> dict:
    n = int(mat.n)
    stops_out = []
    for idx, sm in enumerate(mat.stops):
        stops_out.append({
            "index": idx,
            "id": point_ids[idx] if idx < len(point_ids) else None,
            "valid": bool(sm.valid),
            "error_code": sm.error_code,
            "proj_lat": round(sm.proj_lat, 6) if sm.valid else None,
            "proj_lon": round(sm.proj_lon, 6) if sm.valid else None,
            "snap_dist_m": round(sm.snap_dist_m, 1) if sm.valid else None,
        })

    has_tolls = hasattr(mat, "toll_usd") and len(mat.toll_usd) == n * n
    if flat:
        time_out = [None if r == 0 else round(t, 2) for r, t in zip(mat.reachable, mat.time_s)]
        dist_out = [None if r == 0 else round(d, 2) for r, d in zip(mat.reachable, mat.dist_m)]
        toll_out = [None if r == 0 else round(tl, 2) for r, tl in zip(mat.reachable, mat.toll_usd)] if has_tolls else None
    else:
        time_out = []
        dist_out = []
        toll_out = [] if has_tolls else None
        reach = mat.reachable
        ts = mat.time_s
        dm = mat.dist_m
        tlm = mat.toll_usd if has_tolls else None
        for i in range(n):
            base = i * n
            time_out.append([None if reach[base + j] == 0 else round(ts[base + j], 2) for j in range(n)])
            dist_out.append([None if reach[base + j] == 0 else round(dm[base + j], 2) for j in range(n)])
            if has_tolls:
                toll_out.append([None if reach[base + j] == 0 else round(tlm[base + j], 2) for j in range(n)])

    res = {
        "success": bool(mat.valid),
        "matrix_id": matrix_id,
        "n": n,
        "metric_version": int(mat.metric_version),
        "recomputed_full": bool(mat.recomputed_full),
        "compute_ms": round(float(mat.compute_ms), 2),
        "stops": stops_out,
        "time_s": time_out,
        "dist_m": dist_out,
    }
    if toll_out is not None:
        res["toll_usd"] = toll_out
    return res


@app.post("/route/matrix", summary="Ma trận CCH đa kênh (time_s, dist_m, toll_usd) & mở rộng động (N+m)x(N+m)")
def compute_route_matrix(req: MatrixRequest, response: Response):
    if not cch_ctx or not snap or not hasattr(routing_engine, "compute_cch_matrix"):
        raise HTTPException(status_code=503, detail="CCH Matrix Engine chưa sẵn sàng.")
    use_base = (req.metric == "base")
    if req.matrix_id:
        _sync_lazy_weather_for_coords(
            [(p.lat, p.lon) for p in req.new_points],
            connect_segments=False,
            use_base=use_base,
        )
    elif req.points:
        _sync_lazy_weather_for_coords(
            [(p.lat, p.lon) for p in req.points],
            connect_segments=False,
            use_base=use_base,
        )
    has_prof_ovr = any([
        req.profile is not None,
        req.weight_kg is not None,
        req.height_m is not None,
        req.length_m is not None,
        req.axles is not None,
        req.hazmat,
        req.avoid_tolls,
        req.payment_method is not None,
    ])

    if req.matrix_id:
        entry = matrix_sessions.get(req.matrix_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="Không tìm thấy matrix_id hoặc session đã hết hạn.")
        if len(entry) == 3:
            prev_mat, prev_ids, prev_prof = entry
        else:
            prev_mat, prev_ids = entry
            prev_prof = None
        new_inputs = [routing_engine.MatrixStopInput(p.lat, p.lon) for p in req.new_points]
        use_prof = prev_prof
        if use_prof is None and has_prof_ovr:
            sched = WsdotTollSchedule()
            use_prof = build_cpp_routing_profile(
                routing_engine,
                sched,
                profile_name=req.profile,
                height_m=req.height_m,
                gross_weight_kg=req.weight_kg,
                length_m=req.length_m,
                axles=req.axles,
                is_hazmat=req.hazmat,
                avoid_tolls=req.avoid_tolls,
                payment_method=req.payment_method,
            )
        if use_prof is not None and hasattr(routing_engine, "expand_cch_matrix_for_profile"):
            mat = routing_engine.expand_cch_matrix_for_profile(
                cch_ctx, snap, prev_mat, new_inputs, use_prof, MATRIX_THREADS, MAX_INTERIOR_SNAP_DIST_M, use_base
            )
        else:
            mat = routing_engine.expand_cch_matrix(
                cch_ctx, snap, prev_mat, new_inputs, MATRIX_THREADS, MAX_INTERIOR_SNAP_DIST_M, use_base
            )
        all_ids = list(prev_ids) + [p.id for p in req.new_points]
        mid = req.matrix_id
        if req.store_session:
            matrix_sessions.move_to_end(mid)
            matrix_sessions[mid] = (mat, all_ids, use_prof)
    else:
        if not req.points:
            raise HTTPException(status_code=400, detail="Cần cung cấp danh sách points hoặc matrix_id.")
        if len(req.points) > 2500:
            raise HTTPException(status_code=400, detail="Số điểm vượt quá giới hạn an toàn (2500 điểm).")
        inputs = [routing_engine.MatrixStopInput(p.lat, p.lon) for p in req.points]
        saved_prof = None
        if has_prof_ovr and hasattr(routing_engine, "compute_cch_matrix_for_profile"):
            sched = WsdotTollSchedule()
            saved_prof = build_cpp_routing_profile(
                routing_engine,
                sched,
                profile_name=req.profile,
                height_m=req.height_m,
                gross_weight_kg=req.weight_kg,
                length_m=req.length_m,
                axles=req.axles,
                is_hazmat=req.hazmat,
                avoid_tolls=req.avoid_tolls,
                payment_method=req.payment_method,
            )
            mat = routing_engine.compute_cch_matrix_for_profile(
                cch_ctx, snap, inputs, saved_prof, MATRIX_THREADS, MAX_INTERIOR_SNAP_DIST_M, use_base
            )
        else:
            mat = routing_engine.compute_cch_matrix(
                cch_ctx, snap, inputs, MATRIX_THREADS, MAX_INTERIOR_SNAP_DIST_M, use_base
            )
        all_ids = [p.id for p in req.points]
        mid = None
        if req.store_session:
            mid = uuid.uuid4().hex[:12]
            matrix_sessions[mid] = (mat, all_ids, saved_prof)
            while len(matrix_sessions) > MAX_MATRIX_SESSIONS:
                matrix_sessions.popitem(last=False)

    response.headers["X-Metric-Version"] = str(int(mat.metric_version))
    response.headers["Cache-Control"] = "no-store"
    return _serialize_matrix_result(mat, all_ids, mid, req.flat)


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


def _ensure_vrp_geocoder() -> WA5TierGeocoder:
    global vrp_confirm_store, vrp_geocoder
    if vrp_geocoder is None:
        conf_path = os.environ.get("CONFIRMED_DB_PATH", os.path.join(DATA_DIR, "locations_confirmed.sqlite"))
        if vrp_confirm_store is None:
            vrp_confirm_store = DriverConfirmationStore(conf_path)
        vrp_geocoder = WA5TierGeocoder(
            db_path=os.path.join(DATA_DIR, "database.sqlite"),
            confirmation_store=vrp_confirm_store,
            routing_engine_mod=routing_engine,
            cch_ctx=cch_ctx,
            snap_tree=snap,
            coverage_data=coverage_data,
            max_snap_dist_m=MAX_INTERIOR_SNAP_DIST_M,
        )
    return vrp_geocoder


@app.post("/vrp/import-xlsx", summary="Đọc & kiểm định XLSX 5 sheet + Geocoding 5 tầng Washington (Phase 6.1-A)")
async def vrp_import_xlsx(
    file: UploadFile = File(...),
    require_order_items: bool = Query(default=True),
    export_resolved: bool = Query(default=False),
):
    raw_bytes = await file.read()
    imp = import_vrp_workbook(raw_bytes, require_order_items=require_order_items)
    geo = _ensure_vrp_geocoder()
    resolved = geo.resolve_batch(imp.locations) if imp.locations else []

    tier_counts: dict = {}
    needs_review_count = 0
    rejected_count = 0
    for loc in resolved:
        t = loc.tier.value
        tier_counts[t] = tier_counts.get(t, 0) + 1
        if loc.needs_review:
            needs_review_count += 1
        if loc.rejected:
            rejected_count += 1

    out = {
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


@app.post("/vrp/import-xlsx/download-resolved", summary="Xuất file Locations_resolved.xlsx để điều phối viên hiệu đính")
async def vrp_download_resolved(file: UploadFile = File(...)):
    raw_bytes = await file.read()
    imp = import_vrp_workbook(raw_bytes, require_order_items=False)
    geo = _ensure_vrp_geocoder()
    resolved = geo.resolve_batch(imp.locations) if imp.locations else []
    xlsx_bytes = export_locations_resolved_xlsx(resolved)
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="Locations_resolved.xlsx"'},
    )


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


@app.post("/vrp/locations/verify", summary="Bóc tách địa chỉ Mỹ (CRF/libpostal) + đối chiếu 5 tầng & SCC")
def vrp_verify_location(req: LocationVerifyReq):
    geo = _ensure_vrp_geocoder()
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
        geocoder=geo,
        persist_confirmed=req.persist_confirmed,
    )


@app.get("/vrp/locations/suggest", summary="Gợi ý địa điểm (Location Book: session -> confirmed -> places_fts)")
def vrp_suggest_locations(
    q: str = Query(default=""),
    session_id: Optional[str] = Query(default=None),
    limit: int = Query(default=10, ge=1, le=30),
):
    geo = _ensure_vrp_geocoder()
    sess_locs = None
    if session_id:
        sm = _ensure_session_manager()
        sess = sm.get_session(session_id)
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
        "suggestions": suggest_locations(query=q, geocoder=geo, session_locations=sess_locs, limit=limit),
    }


@app.post("/vrp/locations/{location_id}/confirm", summary="Lưu tọa độ tài xế/điều phối xác nhận (Tầng 2 WAL)")
def vrp_confirm_location(location_id: str, req: LocationConfirmReq):
    geo = _ensure_vrp_geocoder()
    ok, s_lat, s_lon, s_dist, reason = geo._snap_point(req.lat, req.lon)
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
    assert vrp_confirm_store is not None
    rec = vrp_confirm_store.confirm(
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


@app.get("/vrp/locations/{location_id}", summary="Xem tọa độ Tầng 2 đã xác nhận cho location_id")
def vrp_get_confirmed_location(location_id: str):
    _ensure_vrp_geocoder()
    assert vrp_confirm_store is not None
    rec = vrp_confirm_store.get_by_id(location_id)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"Chưa có xác nhận thực tế cho '{location_id}'.")
    return rec.__dict__


def _ensure_fleet_store() -> FleetTypeCatalogStore:
    global vrp_fleet_store
    if vrp_fleet_store is None:
        fpath = os.environ.get("FLEET_DB_PATH", os.path.join(DATA_DIR, "fleet_catalog.sqlite"))
        vrp_fleet_store = FleetTypeCatalogStore(fpath)
    return vrp_fleet_store


@app.get("/fleet", summary="Trang quản lý Danh mục Loại xe & Chia lộ trình (Phase 6.1-B)")
def fleet_page():
    fpath = os.path.join(STATIC_DIR, "fleet.html") if os.path.isdir(STATIC_DIR) else None
    if fpath and os.path.isfile(fpath):
        return FileResponse(fpath)
    raise HTTPException(status_code=404, detail="Không tìm thấy fleet.html.")


@app.get("/vrp/vehicle-types", summary="Tìm kiếm & liệt kê các loại xe trong Danh mục")
def list_vehicle_types(q: str = ""):
    store = _ensure_fleet_store()
    items = store.list_types(q)
    return {"items": [it.dict() for it in items], "count": len(items)}


@app.post("/vrp/vehicle-types", summary="Thêm hoặc cập nhật 1 loại xe đặc thù")
def upsert_vehicle_type(spec: VehicleTypeSpec):
    store = _ensure_fleet_store()
    saved = store.upsert(spec)
    return {"ok": True, "item": saved.dict()}


@app.delete("/vrp/vehicle-types/{type_id}", summary="Xóa 1 loại xe khỏi Danh mục")
def delete_vehicle_type(type_id: str):
    store = _ensure_fleet_store()
    deleted = store.delete(type_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy type_id '{type_id}'.")
    return {"ok": True, "deleted": type_id}


@app.post("/vrp/vehicle-types/import-xlsx", summary="Import hàng loạt loại xe từ file XLSX")
async def import_vehicle_types_from_xlsx(file: UploadFile = File(...)):
    store = _ensure_fleet_store()
    raw = await file.read()
    ok, issues, items = import_vehicle_types_xlsx(store, raw)
    if (
        ok
        and items
        and cch_ctx is not None
        and getattr(cch_ctx, "has_arc_restrictions", False)
        and hasattr(routing_engine, "prewarm_profile_metric")
        and os.environ.get("PREWARM_FLEET_PROFILES", "1") != "0"
    ):
        import threading as _th
        from app.routing.tolls import (
            WsdotTollSchedule as _TollSched,
            anchor_toll_datetime as _anchor_toll_dt,
            build_cpp_routing_profile as _build_prof,
            infer_vehicle_defaults as _infer_def,
            profile_signature_for_vehicle as _prof_sig,
        )

        def _bg_reprewarm() -> None:
            try:
                vehs, _ = store.expand_daily_fleet()
                if not vehs:
                    return
                sched = _TollSched()
                when_dt = _anchor_toll_dt(25200.0)
                grouped: dict = {}
                for oidx, v in enumerate(vehs):
                    sg = _prof_sig(v, fuel_price_per_l_usd=1.15)
                    if sg not in grouped:
                        grouped[sg] = [0, oidx, v]
                    grouped[sg][0] += 1
                top3 = sorted(grouped.values(), key=lambda it: it[0], reverse=True)[:3]
                ranked = [(cnt, v) for cnt, _oidx, v in sorted(top3, key=lambda it: it[1])]
                for pidx, (cnt, v) in enumerate(ranked):
                    defs = _infer_def(v.cap_weight_kg, v.features)
                    h_m = float(v.height_m if v.height_m is not None else defs["height_m"])
                    l_m = float(v.length_m if v.length_m is not None else defs["length_m"])
                    emp_kg = float(v.empty_weight_kg if v.empty_weight_kg is not None else defs["empty_weight_kg"])
                    gr_kg = float(v.max_gross_weight_kg if v.max_gross_weight_kg is not None else (emp_kg + v.cap_weight_kg))
                    ax = int(v.axles if v.axles is not None else defs["axles"])
                    ef = float(v.empty_fuel_l_per_km if v.empty_fuel_l_per_km is not None else defs["empty_fuel_l_per_km"])
                    prof = _build_prof(
                        routing_engine,
                        sched,
                        height_m=h_m,
                        gross_weight_kg=gr_kg,
                        length_m=l_m,
                        axles=ax,
                        is_hgv=bool(defs["is_hgv"] or gr_kg > 3500.0),
                        is_hazmat=bool(defs["is_hazmat"] or ("hazmat" in [f.lower() for f in v.features])),
                        avoid_tolls=not bool(getattr(v, "allow_tolls", True)),
                        cost_per_hour_usd=float(v.cost_per_hour),
                        empty_fuel_l_per_km=ef,
                        fuel_price_per_l_usd=1.15,
                        wear_cost_per_km_usd=float(defs["wear_cost_per_km_usd"]),
                        payment_method="good_to_go",
                        when=when_dt,
                        profile_id=pidx,
                    )
                    prof.active_units_hint = max(1, int(cnt))
                    routing_engine.prewarm_profile_metric(cch_ctx, prof, MATRIX_THREADS, False)
            except Exception:
                pass

        _th.Thread(target=_bg_reprewarm, name="fleet-import-prewarm", daemon=True).start()
    return {
        "ok": ok,
        "count": len(items),
        "issues": [iss.dict() for iss in issues],
        "items": [it.dict() for it in items],
    }


@app.get("/vrp/templates/vehicle-types.xlsx", summary="Tải file XLSX mẫu Danh mục Loại xe")
def download_vehicle_types_template():
    data = build_vehicle_types_template_xlsx()
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="VehicleTypes_template.xlsx"'},
    )


@app.get("/vrp/templates/orders.xlsx", summary="Tải file XLSX mẫu Đơn hàng 5 sheet")
def download_orders_template():
    sample_path = os.path.join(os.path.dirname(__file__), "vrp", "fixtures", "wa_sample_day.xlsx")
    if not os.path.isfile(sample_path):
        raise HTTPException(status_code=404, detail="Không tìm thấy file mẫu wa_sample_day.xlsx.")
    with open(sample_path, "rb") as f:
        data = f.read()
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="Orders_5sheet_template.xlsx"'},
    )


@app.get("/vrp/templates/orders-stress.xlsx", summary="Tải file XLSX mẫu Phức tạp 200 đơn (Multi-Vehicle Stress Test)")
def download_orders_stress_template():
    sample_path = os.path.join(os.path.dirname(__file__), "vrp", "fixtures", "wa_stress_200_orders.xlsx")
    if not os.path.isfile(sample_path):
        raise HTTPException(status_code=404, detail="Không tìm thấy file mẫu wa_stress_200_orders.xlsx.")
    with open(sample_path, "rb") as f:
        data = f.read()
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="Orders_200_stress_test.xlsx"'},
    )


vrp_event_hub = VehicleEventHub()


def _publish_changed_vehicles(session_id: str, res: Any, reason: str) -> None:
    if not isinstance(res, dict):
        return
    changed = res.get("changed_vehicles")
    if changed is None and isinstance(res.get("plan"), dict):
        changed = res["plan"].get("changed_vehicles")
    if changed:
        vrp_event_hub.publish_batch(session_id, changed, reason)


def _ensure_session_manager() -> DispatchSessionManager:
    global vrp_session_manager
    if vrp_session_manager is None:
        db_path = os.environ.get("VRP_BACKLOG_DB", "/app/data/order_backlog.sqlite")
        vrp_session_manager = DispatchSessionManager(db_path)
    return vrp_session_manager


@app.get("/vrp/plan/jobs/{job_id}", summary="Truy vấn trạng thái tiến trình thực tế (Trace / TodoQueue) của tác vụ lập lịch")
def vrp_get_plan_job_progress(job_id: str):
    tr = plan_job_registry.get(job_id)
    if tr is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy job_id '{job_id}'.")
    return tr.snapshot()


@app.post("/vrp/plan/jobs/{job_id}/cancel", summary="Đánh dấu hủy theo dõi tiến trình tác vụ lập lịch")
def vrp_cancel_plan_job(job_id: str):
    tr = plan_job_registry.get(job_id)
    if tr is None:
        return {"ok": True, "cancelled": False}
    tr.cancel()
    return {"ok": True, "cancelled": True}


@app.get("/vrp/plan/jobs/{job_id}/stream", summary="Luồng SSE thời gian thực cho Trace / TodoQueue lập lịch")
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


@app.post("/vrp/plan/day-start", summary="Tiền xử lý XLSX + chọn xe khả dụng + chia lộ trình PDPTW Hybrid (Phase 6.1-B)")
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
    if not cch_ctx or not snap or not hasattr(routing_engine, "solve_pdptw_hybrid"):
        raise HTTPException(status_code=503, detail="C++ Hybrid PDPTW Solver chưa sẵn sàng.")
    raw = await file.read()
    tracker = plan_job_registry.get_or_create(job_id) if (job_id and str(job_id).strip()) else None
    try:
        ovr_raw = json.loads(off_overrides_json or "[]")
        overrides = [VehicleOffOverride(**x) for x in ovr_raw]
    except Exception as exc:
        if tracker is not None:
            tracker.fail(f"Invalid off_overrides_json: {exc}")
        raise HTTPException(status_code=400, detail=f"off_overrides_json không hợp lệ: {exc}")

    geo = _ensure_vrp_geocoder()
    fstore = _ensure_fleet_store()
    sm = _ensure_session_manager()
    try:
        res = await asyncio.to_thread(
            plan_day_start_from_workbook,
            raw_xlsx=raw,
            geocoder=geo,
            fleet_store=fstore,
            routing_engine_mod=routing_engine,
            cch_ctx=cch_ctx,
            snap_tree=snap,
            off_overrides=overrides,
            use_catalog_fleet=use_catalog_fleet,
            alns_max_iterations=alns_max_iterations,
            time_limit_s=time_limit_s,
            num_starts=num_starts,
            max_snap_dist_m=MAX_INTERIOR_SNAP_DIST_M,
            matrix_threads=MATRIX_THREADS,
            session_manager=sm,
            current_time_str=current_time,
            time_to_wait_min=time_to_wait_min,
            redis_client=cache,
            progress_tracker=tracker,
        )
    except Exception as exc:
        if tracker is not None:
            tracker.fail(str(exc))
        raise
    if isinstance(res, dict) and res.get("ok") and res.get("session_id"):
        _publish_changed_vehicles(res["session_id"], res, "DAY_START")
    return res


@app.post("/vrp/plan/{session_id}/orders/add", summary="Thêm đơn hàng động tức thì (Fast Path + ACCEPT/DEFER/REJECT)")
def vrp_add_order(session_id: str, payload: dict):
    if not cch_ctx or not snap or not hasattr(routing_engine, "insert_orders_fast"):
        raise HTTPException(status_code=503, detail="C++ Fast Insertion chưa sẵn sàng.")
    sm = _ensure_session_manager()
    sess = sm.get_session(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")
    geo = _ensure_vrp_geocoder()
    res = add_order_to_session(
        session=sess,
        geocoder=geo,
        routing_engine_mod=routing_engine,
        cch_ctx=cch_ctx,
        snap_tree=snap,
        order_payload=payload,
        current_time_str=payload.get("current_time"),
        matrix_threads=MATRIX_THREADS,
        max_snap_dist_m=MAX_INTERIOR_SNAP_DIST_M,
    )
    _publish_changed_vehicles(session_id, res, "ORDER_ADDED")
    return res


@app.post("/vrp/plan/{session_id}/deferred/retry-due", summary="Thử lại các đơn DEFERRED đã tới hạn (FIFO Round-Robin)")
def vrp_retry_deferred(
    session_id: str,
    current_time: Optional[str] = Query(default=None),
    force_all: bool = Query(default=False),
):
    if not hasattr(routing_engine, "insert_orders_fast"):
        raise HTTPException(status_code=503, detail="C++ Fast Insertion chưa sẵn sàng.")
    sm = _ensure_session_manager()
    sess = sm.get_session(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")
    res = retry_due_deferred(
        session=sess,
        routing_engine_mod=routing_engine,
        current_time_str=current_time,
        force_all=force_all,
        cch_ctx=cch_ctx,
        snap_tree=snap,
        matrix_threads=MATRIX_THREADS,
        max_snap_dist_m=MAX_INTERIOR_SNAP_DIST_M,
    )
    _publish_changed_vehicles(session_id, res, "RETRY_DEFERRED")
    return res


@app.post("/vrp/plan/{session_id}/reoptimize", summary="Tái tối ưu đội xe (live_freeze 30m hoặc pre_shift mở khóa toàn bộ)")
def vrp_reoptimize_session(
    session_id: str,
    current_time: Optional[str] = Query(default=None),
    alns_max_iterations: int = Query(default=300, ge=20, le=2000),
    time_limit_s: float = Query(default=5.0, ge=0.5, le=30.0),
    mode: str = Query(default="live_freeze"),
):
    if not hasattr(routing_engine, "solve_pdptw_hybrid"):
        raise HTTPException(status_code=503, detail="C++ Hybrid Solver chưa sẵn sàng.")
    sm = _ensure_session_manager()
    sess = sm.get_session(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")
    res = reoptimize_session(
        session=sess,
        routing_engine_mod=routing_engine,
        current_time_str=current_time,
        alns_max_iterations=alns_max_iterations,
        time_limit_s=time_limit_s,
        cch_ctx=cch_ctx,
        snap_tree=snap,
        max_snap_dist_m=MAX_INTERIOR_SNAP_DIST_M,
        matrix_threads=MATRIX_THREADS,
        mode=mode,
    )
    _publish_changed_vehicles(session_id, res, "MANUAL_REOPTIMIZE")
    return res


@app.post("/vrp/plan/{session_id}/orders/batch-update", summary="Áp dụng hàng loạt thay đổi đơn hàng (edits/deletes/adds) & tái tối ưu 1 lần")
def vrp_batch_update_orders(session_id: str, payload: dict):
    if not cch_ctx or not snap or not hasattr(routing_engine, "solve_pdptw_hybrid"):
        raise HTTPException(status_code=503, detail="C++ Hybrid Solver chưa sẵn sàng.")
    sm = _ensure_session_manager()
    sess = sm.get_session(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")
    geo = _ensure_vrp_geocoder()
    res = batch_update_orders(
        session=sess,
        geocoder=geo,
        routing_engine_mod=routing_engine,
        cch_ctx=cch_ctx,
        snap_tree=snap,
        payload=payload,
        matrix_threads=MATRIX_THREADS,
        max_snap_dist_m=MAX_INTERIOR_SNAP_DIST_M,
    )
    _publish_changed_vehicles(session_id, res, "BATCH_UPDATED")
    return res


@app.get("/vrp/plan/{session_id}/orders/export-xlsx", summary="Xuất file XLSX 5 sheet đơn hàng hiện hành (đã đồng bộ sửa/xóa/thêm)")
def vrp_export_orders_xlsx(session_id: str):
    sm = _ensure_session_manager()
    sess = sm.get_session(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")
    xlsx_bytes = export_session_orders_xlsx(sess)
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="Updated_Orders.xlsx"'},
    )


@app.get("/vrp/plan/{session_id}/orders/{order_id}", summary="Xem chi tiết 1 đơn hàng hiện hành trong session")
def vrp_get_order_detail(session_id: str, order_id: str):
    sm = _ensure_session_manager()
    sess = sm.get_session(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")
    det = get_session_order_detail(sess, order_id)
    if det is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy đơn {order_id}")
    return det


@app.post("/vrp/plan/{session_id}/tick", summary="Chu kỳ Rolling-Horizon: đồng bộ metric thời tiết, retry Deferred & re-optimize khi lệch ETA")
def vrp_rolling_tick_session(
    session_id: str,
    current_time: Optional[str] = Query(default=None),
    force_reopt: bool = Query(default=False),
    alns_max_iterations: int = Query(default=200, ge=20, le=2000),
    time_limit_s: float = Query(default=3.0, ge=0.5, le=30.0),
):
    if not hasattr(routing_engine, "solve_pdptw_hybrid"):
        raise HTTPException(status_code=503, detail="C++ Hybrid Solver chưa sẵn sàng.")
    sm = _ensure_session_manager()
    sess = sm.get_session(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")
    res = rolling_tick_session(
        session=sess,
        routing_engine_mod=routing_engine,
        cch_ctx=cch_ctx,
        snap_tree=snap,
        weather_engine=None,
        weather_grid=weather_grid,
        current_time_str=current_time,
        force_reopt=force_reopt,
        alns_max_iterations=alns_max_iterations,
        time_limit_s=time_limit_s,
        max_snap_dist_m=MAX_INTERIOR_SNAP_DIST_M,
        matrix_threads=MATRIX_THREADS,
    )
    _publish_changed_vehicles(session_id, res, "ROLLING_TICK")
    return res


@app.post("/vrp/plan/{session_id}/simulate-storm", summary="Bật/tắt bão mưa qua mô hình Phase 7 trên vùng hoạt động + đồng bộ CCH & Rolling Tick")
def vrp_simulate_storm(
    session_id: str,
    current_time: Optional[str] = Query(default=None),
    action: str = Query(default="toggle", pattern="^(toggle|storm|clear)$"),
    immediate: bool = Query(default=False),
):
    if not hasattr(routing_engine, "solve_pdptw_hybrid"):
        raise HTTPException(status_code=503, detail="C++ Hybrid Solver chưa sẵn sàng.")
    sm = _ensure_session_manager()
    sess = sm.get_session(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")

    svc = _ensure_weather_service()
    currently_storm = bool(svc.storm_active)
    want_storm = (not currently_storm) if action == "toggle" else (action == "storm")
    return _apply_weather_wave_to_session(
        sess=sess,
        wave="storm" if want_storm else "clear",
        current_time=current_time,
        target_cells=None,
        customize_cch=True,
        bypass_improve_hysteresis=immediate,
    )


class WeatherWaveReq(BaseModel):
    wave: str = "light"  # light | storm | minor_shift | clear | moderate | heavy | snow_ice
    current_time: Optional[str] = None
    target_cells: Optional[List[int]] = None
    target_vehicle_id: Optional[str] = None
    customize_cch: bool = True


def _collect_wave_cells(
    svc: Phase7WeatherService,
    sess: Any,
    target_cells: Optional[List[int]],
    target_vehicle_id: Optional[str],
) -> Set[int]:
    if target_cells:
        return {int(c) for c in target_cells}
    if weather_grid is None:
        return set()

    seed_cids: List[int] = []
    if target_vehicle_id:
        for v_idx, r in enumerate(sess.cpp_routes):
            if sess.vehicles[v_idx].vehicle_id == target_vehicle_id:
                dep_lid = sess.depot_loc_by_id.get(sess.vehicles[v_idx].depot_id)
                if dep_lid and dep_lid in sess.loc_by_id:
                    dgl = sess.loc_by_id[dep_lid]
                    seed_cids.append(int(weather_grid.get_cell_id(float(dgl.snapped_lat), float(dgl.snapped_lon))))
                for st in r.stops:
                    ord_obj = sess.orders[st.order_idx]
                    lid = ord_obj.pickup_location_id if st.is_pickup else ord_obj.delivery_location_id
                    gl = sess.loc_by_id[lid]
                    seed_cids.append(int(weather_grid.get_cell_id(float(gl.snapped_lat), float(gl.snapped_lon))))
    if not seed_cids:
        for lid in sess.active_loc_ids:
            gl = sess.loc_by_id[lid]
            seed_cids.append(int(weather_grid.get_cell_id(float(gl.snapped_lat), float(gl.snapped_lon))))

    if not seed_cids:
        return set()

    cols = svc.grid_cols
    rows = svc.grid_rows
    rs = [c // cols for c in seed_cids]
    cs = [c % cols for c in seed_cids]
    r0, r1 = max(0, min(rs) - 1), min(rows - 1, max(rs) + 1)
    c0, c1 = max(0, min(cs) - 1), min(cols - 1, max(cs) + 1)
    chosen: Set[int] = set()
    for rr in range(r0, r1 + 1):
        for cc in range(c0, c1 + 1):
            cand = rr * cols + cc
            if not svc.road_cells_set or cand in svc.road_cells_set:
                chosen.add(cand)
    return chosen


def _apply_weather_wave_to_session(
    *,
    sess: Any,
    wave: str,
    current_time: Optional[str] = None,
    target_cells: Optional[List[int]] = None,
    target_vehicle_id: Optional[str] = None,
    customize_cch: bool = True,
    bypass_improve_hysteresis: bool = False,
) -> dict:
    wave = wave.strip().lower()
    svc = _ensure_weather_service()
    chosen_cells = _collect_wave_cells(svc, sess, target_cells, target_vehicle_id)
    wave_res = svc.apply_simulation_wave(
        wave=wave,
        target_cells=chosen_cells,
        current_time_str=current_time,
        customize_cch=customize_cch,
        bypass_improve_hysteresis=bypass_improve_hysteresis,
    )

    res = rolling_tick_session(
        session=sess,
        routing_engine_mod=routing_engine,
        cch_ctx=cch_ctx,
        snap_tree=snap,
        weather_engine=None,
        weather_grid=weather_grid,
        current_time_str=current_time,
        force_reopt=False,
        max_snap_dist_m=MAX_INTERIOR_SNAP_DIST_M,
        matrix_threads=MATRIX_THREADS,
        allow_cch_customize=customize_cch,
    )
    res["wave"] = wave
    res["storm_active"] = bool(wave_res.get("storm_active", False))
    res["weather_cycle"] = wave_res
    _publish_changed_vehicles(sess.session_id, res, f"WEATHER_WAVE_{wave.upper()}")
    return res


@app.post("/vrp/plan/{session_id}/weather-wave", summary="Kích hoạt wave thời tiết qua mô hình Phase 7 trong Simulation")
def vrp_weather_wave(session_id: str, req: WeatherWaveReq):
    if not hasattr(routing_engine, "solve_pdptw_hybrid"):
        raise HTTPException(status_code=503, detail="C++ Hybrid Solver chưa sẵn sàng.")
    sm = _ensure_session_manager()
    sess = sm.get_session(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")
    allowed_waves = ("light", "moderate", "heavy", "storm", "snow_ice", "minor_shift", "clear")
    if req.wave.strip().lower() not in allowed_waves:
        raise HTTPException(status_code=400, detail=f"wave phải là một trong: {', '.join(allowed_waves)}")
    return _apply_weather_wave_to_session(
        sess=sess,
        wave=req.wave,
        current_time=req.current_time,
        target_cells=req.target_cells,
        target_vehicle_id=req.target_vehicle_id,
        customize_cch=req.customize_cch,
    )


class Phase7SpeedMultipliersReq(BaseModel):
    model_version: str = "phase7-admin-override"
    cell_multipliers: dict[str, float] = {}
    location_multipliers: dict[str, float] = {}
    global_multiplier: float = 1.0
    current_time: Optional[str] = None
    trigger_tick: bool = True


@app.post("/vrp/plan/{session_id}/apply-speed-multipliers", summary="Công cụ ghi đè thủ công hệ số tốc độ cho kiểm thử (Admin Override)")
def vrp_apply_phase7_speed_multipliers(session_id: str, req: Phase7SpeedMultipliersReq):
    if not hasattr(routing_engine, "solve_pdptw_hybrid"):
        raise HTTPException(status_code=503, detail="C++ Hybrid Solver chưa sẵn sàng.")
    sm = _ensure_session_manager()
    sess = sm.get_session(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")

    def _clamp_sp(val: float) -> float:
        return max(0.2, min(1.5, float(val)))

    svc = _ensure_weather_service()
    cell_ov = {int(k): _clamp_sp(v) for k, v in req.cell_multipliers.items()}
    loc_ov = {str(k): _clamp_sp(v) for k, v in req.location_multipliers.items()}
    glob_sp = _clamp_sp(req.global_multiplier)

    prev_loc_ov = getattr(sess, "admin_location_multipliers", {}) or {}
    if loc_ov != prev_loc_ov:
        sess.admin_location_multipliers = loc_ov
        sess._force_admin_loc_sync = True

    if cell_ov or abs(glob_sp - 1.0) > 1e-4 or svc.admin_override_active:
        svc.apply_admin_override(
            model_version=req.model_version,
            cell_multipliers=cell_ov,
            global_multiplier=glob_sp,
        )

    if req.trigger_tick:
        res = rolling_tick_session(
            session=sess,
            routing_engine_mod=routing_engine,
            cch_ctx=cch_ctx,
            snap_tree=snap,
            weather_engine=None,
            weather_grid=weather_grid,
            current_time_str=req.current_time,
            force_reopt=False,
            max_snap_dist_m=MAX_INTERIOR_SNAP_DIST_M,
            matrix_threads=MATRIX_THREADS,
        )
    else:
        sync_info = sync_session_metric_and_check_drift(
            session=sess,
            routing_engine_mod=routing_engine,
            cch_ctx=cch_ctx,
            snap_tree=snap,
            weather_engine=None,
            weather_grid=weather_grid,
            max_snap_dist_m=MAX_INTERIOR_SNAP_DIST_M,
            matrix_threads=MATRIX_THREADS,
        )
        res = {"ok": True, "metric_sync": sync_info, "reoptimized": False}

    res["model_version"] = req.model_version
    _publish_changed_vehicles(session_id, res, f"ADMIN_OVERRIDE_{req.model_version}")
    return res


@app.post("/vrp/plan/{session_id}/end-of-day", summary="Chốt ca: chuyển toàn bộ DEFERRED còn lại sang Công việc ngày mai")
def vrp_end_of_day(session_id: str):
    sm = _ensure_session_manager()
    sess = sm.get_session(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")
    return end_of_day_rollover(session=sess, session_manager=sm)


@app.get("/vrp/plan/{session_id}/backlog/export-xlsx", summary="Xuất file XLSX 5 sheet cho Công việc ngày mai (Backlog + DEFERRED)")
def vrp_export_backlog_xlsx(session_id: str):
    sm = _ensure_session_manager()
    sess = sm.get_session(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")
    xlsx_bytes = export_next_day_backlog_xlsx(sess)
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="NextDay_Backlog_orders.xlsx"'},
    )


@app.get("/vrp/plan/{session_id}/vehicles/{vehicle_id}/geometry", summary="Lấy Polyline5 & danh sách điểm dừng của 1 xe (hỗ trợ Redis cache theo route_epoch/route_seq)")
def vrp_vehicle_geometry(session_id: str, vehicle_id: str, v: Optional[str] = Query(default=None)):
    if not cch_ctx or not snap:
        raise HTTPException(status_code=503, detail="CCH Engine chưa sẵn sàng.")
    sm = _ensure_session_manager()
    sess = sm.get_session(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")

    ep = int(getattr(sess, "route_epoch", 1))
    seq = int(sess.vehicle_route_seq.get(vehicle_id, 1))
    cache_key = f"vrp_geo:{session_id}:{vehicle_id}:{ep}:{seq}"

    if cache is not None:
        try:
            cached_raw = cache.get(cache_key)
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
            routing_engine_mod=routing_engine,
            cch_ctx=cch_ctx,
            snap_tree=snap,
            matrix_threads=MATRIX_THREADS,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    geo["cache_hit"] = False
    if cache is not None and geo.get("ok"):
        try:
            cache.setex(cache_key, 7200, json.dumps(geo))
        except Exception:
            pass
    return geo


class GeometryBatchReq(BaseModel):
    vehicle_ids: List[str] = []


@app.post("/vrp/plan/{session_id}/geometry-batch", summary="Lấy song song Polyline5 nhiều xe cùng lúc qua C++ route_batch_cch + Redis MGET")
def vrp_vehicle_geometry_batch(session_id: str, req: GeometryBatchReq):
    if not cch_ctx or not snap:
        raise HTTPException(status_code=503, detail="CCH Engine chưa sẵn sàng.")
    sm = _ensure_session_manager()
    sess = sm.get_session(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy session {session_id}")
    return build_vehicles_route_geometry_batch(
        session=sess,
        vehicle_ids=req.vehicle_ids or None,
        routing_engine_mod=routing_engine,
        cch_ctx=cch_ctx,
        snap_tree=snap,
        redis_client=cache,
        matrix_threads=MATRIX_THREADS,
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


@app.get("/vrp/plan/{session_id}/vehicles/{vehicle_id}/events", summary="SSE stream đẩy thông báo nhẹ khi lộ trình xe thay đổi (Admin / Driver App)")
async def vrp_vehicle_sse_events(session_id: str, vehicle_id: str, request: Request):
    sm = _ensure_session_manager()
    sess = sm.get_session(session_id)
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


@app.websocket("/vrp/ws/{session_id}/{vehicle_id}")
async def vrp_vehicle_websocket(websocket: WebSocket, session_id: str, vehicle_id: str):
    """WebSocket 2 chiều cho Driver App: nhận ROUTE_UPDATED push & nhận GPS/PING từ tài xế."""
    sm = _ensure_session_manager()
    sess = sm.get_session(session_id)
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


@app.get("/health")
def health():
    snap_stats = {"hits": 0, "misses": 0}
    if hasattr(routing_engine, "get_snap_cache_stats"):
        s = routing_engine.get_snap_cache_stats()
        snap_stats = {"hits": s.hits, "misses": s.misses}
    bounds = None
    if cch_ctx is not None and hasattr(cch_ctx, "min_lat"):
        bounds = {
            "min_lat": cch_ctx.min_lat,
            "max_lat": cch_ctx.max_lat,
            "min_lon": cch_ctx.min_lon,
            "max_lon": cch_ctx.max_lon,
        }
    return {
        "status": "ok",
        "backend": "cch",
        "metric_version": cch_ctx.metric_version() if cch_ctx else 0,
        "cch_loaded": cch_ctx is not None,
        "has_arc_restrictions": bool(getattr(cch_ctx, "has_arc_restrictions", False)) if cch_ctx else False,
        "snap_loaded": snap is not None,
        "geocoder_loaded": geocoder is not None,
        "redis_connected": cache is not None,
        "snap_cache": snap_stats,
        "bounds": bounds,
        "largest_scc_nodes": getattr(cch_ctx, "largest_scc_nodes", 0) if cch_ctx else 0,
        "total_nodes": cch_ctx.num_nodes() if (cch_ctx and hasattr(cch_ctx, "num_nodes")) else 0,
    }


@app.get("/coverage")
def get_coverage():
    if not coverage_data:
        raise HTTPException(status_code=503, detail="Coverage mask chưa sẵn sàng.")
    return coverage_data


@app.get("/")
def root():
    """Trả về frontend HTML nếu có, fallback về JSON."""
    index_path = os.path.join(STATIC_DIR, "index.html") if os.path.isdir(STATIC_DIR) else None
    if index_path and os.path.isfile(index_path):
        return FileResponse(index_path)
    return {"message": "Routing Engine API. Truy cap /docs de xem Swagger UI."}
