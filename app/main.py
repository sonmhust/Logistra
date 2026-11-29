# pyrefly: ignore [missing-import]
from fastapi import FastAPI, HTTPException, Header, Response
# pyrefly: ignore [missing-import]
from fastapi.staticfiles import StaticFiles
# pyrefly: ignore [missing-import]
from fastapi.responses import FileResponse, JSONResponse
try:
    # pyrefly: ignore [missing-import]
    from fastapi.responses import ORJSONResponse as DefaultFastResponse
except Exception:
    DefaultFastResponse = JSONResponse
# pyrefly: ignore [missing-import]
from fastapi.middleware.cors import CORSMiddleware
# pyrefly: ignore [missing-import]
from pydantic import BaseModel
from typing import Optional, List
import asyncio
import sys
import os
import json
import redis

from app.batcher import SelfClockingBatcher, QueueFullError
from app.coverage import build_or_load_coverage_mask, point_in_coverage
from app.weather.provider import OpenMeteoProvider, FixtureProvider
from app.weather.rules import WeatherRuleEngine

DATA_DIR = os.environ.get("DATA_DIR", "/app/data")
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
DYNAMIC_METRIC = os.environ.get("DYNAMIC_METRIC", "1") != "0"
BATCHING_ENABLED = os.environ.get("BATCHING", "1") != "0"
ENGINE_THREADS = int(os.environ.get("ENGINE_THREADS", str(min(os.cpu_count() or 2, 2))))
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
cache: redis.Redis = None
admin_overrides: dict = {}
next_override_id: int = 1
weather_grid = None
weather_engine = WeatherRuleEngine()
WEATHER_FIXTURE_PATH = os.environ.get(
    "WEATHER_FIXTURE",
    os.path.join(os.path.dirname(__file__), "weather", "fixtures", "seattle_heavy_rain.json"),
)
WEATHER_PROVIDER_MODE = os.environ.get("WEATHER_PROVIDER", "openmeteo")


def _refresh_weather_internal(provider_mode: Optional[str] = None) -> dict:
    if weather_grid is None:
        return {"ok": False, "reason": "weather_grid_not_ready"}
    mode = provider_mode or WEATHER_PROVIDER_MODE
    try:
        if mode == "fixture":
            prov = FixtureProvider(WEATHER_FIXTURE_PATH)
        else:
            prov = OpenMeteoProvider(timeout_s=5.0, max_retries=1)

        # Lấy tối đa 150 ô quanh tâm để đảm bảo latency < 5s khi demo
        n_cells = weather_grid.num_cells()
        centers = []
        for cid in range(min(n_cells, 150)):
            b = weather_grid.get_cell_bbox(cid)
            centers.append((cid, b.center_lat, b.center_lon))

        mm_map = prov.fetch_precipitation(centers)
        changed = weather_engine.update(mm_map)
        return {"ok": True, "cells": len(mm_map), "changed": changed, "stale": False}
    except Exception as exc:
        weather_engine.check_stale()
        return {"ok": False, "error": str(exc), "stale": weather_engine.stale}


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
    try:
        db_path = os.path.join(DATA_DIR, "database.sqlite")
        geocoder = routing_engine.GeocodingDB(db_path)
        print(f"[startup] GeocodingDB connected: {db_path}")
    except Exception as e:
        print(f"[startup] Lỗi kết nối GeocodingDB: {e}")
        geocoder = None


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


# ──────────────────────────────────────────────
# Endpoint 1: Nhận toạ độ trực tiếp (System2System / click bản đồ)
# ──────────────────────────────────────────────
class CoordsRouteRequest(BaseModel):
    lat_a: float
    lon_a: float
    lat_b: float
    lon_b: float
    mode: int = 1  # 1 = MODE_CAR

@app.post("/route/coords", summary="Tìm đường từ toạ độ GPS")
async def route_from_coords(req: CoordsRouteRequest, response: Response, format: str = "legacy", metric: str = "current"):
    return await compute_route(req.lat_a, req.lon_a, req.lat_b, req.lon_b, req.mode, format, response, metric)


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


@app.get("/weather/cells", summary="GeoJSON lưới ô thời tiết & hệ số tốc độ (P5.4)")
def get_weather_cells():
    if weather_grid is None:
        return {"type": "FeatureCollection", "features": []}
    return weather_engine.to_geojson(weather_grid)


@app.post("/admin/weather/refresh", summary="Cập nhật dữ liệu mưa ngay lập tức (OpenMeteo/Fixture)")
def refresh_weather(provider: Optional[str] = None, authorization: Optional[str] = Header(default=None)):
    _verify_admin(authorization)
    return _refresh_weather_internal(provider)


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
