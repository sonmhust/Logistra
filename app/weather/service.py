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
        session_manager_getter: Optional[Callable[[], Any]] = None,
        provider: Optional[WeatherProvider] = None,
        model: Optional[ResilientAlphaModel] = None,
        interpolator: Optional[WeatherInterpolator] = None,
        cell_urban_path: str = "models/phase7/cell_class_urban.json",
        lattice_path: str = "models/phase7/weather_lattice.json",
        live_log_dir: Optional[str] = None,
        cch_rel_threshold: float = 0.02,
        improve_hysteresis_cycles: int = 2,
        stale_timeout_s: float = 3600.0,
        lattice_interval_s: float = 3600.0,
        min_active_interval_min: float = 15.0,
        max_active_cells: Optional[int] = None,
        lattice_daily_budget: Optional[int] = None,
        active_daily_budget: Optional[int] = None,
        enable_live_log: Optional[bool] = None,
    ):
        self.routing_engine_mod = routing_engine_mod
        self.cch_ctx = cch_ctx
        self.weather_grid = weather_grid
        self.session_manager_getter = session_manager_getter

        self.cch_rel_threshold = float(cch_rel_threshold)
        self.improve_hysteresis_cycles = max(1, int(improve_hysteresis_cycles))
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
        self.customize_threads = max(1, int(os.getenv("PHASE7_CUSTOMIZE_THREADS", "4")))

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

        # Admin manual override state (`apply-speed-multipliers`)
        self.admin_override_active: bool = False
        self.admin_model_version: Optional[str] = None

        self._wa_holidays_cache: Dict[int, Any] = {}
        self._stop_event = threading.Event()
        self._bg_thread: Optional[threading.Thread] = None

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

    def bind_engine(
        self,
        *,
        routing_engine_mod: Any,
        cch_ctx: Any,
        weather_grid: Any,
        session_manager_getter: Optional[Callable[[], Any]] = None,
    ) -> None:
        with self._lock:
            self.routing_engine_mod = routing_engine_mod
            self.cch_ctx = cch_ctx
            self.weather_grid = weather_grid
            if session_manager_getter is not None:
                self.session_manager_getter = session_manager_getter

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
        """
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
    ) -> Dict[str, Any]:
        self.cycle_count += 1
        self.last_cycle_utc = now_u
        self.admin_override_active = False
        self.admin_model_version = None

        n_p = len(self.pairs)
        if n_p == 0:
            return {
                "ok": True,
                "mode": self.model.mode,
                "cch_customized": False,
                "gate_reason": "no_pairs",
                "metric_version": int(self.cch_ctx.metric_version()) if self.cch_ctx else 0,
            }

        pair_df = self._build_pair_dataframe_locked(weather_by_cell, now_u)
        alpha_arr, eff_mode = self.model.predict_frame(pair_df, weather_stale=weather_stale)
        cand_sp = np.asarray(alpha_to_speed_mult(alpha_arr), dtype=np.float64)

        self.last_alpha = alpha_arr
        self.last_cand_speed_mult = cand_sp
        self.last_ml_speed_mult = cand_sp.copy()
        self.last_effective_mode = eff_mode

        # Tier-2 Gate against `last_applied_speed_mult`
        applied = self.last_applied_speed_mult
        if eff_mode == "disabled":
            any_diff = bool(np.any(np.abs(applied - 1.0) > 1e-4))
            should_apply = any_diff
            self.improve_streak = 0
            gate_reason = "kill_switch_restore" if any_diff else "disabled_noop"
            max_rel_diff = float(np.max(np.abs(cand_sp - applied) / np.maximum(applied, 1e-6)))
        else:
            rel_drop = (applied - cand_sp) / np.maximum(applied, 1e-6)
            rel_gain = (cand_sp - applied) / np.maximum(applied, 1e-6)
            max_rel_diff = float(np.max(np.maximum(rel_drop, rel_gain)))
            any_worse = bool(np.any(rel_drop >= self.cch_rel_threshold - 1e-12))
            any_better = bool(np.any(rel_gain >= self.cch_rel_threshold - 1e-12))

            if any_worse:
                should_apply = True
                self.improve_streak = 0
                gate_reason = "worsened_immediate"
            elif any_better:
                self.improve_streak += 1
                if self.improve_streak >= self.improve_hysteresis_cycles:
                    should_apply = True
                    self.improve_streak = 0
                    gate_reason = "improved_after_hysteresis"
                else:
                    should_apply = False
                    gate_reason = f"improving_hold_{self.improve_streak}_of_{self.improve_hysteresis_cycles}"
            else:
                self.improve_streak = 0
                should_apply = False
                gate_reason = "below_threshold"

        cch_customized = False
        cust_ms = 0.0
        if should_apply and customize_cch:
            cch_customized, cust_ms = self._push_multipliers_to_cch(cand_sp, source=source_tag, now_u=now_u)
            if cch_customized:
                self.last_applied_speed_mult = cand_sp.copy()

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
            "customize_ms": round(cust_ms, 2),
            "metric_version": int(self.cch_ctx.metric_version()) if self.cch_ctx else 0,
        }

    def _push_multipliers_to_cch(
        self,
        speed_mult_arr: np.ndarray,
        *,
        source: str,
        now_u: datetime,
    ) -> Tuple[bool, float]:
        if (
            self.routing_engine_mod is None
            or self.cch_ctx is None
            or self.weather_grid is None
            or not hasattr(self.routing_engine_mod, "apply_weather_grid_overrides")
        ):
            self.cch_apply_count += 1
            self.last_cch_apply_utc = now_u
            self.last_cch_customize_ms = 0.0
            return True, 0.0

        mask = np.abs(speed_mult_arr - 1.0) > 1e-4
        cids_m = self.pair_cids[mask].tolist()
        rcs_m = self.pair_rc_codes[mask].tolist()
        sps_m = speed_mult_arr[mask].tolist()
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

        self.cch_apply_count += 1
        self.last_cch_apply_utc = now_u
        self.last_cch_customize_ms = cust_ms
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

            eval_res = self._evaluate_and_customize_locked(
                weather_by_cell=merged,
                weather_sources=sources,
                weather_stale=is_stale,
                now_u=t_u,
                source_tag=f"phase7-{self.model.mode}",
                customize_cch=customize_cch,
                write_log=True,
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
    ) -> Dict[str, Any]:
        """
        Inject synthetic weather (`clear`, `light`, `minor_shift`, `storm`, `snow_ice`, ...) for `target_cells`
        at the simulated Seattle clock and run through the **exact** `ResilientAlphaModel -> Tier-2 Gate -> CCH`
        pipeline.
        """
        w_name = wave.strip().lower()
        t_u = self._sim_clock_to_utc(current_time_str)
        chosen = {int(c) for c in target_cells}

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
                    cm = self.cell_meta.get(cid)
                    if cm is None and self.weather_grid is not None:
                        b = self.weather_grid.get_cell_bbox(cid)
                        cm = {"center_lat": float(b.center_lat), "center_lon": float(b.center_lon)}
                    if cm is not None:
                        self.sim_cell_weather[cid] = build_wave_weather_record(
                            w_name, float(cm["center_lat"]), float(cm["center_lon"]), t_u
                        )
                self.storm_active = w_name in ("storm", "heavy", "snow_ice")

            sources = {cid: ("simulation_target" if cid in chosen else "simulation_bg") for cid in self.sim_cell_weather}
            self.merged_weather = dict(self.sim_cell_weather)
            self.weather_sources = sources
            self.weather_stale = False

            if bypass_improve_hysteresis:
                self.improve_streak = max(self.improve_streak, self.improve_hysteresis_cycles - 1)

            res = self._evaluate_and_customize_locked(
                weather_by_cell=self.sim_cell_weather,
                weather_sources=sources,
                weather_stale=False,
                now_u=t_u,
                source_tag=f"phase7-sim-{w_name}",
                customize_cch=customize_cch,
                write_log=False,
            )
            return {**res, "wave": w_name, "storm_active": self.storm_active, "target_cells_count": len(chosen)}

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
        g_sp = max(0.2, min(1.5, float(global_multiplier)))
        is_reset = (not cell_multipliers) and (abs(g_sp - 1.0) <= 1e-4)
        with self._lock:
            base_ml = self.last_ml_speed_mult.copy()
            if is_reset:
                cand_sp = base_ml
            else:
                cand_sp = np.clip(base_ml * g_sp, 0.2, 1.5)
                if cell_multipliers:
                    for i, cid in enumerate(self.pair_cids):
                        if int(cid) in cell_multipliers:
                            c_sp = max(0.2, min(1.5, float(cell_multipliers[int(cid)])))
                            cand_sp[i] = min(cand_sp[i], max(0.2, min(1.5, base_ml[i] * c_sp)))

            cch_customized, cust_ms = self._push_multipliers_to_cch(
                cand_sp, source=f"admin-{model_version}", now_u=t_u
            )
            self.last_applied_speed_mult = cand_sp.copy()
            self.last_cand_speed_mult = cand_sp.copy()
            self.last_alpha = np.clip(1.0 / np.maximum(cand_sp, 1e-6), 0.5, 5.0)
            self.improve_streak = 0
            self.admin_override_active = not is_reset
            self.admin_model_version = None if is_reset else model_version
            self.last_gate_reason = "admin_override_reset" if is_reset else "admin_manual_override"
            return {
                "ok": True,
                "cch_customized": cch_customized,
                "customize_ms": round(cust_ms, 2),
                "metric_version": int(self.cch_ctx.metric_version()) if self.cch_ctx else 0,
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
                "cch": {
                    "metric_version": int(self.cch_ctx.metric_version()) if self.cch_ctx else 0,
                    "has_arc_classes": bool(getattr(self.cch_ctx, "has_arc_classes", False)) if self.cch_ctx else False,
                    "apply_count": self.cch_apply_count,
                    "cycle_count": self.cycle_count,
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
