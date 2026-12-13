"""
Phase 7.6 — Standalone `weather-ml` FastAPI microservice (`app.services.weather_app`).

Runs `Phase7WeatherService` + LightGBM (`ResilientAlphaModel`) + `OpenMeteoProvider`
in complete isolation from C++ `CCHTopology` (`cch_topo.bin`), `SnapTree` (`snap_tree.bin`),
and `cch_metric.bin` (0 MiB graph memory).

Communicates with `vrp-solver` and `map-matrix` via Redis:
- Reads `vrp:active_corridor_cells` (written by `vrp-solver`)
- Writes `weather:latest_multipliers` and publishes `weather:updates` (read by `map-matrix`)
"""

from __future__ import annotations

import logging
import math
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, Header, HTTPException, Query, Response
from pydantic import BaseModel, Field

from app.weather.alpha_model import ResilientAlphaModel
from app.weather.provider import FixtureProvider, OpenMeteoProvider, WeatherProvider
from app.weather.service import Phase7WeatherService

logger = logging.getLogger("sooslemap.weather_app")

_UNSET = object()

ALLOWED_SIM_WAVES = (
    "light",
    "moderate",
    "heavy",
    "storm",
    "snow_ice",
    "minor_shift",
    "clear",
)


@dataclass(frozen=True)
class _CellBBox:
    min_lat: float
    max_lat: float
    min_lon: float
    max_lon: float
    center_lat: float
    center_lon: float


class PythonWeatherGrid:
    """Lightweight pure-Python WeatherGrid (no C++ `routing_engine` / `.bin` dependency)."""

    def __init__(
        self,
        *,
        min_lat: float,
        max_lat: float,
        min_lon: float,
        max_lon: float,
        step_deg: float,
        rows: int,
        cols: int,
    ) -> None:
        self.min_lat = float(min_lat)
        self.max_lat = float(max_lat)
        self.min_lon = float(min_lon)
        self.max_lon = float(max_lon)
        self.step_deg = max(1e-5, float(step_deg))
        self.rows = max(1, int(rows))
        self.cols = max(1, int(cols))

    @classmethod
    def from_service(cls, svc: Phase7WeatherService) -> "PythonWeatherGrid":
        return cls(
            min_lat=svc.grid_min_lat,
            max_lat=svc.grid_max_lat,
            min_lon=svc.grid_min_lon,
            max_lon=svc.grid_max_lon,
            step_deg=svc.grid_step_deg,
            rows=svc.grid_rows,
            cols=svc.grid_cols,
        )

    def num_cells(self) -> int:
        return self.rows * self.cols

    def get_cell_id(self, lat: float, lon: float) -> int:
        r = max(0, min(self.rows - 1, int(math.floor((float(lat) - self.min_lat) / self.step_deg))))
        c = max(0, min(self.cols - 1, int(math.floor((float(lon) - self.min_lon) / self.step_deg))))
        return r * self.cols + c

    def get_cell_bbox(self, cid: int) -> _CellBBox:
        n_total = self.rows * self.cols
        safe_cid = max(0, min(n_total - 1, int(cid)))
        r, c = divmod(safe_cid, self.cols)
        la0 = self.min_lat + r * self.step_deg
        lo0 = self.min_lon + c * self.step_deg
        return _CellBBox(
            min_lat=la0,
            max_lat=la0 + self.step_deg,
            min_lon=lo0,
            max_lon=lo0 + self.step_deg,
            center_lat=la0 + 0.5 * self.step_deg,
            center_lon=lo0 + 0.5 * self.step_deg,
        )


class SimulateWaveReq(BaseModel):
    wave: str = "light"
    target_cells: Optional[List[int]] = Field(default_factory=list)
    current_time: Optional[str] = None
    bypass_improve_hysteresis: bool = False
    respect_corridor: bool = False
    force_publish: bool = False


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        v = float(raw)
        return v if math.isfinite(v) else default
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def build_weather_provider(mode: Optional[str] = None) -> WeatherProvider:
    m = (mode or os.getenv("WEATHER_PROVIDER", "openmeteo")).strip().lower()
    if m == "fixture":
        default_fixture = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "weather",
            "fixtures",
            "seattle_heavy_rain.json",
        )
        fixture_path = os.getenv("WEATHER_FIXTURE", default_fixture)
        return FixtureProvider(fixture_path)

    prov = OpenMeteoProvider(
        timeout_s=max(1.0, _env_float("OPEN_METEO_TIMEOUT_S", 12.0)),
        max_retries=max(0, _env_int("OPEN_METEO_MAX_RETRIES", 3)),
        batch_coords=max(1, min(50, _env_int("OPEN_METEO_BATCH_COORDS", 50))),
    )
    custom_url = os.getenv("OPEN_METEO_BASE_URL", "").strip()
    if custom_url:
        prov.BASE_URL = custom_url
    return prov


