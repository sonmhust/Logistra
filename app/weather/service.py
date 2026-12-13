"""
Phase 7 Stage 3 — Unified global weather & traffic multiplier service (`Phase7WeatherService`).

Replaces Phase 5 `WeatherRuleEngine` with a single server-wide orchestrator:
1. Two-layer spatial weather coverage for ALL 2,292 road-bearing cells:
   - Layer 1: Coarse 0.4° lattice (164 points) fetched hourly -> interpolated to all 2,292 road cells.
   - Layer 2: Active dispatch cells (bbox of stops/depots across all sessions + 1-cell halo, <= 150 cells)
     fetched on an adaptive interval driven by `max_active_today` and remaining daily Open-Meteo budget.
2. Runs `ResilientAlphaModel` for all 5,878 `(cell_id, road_class)` pairs on every cycle (Tier 1).
3. Enforces the Tier-2 CCH customization gate:
   - Compares candidate `speed_mult` against `last_applied` across all `(cell, road_class)` pairs.
   - Worsening >= 2% applies immediately; improving >= 2% requires 2 consecutive cycles (anti-flap).
   - Calls C++ `apply_weather_grid_overrides` AT MOST ONCE per cycle for the entire server.
4. Simulation wave support (`apply_simulation_wave`) routed through the exact same ML -> Gate -> CCH pipeline.
5. Appends compressed Parquet audit logs to `data/phase7/live_log/YYYY-MM-DD/` for monitoring & retraining.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
import weakref
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from zoneinfo import ZoneInfo

import holidays
import numpy as np
import pandas as pd

from app.weather.alpha_model import (
    ROAD_CLASSES,
    WEATHER_INPUT_COLUMNS,
    ResilientAlphaModel,
    alpha_to_speed_mult,
)
from app.weather.interpolation import WeatherInterpolator
from app.weather.provider import (
    FixtureProvider,
    OpenMeteoProvider,
    WeatherProvider,
    build_wave_weather_record,
    finalize_weather_record,
)

logger = logging.getLogger("sooslemap.weather.service")

SEATTLE_TZ = ZoneInfo("America/Los_Angeles")
SIM_REFERENCE_DATE_STR = "2025-11-19"  # Regular Wednesday in Seattle for deterministic simulation waves

_CTX_WEATHER_SERVICES: Dict[int, "weakref.ReferenceType[Phase7WeatherService]"] = {}
_CTX_WEATHER_LOCK = threading.Lock()


def default_customize_threads(cpu_count: Optional[int] = None) -> int:
    """
    Choose optimal C++ CCH customization threads for hybrid P/E-core CPUs (e.g. 14C/20T = 6P + 8E -> 12 threads),
    preventing atomic spin-yield barrier stalls on slower E-cores while scaling down cleanly on smaller machines.
    """
    n_cpu = int(cpu_count if cpu_count is not None else (os.cpu_count() or 4))
    return min(12, max(4, n_cpu // 2 + 2))


SPEED_MULT_MIN: float = 0.2
SPEED_MULT_MAX: float = 1.5


def clamp_speed_mult(val: Any, default: float = 1.0) -> float:
    """Clamp a scalar speed multiplier safely to [0.2, 1.5]; non-finite values fall back to `default`."""
    try:
        x = float(val)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(x):
        return float(default)
    return max(SPEED_MULT_MIN, min(SPEED_MULT_MAX, x))


def sanitize_speed_mult_array(arr: Any, default: float = 1.0) -> np.ndarray:
    """Clamp every element of a speed multiplier array to [0.2, 1.5], replacing NaN/Inf with `default`."""
    out = np.asarray(arr, dtype=np.float64).copy()
    if out.size == 0:
        return out
    bad = ~np.isfinite(out)
    if np.any(bad):
        out[bad] = float(default)
    return np.clip(out, SPEED_MULT_MIN, SPEED_MULT_MAX)


def get_weather_service_for_ctx(cch_ctx: Any) -> Optional["Phase7WeatherService"]:
    if cch_ctx is None:
        return None
    with _CTX_WEATHER_LOCK:
        ref = _CTX_WEATHER_SERVICES.get(id(cch_ctx))
    return ref() if ref is not None else None


def _decode_polyline5(encoded: str) -> List[Tuple[float, float]]:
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
        while True:
            if idx >= n:
                return pts
            b = ord(encoded[idx]) - 63
            idx += 1
            result |= (b & 0x1F) << shift
            shift += 5
            if b < 0x20:
                break
        dlat = ~(result >> 1) if (result & 1) else (result >> 1)
        lat += dlat

        shift = 0
        result = 0
        while True:
            if idx >= n:
                return pts
            b = ord(encoded[idx]) - 63
            idx += 1
            result |= (b & 0x1F) << shift
            shift += 5
            if b < 0x20:
                break
        dlon = ~(result >> 1) if (result & 1) else (result >> 1)
        lon += dlon
        pts.append((lat * 1e-5, lon * 1e-5))
    return pts


def compute_adaptive_interval_min(
    *,
    now_utc: datetime,
    max_active_today: int,
    active_calls_used_today: int,
    active_daily_budget: int = 5000,
    min_interval_min: float = 15.0,
) -> float:
    """
    Adaptive active-cell polling interval (minutes):
      interval = max(15.0, remaining_minutes_in_utc_day * max_active_today / remaining_active_budget)

    Guarantees:
    - Never shorter than `min_interval_min` (15 minutes).
    - Automatically stretches if active cells spike mid-day so daily budget is never exhausted early.
    - If remaining budget cannot cover even one more peak cycle, waits until UTC midnight.
    """
    t_u = now_utc.astimezone(timezone.utc)
    next_midnight = t_u.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    remaining_min = max(1.0, (next_midnight - t_u).total_seconds() / 60.0)

    floor_min = max(1.0, float(min_interval_min))
    if max_active_today <= 0:
        return floor_min

    rem_budget = int(active_daily_budget) - int(active_calls_used_today)
    if rem_budget < max_active_today or rem_budget <= 0:
        return max(floor_min, remaining_min)

    raw = (remaining_min * float(max_active_today)) / float(rem_budget)
    return max(floor_min, raw)


class Phase7WeatherService:
    """Server-wide Phase 7 weather & per-(cell, road_class) CCH multiplier service."""

    def __init__(
        self,
        *,
        routing_engine_mod: Any = None,
        cch_ctx: Any = None,
        weather_grid: Any = None,
        snap_tree: Any = None,
        session_manager_getter: Optional[Callable[[], Any]] = None,
        provider: Optional[WeatherProvider] = None,
        model: Optional[ResilientAlphaModel] = None,
        interpolator: Optional[WeatherInterpolator] = None,
        cell_urban_path: str = "models/phase7/cell_class_urban.json",
        lattice_path: str = "models/phase7/weather_lattice.json",
        live_log_dir: Optional[str] = None,
        cch_rel_threshold: float = 0.02,
        improve_hysteresis_cycles: int = 2,
        corridor_halo_cells: Optional[int] = None,
        hibernate_when_idle: Optional[bool] = None,
        stale_timeout_s: float = 3600.0,
        lattice_interval_s: float = 3600.0,
        min_active_interval_min: float = 15.0,
        max_active_cells: Optional[int] = None,
        lattice_daily_budget: Optional[int] = None,
        active_daily_budget: Optional[int] = None,
        enable_live_log: Optional[bool] = None,
        redis_client: Any = None,
        corridor_cells_getter: Optional[Callable[[], Optional[Iterable[Any]]]] = None,
        redis_corridor_key: str = "vrp:active_corridor_cells",
        redis_multipliers_key: str = "weather:latest_multipliers",
        redis_updates_channel: str = "weather:updates",
        initial_weather_version: int = 0,
    ):
        self.routing_engine_mod = routing_engine_mod
        self.cch_ctx = cch_ctx
        self.weather_grid = weather_grid
        self.snap_tree = snap_tree
        self.session_manager_getter = session_manager_getter
        self.redis_client = redis_client
        self.corridor_cells_getter = corridor_cells_getter
        self.redis_corridor_key = str(redis_corridor_key or "vrp:active_corridor_cells")
        self.redis_multipliers_key = str(redis_multipliers_key or "weather:latest_multipliers")
        self.redis_updates_channel = str(redis_updates_channel or "weather:updates")

        self.cch_rel_threshold = float(cch_rel_threshold)
        self.improve_hysteresis_cycles = max(1, int(improve_hysteresis_cycles))
        self.corridor_halo_cells = max(
            0,
            int(
                corridor_halo_cells
                if corridor_halo_cells is not None
                else os.getenv("PHASE7_CORRIDOR_HALO_CELLS", "2")
            ),
        )
        if hibernate_when_idle is None:
            self.hibernate_when_idle = os.getenv("PHASE7_HIBERNATE_WHEN_IDLE", "1").strip().lower() not in (
                "0",
                "false",
                "no",
            )
        else:
            self.hibernate_when_idle = bool(hibernate_when_idle)
        self.stale_timeout_s = float(stale_timeout_s)
        self.lattice_interval_s = float(lattice_interval_s)
        self.min_active_interval_min = float(min_active_interval_min)

        self.max_active_cells = int(
            max_active_cells if max_active_cells is not None else os.getenv("PHASE7_MAX_ACTIVE_CELLS", "150")
        )
        self.lattice_daily_budget = int(
            lattice_daily_budget if lattice_daily_budget is not None else os.getenv("PHASE7_LATTICE_DAILY_BUDGET", "4000")
        )
        self.active_daily_budget = int(
            active_daily_budget if active_daily_budget is not None else os.getenv("PHASE7_ACTIVE_DAILY_BUDGET", "5000")
        )
        self.customize_threads = max(
            1, int(os.getenv("PHASE7_CUSTOMIZE_THREADS", str(default_customize_threads())))
        )

        self.live_log_dir = live_log_dir or os.getenv("PHASE7_LIVE_LOG_DIR", "data/phase7/live_log")
        if enable_live_log is None:
            self.enable_live_log = os.getenv("PHASE7_LIVE_LOG_ENABLED", "1").strip().lower() not in ("0", "false", "no")
        else:
            self.enable_live_log = bool(enable_live_log)

        self.provider: WeatherProvider = provider or OpenMeteoProvider()
        self.model: ResilientAlphaModel = model or ResilientAlphaModel()

        # Load road-cell & (cell, road_class) urban metadata
        self._load_road_metadata(cell_urban_path, lattice_path, interpolator)

        # Runtime state protected by RLock; C++ CCH customization runs outside `_lock` under `_cch_lock`
        # so `/weather/status`, `/weather/cells`, and `/route/coords` never block during 5s CCH rebuilds.
        self._lock = threading.RLock()
        self._cch_lock = threading.Lock()
        self._utc_date: str = ""
        self.max_active_today: int = 0
        self.current_active_cells: List[int] = []
        self.current_interval_min: float = self.min_active_interval_min

        self.lattice_weather: Dict[int, Dict[str, float]] = {}
        self.interpolated_weather: Dict[int, Dict[str, float]] = {}
        self.active_exact_weather: Dict[int, Dict[str, float]] = {}
        self.merged_weather: Dict[int, Dict[str, float]] = {}
        self.weather_sources: Dict[int, str] = {}

        self.last_lattice_fetch_utc: Optional[datetime] = None
        self.last_active_fetch_utc: Optional[datetime] = None
        self.last_cycle_utc: Optional[datetime] = None
        self.last_fetch_error: Optional[str] = None
        self.weather_stale: bool = True

        # Simulation state (used by weather-wave / simulate-storm without corrupting live Open-Meteo state)
        self.sim_cell_weather: Dict[int, Dict[str, float]] = {}
        self.storm_active: bool = False

        # Per-pair state aligned with `self.pairs` (length = N_pairs, e.g. 5,878)
        n_p = len(self.pairs)
        self.last_alpha = np.ones(n_p, dtype=np.float64)
        self.last_cand_speed_mult = np.ones(n_p, dtype=np.float64)
        self.last_ml_speed_mult = np.ones(n_p, dtype=np.float64)
        self.last_applied_speed_mult = np.ones(n_p, dtype=np.float64)
        self.improve_streak: int = 0

        self.cch_apply_count: int = 0
        self.cycle_count: int = 0
        self.last_cch_apply_utc: Optional[datetime] = None
        self.last_cch_customize_ms: float = 0.0
        self.last_gate_reason: str = "init"
        self.last_effective_mode: str = self.model.mode

        # Phase 7.5 Active-Corridor Gate & Lazy Dirty Sync state
        n_grid_total = max(1, int(self.grid_rows * self.grid_cols))
        self.cch_lazy_dirty: bool = False
        self.dirty_cell_mask: np.ndarray = np.zeros(n_grid_total, dtype=bool)
        self.active_corridor_mask: np.ndarray = np.zeros(n_grid_total, dtype=bool)
        self.pending_cand_speed_mult: Optional[np.ndarray] = None
        self.lazy_sync_count: int = 0
        self.deferred_customize_count: int = 0
        self._leg_corridor_cache: "OrderedDict[Tuple[int, int, int, int], Tuple[int, ...]]" = OrderedDict()

        # Admin manual override state (`apply-speed-multipliers`)
        self.admin_override_active: bool = False
        self.admin_model_version: Optional[str] = None

        # Split-container Redis publish & corridor sync telemetry
        self.weather_version: int = max(0, int(initial_weather_version))
        self.last_published_version: int = 0
        self.publish_count: int = 0
        self.last_publish_utc: Optional[datetime] = None
        self.last_publish_error: Optional[str] = None
        self.last_corridor_error: Optional[str] = None
        self.last_corridor_source: str = "none"

        self._wa_holidays_cache: Dict[int, Any] = {}
        self._stop_event = threading.Event()
        self._bg_thread: Optional[threading.Thread] = None
        self._register_ctx_binding(cch_ctx)

    def _load_road_metadata(
        self,
        cell_urban_path: str,
        lattice_path: str,
        interpolator: Optional[WeatherInterpolator],
    ) -> None:
        if os.path.isfile(cell_urban_path):
            with open(cell_urban_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
            g = meta["grid"]
            self.grid_min_lat = float(g["min_lat"])
            self.grid_max_lat = float(g["max_lat"])
            self.grid_min_lon = float(g["min_lon"])
            self.grid_max_lon = float(g["max_lon"])
            self.grid_step_deg = float(g["cell_size_deg"])
            self.grid_rows = int(g["rows"])
            self.grid_cols = int(g["cols"])
            self.road_cells: List[int] = [int(c) for c in meta["road_cells"]]
            self.cell_meta: Dict[int, Dict[str, Any]] = {
                int(k): v for k, v in meta["cells"].items()
            }
            self.pairs: List[Dict[str, Any]] = list(meta["pairs"])
        else:
            # Minimal fallback for synthetic unit tests when cell_class_urban.json is not provided
            self.grid_min_lat = 45.5343205
            self.grid_max_lat = 49.0725455
            self.grid_min_lon = -124.7370417
            self.grid_max_lon = -116.8549539
            self.grid_step_deg = 0.1
            self.grid_rows = 36
            self.grid_cols = 79
            self.road_cells = []
            self.cell_meta = {}
            self.pairs = []
            if self.weather_grid is not None:
                n_c = int(self.weather_grid.num_cells())
                for cid in range(n_c):
                    b = self.weather_grid.get_cell_bbox(cid)
                    self.road_cells.append(cid)
                    self.cell_meta[cid] = {
                        "center_lat": float(b.center_lat),
                        "center_lon": float(b.center_lon),
                        "is_urban": 1,
                        "road_length_m": 1000.0,
                    }
                    for rc_i, rc_n in enumerate(ROAD_CLASSES):
                        self.pairs.append(
                            {
                                "cell_id": cid,
                                "road_class": rc_n,
                                "road_class_code": rc_i,
                                "is_urban": 1,
                                "road_length_m": 250.0,
                            }
                        )

        self.road_cells_set: Set[int] = set(self.road_cells)
        self._cid_to_cell_pos: Dict[int, int] = {c: i for i, c in enumerate(self.road_cells)}
        self.pair_cids = np.array([int(p["cell_id"]) for p in self.pairs], dtype=np.int32)
        self._pair_cell_pos = np.array([self._cid_to_cell_pos.get(int(c), -1) for c in self.pair_cids], dtype=np.int32)
        self.pair_rc_names = [str(p["road_class"]) for p in self.pairs]
        self.pair_rc_codes = np.array([int(p["road_class_code"]) for p in self.pairs], dtype=np.int32)
        self.pair_is_urban = np.array([int(p["is_urban"]) for p in self.pairs], dtype=np.int32)
        self.pair_index_by_key: Dict[Tuple[int, str], int] = {
            (int(p["cell_id"]), str(p["road_class"])): i for i, p in enumerate(self.pairs)
        }

        if interpolator is not None:
            self.interpolator = interpolator
        elif os.path.isfile(lattice_path):
            self.interpolator = WeatherInterpolator.load(lattice_path)
        elif self.road_cells:
            centers = [
                (cid, float(self.cell_meta[cid]["center_lat"]), float(self.cell_meta[cid]["center_lon"]))
                for cid in self.road_cells
            ]
            self.interpolator = WeatherInterpolator.from_cell_centers_idw(
                centers,
                min_lat=self.grid_min_lat,
                min_lon=self.grid_min_lon,
                base_step_deg=self.grid_step_deg,
                stride=4,
            )
        else:
            self.interpolator = None

    def _register_ctx_binding(self, ctx: Any) -> None:
        if ctx is not None:
            with _CTX_WEATHER_LOCK:
                _CTX_WEATHER_SERVICES[id(ctx)] = weakref.ref(self)

    def bind_engine(
        self,
        *,
        routing_engine_mod: Any,
        cch_ctx: Any,
        weather_grid: Any,
        snap_tree: Any = None,
        session_manager_getter: Optional[Callable[[], Any]] = None,
    ) -> None:
        with self._lock:
            self.routing_engine_mod = routing_engine_mod
            self.cch_ctx = cch_ctx
            self.weather_grid = weather_grid
            if snap_tree is not None:
                self.snap_tree = snap_tree
            if session_manager_getter is not None:
                self.session_manager_getter = session_manager_getter
            self._register_ctx_binding(cch_ctx)

    def bind_redis(
        self,
        *,
        redis_client: Any = None,
        corridor_cells_getter: Optional[Callable[[], Optional[Iterable[Any]]]] = None,
    ) -> None:
        with self._lock:
            self.redis_client = redis_client
            if corridor_cells_getter is not None:
                self.corridor_cells_getter = corridor_cells_getter

    def _sanitize_corridor_cell_ids(self, raw_ids: Iterable[Any]) -> List[int]:
        n_total = max(1, int(self.grid_rows * self.grid_cols))
        valid: Set[int] = set()
        for item in raw_ids:
            if isinstance(item, bool) or item is None:
                continue
            try:
                if isinstance(item, float) and not math.isfinite(item):
                    continue
                cid = int(item)
            except (TypeError, ValueError, OverflowError):
                continue
            if 0 <= cid < n_total:
                valid.add(cid)
        return sorted(valid)

    def _read_external_corridor_cells(self) -> Optional[List[int]]:
        """
        Safely read active corridor cell IDs from `corridor_cells_getter` or Redis `vrp:active_corridor_cells`.
        Returns `None` when no external source is configured or when a read/parse failure occurs,
        or a sanitized sorted list of valid `cell_id`s in `[0, grid_rows * grid_cols)`.
        """
        if self.corridor_cells_getter is not None:
            try:
                raw = self.corridor_cells_getter()
            except Exception as exc:
                self.last_corridor_error = f"getter: {exc}"
                logger.warning("Failed to read corridor cells from getter: %s", exc)
                return None
            self.last_corridor_error = None
            self.last_corridor_source = "getter"
            if raw is None:
                return []
            if isinstance(raw, dict):
                raw_ids = raw.get("cell_ids")
                if not isinstance(raw_ids, (list, tuple, set)):
                    return []
                return self._sanitize_corridor_cell_ids(raw_ids)
            if isinstance(raw, (list, tuple, set, np.ndarray)):
                return self._sanitize_corridor_cell_ids(raw)
            return []

        if self.redis_client is None:
            return None

        try:
            raw_val = self.redis_client.get(self.redis_corridor_key)
        except Exception as exc:
            self.last_corridor_error = f"redis_get: {exc}"
            logger.warning("Redis read failed for %s: %s", self.redis_corridor_key, exc)
            return None

        if raw_val is None:
            self.last_corridor_error = None
            self.last_corridor_source = "redis_empty"
            return []

        try:
            if isinstance(raw_val, (bytes, bytearray)):
                raw_val = raw_val.decode("utf-8", errors="replace")
            parsed = json.loads(raw_val) if isinstance(raw_val, str) else raw_val
        except Exception as exc:
            self.last_corridor_error = f"redis_json: {exc}"
            logger.warning("Invalid JSON in Redis key %s: %s", self.redis_corridor_key, exc)
            return None

        if isinstance(parsed, dict):
            raw_ids = parsed.get("cell_ids")
            if raw_ids is None:
                self.last_corridor_error = "redis_schema: missing cell_ids"
                logger.warning("Missing 'cell_ids' in Redis key %s", self.redis_corridor_key)
                return None
            if not isinstance(raw_ids, (list, tuple, set)):
                self.last_corridor_error = "redis_schema: cell_ids not a list"
                logger.warning("Invalid 'cell_ids' type in Redis key %s", self.redis_corridor_key)
                return None
        elif isinstance(parsed, (list, tuple)):
            raw_ids = parsed
        else:
            self.last_corridor_error = "redis_schema: unexpected root type"
            logger.warning("Unexpected JSON root in Redis key %s", self.redis_corridor_key)
            return None

        self.last_corridor_error = None
        self.last_corridor_source = "redis"
        return self._sanitize_corridor_cell_ids(raw_ids)

    def _roll_utc_day_locked(self, now_u: datetime) -> None:
        d = now_u.strftime("%Y-%m-%d")
        if d != self._utc_date:
            self._utc_date = d
            self.max_active_today = 0

    def _is_wa_holiday(self, dt_local: datetime) -> int:
        yr = dt_local.year
        if yr not in self._wa_holidays_cache:
            self._wa_holidays_cache[yr] = holidays.country_holidays("US", subdiv="WA", years=[yr])
        return 1 if dt_local.date() in self._wa_holidays_cache[yr] else 0

    def collect_active_cells(self, sessions: Optional[Sequence[Any]] = None) -> List[int]:
        """
        Union active cells across all active dispatch sessions:
        each session contributes the bounding box of its active stop/depot cells + 1-cell halo,
        intersected with `road_cells_set`, capped at `max_active_cells` (150) prioritizing
        stop-containing cells and their immediate 1-cell halo first.

        In split-container mode (`session_manager_getter is None` and `redis_client` /
        `corridor_cells_getter` configured), reads active cells from Redis `vrp:active_corridor_cells`.
        """
        if sessions is None and self.session_manager_getter is None and (
            self.corridor_cells_getter is not None or self.redis_client is not None
        ):
            ext = self._read_external_corridor_cells()
            if not ext:
                return []
            filtered = [c for c in ext if (not self.road_cells_set or c in self.road_cells_set)]
            if len(filtered) <= self.max_active_cells:
                return sorted(filtered)
            prioritized = sorted(
                filtered,
                key=lambda c: -float(self.cell_meta.get(c, {}).get("road_length_m", 0.0)),
            )
            return sorted(prioritized[: self.max_active_cells])

        if self.weather_grid is None:
            return []
        if sessions is None:
            if self.session_manager_getter is None:
                return []
            sm = self.session_manager_getter()
            sessions = sm.list_sessions() if (sm is not None and hasattr(sm, "list_sessions")) else []
        if not sessions:
            return []

        cols = self.grid_cols
        rows = self.grid_rows
        core_cells: Set[int] = set()
        halo_cells: Set[int] = set()
        bbox_cells: Set[int] = set()

        for sess in sessions:
            s_cids: List[int] = []
            for lid in getattr(sess, "active_loc_ids", []):
                gl = sess.loc_by_id.get(lid)
                if gl is None or gl.snapped_lat is None or gl.snapped_lon is None:
                    continue
                cid = int(self.weather_grid.get_cell_id(float(gl.snapped_lat), float(gl.snapped_lon)))
                if not self.road_cells_set or cid in self.road_cells_set:
                    core_cells.add(cid)
                s_cids.append(cid)

            if not s_cids:
                continue

            rs = [c // cols for c in s_cids]
            cs = [c % cols for c in s_cids]
            for c in s_cids:
                rc, cc = c // cols, c % cols
                for dr in (-1, 0, 1):
                    for dc in (-1, 0, 1):
                        nr, nc = rc + dr, cc + dc
                        if 0 <= nr < rows and 0 <= nc < cols:
                            cand = nr * cols + nc
                            if not self.road_cells_set or cand in self.road_cells_set:
                                halo_cells.add(cand)

            r0, r1 = max(0, min(rs) - 1), min(rows - 1, max(rs) + 1)
            c0, c1 = max(0, min(cs) - 1), min(cols - 1, max(cs) + 1)
            for rr in range(r0, r1 + 1):
                for cc in range(c0, c1 + 1):
                    cand = rr * cols + cc
                    if not self.road_cells_set or cand in self.road_cells_set:
                        bbox_cells.add(cand)

        if len(bbox_cells) <= self.max_active_cells:
            return sorted(bbox_cells)

        # Priority cap when bbox exceeds 150 cells: core stop cells -> 1-ring halo -> highest road-length bbox cells
        ordered: List[int] = sorted(core_cells)
        if len(ordered) < self.max_active_cells:
            rem_halo = sorted(
                halo_cells - core_cells,
                key=lambda c: -float(self.cell_meta.get(c, {}).get("road_length_m", 0.0)),
            )
            ordered.extend(rem_halo[: self.max_active_cells - len(ordered)])
        if len(ordered) < self.max_active_cells:
            rem_bbox = sorted(
                bbox_cells - core_cells - halo_cells,
                key=lambda c: -float(self.cell_meta.get(c, {}).get("road_length_m", 0.0)),
            )
            ordered.extend(rem_bbox[: self.max_active_cells - len(ordered)])
        return sorted(ordered[: self.max_active_cells])

    def _coord_to_cell_id(self, lat: float, lon: float) -> Optional[int]:
        la = float(lat)
        lo = float(lon)
        if not (math.isfinite(la) and math.isfinite(lo)):
            return None
        n_total = self.grid_rows * self.grid_cols
        if n_total <= 0:
            return None
        if self.weather_grid is not None and hasattr(self.weather_grid, "get_cell_id"):
            cid = int(self.weather_grid.get_cell_id(la, lo))
            return cid if 0 <= cid < n_total else None
        if (
            la < self.grid_min_lat - self.grid_step_deg
            or la > self.grid_max_lat + self.grid_step_deg
            or lo < self.grid_min_lon - self.grid_step_deg
            or lo > self.grid_max_lon + self.grid_step_deg
        ):
            return None
        r = max(0, min(self.grid_rows - 1, int(math.floor((la - self.grid_min_lat) / max(1e-9, self.grid_step_deg)))))
        c = max(0, min(self.grid_cols - 1, int(math.floor((lo - self.grid_min_lon) / max(1e-9, self.grid_step_deg)))))
        return r * self.grid_cols + c

    def _mark_segment_on_mask(
        self,
        mask: np.ndarray,
        lat_a: float,
        lon_a: float,
        lat_b: float,
        lon_b: float,
    ) -> None:
        ca = self._coord_to_cell_id(lat_a, lon_a)
        cb = self._coord_to_cell_id(lat_b, lon_b)
        if ca is not None:
            mask[ca] = True
        if cb is not None:
            mask[cb] = True
        step = max(1e-4, 0.25 * float(self.grid_step_deg))
        span = max(abs(float(lat_b) - float(lat_a)), abs(float(lon_b) - float(lon_a)))
        steps = max(1, min(512, int(math.ceil(span / step))))
        if steps <= 1:
            return
        dlat = (float(lat_b) - float(lat_a)) / steps
        dlon = (float(lon_b) - float(lon_a)) / steps
        for k in range(1, steps):
            cid = self._coord_to_cell_id(float(lat_a) + dlat * k, float(lon_a) + dlon * k)
            if cid is not None:
                mask[cid] = True

    def _mark_leg_with_road_or_chord(
        self,
        mask: np.ndarray,
        lat_a: float,
        lon_a: float,
        lat_b: float,
        lon_b: float,
    ) -> None:
        ca = self._coord_to_cell_id(lat_a, lon_a)
        cb = self._coord_to_cell_id(lat_b, lon_b)
        if ca is not None and cb is not None and self.grid_cols > 0:
            dr = abs((ca // self.grid_cols) - (cb // self.grid_cols))
            dc = abs((ca % self.grid_cols) - (cb % self.grid_cols))
            if (
                max(dr, dc) > 2
                and self.routing_engine_mod is not None
                and self.cch_ctx is not None
                and self.snap_tree is not None
                and hasattr(self.routing_engine_mod, "snap_nearest_cch_cached")
                and hasattr(self.routing_engine_mod, "find_shortest_path_cch_endpoints")
            ):
                lkey = (
                    int(round(float(lat_a) * 10_000)),
                    int(round(float(lon_a) * 10_000)),
                    int(round(float(lat_b) * 10_000)),
                    int(round(float(lon_b) * 10_000)),
                )
                cached_cids = self._leg_corridor_cache.get(lkey)
                if cached_cids is not None:
                    self._leg_corridor_cache.move_to_end(lkey)
                    for cid in cached_cids:
                        if 0 <= cid < len(mask):
                            mask[cid] = True
                    return
                try:
                    sa = self.routing_engine_mod.snap_nearest_cch_cached(self.snap_tree, self.cch_ctx, float(lat_a), float(lon_a))
                    sb = self.routing_engine_mod.snap_nearest_cch_cached(self.snap_tree, self.cch_ctx, float(lat_b), float(lon_b))
                    if getattr(sa, "valid", False) and getattr(sb, "valid", False):
                        rt = self.routing_engine_mod.find_shortest_path_cch_endpoints(self.cch_ctx, sa, sb, True)
                        pcoords = getattr(rt, "path_coords", None) if getattr(rt, "valid", False) else None
                        if pcoords and len(pcoords) >= 2:
                            tmp = np.zeros(len(mask), dtype=bool)
                            stride = max(1, len(pcoords) // 256)
                            prev_pt = pcoords[0]
                            for idx_p in range(stride, len(pcoords), stride):
                                cur_pt = pcoords[idx_p]
                                self._mark_segment_on_mask(tmp, prev_pt[0], prev_pt[1], cur_pt[0], cur_pt[1])
                                prev_pt = cur_pt
                            if prev_pt != pcoords[-1]:
                                self._mark_segment_on_mask(tmp, prev_pt[0], prev_pt[1], pcoords[-1][0], pcoords[-1][1])
                            cids_tup = tuple(int(x) for x in np.flatnonzero(tmp))
                            self._leg_corridor_cache[lkey] = cids_tup
                            while len(self._leg_corridor_cache) > 2048:
                                self._leg_corridor_cache.popitem(last=False)
                            mask |= tmp
                            return
                except Exception:
                    pass
        self._mark_segment_on_mask(mask, lat_a, lon_a, lat_b, lon_b)

    def _dilate_cell_mask(self, core_mask: np.ndarray, halo: int) -> np.ndarray:
        if halo <= 0 or not np.any(core_mask):
            return core_mask.copy()
        rows = self.grid_rows
        cols = self.grid_cols
        out = core_mask.copy()
        idx = np.flatnonzero(core_mask)
        rs = idx // cols
        cs = idx % cols
        for dr in range(-halo, halo + 1):
            nr = rs + dr
            valid_r = (nr >= 0) & (nr < rows)
            if not np.any(valid_r):
                continue
            nr_v = nr[valid_r]
            cs_v = cs[valid_r]
            for dc in range(-halo, halo + 1):
                if dr == 0 and dc == 0:
                    continue
                nc = cs_v + dc
                valid_c = (nc >= 0) & (nc < cols)
                if np.any(valid_c):
                    out[nr_v[valid_c] * cols + nc[valid_c]] = True
        return out

    def collect_active_corridor_mask(
        self,
        sessions: Optional[Sequence[Any]] = None,
        *,
        halo_cells: Optional[int] = None,
    ) -> np.ndarray:
        """
        Build flat `bool[grid_rows * grid_cols]` active-corridor mask across all live dispatch sessions:
        marks every active depot/stop cell, traces every active vehicle's route geometry (cached Polyline5,
        explicit `route_coords`, C++ road path, or dense stop-to-stop segment supercover so intermediate transit
        cells like Tacoma on a Seattle->Olympia leg are always included), and dilates by `halo_cells` (default 2).
        """
        n_total = max(1, int(self.grid_rows * self.grid_cols))
        core_mask = np.zeros(n_total, dtype=bool)
        if sessions is None and self.session_manager_getter is None and (
            self.corridor_cells_getter is not None or self.redis_client is not None
        ):
            ext = self._read_external_corridor_cells()
            if ext:
                core_mask[ext] = True
            halo = 0 if halo_cells is None else max(0, int(halo_cells))
            dilated = self._dilate_cell_mask(core_mask, halo)
            if self.road_cells_set:
                road_mask = np.zeros(n_total, dtype=bool)
                valid_rc = [c for c in self.road_cells if 0 <= c < n_total]
                if valid_rc:
                    road_mask[valid_rc] = True
                dilated &= road_mask
            return dilated

        if sessions is None:
            if self.session_manager_getter is None:
                return core_mask
            sm = self.session_manager_getter()
            sessions = sm.list_sessions() if (sm is not None and hasattr(sm, "list_sessions")) else []
        if not sessions:
            return core_mask

        for sess in sessions:
            loc_by_id = getattr(sess, "loc_by_id", None) or {}
            for lid in getattr(sess, "active_loc_ids", []) or []:
                gl = loc_by_id.get(lid)
                if gl is None or getattr(gl, "snapped_lat", None) is None or getattr(gl, "snapped_lon", None) is None:
                    continue
                cid = self._coord_to_cell_id(float(gl.snapped_lat), float(gl.snapped_lon))
                if cid is not None:
                    core_mask[cid] = True

            # 1) Explicit polyline caches on session (`cached_vehicle_polylines` / `route_polylines`)
            poly_map = getattr(sess, "cached_vehicle_polylines", None) or getattr(sess, "route_polylines", None)
            traced_vids: Set[str] = set()
            if isinstance(poly_map, dict):
                for vid, polys in poly_map.items():
                    pts_any = False
                    for poly_str in (polys if isinstance(polys, (list, tuple)) else [polys]):
                        pts = _decode_polyline5(str(poly_str))
                        if pts:
                            pts_any = True
                            stride = max(1, len(pts) // 256)
                            prev_p = pts[0]
                            cid0 = self._coord_to_cell_id(prev_p[0], prev_p[1])
                            if cid0 is not None:
                                core_mask[cid0] = True
                            for k in range(stride, len(pts), stride):
                                cur_p = pts[k]
                                self._mark_segment_on_mask(core_mask, prev_p[0], prev_p[1], cur_p[0], cur_p[1])
                                prev_p = cur_p
                            if prev_p != pts[-1]:
                                self._mark_segment_on_mask(core_mask, prev_p[0], prev_p[1], pts[-1][0], pts[-1][1])
                    if pts_any:
                        traced_vids.add(str(vid))

            # 2) Explicit coordinate polylines / stop sequences (`route_coords` / `stops_coords`)
            for rc_seq in getattr(sess, "route_coords", []) or []:
                if rc_seq and len(rc_seq) >= 2:
                    for k in range(len(rc_seq) - 1):
                        self._mark_leg_with_road_or_chord(
                            core_mask, rc_seq[k][0], rc_seq[k][1], rc_seq[k + 1][0], rc_seq[k + 1][1]
                        )
            stops_seq = getattr(sess, "stops_coords", None)
            if stops_seq:
                for pt in stops_seq:
                    cid = self._coord_to_cell_id(pt[0], pt[1])
                    if cid is not None:
                        core_mask[cid] = True
                for k in range(len(stops_seq) - 1):
                    self._mark_leg_with_road_or_chord(
                        core_mask, stops_seq[k][0], stops_seq[k][1], stops_seq[k + 1][0], stops_seq[k + 1][1]
                    )

            # 3) Active vehicle routes (`cpp_routes`: depot -> stops -> depot)
            vehs = getattr(sess, "vehicles", None) or []
            orders = getattr(sess, "orders", None) or []
            depot_loc_by_id = getattr(sess, "depot_loc_by_id", None) or {}
            for v_idx, r_obj in enumerate(getattr(sess, "cpp_routes", []) or []):
                r_stops = getattr(r_obj, "stops", None)
                if not r_stops:
                    continue
                vid = str(vehs[v_idx].vehicle_id) if v_idx < len(vehs) else ""
                if vid and vid in traced_vids:
                    continue
                chain: List[Tuple[float, float]] = []
                dep_gl = None
                if v_idx < len(vehs):
                    dep_lid = depot_loc_by_id.get(vehs[v_idx].depot_id)
                    dep_gl = loc_by_id.get(dep_lid) if dep_lid else None
                if dep_gl is not None and dep_gl.snapped_lat is not None and dep_gl.snapped_lon is not None:
                    chain.append((float(dep_gl.snapped_lat), float(dep_gl.snapped_lon)))
                for st in r_stops:
                    oidx = int(getattr(st, "order_idx", -1))
                    if 0 <= oidx < len(orders):
                        ord_meta = orders[oidx]
                        lid = ord_meta.pickup_location_id if getattr(st, "is_pickup", False) else ord_meta.delivery_location_id
                        gl = loc_by_id.get(lid)
                        if gl is not None and gl.snapped_lat is not None and gl.snapped_lon is not None:
                            chain.append((float(gl.snapped_lat), float(gl.snapped_lon)))
                if dep_gl is not None and dep_gl.snapped_lat is not None and dep_gl.snapped_lon is not None:
                    chain.append((float(dep_gl.snapped_lat), float(dep_gl.snapped_lon)))
                for k in range(len(chain) - 1):
                    self._mark_leg_with_road_or_chord(
                        core_mask, chain[k][0], chain[k][1], chain[k + 1][0], chain[k + 1][1]
                    )

        halo = self.corridor_halo_cells if halo_cells is None else max(0, int(halo_cells))
        dilated = self._dilate_cell_mask(core_mask, halo)
        if self.road_cells_set:
            road_mask = np.zeros(n_total, dtype=bool)
            valid_rc = [c for c in self.road_cells if 0 <= c < n_total]
            if valid_rc:
                road_mask[valid_rc] = True
            dilated &= road_mask
        return dilated

    def ensure_fresh_for_coords(
        self,
        coords: Sequence[Tuple[float, float]],
        *,
        connect_segments: bool = True,
        halo_cells: Optional[int] = None,
        now_utc: Optional[datetime] = None,
    ) -> bool:
        """
        O(1) lazy dirty wakeup guard before answering `/route`, `/route/matrix`, or VRP planning/insertion:
        if deferred out-of-corridor weather multipliers overlap `coords` (plus segment corridor / bbox & halo),
        pushes `pending_cand_speed_mult` to C++ CCH once so distant queries never see stale dry weights.
        """
        if not self.cch_lazy_dirty or not coords:
            return False

        with self._lock:
            if not self.cch_lazy_dirty or self.pending_cand_speed_mult is None:
                return False

            n_total = max(1, int(self.grid_rows * self.grid_cols))
            q_core = np.zeros(n_total, dtype=bool)
            valid_pts: List[Tuple[float, float]] = []
            cids: List[int] = []
            for pt in coords:
                if pt is None or len(pt) < 2:
                    continue
                cid = self._coord_to_cell_id(pt[0], pt[1])
                if cid is not None:
                    q_core[cid] = True
                    cids.append(cid)
                    valid_pts.append((float(pt[0]), float(pt[1])))

            if not cids:
                return False

            if connect_segments and len(valid_pts) >= 2:
                if len(valid_pts) <= 16:
                    for k in range(len(valid_pts) - 1):
                        self._mark_leg_with_road_or_chord(
                            q_core,
                            valid_pts[k][0],
                            valid_pts[k][1],
                            valid_pts[k + 1][0],
                            valid_pts[k + 1][1],
                        )
                elif self.grid_cols > 0:
                    rs = [c // self.grid_cols for c in cids]
                    cs = [c % self.grid_cols for c in cids]
                    r0, r1 = max(0, min(rs)), min(self.grid_rows - 1, max(rs))
                    c0, c1 = max(0, min(cs)), min(self.grid_cols - 1, max(cs))
                    for rr in range(r0, r1 + 1):
                        q_core[rr * self.grid_cols + c0 : rr * self.grid_cols + c1 + 1] = True
            elif len(cids) >= 2 and self.grid_cols > 0:
                rs = [c // self.grid_cols for c in cids]
                cs = [c % self.grid_cols for c in cids]
                r0, r1 = max(0, min(rs)), min(self.grid_rows - 1, max(rs))
                c0, c1 = max(0, min(cs)), min(self.grid_cols - 1, max(cs))
                for rr in range(r0, r1 + 1):
                    q_core[rr * self.grid_cols + c0 : rr * self.grid_cols + c1 + 1] = True

            halo = self.corridor_halo_cells if halo_cells is None else max(0, int(halo_cells))
            q_mask = self._dilate_cell_mask(q_core, halo)
            if not bool(np.any(q_mask & self.dirty_cell_mask)):
                return False

            t_u = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
            cand_sp = self.pending_cand_speed_mult.copy()
            cch_customized, _ = self._push_multipliers_to_cch(
                cand_sp,
                source="phase7-lazy-dirty-sync",
                now_u=t_u,
            )
            if cch_customized:
                self.last_applied_speed_mult = cand_sp
                self.cch_lazy_dirty = False
                self.dirty_cell_mask.fill(False)
                self.pending_cand_speed_mult = None
                self.lazy_sync_count += 1
                self.last_gate_reason = "lazy_dirty_sync"
                return True
            return False

    def update_active_tracking_and_interval(
        self,
        active_cells: Sequence[int],
        *,
        now_utc: Optional[datetime] = None,
    ) -> float:
        t_u = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with self._lock:
            self._roll_utc_day_locked(t_u)
            self.current_active_cells = sorted({int(c) for c in active_cells})
            self.max_active_today = max(self.max_active_today, len(self.current_active_cells))
            stats = self.provider.call_stats(now_utc=t_u)
            active_used = int(stats.get("location_calls_by_tier", {}).get("active", 0))
            self.current_interval_min = compute_adaptive_interval_min(
                now_utc=t_u,
                max_active_today=self.max_active_today,
                active_calls_used_today=active_used,
                active_daily_budget=self.active_daily_budget,
                min_interval_min=self.min_active_interval_min,
            )
            return self.current_interval_min

    def _build_pair_dataframe_locked(
        self,
        weather_by_cell: Dict[int, Dict[str, float]],
        now_u: datetime,
    ) -> pd.DataFrame:
        n_p = len(self.pairs)
        t_loc = now_u.astimezone(SEATTLE_TZ)
        hr = int(t_loc.hour)
        dow = int(t_loc.day_of_week if hasattr(t_loc, "day_of_week") else t_loc.weekday())
        mon = int(t_loc.month)
        hol = self._is_wa_holiday(t_loc)

        cols: Dict[str, Any] = {}
        if weather_by_cell and len(self.road_cells) > 0:
            n_rc = len(self.road_cells)
            valid_pos = self._pair_cell_pos >= 0
            safe_pos = np.maximum(self._pair_cell_pos, 0)
            for wcol in WEATHER_INPUT_COLUMNS:
                cell_vals = np.array(
                    [
                        float(weather_by_cell[c][wcol])
                        if (c in weather_by_cell and wcol in weather_by_cell[c])
                        else np.nan
                        for c in self.road_cells
                    ],
                    dtype=np.float64,
                )
                mapped = cell_vals[safe_pos]
                if not np.all(valid_pos):
                    mapped = np.where(valid_pos, mapped, np.nan)
                cols[wcol] = mapped
        else:
            for wcol in WEATHER_INPUT_COLUMNS:
                cols[wcol] = np.full(n_p, np.nan, dtype=np.float64)

        cols["hour"] = np.full(n_p, hr, dtype=np.int32)
        cols["day_of_week"] = np.full(n_p, dow, dtype=np.int32)
        cols["month"] = np.full(n_p, mon, dtype=np.int32)
        cols["is_holiday"] = np.full(n_p, hol, dtype=np.int32)
        cols["road_class"] = self.pair_rc_names
        cols["is_urban"] = self.pair_is_urban
        return pd.DataFrame(cols)

    def _evaluate_and_customize_locked(
        self,
        *,
        weather_by_cell: Dict[int, Dict[str, float]],
        weather_sources: Dict[int, str],
        weather_stale: bool,
        now_u: datetime,
        source_tag: str,
        customize_cch: bool = True,
        write_log: bool = True,
        corridor_mask: Optional[np.ndarray] = None,
        force_publish: bool = False,
    ) -> Dict[str, Any]:
        self.cycle_count += 1
        self.last_cycle_utc = now_u
        self.admin_override_active = False
        self.admin_model_version = None

        n_p = len(self.pairs)
        if n_p == 0:
            redis_pub = False
            if force_publish:
                self.weather_version += 1
                redis_pub = self._publish_multipliers_to_redis_locked(
                    self.last_applied_speed_mult,
                    version=self.weather_version,
                    source=source_tag,
                    now_u=now_u,
                )
            return {
                "ok": True,
                "mode": self.model.mode,
                "cch_customized": False,
                "cch_lazy_dirty": self.cch_lazy_dirty,
                "gate_reason": "no_pairs",
                "metric_version": int(self.cch_ctx.metric_version()) if self.cch_ctx else 0,
                "weather_version": self.weather_version,
                "redis_published": redis_pub,
            }

        pair_df = self._build_pair_dataframe_locked(weather_by_cell, now_u)
        alpha_arr, eff_mode = self.model.predict_frame(pair_df, weather_stale=weather_stale)
        alpha_arr = np.asarray(alpha_arr, dtype=np.float64).copy()
        bad_alpha = ~np.isfinite(alpha_arr)
        if np.any(bad_alpha):
            alpha_arr[bad_alpha] = 1.0
        cand_sp = sanitize_speed_mult_array(alpha_to_speed_mult(alpha_arr))

        self.last_alpha = alpha_arr
        self.last_cand_speed_mult = cand_sp
        self.last_ml_speed_mult = cand_sp.copy()
        self.last_effective_mode = eff_mode

        if corridor_mask is not None and len(corridor_mask) == len(self.active_corridor_mask):
            self.active_corridor_mask = corridor_mask.copy()

        # Tier-2 Gate against `last_applied_speed_mult` (with Phase 7.5 Active-Corridor filter when bound)
        applied = self.last_applied_speed_mult
        deferred_now = False
        if eff_mode == "disabled":
            any_diff = bool(np.any(np.abs(applied - 1.0) > 1e-4))
            should_apply = any_diff
            self.improve_streak = 0
            gate_reason = "kill_switch_restore" if any_diff else "disabled_noop"
            max_rel_diff = float(np.max(np.abs(cand_sp - applied) / np.maximum(applied, 1e-6)))
            if not any_diff:
                self.cch_lazy_dirty = False
                self.dirty_cell_mask.fill(False)
                self.pending_cand_speed_mult = None
        else:
            rel_drop = (applied - cand_sp) / np.maximum(applied, 1e-6)
            rel_gain = (cand_sp - applied) / np.maximum(applied, 1e-6)
            max_rel_diff = float(np.max(np.maximum(rel_drop, rel_gain)))
            worse_pairs = rel_drop >= (self.cch_rel_threshold - 1e-12)
            better_pairs = rel_gain >= (self.cch_rel_threshold - 1e-12)

            if corridor_mask is not None:
                valid_cids = (self.pair_cids >= 0) & (self.pair_cids < len(corridor_mask))
                active_pair_mask = np.zeros(n_p, dtype=bool)
                active_pair_mask[valid_cids] = corridor_mask[self.pair_cids[valid_cids]]
                has_active_corridor = bool(np.any(active_pair_mask))
                if not has_active_corridor and not self.hibernate_when_idle:
                    # Server đang giữ ấm đội xe sẵn sàng (PREWARM_FLEET_PROFILES=1, chưa có phiên mở):
                    # cập nhật thời tiết ngay ở luồng nền lúc boot & mỗi khi sang giờ mới để người dùng
                    # bấm Run lần đầu không bị chặn ~30s bởi Lazy Dirty Sync + warm-refresh 3 hồ sơ xe.
                    corridor_mask = None
                    has_active_corridor = True
                    eval_worse = bool(np.any(worse_pairs))
                    eval_better = bool(np.any(better_pairs))
                else:
                    eval_worse = bool(np.any(worse_pairs & active_pair_mask))
                    eval_better = bool(np.any(better_pairs & active_pair_mask))
            else:
                valid_cids = (self.pair_cids >= 0) & (self.pair_cids < len(self.dirty_cell_mask))
                has_active_corridor = True
                eval_worse = bool(np.any(worse_pairs))
                eval_better = bool(np.any(better_pairs))

            if eval_worse:
                should_apply = True
                self.improve_streak = 0
                gate_reason = "worsened_immediate"
            elif eval_better:
                self.improve_streak += 1
                if self.improve_streak >= self.improve_hysteresis_cycles:
                    should_apply = True
                    self.improve_streak = 0
                    gate_reason = "improved_after_hysteresis"
                else:
                    should_apply = False
                    gate_reason = f"improving_hold_{self.improve_streak}_of_{self.improve_hysteresis_cycles}"
                    if corridor_mask is not None:
                        outside_changed = (worse_pairs | better_pairs) & (~active_pair_mask)
                        if bool(np.any(outside_changed)):
                            self.dirty_cell_mask.fill(False)
                            self.dirty_cell_mask[self.pair_cids[(worse_pairs | better_pairs) & valid_cids]] = True
                            self.pending_cand_speed_mult = cand_sp.copy()
                            self.cch_lazy_dirty = True
            else:
                self.improve_streak = 0
                should_apply = False
                changed_global = worse_pairs | better_pairs
                if corridor_mask is not None and bool(np.any(changed_global)):
                    self.dirty_cell_mask.fill(False)
                    self.dirty_cell_mask[self.pair_cids[changed_global & valid_cids]] = True
                    self.pending_cand_speed_mult = cand_sp.copy()
                    self.cch_lazy_dirty = True
                    self.deferred_customize_count += 1
                    deferred_now = True
                    gate_reason = (
                        "deferred_outside_corridor"
                        if has_active_corridor
                        else "deferred_no_active_sessions"
                    )
                else:
                    if corridor_mask is not None and not bool(np.any(changed_global)):
                        self.cch_lazy_dirty = False
                        self.dirty_cell_mask.fill(False)
                        self.pending_cand_speed_mult = None
                    gate_reason = "below_threshold"

        cch_customized = False
        cust_ms = 0.0
        redis_published = False
        if should_apply and customize_cch:
            cch_customized, cust_ms = self._push_multipliers_to_cch(cand_sp, source=source_tag, now_u=now_u)
            if cch_customized:
                self.last_applied_speed_mult = cand_sp.copy()
                self.cch_lazy_dirty = False
                self.dirty_cell_mask.fill(False)
                self.pending_cand_speed_mult = None
                redis_published = self.last_publish_error is None and self.redis_client is not None and self.last_published_version == self.weather_version
        elif force_publish:
            self.weather_version += 1
            redis_published = self._publish_multipliers_to_redis_locked(
                self.last_applied_speed_mult,
                version=self.weather_version,
                source=f"{source_tag}-sync",
                now_u=now_u,
            )

        self.last_gate_reason = gate_reason

        if write_log and self.enable_live_log:
            self._write_live_log_safe(
                pair_df=pair_df,
                weather_sources=weather_sources,
                alpha_arr=alpha_arr,
                cand_sp=cand_sp,
                applied_sp=self.last_applied_speed_mult,
                eff_mode=eff_mode,
                cch_customized=cch_customized,
                now_u=now_u,
            )

        return {
            "ok": True,
            "mode": eff_mode,
            "model_version": self.model.model_version,
            "weather_stale": weather_stale,
            "gate_reason": gate_reason,
            "max_rel_diff": round(max_rel_diff, 5),
            "improve_streak": self.improve_streak,
            "cch_customized": cch_customized,
            "cch_lazy_dirty": self.cch_lazy_dirty,
            "dirty_cells": int(np.count_nonzero(self.dirty_cell_mask)),
            "deferred_customize": deferred_now,
            "customize_ms": round(cust_ms, 2),
            "metric_version": int(self.cch_ctx.metric_version()) if self.cch_ctx else 0,
            "weather_version": self.weather_version,
            "redis_published": redis_published,
        }

    def _build_multiplier_pairs_payload(self, speed_mult_arr: np.ndarray) -> List[List[Any]]:
        if len(self.pairs) == 0:
            return []
        sanitized = sanitize_speed_mult_array(speed_mult_arr)
        return [
            [int(cid), int(rc), round(float(sp), 4)]
            for cid, rc, sp in zip(
                self.pair_cids.tolist(),
                self.pair_rc_codes.tolist(),
                sanitized.tolist(),
            )
        ]

    def _publish_multipliers_to_redis_locked(
        self,
        speed_mult_arr: np.ndarray,
        *,
        version: int,
        source: str,
        now_u: datetime,
    ) -> bool:
        if self.redis_client is None:
            return False
        try:
            pairs_payload = self._build_multiplier_pairs_payload(speed_mult_arr)
            payload_obj = {
                "version": int(version),
                "source": str(source),
                "timestamp_utc": now_u.astimezone(timezone.utc).isoformat(),
                "pairs": pairs_payload,
            }
            update_obj = {
                "version": int(version),
                "source": str(source),
            }
            payload_json = json.dumps(payload_obj, separators=(",", ":"))
            update_json = json.dumps(update_obj, separators=(",", ":"))
            self.redis_client.set(self.redis_multipliers_key, payload_json)
            self.redis_client.publish(self.redis_updates_channel, update_json)
            self.last_published_version = int(version)
            self.publish_count += 1
            self.last_publish_utc = now_u
            self.last_publish_error = None
            return True
        except Exception as exc:
            self.last_publish_error = str(exc)
            logger.warning("Failed to publish weather multipliers to Redis: %s", exc)
            return False

    def _push_multipliers_to_cch(
        self,
        speed_mult_arr: np.ndarray,
        *,
        source: str,
        now_u: datetime,
    ) -> Tuple[bool, float]:
        sanitized = sanitize_speed_mult_array(speed_mult_arr)
        if (
            self.routing_engine_mod is None
            or self.cch_ctx is None
            or self.weather_grid is None
            or not hasattr(self.routing_engine_mod, "apply_weather_grid_overrides")
        ):
            self.weather_version += 1
            self.cch_apply_count += 1
            self.last_cch_apply_utc = now_u
            self.last_cch_customize_ms = 0.0
            self._publish_multipliers_to_redis_locked(
                sanitized,
                version=self.weather_version,
                source=source,
                now_u=now_u,
            )
            return True, 0.0

        mask = np.abs(sanitized - 1.0) > 1e-4
        cids_m = self.pair_cids[mask].tolist()
        rcs_m = self.pair_rc_codes[mask].tolist()
        sps_m = sanitized[mask].tolist()
        ov_dict: Dict[Tuple[int, int], float] = dict(zip(zip(cids_m, rcs_m), sps_m))

        with self._cch_lock:
            t0 = time.perf_counter()
            self.routing_engine_mod.apply_weather_grid_overrides(
                self.cch_ctx,
                self.weather_grid,
                ov_dict,
                source,
                self.customize_threads,
            )
            wall_ms = (time.perf_counter() - t0) * 1000.0
            cpp_ms = float(self.cch_ctx.customize_ms()) if hasattr(self.cch_ctx, "customize_ms") else wall_ms
            cust_ms = cpp_ms if cpp_ms > 0.0 else wall_ms

        self.weather_version += 1
        self.cch_apply_count += 1
        self.last_cch_apply_utc = now_u
        self.last_cch_customize_ms = cust_ms
        self._publish_multipliers_to_redis_locked(
            sanitized,
            version=self.weather_version,
            source=source,
            now_u=now_u,
        )
        return True, cust_ms

    def run_cycle(
        self,
        *,
        now_utc: Optional[datetime] = None,
        force_lattice: bool = False,
        force_active: bool = False,
        provider_override: Optional[WeatherProvider] = None,
        sessions: Optional[Sequence[Any]] = None,
        customize_cch: bool = True,
        force_publish: bool = False,
    ) -> Dict[str, Any]:
        """
        Execute one complete server weather cycle:
        1. Refresh coarse lattice if due (>= 60 min or forced) and within daily budget -> interpolate 2,292 cells.
        2. Collect active session cells, update `max_active_today` & adaptive interval, and fetch exact active cells
           if non-empty and within daily budget -> override interpolated cells.
        3. Run Tier-1 prediction + Tier-2 CCH gate (at most 1 CCH customization per cycle).
        """
        t_u = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        prov = provider_override or self.provider

        with self._lock:
            self._roll_utc_day_locked(t_u)
            self.sim_cell_weather.clear()
            self.storm_active = False

            if not self.model.enabled:
                res = self._evaluate_and_customize_locked(
                    weather_by_cell={},
                    weather_sources={},
                    weather_stale=False,
                    now_u=t_u,
                    source_tag="phase7-disabled",
                    customize_cch=customize_cch,
                    write_log=False,
                )
                return {**res, "lattice_fetched": False, "active_fetched": False, "active_cells": 0}

            stats_before = prov.call_stats(now_utc=t_u)
            lat_used = int(stats_before.get("location_calls_by_tier", {}).get("lattice", 0))

            # Layer 1: Coarse lattice (hourly)
            lattice_fetched = False
            lattice_due = (
                force_lattice
                or self.last_lattice_fetch_utc is None
                or (t_u - self.last_lattice_fetch_utc).total_seconds() >= self.lattice_interval_s - 1e-6
            )
            if lattice_due and self.interpolator is not None:
                lat_locs = self.interpolator.lattice_locations()
                if lat_locs and (lat_used + len(lat_locs) <= self.lattice_daily_budget or force_lattice):
                    try:
                        fetched_lat = prov.fetch_hourly_weather(lat_locs, now_utc=t_u, tier="lattice")
                        self.lattice_weather = fetched_lat
                        self.interpolated_weather = self.interpolator.interpolate(fetched_lat, now_utc=t_u)
                        self.last_lattice_fetch_utc = t_u
                        self.last_fetch_error = None
                        lattice_fetched = True
                    except Exception as exc:
                        self.last_fetch_error = f"lattice: {exc}"
                        logger.warning("Layer-1 lattice weather fetch failed: %s", exc)
            elif self.lattice_weather and self.interpolator is not None:
                # Recompute solar `is_dark` for the current timestamp even when reusing the hourly lattice
                self.interpolated_weather = self.interpolator.interpolate(self.lattice_weather, now_utc=t_u)

            # Layer 2: Active dispatch cells
            active_cids = self.collect_active_cells(sessions=sessions)
            self.update_active_tracking_and_interval(active_cids, now_utc=t_u)
            stats_mid = prov.call_stats(now_utc=t_u)
            act_used = int(stats_mid.get("location_calls_by_tier", {}).get("active", 0))

            active_fetched = False
            active_due = (
                bool(active_cids)
                and (
                    force_active
                    or self.last_active_fetch_utc is None
                    or (t_u - self.last_active_fetch_utc).total_seconds() >= (self.current_interval_min * 60.0 - 1.0)
                )
            )
            if active_due and (act_used + len(active_cids) <= self.active_daily_budget or force_active):
                act_locs = []
                for cid in active_cids:
                    cm = self.cell_meta.get(cid)
                    if cm is not None:
                        act_locs.append((cid, float(cm["center_lat"]), float(cm["center_lon"])))
                    elif self.weather_grid is not None:
                        b = self.weather_grid.get_cell_bbox(cid)
                        act_locs.append((cid, float(b.center_lat), float(b.center_lon)))
                if act_locs:
                    try:
                        self.active_exact_weather = prov.fetch_hourly_weather(act_locs, now_utc=t_u, tier="active")
                        self.last_active_fetch_utc = t_u
                        self.last_fetch_error = None
                        active_fetched = True
                        # Refresh interval after spending active calls
                        self.update_active_tracking_and_interval(active_cids, now_utc=t_u)
                    except Exception as exc:
                        self.last_fetch_error = f"active: {exc}"
                        logger.warning("Layer-2 active weather fetch failed: %s", exc)

            # Keep only active cells that are still fresh (<= stale_timeout_s)
            fresh_exact: Dict[int, Dict[str, float]] = {}
            if self.last_active_fetch_utc is not None and (t_u - self.last_active_fetch_utc).total_seconds() <= self.stale_timeout_s:
                for cid, w in self.active_exact_weather.items():
                    cm = self.cell_meta.get(cid)
                    la = float(cm["center_lat"]) if cm else 47.6
                    lo = float(cm["center_lon"]) if cm else -122.3
                    fresh_exact[int(cid)] = finalize_weather_record(w, la, lo, t_u)

            merged, sources = WeatherInterpolator.merge_with_exact(self.interpolated_weather, fresh_exact)
            self.merged_weather = merged
            self.weather_sources = sources

            latest_ts = max(
                [ts for ts in (self.last_lattice_fetch_utc, self.last_active_fetch_utc) if ts is not None],
                default=None,
            )
            is_stale = (
                latest_ts is None
                or (t_u - latest_ts).total_seconds() > self.stale_timeout_s
                or len(merged) == 0
            )
            self.weather_stale = is_stale

            corridor_mask: Optional[np.ndarray] = None
            if (
                sessions is not None
                or self.session_manager_getter is not None
                or self.corridor_cells_getter is not None
                or self.redis_client is not None
            ):
                corridor_mask = self.collect_active_corridor_mask(sessions=sessions)

            eval_res = self._evaluate_and_customize_locked(
                weather_by_cell=merged,
                weather_sources=sources,
                weather_stale=is_stale,
                now_u=t_u,
                source_tag=f"phase7-{self.model.mode}",
                customize_cch=customize_cch,
                write_log=True,
                corridor_mask=corridor_mask,
                force_publish=force_publish,
            )
            return {
                **eval_res,
                "lattice_fetched": lattice_fetched,
                "active_fetched": active_fetched,
                "active_cells": len(active_cids),
                "max_active_today": self.max_active_today,
                "interval_min": round(self.current_interval_min, 2),
                "last_error": self.last_fetch_error,
            }

    @staticmethod
    def _sim_clock_to_utc(current_time_str: Optional[str]) -> datetime:
        hh, mm, ss = 8, 0, 0
        if current_time_str:
            parts = str(current_time_str).strip().split(":")
            if len(parts) >= 2:
                hh = max(0, min(23, int(float(parts[0]))))
                mm = max(0, min(59, int(float(parts[1]))))
            if len(parts) >= 3:
                ss = max(0, min(59, int(float(parts[2]))))
        y, mo, d = (int(x) for x in SIM_REFERENCE_DATE_STR.split("-"))
        dt_loc = datetime(y, mo, d, hh, mm, ss, tzinfo=SEATTLE_TZ)
        return dt_loc.astimezone(timezone.utc)

    def apply_simulation_wave(
        self,
        *,
        wave: str,
        target_cells: Iterable[int],
        current_time_str: Optional[str] = None,
        customize_cch: bool = True,
        bypass_improve_hysteresis: bool = False,
        respect_corridor: bool = False,
        sessions: Optional[Sequence[Any]] = None,
        force_publish: bool = False,
    ) -> Dict[str, Any]:
        """
        Inject synthetic weather (`clear`, `light`, `minor_shift`, `storm`, `snow_ice`, ...) for `target_cells`
        at the simulated Seattle clock and run through the **exact** `ResilientAlphaModel -> Tier-2 Gate -> CCH`
        pipeline.
        """
        w_name = wave.strip().lower()
        t_u = self._sim_clock_to_utc(current_time_str)
        n_total = max(1, int(self.grid_rows * self.grid_cols))
        chosen = self._sanitize_corridor_cell_ids(target_cells)
        chosen_set = set(chosen)

        with self._lock:
            def _make_clear_map() -> Dict[int, Dict[str, float]]:
                if self.interpolator is not None:
                    lat_cl = {
                        int(lid): build_wave_weather_record("clear", float(la), float(lo), t_u)
                        for lid, la, lo in self.interpolator.lattice_locations()
                    }
                    return self.interpolator.interpolate(lat_cl, now_utc=t_u)
                return {
                    cid: build_wave_weather_record(
                        "clear",
                        float(self.cell_meta[cid]["center_lat"]),
                        float(self.cell_meta[cid]["center_lon"]),
                        t_u,
                    )
                    for cid in self.road_cells
                }

            # Initialize baseline clear sky across all road cells if simulation wasn't active yet
            if not self.sim_cell_weather:
                self.sim_cell_weather = _make_clear_map()
            else:
                # Update solar `is_dark` for the new simulated clock across all cells
                for cid, prev_w in list(self.sim_cell_weather.items()):
                    cm = self.cell_meta.get(cid, {"center_lat": 47.6, "center_lon": -122.3})
                    self.sim_cell_weather[cid] = finalize_weather_record(
                        prev_w, float(cm["center_lat"]), float(cm["center_lon"]), t_u
                    )

            if w_name == "clear":
                self.sim_cell_weather = _make_clear_map()
                self.storm_active = False
            elif w_name == "minor_shift":
                # Minor breeze / cloud / temperature fluctuation within current regime (if already wet, +0.02 mm/h)
                for cid in chosen:
                    if cid not in self.sim_cell_weather:
                        continue
                    cm = self.cell_meta.get(cid, {"center_lat": 47.6, "center_lon": -122.3})
                    tweaked = dict(self.sim_cell_weather[cid])
                    cur_p = float(tweaked.get("precipitation", 0.0))
                    if cur_p >= 0.1:
                        tweaked["precipitation"] = cur_p + 0.02
                        tweaked["rain"] = float(tweaked.get("rain", cur_p)) + 0.02
                    tweaked["temperature_2m"] = float(tweaked.get("temperature_2m", 12.0)) + 0.2
                    tweaked["cloud_cover"] = min(100.0, float(tweaked.get("cloud_cover", 20.0)) + 5.0)
                    tweaked["wind_speed_10m"] = float(tweaked.get("wind_speed_10m", 8.0)) + 0.5
                    tweaked["wind_gusts_10m"] = float(tweaked.get("wind_gusts_10m", 14.0)) + 0.5
                    self.sim_cell_weather[cid] = finalize_weather_record(
                        tweaked, float(cm["center_lat"]), float(cm["center_lon"]), t_u
                    )
            else:
                for cid in chosen:
                    if not (0 <= cid < n_total):
                        continue
                    cm = self.cell_meta.get(cid)
                    if cm is None and self.weather_grid is not None:
                        b = self.weather_grid.get_cell_bbox(cid)
                        cm = {"center_lat": float(b.center_lat), "center_lon": float(b.center_lon)}
                    if cm is not None:
                        self.sim_cell_weather[cid] = build_wave_weather_record(
                            w_name, float(cm["center_lat"]), float(cm["center_lon"]), t_u
                        )
                self.storm_active = bool(chosen_set) and w_name in ("storm", "heavy", "snow_ice")

            sources = {cid: ("simulation_target" if cid in chosen_set else "simulation_bg") for cid in self.sim_cell_weather}
            self.merged_weather = dict(self.sim_cell_weather)
            self.weather_sources = sources
            self.weather_stale = False

            if bypass_improve_hysteresis:
                self.improve_streak = max(self.improve_streak, self.improve_hysteresis_cycles - 1)

            corridor_mask: Optional[np.ndarray] = None
            if respect_corridor:
                corridor_mask = self.collect_active_corridor_mask(sessions=sessions)

            res = self._evaluate_and_customize_locked(
                weather_by_cell=self.sim_cell_weather,
                weather_sources=sources,
                weather_stale=False,
                now_u=t_u,
                source_tag=f"phase7-sim-{w_name}",
                customize_cch=customize_cch,
                write_log=False,
                corridor_mask=corridor_mask,
                force_publish=force_publish,
            )
            return {**res, "wave": w_name, "storm_active": self.storm_active, "target_cells_count": len(chosen_set)}

    def apply_admin_override(
        self,
        *,
        model_version: str,
        cell_multipliers: Dict[int, float],
        global_multiplier: float = 1.0,
    ) -> Dict[str, Any]:
        """
        Manual admin override (`POST /vrp/plan/{session_id}/apply-speed-multipliers`) for controlled testing.
        Multiplies on top of the current Phase 7 ML speed baseline (`self.last_ml_speed_mult`), and cleanly
        restores the ML baseline when reset (`global_multiplier == 1.0` and empty `cell_multipliers`).
        """
        t_u = datetime.now(timezone.utc)
        g_sp = clamp_speed_mult(global_multiplier, default=1.0)
        is_reset = (not cell_multipliers) and (abs(g_sp - 1.0) <= 1e-4)
        with self._lock:
            base_ml = sanitize_speed_mult_array(self.last_ml_speed_mult)
            if is_reset:
                cand_sp = base_ml
            else:
                cand_sp = sanitize_speed_mult_array(base_ml * g_sp)
                if cell_multipliers:
                    sanitized_cells = {int(k): clamp_speed_mult(v, default=1.0) for k, v in cell_multipliers.items()}
                    for i, cid in enumerate(self.pair_cids):
                        c_int = int(cid)
                        if c_int in sanitized_cells:
                            c_sp = sanitized_cells[c_int]
                            cand_sp[i] = min(cand_sp[i], clamp_speed_mult(base_ml[i] * c_sp))

            cch_customized, cust_ms = self._push_multipliers_to_cch(
                cand_sp, source=f"admin-{model_version}", now_u=t_u
            )
            self.last_applied_speed_mult = cand_sp.copy()
            self.last_cand_speed_mult = cand_sp.copy()
            self.last_alpha = np.clip(1.0 / np.maximum(cand_sp, 1e-6), 0.5, 5.0)
            self.improve_streak = 0
            self.cch_lazy_dirty = False
            self.dirty_cell_mask.fill(False)
            self.pending_cand_speed_mult = None
            self.admin_override_active = not is_reset
            self.admin_model_version = None if is_reset else model_version
            self.last_gate_reason = "admin_override_reset" if is_reset else "admin_manual_override"
            return {
                "ok": True,
                "cch_customized": cch_customized,
                "customize_ms": round(cust_ms, 2),
                "metric_version": int(self.cch_ctx.metric_version()) if self.cch_ctx else 0,
                "weather_version": self.weather_version,
                "redis_published": self.redis_client is not None and self.last_publish_error is None and self.last_published_version == self.weather_version,
            }

    def _write_live_log_safe(
        self,
        *,
        pair_df: pd.DataFrame,
        weather_sources: Dict[int, str],
        alpha_arr: np.ndarray,
        cand_sp: np.ndarray,
        applied_sp: np.ndarray,
        eff_mode: str,
        cch_customized: bool,
        now_u: datetime,
    ) -> None:
        try:
            day_dir = os.path.join(self.live_log_dir, now_u.strftime("%Y-%m-%d"))
            os.makedirs(day_dir, exist_ok=True)
            ts_ms = int(now_u.timestamp() * 1000)
            fname = os.path.join(day_dir, f"cycle_{ts_ms}.parquet")
            log_df = pair_df.copy()
            log_df.insert(0, "timestamp_utc", now_u.isoformat())
            log_df.insert(1, "cell_id", self.pair_cids)
            log_df.insert(
                2,
                "weather_source",
                [weather_sources.get(int(c), "missing") for c in self.pair_cids],
            )
            log_df["alpha"] = alpha_arr.astype(np.float32)
            log_df["candidate_speed_mult"] = cand_sp.astype(np.float32)
            log_df["applied_speed_mult"] = applied_sp.astype(np.float32)
            log_df["mode"] = eff_mode
            log_df["cch_customized"] = bool(cch_customized)
            log_df.to_parquet(fname, index=False)
        except Exception as exc:
            logger.debug("Live log write skipped: %s", exc)

    def get_cell_predictions(self, cell_id: int) -> Dict[str, Any]:
        """Inspect current weather, source, `alpha`, and applied `speed_mult` for one `cell_id`."""
        cid = int(cell_id)
        with self._lock:
            alpha_by_rc: Dict[str, float] = {}
            sp_by_rc: Dict[str, float] = {}
            for rc in ROAD_CLASSES:
                idx = self.pair_index_by_key.get((cid, rc))
                if idx is not None:
                    alpha_by_rc[rc] = round(float(self.last_alpha[idx]), 4)
                    sp_by_rc[rc] = round(float(self.last_applied_speed_mult[idx]), 4)
            return {
                "cell_id": cid,
                "weather_source": self.weather_sources.get(cid, "none"),
                "weather": dict(self.merged_weather.get(cid, {})),
                "alpha_by_class": alpha_by_rc,
                "applied_speed_mult_by_class": sp_by_rc,
            }

    def to_geojson(self, grid: Any = None, *, active_only: bool = False) -> Dict[str, Any]:
        g = grid or self.weather_grid
        if g is None:
            return {"type": "FeatureCollection", "features": []}

        with self._lock:
            target_cids = self.current_active_cells if active_only else self.road_cells
            features: List[Dict[str, Any]] = []
            for cid in target_cids:
                w = self.merged_weather.get(cid)
                alpha_by_rc: Dict[str, float] = {}
                sp_by_rc: Dict[str, float] = {}
                for rc in ROAD_CLASSES:
                    idx = self.pair_index_by_key.get((cid, rc))
                    if idx is not None:
                        alpha_by_rc[rc] = round(float(self.last_alpha[idx]), 4)
                        sp_by_rc[rc] = round(float(self.last_applied_speed_mult[idx]), 4)
                if not alpha_by_rc and w is None:
                    continue
                box = g.get_cell_bbox(int(cid))
                mm_h = round(float(w.get("precipitation", 0.0)), 2) if w else 0.0
                features.append(
                    {
                        "type": "Feature",
                        "properties": {
                            "cell_id": int(cid),
                            "weather_source": self.weather_sources.get(cid, "none"),
                            "mm_h": mm_h,
                            "precipitation": mm_h,
                            "snowfall_cm_h": round(float(w.get("snowfall", 0.0)), 2) if w else 0.0,
                            "temperature_c": round(float(w.get("temperature_2m", 0.0)), 1) if w else None,
                            "wind_gusts_kmh": round(float(w.get("wind_gusts_10m", 0.0)), 1) if w else None,
                            "icy": int(w.get("icy", 0)) if w else 0,
                            "is_dark": int(w.get("is_dark", 0)) if w else 0,
                            "alpha_by_class": alpha_by_rc,
                            "applied_speed_mult_by_class": sp_by_rc,
                            "primary_speed_mult": sp_by_rc.get(
                                "primary_secondary",
                                next(iter(sp_by_rc.values()), 1.0),
                            ),
                        },
                        "geometry": {
                            "type": "Polygon",
                            "coordinates": [
                                [
                                    [box.min_lon, box.min_lat],
                                    [box.max_lon, box.min_lat],
                                    [box.max_lon, box.max_lat],
                                    [box.min_lon, box.max_lat],
                                    [box.min_lon, box.min_lat],
                                ]
                            ],
                        },
                    }
                )
            return {"type": "FeatureCollection", "features": features}

    def status_dict(self, now_utc: Optional[datetime] = None) -> Dict[str, Any]:
        t_u = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with self._lock:
            self._roll_utc_day_locked(t_u)
            m_st = self.model.status_dict()
            p_st = self.provider.call_stats(now_utc=t_u)
            return {
                "enabled": m_st["enabled"],
                "mode": "admin_override" if self.admin_override_active else self.last_effective_mode,
                "model_version": self.admin_model_version or m_st["model_version"],
                "model_loaded": m_st["model_loaded"],
                "model_load_failures": m_st["load_failures"],
                "model_predict_failures": m_st["predict_failures"],
                "model_last_error": m_st["last_error"],
                "road_cells_total": len(self.road_cells),
                "cell_class_pairs_total": len(self.pairs),
                "lattice_points": len(self.interpolator.lattice_ids) if self.interpolator else 0,
                "interpolation_method": self.interpolator.method if self.interpolator else "none",
                "active_cells_current": len(self.current_active_cells),
                "max_active_today": self.max_active_today,
                "adaptive_interval_min": round(self.current_interval_min, 2),
                "budgets_daily": {
                    "lattice": self.lattice_daily_budget,
                    "active": self.active_daily_budget,
                    "total_target": self.lattice_daily_budget + self.active_daily_budget,
                },
                "api_calls": p_st,
                "last_lattice_fetch_utc": self.last_lattice_fetch_utc.isoformat() if self.last_lattice_fetch_utc else None,
                "last_active_fetch_utc": self.last_active_fetch_utc.isoformat() if self.last_active_fetch_utc else None,
                "last_cycle_utc": self.last_cycle_utc.isoformat() if self.last_cycle_utc else None,
                "weather_stale": self.weather_stale,
                "last_fetch_error": self.last_fetch_error,
                "weather_version": self.weather_version,
                "redis": {
                    "configured": self.redis_client is not None,
                    "last_published_version": self.last_published_version,
                    "publish_count": self.publish_count,
                    "last_publish_utc": self.last_publish_utc.isoformat() if self.last_publish_utc else None,
                    "last_publish_error": self.last_publish_error,
                    "last_corridor_error": self.last_corridor_error,
                    "last_corridor_source": self.last_corridor_source,
                },
                "cch": {
                    "metric_version": int(self.cch_ctx.metric_version()) if self.cch_ctx else 0,
                    "has_arc_classes": bool(getattr(self.cch_ctx, "has_arc_classes", False)) if self.cch_ctx else False,
                    "apply_count": self.cch_apply_count,
                    "cycle_count": self.cycle_count,
                    "customize_threads": self.customize_threads,
                    "corridor_halo_cells": self.corridor_halo_cells,
                    "corridor_cells_active": int(np.count_nonzero(self.active_corridor_mask)),
                    "lazy_dirty": self.cch_lazy_dirty,
                    "dirty_cells": int(np.count_nonzero(self.dirty_cell_mask)),
                    "deferred_customize_count": self.deferred_customize_count,
                    "lazy_sync_count": self.lazy_sync_count,
                    "last_apply_utc": self.last_cch_apply_utc.isoformat() if self.last_cch_apply_utc else None,
                    "last_customize_ms": round(self.last_cch_customize_ms, 2),
                    "last_gate_reason": self.last_gate_reason,
                    "improve_streak": self.improve_streak,
                },
            }

    def start_background(self) -> None:
        if self._bg_thread is not None and self._bg_thread.is_alive():
            return
        self._stop_event.clear()
        self._bg_thread = threading.Thread(target=self._background_loop, name="phase7-weather-bg", daemon=True)
        self._bg_thread.start()
        logger.info("Phase7WeatherService background loop started")

    def stop_background(self, timeout_s: float = 5.0) -> None:
        self._stop_event.set()
        if self._bg_thread is not None and self._bg_thread.is_alive():
            self._bg_thread.join(timeout=timeout_s)
        self._bg_thread = None

    def _background_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.run_cycle()
            except Exception as exc:
                logger.exception("Unhandled error in Phase7WeatherService background loop: %s", exc)
            # Wake up every 60s to check if either the hourly lattice or adaptive active interval is due
            self._stop_event.wait(timeout=60.0)