def build_redis_client_from_env() -> tuple[Any, bool]:
    redis_url = os.getenv("REDIS_URL", "").strip()
    if not redis_url:
        return None, False
    try:
        import redis  # type: ignore

        client = redis.Redis.from_url(
            redis_url,
            decode_responses=True,
            socket_connect_timeout=max(0.2, _env_float("REDIS_CONNECT_TIMEOUT_S", 2.0)),
            socket_timeout=max(0.2, _env_float("REDIS_SOCKET_TIMEOUT_S", 2.0)),
        )
        return client, True
    except Exception as exc:
        logger.warning("Failed to initialize Redis client for REDIS_URL=%s: %s", redis_url, exc)
        return None, False


def _verify_admin(authorization: Optional[str], expected_token: str) -> None:
    if not expected_token:
        return
    if not authorization or authorization != f"Bearer {expected_token}":
        raise HTTPException(status_code=401, detail="Unauthorized admin token.")


def create_weather_app(
    *,
    engine: Optional[Phase7WeatherService] = None,
    redis_client: Any = _UNSET,
    provider: Optional[WeatherProvider] = None,
    model: Optional[ResilientAlphaModel] = None,
    start_background: Optional[bool] = None,
    cell_urban_path: Optional[str] = None,
    lattice_path: Optional[str] = None,
    live_log_dir: Optional[str] = None,
    admin_token: Optional[str] = None,
    hibernate_when_idle: Optional[bool] = None,
) -> FastAPI:
    """Factory for the standalone `weather-ml` FastAPI app with clean dependency injection for tests."""

    def _init_state(target_app: FastAPI) -> Phase7WeatherService:
        existing: Optional[Phase7WeatherService] = getattr(target_app.state, "weather_service", None)
        if existing is not None:
            return existing

        owned_redis = False
        r_client: Any
        if redis_client is _UNSET:
            r_client, owned_redis = build_redis_client_from_env()
        else:
            r_client = redis_client

        if engine is not None:
            svc = engine
            if redis_client is not _UNSET:
                svc.bind_redis(redis_client=r_client)
            elif svc.redis_client is None and r_client is not None:
                svc.bind_redis(redis_client=r_client)
            if svc.weather_grid is None:
                svc.weather_grid = PythonWeatherGrid.from_service(svc)
        else:
            data_dir = os.getenv("DATA_DIR", "/app/data")
            default_live_log = live_log_dir or os.getenv(
                "PHASE7_LIVE_LOG_DIR",
                os.path.join(data_dir, "phase7", "live_log"),
            )
            hib = hibernate_when_idle
            if hib is None:
                hib_env = os.getenv("PHASE7_HIBERNATE_WHEN_IDLE")
                if hib_env is not None and hib_env.strip() != "":
                    hib = hib_env.strip().lower() not in ("0", "false", "no", "off")
                else:
                    hib = _env_bool("PREWARM_FLEET_PROFILES", True) is False

            svc = Phase7WeatherService(
                routing_engine_mod=None,
                cch_ctx=None,
                weather_grid=None,
                snap_tree=None,
                session_manager_getter=None,
                provider=provider or build_weather_provider(),
                model=model,
                cell_urban_path=cell_urban_path or os.getenv("PHASE7_CELL_URBAN_PATH", "models/phase7/cell_class_urban.json"),
                lattice_path=lattice_path or os.getenv("PHASE7_LATTICE_PATH", "models/phase7/weather_lattice.json"),
                live_log_dir=default_live_log,
                hibernate_when_idle=hib,
                redis_client=r_client,
            )
            svc.weather_grid = PythonWeatherGrid.from_service(svc)

        target_app.state.weather_service = svc
        target_app.state.redis_client = svc.redis_client
        target_app.state.owned_redis = owned_redis
        return svc

    @asynccontextmanager
    async def lifespan(app_inst: FastAPI):
        svc = _init_state(app_inst)
        bg_on = start_background if start_background is not None else _env_bool("PHASE7_BG_ENABLED", True)
        if bg_on:
            svc.start_background()
        try:
            yield
        finally:
            svc.stop_background(timeout_s=5.0)
            if getattr(app_inst.state, "owned_redis", False):
                rc = getattr(app_inst.state, "redis_client", None)
                if rc is not None and hasattr(rc, "close"):
                    try:
                        rc.close()
                    except Exception:
                        pass

    app_inst = FastAPI(
        title="SoosleMap Weather ML Service",
        description="Standalone Phase 7 weather & LightGBM speed-multiplier service (no CCH graph)",
        version="7.6.0",
        lifespan=lifespan,
    )
    app_inst.state.weather_service = None
    app_inst.state.redis_client = None
    app_inst.state.owned_redis = False

    def _get_service() -> Phase7WeatherService:
        return _init_state(app_inst)

    def _effective_admin_token() -> str:
        return admin_token if admin_token is not None else os.getenv("ADMIN_TOKEN", "")

    @app_inst.get("/health", summary="Healthcheck của weather-ml-service")
    def health(response: Response) -> Dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        svc = _get_service()
        st = svc.status_dict()
        return {
            "status": "ok",
            "service": "weather-ml",
            "cch_loaded": False,
            "snap_tree_loaded": False,
            "weather_version": int(svc.weather_version),
            "model_mode": st.get("mode", "unknown"),
            "road_cells_total": st.get("road_cells_total", 0),
            "redis_configured": svc.redis_client is not None,
            "background_running": bool(svc._bg_thread is not None and svc._bg_thread.is_alive()),
        }

    @app_inst.get("/weather/status", summary="Trạng thái dịch vụ thời tiết & mô hình Phase 7")
    def get_weather_status(response: Response) -> Dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        return _get_service().status_dict()

    @app_inst.get("/weather/cells", summary="GeoJSON lưới ô thời tiết, nguồn dữ liệu, alpha & hệ số tốc độ")
    def get_weather_cells(
        response: Response,
        active_only: bool = Query(default=False),
    ) -> Dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        svc = _get_service()
        return svc.to_geojson(svc.weather_grid, active_only=active_only)

    @app_inst.post("/admin/weather/refresh", summary="Chạy ngay 1 chu kỳ lấy thời tiết & đẩy hệ số lên Redis")
    def refresh_weather(
        provider: Optional[str] = None,
        force_lattice: bool = Query(default=True),
        force_active: bool = Query(default=True),
        force_publish: bool = Query(default=False),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        _verify_admin(authorization, _effective_admin_token())
        svc = _get_service()
        prov_ovr = build_weather_provider(provider) if provider else None
        try:
            return svc.run_cycle(
                force_lattice=force_lattice,
                force_active=force_active,
                provider_override=prov_ovr,
                force_publish=force_publish,
            )
        except Exception as exc:
            return {
                "ok": False,
                "error": str(exc),
                "status": svc.status_dict(),
            }

    @app_inst.post(
        "/internal/weather/simulate-wave",
        summary="Kích hoạt wave thời tiết nội bộ và đẩy gói hệ số lên Redis",
    )
    def simulate_wave(req: SimulateWaveReq) -> Dict[str, Any]:
        w_norm = req.wave.strip().lower()
        if w_norm not in ALLOWED_SIM_WAVES:
            raise HTTPException(
                status_code=400,
                detail=f"wave phải là một trong: {', '.join(ALLOWED_SIM_WAVES)}",
            )
        svc = _get_service()
        return svc.apply_simulation_wave(
            wave=w_norm,
            target_cells=req.target_cells or [],
            current_time_str=req.current_time,
            customize_cch=True,
            bypass_improve_hysteresis=req.bypass_improve_hysteresis,
            respect_corridor=req.respect_corridor,
            force_publish=req.force_publish,
        )

    return app_inst


app = create_weather_app()
