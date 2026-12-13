"""Standalone FastAPI microservice for map-matrix-service (Phase 7.6).

Responsibilities:
- Read-only ``mmap`` loading of ``cch_topo.bin``, ``snap_tree.bin``, and sidecars
  (``cch_arc_class.bin``, ``cch_arc_restrictions.bin``) from ``DATA_DIR``.
- Shared ``/dev/shm/routing_metrics`` (``SHARED_METRIC_DIR``) dynamic metric reload
  before routing/matrix queries via ``reload_shared_metric_if_changed``.
- Optional background ``weather-applier`` worker (``ENABLE_WEATHER_APPLIER=1``)
  using Redis distributed lock ``weather:applier_lock`` and ``weather:updates`` /
  ``weather:latest_multipliers`` to produce ``time_metric_v{N}.bin`` and evict
  base ``cch_metric.bin`` pages from RAM.
- Internal HTTP endpoints:
  - ``POST /internal/snap-batch``
  - ``POST /internal/matrix-profiles``
  - ``POST /internal/route-batch``
- Public routes preserved from monolith:
  - ``GET /health``
  - ``GET /metric``
  - ``GET /coverage``
  - ``POST /route/coords``
  - ``POST /route/matrix``
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextlib import asynccontextmanager
import datetime as dt
import json
import logging
import math
import os
import shutil
import socket
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
import uuid

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

try:
    import redis  # type: ignore
except ImportError:  # pragma: no cover
    redis = None

from app.batcher import QueueFullError, SelfClockingBatcher
from app.coverage import build_or_load_coverage_mask, point_in_coverage
from app.routing.tolls import (
    WsdotTollSchedule,
    anchor_toll_datetime,
    build_cpp_routing_profile,
)

logger = logging.getLogger("sooslemap.map_matrix")

_ROAD_CLASS_NAME_TO_CODE: Dict[str, int] = {
    "motorway_trunk": 0,
    "motorway": 0,
    "primary_secondary": 1,
    "primary": 1,
    "tertiary_residential": 2,
    "residential": 2,
    "other": 3,
}


def _env_flag(name: str, default: str = "0") -> bool:
    raw = os.environ.get(name, default)
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _is_finite_number(val: Any) -> bool:
    if isinstance(val, bool):
        return False
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


def _is_valid_lat_lon(lat: Any, lon: Any) -> bool:
    if not (_is_finite_number(lat) and _is_finite_number(lon)):
        return False
    la = float(lat)
    lo = float(lon)
    return -90.0 <= la <= 90.0 and -180.0 <= lo <= 180.0


def _sanitize_float(val: Any, default: float = 0.0) -> float:
    if not _is_finite_number(val):
        return default
    return float(val)


def _extract_lat_lon(pt: Any) -> Tuple[bool, float, float]:
    try:
        if isinstance(pt, dict):
            raw_lat, raw_lon = pt.get("lat"), pt.get("lon")
        elif hasattr(pt, "lat") and hasattr(pt, "lon"):
            raw_lat, raw_lon = pt.lat, pt.lon
        elif isinstance(pt, (list, tuple)) and len(pt) >= 2:
            raw_lat, raw_lon = pt[0], pt[1]
        else:
            return False, 0.0, 0.0
    except Exception:
        return False, 0.0, 0.0
    if not _is_valid_lat_lon(raw_lat, raw_lon):
        return False, 0.0, 0.0
    return True, float(raw_lat), float(raw_lon)


def _import_routing_engine() -> Any:
    build_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "build"))
    if build_dir not in sys.path:
        sys.path.append(build_dir)
    try:
        import routing_engine  # type: ignore

        return routing_engine
    except ImportError as exc:
        logger.warning("routing_engine not found (%s); map-matrix engine inactive.", exc)
        return None


def _clamp_speed_mult(raw_val: Any) -> Optional[float]:
    if not _is_finite_number(raw_val):
        return None
    val = float(raw_val)
    if val == 0.0:
        return 0.0
    if val < 0.0:
        return 0.2
    return max(0.2, min(1.5, val))


def _parse_road_class_code(raw_rc: Any) -> Optional[int]:
    if isinstance(raw_rc, bool):
        return None
    if isinstance(raw_rc, int):
        return raw_rc if 0 <= raw_rc < 4 else None
    if isinstance(raw_rc, str):
        s = raw_rc.strip().lower()
        if s.isdigit():
            v = int(s)
            return v if 0 <= v < 4 else None
        return _ROAD_CLASS_NAME_TO_CODE.get(s)
    return None


class MapMatrixState:
    """Isolated runtime state for a map-matrix-service instance."""

    def __init__(
        self,
        *,
        routing_engine_mod: Any = None,
        cch_ctx: Any = None,
        snap_tree: Any = None,
        weather_grid: Any = None,
        coverage_data: Optional[dict] = None,
        redis_client: Any = None,
        data_dir: Optional[str] = None,
        shared_metric_dir: Optional[str] = None,
        enable_weather_applier: Optional[bool] = None,
        auto_load_on_startup: bool = True,
        toll_schedule: Any = None,
        dynamic_metric: Optional[bool] = None,
        batching_enabled: Optional[bool] = None,
        engine_threads: Optional[int] = None,
        matrix_threads: Optional[int] = None,
        max_snap_dist_m: Optional[float] = None,
        max_interior_snap_dist_m: Optional[float] = None,
    ) -> None:
        self.routing_engine = routing_engine_mod
        self.cch_ctx = cch_ctx
        self.snap_tree = snap_tree
        self.weather_grid = weather_grid
        self.coverage_data = coverage_data
        self.redis_client = redis_client
        self.owns_redis = False

        self.data_dir = data_dir or os.environ.get("DATA_DIR", "/app/data")
        self.shared_metric_dir = shared_metric_dir or os.environ.get(
            "SHARED_METRIC_DIR", "/dev/shm/routing_metrics"
        )
        self.base_metric_path = os.path.join(self.data_dir, "cch_metric.bin")
        self.enable_weather_applier = (
            bool(enable_weather_applier)
            if enable_weather_applier is not None
            else _env_flag("ENABLE_WEATHER_APPLIER", "0")
        )
        self.auto_load_on_startup = bool(auto_load_on_startup)
        self.toll_schedule = toll_schedule

        self.dynamic_metric = (
            bool(dynamic_metric)
            if dynamic_metric is not None
            else (os.environ.get("DYNAMIC_METRIC", "1") != "0")
        )
        self.batching_enabled = (
            bool(batching_enabled)
            if batching_enabled is not None
            else (os.environ.get("BATCHING", "1") != "0")
        )
        self.engine_threads = int(
            engine_threads
            if engine_threads is not None
            else os.environ.get("ENGINE_THREADS", str(min(os.cpu_count() or 2, 2)))
        )
        self.matrix_threads = int(
            matrix_threads
            if matrix_threads is not None
            else os.environ.get("MATRIX_THREADS", str(min(os.cpu_count() or 4, 8)))
        )
        self.max_snap_dist_m = float(
            max_snap_dist_m
            if max_snap_dist_m is not None
            else os.environ.get("MAX_SNAP_DIST_M", "5000.0")
        )
        self.max_interior_snap_dist_m = float(
            max_interior_snap_dist_m
            if max_interior_snap_dist_m is not None
            else os.environ.get("MAX_INTERIOR_SNAP_DIST_M", "30000.0")
        )

        self.batcher: Optional[SelfClockingBatcher] = None
        self.matrix_sessions: "OrderedDict[str, object]" = OrderedDict()
        self.max_matrix_sessions = 4
        self.reload_lock = threading.Lock()
        self.applier_worker: Optional["WeatherApplierWorker"] = None
        self.last_applied_weather_version: int = 0
        self.last_applied_source: str = "none"

    def current_metric_version(self) -> int:
        if self.cch_ctx is None or not hasattr(self.cch_ctx, "metric_version"):
            return 0
        try:
            return int(self.cch_ctx.metric_version())
        except Exception:
            return 0

    def get_toll_schedule(self) -> WsdotTollSchedule:
        if self.toll_schedule is None:
            self.toll_schedule = WsdotTollSchedule()
        return self.toll_schedule


class WeatherApplierWorker:
    """Single-writer worker holding Redis ``weather:applier_lock`` to update shared metrics."""

    LOCK_KEY = "weather:applier_lock"
    MULTIPLIERS_KEY = "weather:latest_multipliers"
    UPDATES_CHANNEL = "weather:updates"
    LOCK_TTL_S = 60

    def __init__(
        self,
        state: MapMatrixState,
        *,
        owner_id: Optional[str] = None,
        poll_interval_s: float = 2.0,
    ) -> None:
        self.state = state
        self.owner_id = owner_id or f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self.poll_interval_s = max(0.05, float(poll_interval_s))
        self.lock_held = False
        self.cycles_applied = 0
        self.errors_total = 0
        self.last_error: str = ""
        self._stop_event = threading.Event()
        self._apply_lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._last_lock_reason: str = "lock_not_held"

    @staticmethod
    def _decode_val(raw: Any) -> Optional[str]:
        if raw is None:
            return None
        if isinstance(raw, bytes):
            return raw.decode("utf-8", errors="replace")
        return str(raw)

    def acquire_or_renew_lock(self) -> bool:
        rc = self.state.redis_client
        if rc is None:
            self.lock_held = False
            self._last_lock_reason = "redis_unavailable"
            return False
        try:
            acquired = rc.set(self.LOCK_KEY, self.owner_id, nx=True, ex=self.LOCK_TTL_S)
            if acquired:
                self.lock_held = True
                self._last_lock_reason = "ok"
                return True
            cur_owner = self._decode_val(rc.get(self.LOCK_KEY))
            if cur_owner == self.owner_id:
                try:
                    rc.expire(self.LOCK_KEY, self.LOCK_TTL_S)
                except Exception:
                    pass
                self.lock_held = True
                self._last_lock_reason = "ok"
                return True
            self.lock_held = False
            self._last_lock_reason = "lock_not_held"
            return False
        except Exception as exc:
            self.lock_held = False
            self._last_lock_reason = "redis_error"
            self.errors_total += 1
            self.last_error = f"redis_lock_error: {exc}"
            logger.warning("WeatherApplierWorker failed acquiring Redis lock: %s", exc)
            return False

    def verify_lock_still_owned(self) -> bool:
        rc = self.state.redis_client
        if rc is None:
            self.lock_held = False
            return False
        try:
            cur_owner = self._decode_val(rc.get(self.LOCK_KEY))
            owned = cur_owner == self.owner_id
            self.lock_held = owned
            return owned
        except Exception as exc:
            self.lock_held = False
            self.errors_total += 1
            self.last_error = f"redis_lock_verify_error: {exc}"
            return False

    def release_lock(self) -> None:
        rc = self.state.redis_client
        if rc is None or not self.lock_held:
            self.lock_held = False
            return
        try:
            cur_owner = self._decode_val(rc.get(self.LOCK_KEY))
            if cur_owner == self.owner_id:
                rc.delete(self.LOCK_KEY)
        except Exception:
            pass
        finally:
            self.lock_held = False

    def parse_multipliers_payload(self, raw_payload: Any) -> Optional[Tuple[int, str, Dict[Any, float]]]:
        if raw_payload is None:
            return None
        try:
            if isinstance(raw_payload, bytes):
                data = json.loads(raw_payload.decode("utf-8"))
            elif isinstance(raw_payload, str):
                if not raw_payload.strip():
                    return None
                data = json.loads(raw_payload)
            elif isinstance(raw_payload, dict):
                data = raw_payload
            else:
                raise ValueError(f"Unsupported payload type: {type(raw_payload).__name__}")
        except Exception as exc:
            self.errors_total += 1
            self.last_error = f"invalid_json: {exc}"
            logger.warning("WeatherApplierWorker ignored malformed JSON payload: %s", exc)
            return None

        if not isinstance(data, dict):
            self.errors_total += 1
            self.last_error = "payload_not_object"
            return None

        try:
            version = int(data.get("version", 0))
        except (TypeError, ValueError):
            self.errors_total += 1
            self.last_error = "invalid_version"
            return None

        source = str(data.get("source") or "weather")
        pairs = data.get("pairs")
        if pairs is None:
            pairs = []
        if not isinstance(pairs, list):
            self.errors_total += 1
            self.last_error = "invalid_pairs_type"
            return None

        grid = self.state.weather_grid
        num_cells = int(grid.num_cells()) if (grid is not None and hasattr(grid, "num_cells")) else None

        cell_mults: Dict[Any, float] = {}
        for item in pairs:
            if not isinstance(item, (list, tuple)):
                continue
            if len(item) >= 3:
                raw_cid, raw_rc, raw_mult = item[0], item[1], item[2]
                if isinstance(raw_cid, bool):
                    continue
                try:
                    cid = int(raw_cid)
                except (TypeError, ValueError):
                    continue
                if cid < 0 or (num_cells is not None and cid >= num_cells):
                    continue
                rc_code = _parse_road_class_code(raw_rc)
                if rc_code is None:
                    continue
                mult = _clamp_speed_mult(raw_mult)
                if mult is None:
                    continue
                cell_mults[(cid, rc_code)] = mult
            elif len(item) == 2:
                raw_cid, raw_mult = item[0], item[1]
                if isinstance(raw_cid, bool):
                    continue
                try:
                    cid = int(raw_cid)
                except (TypeError, ValueError):
                    continue
                if cid < 0 or (num_cells is not None and cid >= num_cells):
                    continue
                mult = _clamp_speed_mult(raw_mult)
                if mult is None:
                    continue
                cell_mults[cid] = mult

        return version, source, cell_mults

    def _invoke_cpp_apply(
        self,
        *,
        version: int,
        source: str,
        cell_speed_mult: Dict[Any, float],
    ) -> int:
        re_mod = self.state.routing_engine
        ctx = self.state.cch_ctx
        grid = self.state.weather_grid
        if re_mod is None or ctx is None or grid is None:
            raise RuntimeError("CCH engine / WeatherGrid not ready for weather apply")

        threads = max(1, min(12, self.state.matrix_threads))
        shared_dir = self.state.shared_metric_dir

        if hasattr(re_mod, "apply_weather_grid_overrides_to_shared_dir"):
            if shared_dir:
                os.makedirs(shared_dir, exist_ok=True)
            base_path = self.state.base_metric_path if os.path.isfile(self.state.base_metric_path) else ""
            ver_out = re_mod.apply_weather_grid_overrides_to_shared_dir(
                ctx,
                base_path,
                grid,
                cell_speed_mult,
                shared_dir,
                int(version),
                source,
                threads,
            )
            if int(ver_out) <= 0:
                raise RuntimeError("apply_weather_grid_overrides_to_shared_dir returned 0")
            return int(ver_out)

        if hasattr(re_mod, "apply_weather_grid_overrides"):
            ver_out = re_mod.apply_weather_grid_overrides(
                ctx, grid, cell_speed_mult, source, threads
            )
            if hasattr(re_mod, "save_shared_time_metric") and shared_dir:
                try:
                    os.makedirs(shared_dir, exist_ok=True)
                    re_mod.save_shared_time_metric(shared_dir, int(ver_out), ctx)
                except Exception as exc:
                    logger.debug("save_shared_time_metric fallback skipped: %s", exc)
            if hasattr(re_mod, "evict_metric_pages"):
                try:
                    re_mod.evict_metric_pages(ctx)
                except Exception:
                    pass
            elif hasattr(ctx, "release_cold_pages"):
                try:
                    ctx.release_cold_pages(True)
                except Exception:
                    pass
            return int(ver_out)

        raise RuntimeError("routing_engine lacks weather override apply bindings")

    def apply_latest_from_redis(self, *, force: bool = False) -> Dict[str, Any]:
        with self._apply_lock:
            rc = self.state.redis_client
            if rc is None:
                return {"applied": False, "reason": "redis_unavailable"}

            if not self.acquire_or_renew_lock():
                return {"applied": False, "reason": self._last_lock_reason}

            try:
                raw_payload = rc.get(self.MULTIPLIERS_KEY)
            except Exception as exc:
                self.errors_total += 1
                self.last_error = f"redis_get_error: {exc}"
                logger.warning("WeatherApplierWorker Redis GET failed: %s", exc)
                return {"applied": False, "reason": "redis_error"}

            parsed = self.parse_multipliers_payload(raw_payload)
            if parsed is None:
                return {"applied": False, "reason": "no_valid_payload"}

            version, source, cell_mults = parsed
            if not force and version <= self.state.last_applied_weather_version:
                return {
                    "applied": False,
                    "reason": "already_applied",
                    "version": self.state.last_applied_weather_version,
                }

            # Re-verify distributed lock right before committing metric update.
            if not self.verify_lock_still_owned():
                return {"applied": False, "reason": "lock_lost"}

            try:
                new_ver = self._invoke_cpp_apply(
                    version=version,
                    source=source,
                    cell_speed_mult=cell_mults,
                )
            except Exception as exc:
                self.errors_total += 1
                self.last_error = f"cpp_apply_error: {exc}"
                logger.exception("WeatherApplierWorker C++ apply failed: %s", exc)
                return {"applied": False, "reason": "apply_error", "error": str(exc)}

            self.state.last_applied_weather_version = max(version, int(new_ver))
            self.state.last_applied_source = source
            self.cycles_applied += 1
            return {
                "applied": True,
                "version": int(new_ver),
                "source": source,
                "pairs_applied": len(cell_mults),
            }

    def _run_loop(self) -> None:
        pubsub = None
        while not self._stop_event.is_set():
            rc = self.state.redis_client
            if rc is None:
                self._stop_event.wait(self.poll_interval_s)
                continue
            try:
                if pubsub is None:
                    pubsub = rc.pubsub(ignore_subscribe_messages=True)
                    pubsub.subscribe(self.UPDATES_CHANNEL)
                    # Initial catch-up read once subscribed.
                    self.apply_latest_from_redis()

                msg = pubsub.get_message(timeout=min(1.0, self.poll_interval_s))
                if msg is not None:
                    self.apply_latest_from_redis()
                elif not self._stop_event.is_set():
                    # Periodic catch-up poll in case a Pub/Sub frame was missed.
                    self.apply_latest_from_redis()
            except Exception as exc:
                self.errors_total += 1
                self.last_error = f"pubsub_loop_error: {exc}"
                logger.warning("WeatherApplierWorker loop error: %s", exc)
                if pubsub is not None:
                    try:
                        pubsub.close()
                    except Exception:
                        pass
                    pubsub = None
                self._stop_event.wait(min(2.0, self.poll_interval_s))

        if pubsub is not None:
            try:
                pubsub.close()
            except Exception:
                pass
        self.release_lock()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="weather-applier", daemon=True
        )
        self._thread.start()

    def stop(self, timeout_s: float = 3.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)
            self._thread = None


def _maybe_reload_shared_metric(state: MapMatrixState, *, use_base: bool = False) -> bool:
    if use_base:
        return False
    re_mod = state.routing_engine
    ctx = state.cch_ctx
    shared_dir = state.shared_metric_dir
    if (
        re_mod is None
        or ctx is None
        or not shared_dir
        or not hasattr(re_mod, "reload_shared_metric_if_changed")
    ):
        return False
    ptr_path = os.path.join(shared_dir, "current_metric.ptr")
    bin_path = os.path.join(shared_dir, "current_metric.bin")
    if not (os.path.exists(ptr_path) or os.path.exists(bin_path)):
        return False
    with state.reload_lock:
        try:
            changed = bool(re_mod.reload_shared_metric_if_changed(ctx, shared_dir))
            if changed and hasattr(re_mod, "evict_metric_pages"):
                try:
                    re_mod.evict_metric_pages(ctx, False)
                except TypeError:
                    pass
                except Exception:
                    pass
            return changed
        except Exception as exc:
            logger.warning("reload_shared_metric_if_changed failed: %s", exc)
            return False


def _sync_fast_local_data_dir(src_dir: str, dst_dir: str) -> str:
    """Copy static .bin map files once into native Linux volume (avoids slow WSL2 9p bridge)."""
    if not dst_dir or not os.path.isdir(src_dir):
        return src_dir
    if os.path.abspath(src_dir) == os.path.abspath(dst_dir):
        return src_dir
    try:
        os.makedirs(dst_dir, exist_ok=True)
        for name in os.listdir(dst_dir):
            if name.endswith(".copytmp"):
                try:
                    os.remove(os.path.join(dst_dir, name))
                except OSError:
                    pass

        copied_files = 0
        copied_bytes = 0
        t0 = time.perf_counter()
        for name in sorted(os.listdir(src_dir)):
            low = name.lower()
            if not (low.endswith(".bin") or ("coverage" in low and low.endswith(".json"))):
                continue
            src_path = os.path.join(src_dir, name)
            if not os.path.isfile(src_path):
                continue
            dst_path = os.path.join(dst_dir, name)
            src_sz = os.path.getsize(src_path)
            if os.path.isfile(dst_path) and os.path.getsize(dst_path) == src_sz:
                continue
            tmp_path = os.path.join(dst_dir, f"{name}.copytmp")
            with open(src_path, "rb") as fin, open(tmp_path, "wb") as fout:
                shutil.copyfileobj(fin, fout, length=4 * 1024 * 1024)
            os.replace(tmp_path, dst_path)
            copied_files += 1
            copied_bytes += src_sz

        elapsed = time.perf_counter() - t0
        if copied_files > 0:
            logger.info(
                "Synced %d binary file(s) (%.1f MiB) from %s -> %s in %.2fs",
                copied_files,
                copied_bytes / (1024.0 * 1024.0),
                src_dir,
                dst_dir,
                elapsed,
            )
        else:
            logger.info("Fast local data dir %s already up to date (0 copied)", dst_dir)
        return dst_dir
    except Exception as exc:
        logger.warning("Failed syncing fast local data dir (%s -> %s): %s", src_dir, dst_dir, exc)
        return src_dir


def _startup_load(state: MapMatrixState) -> None:
    if state.auto_load_on_startup:
        fast_dir = os.environ.get("FAST_LOCAL_DATA_DIR", "").strip()
        if fast_dir:
            synced = _sync_fast_local_data_dir(state.data_dir, fast_dir)
            state.data_dir = synced
            state.base_metric_path = os.path.join(synced, "cch_metric.bin")
    if state.redis_client is None:
        redis_url = os.environ.get("REDIS_URL", "")
        if redis_url and redis is not None:
            try:
                rc = redis.from_url(redis_url, decode_responses=True)
                rc.ping()
                state.redis_client = rc
                state.owns_redis = True
                logger.info("Redis connected: %s", redis_url)
            except Exception as exc:
                logger.warning("Redis unavailable (%s): %s", redis_url, exc)
                state.redis_client = None

    if state.routing_engine is None and state.auto_load_on_startup:
        state.routing_engine = _import_routing_engine()

    re_mod = state.routing_engine
    if re_mod is not None and state.auto_load_on_startup and state.cch_ctx is None:
        if hasattr(re_mod, "set_mmap_override") and os.environ.get("ROUTING_USE_MMAP", "1") != "0":
            try:
                re_mod.set_mmap_override(1)
            except Exception:
                pass

        try:
            ctx = re_mod.CCHEngineContext()
            topo_path = os.path.join(state.data_dir, "cch_topo.bin")
            metric_path = os.path.join(state.data_dir, "cch_metric.bin")
            arc_class_path = os.path.join(state.data_dir, "cch_arc_class.bin")
            arc_restr_path = os.path.join(state.data_dir, "cch_arc_restrictions.bin")
            ok = re_mod.load_cch_context(
                ctx,
                topo_path,
                metric_path,
                arc_class_path if os.path.isfile(arc_class_path) else "",
                arc_restr_path if os.path.isfile(arc_restr_path) else "",
            )
            if not ok:
                raise RuntimeError(f"Cannot load CCH context from {topo_path} / {metric_path}")
            state.cch_ctx = ctx
        except Exception as exc:
            logger.error("Failed loading CCH context: %s", exc)
            state.cch_ctx = None

    if (
        re_mod is not None
        and state.auto_load_on_startup
        and state.snap_tree is None
        and hasattr(re_mod, "SnapTree")
    ):
        try:
            snap = re_mod.SnapTree()
            snap_path = os.path.join(state.data_dir, "snap_tree.bin")
            if not re_mod.load_snap_tree(snap, snap_path):
                raise RuntimeError(f"Cannot load SnapTree from {snap_path}")
            state.snap_tree = snap
        except Exception as exc:
            logger.error("Failed loading SnapTree: %s", exc)
            state.snap_tree = None

    if (
        re_mod is not None
        and state.cch_ctx is not None
        and state.weather_grid is None
        and hasattr(re_mod, "WeatherGrid")
    ):
        try:
            state.weather_grid = re_mod.WeatherGrid.build(
                state.cch_ctx.min_lat,
                state.cch_ctx.max_lat,
                state.cch_ctx.min_lon,
                state.cch_ctx.max_lon,
                0.1,
            )
        except Exception as exc:
            logger.warning("WeatherGrid.build skipped: %s", exc)

    if (
        re_mod is not None
        and state.cch_ctx is not None
        and state.snap_tree is not None
        and state.coverage_data is None
    ):
        try:
            cov_path = os.path.join(state.data_dir, "coverage_mask.json")
            state.coverage_data = build_or_load_coverage_mask(
                re_mod,
                state.cch_ctx,
                state.snap_tree,
                cov_path,
                max_snap_dist_m=min(state.max_snap_dist_m, 4800.0),
            )
        except Exception as exc:
            logger.warning("Coverage mask build skipped: %s", exc)

    _maybe_reload_shared_metric(state)

    if state.enable_weather_applier and state.cch_ctx is not None and state.weather_grid is not None:
        state.applier_worker = WeatherApplierWorker(state)
        if state.redis_client is not None:
            state.applier_worker.start()


def _shutdown_cleanup(state: MapMatrixState) -> None:
    if state.applier_worker is not None:
        state.applier_worker.stop()
    if state.owns_redis and state.redis_client is not None:
        try:
            state.redis_client.close()
        except Exception:
            pass


def _build_profile_from_dict(
    state: MapMatrixState,
    prof_dict: Dict[str, Any],
    profile_id: int = 0,
) -> Tuple[Any, Dict[str, float]]:
    re_mod = state.routing_engine
    sched = state.get_toll_schedule()

    def _opt_pos_float(key: str, alt_key: Optional[str] = None) -> Optional[float]:
        raw = prof_dict.get(key)
        if raw is None and alt_key:
            raw = prof_dict.get(alt_key)
        if raw is None or not _is_finite_number(raw):
            return None
        return float(raw)

    h_m = _opt_pos_float("height_m")
    if h_m is None and _is_finite_number(prof_dict.get("height_cm")):
        h_m = float(prof_dict["height_cm"]) / 100.0

    w_kg = _opt_pos_float("gross_weight_kg", "weight_kg")
    if w_kg is None and _is_finite_number(prof_dict.get("gross_weight_100kg")):
        w_kg = float(prof_dict["gross_weight_100kg"]) * 100.0

    l_m = _opt_pos_float("length_m")
    if l_m is None and _is_finite_number(prof_dict.get("length_cm")):
        l_m = float(prof_dict["length_cm"]) / 100.0

    ax_raw = prof_dict.get("axles")
    axles = int(ax_raw) if _is_finite_number(ax_raw) else None

    cost_hr = _opt_pos_float("cost_per_hour_usd", "cost_per_hour")
    empty_fuel = _opt_pos_float("empty_fuel_l_per_km")
    fuel_price = _opt_pos_float("fuel_price_per_l_usd")
    wear_km = _opt_pos_float("wear_cost_per_km_usd")

    if cost_hr is not None:
        cost_hr = max(0.0, cost_hr)
    if empty_fuel is not None:
        empty_fuel = max(0.0, empty_fuel)
    if fuel_price is not None:
        fuel_price = max(0.0, fuel_price)
    if wear_km is not None:
        wear_km = max(0.0, wear_km)

    when = None
    if _is_finite_number(prof_dict.get("shift_time_s")):
        when = anchor_toll_datetime(float(prof_dict["shift_time_s"]))

    if hasattr(re_mod, "RoutingVehicleProfile"):
        prof = build_cpp_routing_profile(
            re_mod,
            sched,
            profile_name=prof_dict.get("profile") or prof_dict.get("profile_name"),
            height_m=h_m,
            gross_weight_kg=w_kg,
            length_m=l_m,
            axles=axles,
            is_hgv=prof_dict.get("is_hgv"),
            is_hazmat=bool(prof_dict.get("is_hazmat", prof_dict.get("hazmat", False))),
            avoid_tolls=bool(prof_dict.get("avoid_tolls", False)),
            cost_per_hour_usd=cost_hr,
            empty_fuel_l_per_km=empty_fuel,
            fuel_price_per_l_usd=(fuel_price if fuel_price is not None else 1.15),
            wear_cost_per_km_usd=wear_km,
            when=when,
            payment_method=prof_dict.get("payment_method"),
            profile_id=int(prof_dict.get("profile_id", profile_id)),
        )
        if _is_finite_number(prof_dict.get("active_units_hint")) and hasattr(prof, "active_units_hint"):
            prof.active_units_hint = max(1, int(prof_dict["active_units_hint"]))
        if "allow_dest_only" in prof_dict and hasattr(prof, "allow_dest_only"):
            prof.allow_dest_only = bool(prof_dict["allow_dest_only"])
        if _is_finite_number(prof_dict.get("dest_only_penalty_usd")) and hasattr(prof, "dest_only_penalty_usd"):
            prof.dest_only_penalty_usd = max(0.0, float(prof_dict["dest_only_penalty_usd"]))
        if isinstance(prof_dict.get("gantry_2axle_cents"), list) and len(prof_dict["gantry_2axle_cents"]) == 256:
            prof.gantry_2axle_cents = [max(0, int(x)) for x in prof_dict["gantry_2axle_cents"]]
        rates = {
            "cost_per_hour_usd": max(0.0, float(getattr(prof, "cost_per_hour_usd", 30.0))),
            "empty_fuel_l_per_km": max(0.0, float(getattr(prof, "empty_fuel_l_per_km", 0.11))),
            "fuel_price_per_l_usd": max(0.0, float(getattr(prof, "fuel_price_per_l_usd", 1.15))),
            "wear_cost_per_km_usd": max(0.0, float(getattr(prof, "wear_cost_per_km_usd", 0.12))),
        }
        return prof, rates

    rates = {
        "cost_per_hour_usd": cost_hr if cost_hr is not None else 30.0,
        "empty_fuel_l_per_km": empty_fuel if empty_fuel is not None else 0.11,
        "fuel_price_per_l_usd": fuel_price if fuel_price is not None else 1.15,
        "wear_cost_per_km_usd": wear_km if wear_km is not None else 0.12,
    }
    return dict(prof_dict), rates


def _snap_single_point(
    state: MapMatrixState,
    lat: float,
    lon: float,
    max_snap_dist_m: float,
) -> Dict[str, Any]:
    if not _is_valid_lat_lon(lat, lon):
        return {
            "valid": False,
            "lat": 0.0,
            "lon": 0.0,
            "dist_m": -1.0,
            "reason": "INVALID_COORDS",
        }
    la = float(lat)
    lo = float(lon)
    ctx = state.cch_ctx
    snap = state.snap_tree
    re_mod = state.routing_engine
    if ctx is None or snap is None or re_mod is None:
        raise HTTPException(status_code=503, detail="CCH Engine chưa sẵn sàng.")

    if hasattr(ctx, "is_within_bounds") and not ctx.is_within_bounds(la, lo):
        return {
            "valid": False,
            "lat": la,
            "lon": lo,
            "dist_m": -1.0,
            "reason": "OUT_OF_MAP_BOUNDS",
        }

    rings = state.coverage_data.get("rings") if state.coverage_data else None
    if rings and not point_in_coverage(la, lo, rings):
        return {
            "valid": False,
            "lat": la,
            "lon": lo,
            "dist_m": -1.0,
            "reason": "OUT_OF_COVERAGE_MASK",
        }

    sr = re_mod.snap_nearest_cch_cached(snap, ctx, la, lo)
    if not getattr(sr, "valid", False):
        return {
            "valid": False,
            "lat": la,
            "lon": lo,
            "dist_m": -1.0,
            "reason": "SNAP_FAILED",
        }

    dist_m = _sanitize_float(getattr(sr, "dist_m", -1.0), -1.0)
    if dist_m < 0.0 or dist_m > float(max_snap_dist_m):
        return {
            "valid": False,
            "lat": la,
            "lon": lo,
            "dist_m": round(dist_m, 2),
            "reason": "SNAP_TOO_FAR",
        }

    return {
        "valid": True,
        "lat": float(sr.proj_lat),
        "lon": float(sr.proj_lon),
        "dist_m": round(dist_m, 2),
        "reason": "ok",
    }


def _serialize_internal_matrix(mat: Any, rates: Dict[str, float]) -> Dict[str, Any]:
    n = int(getattr(mat, "n", 0))
    total = n * n
    ts_raw = list(getattr(mat, "time_s", []) or [])
    dm_raw = list(getattr(mat, "dist_m", []) or [])
    tl_raw = list(getattr(mat, "toll_usd", []) or [])
    ed_raw = list(getattr(mat, "energy_dist_m", []) or [])
    rc_raw = list(getattr(mat, "reachable", []) or [])

    if len(rc_raw) != total:
        rc_raw = [1 if (i < len(ts_raw) and _is_finite_number(ts_raw[i]) and float(ts_raw[i]) >= 0.0) else 0 for i in range(total)]
    if len(tl_raw) != total:
        tl_raw = [0.0] * total
    if len(ed_raw) != total:
        ed_raw = [dm_raw[i] if i < len(dm_raw) else -1.0 for i in range(total)]

    c_hr = rates["cost_per_hour_usd"]
    e_fuel = rates["empty_fuel_l_per_km"]
    f_price = rates["fuel_price_per_l_usd"]
    wear_km = rates["wear_cost_per_km_usd"]

    time_out: List[float] = []
    dist_out: List[float] = []
    toll_out: List[float] = []
    energy_out: List[float] = []
    cost_out: List[float] = []
    reach_out: List[int] = []

    for i in range(total):
        r_flag = 1 if int(rc_raw[i]) != 0 else 0
        t_val = _sanitize_float(ts_raw[i] if i < len(ts_raw) else -1.0, -1.0)
        d_val = _sanitize_float(dm_raw[i] if i < len(dm_raw) else -1.0, -1.0)
        tl_val = _sanitize_float(tl_raw[i], 0.0)
        ed_val = _sanitize_float(ed_raw[i], d_val)
        if r_flag == 0 or t_val < 0.0:
            reach_out.append(0)
            time_out.append(-1.0)
            dist_out.append(-1.0)
            toll_out.append(0.0)
            energy_out.append(-1.0)
            cost_out.append(-1.0)
        else:
            reach_out.append(1)
            time_out.append(round(t_val, 3))
            dist_out.append(round(max(0.0, d_val), 2))
            toll_out.append(round(max(0.0, tl_val), 3))
            energy_out.append(round(max(0.0, ed_val), 2))
            c_val = (
                (t_val / 3600.0) * c_hr
                + (max(0.0, ed_val) / 1000.0) * e_fuel * f_price
                + (max(0.0, d_val) / 1000.0) * wear_km
                + max(0.0, tl_val)
            )
            cost_out.append(round(c_val, 4))

    stops_out = []
    for idx, sm in enumerate(getattr(mat, "stops", []) or []):
        ok_s = bool(getattr(sm, "valid", False))
        stops_out.append({
            "index": idx,
            "valid": ok_s,
            "error_code": str(getattr(sm, "error_code", "ok" if ok_s else "invalid")),
            "proj_lat": round(_sanitize_float(getattr(sm, "proj_lat", 0.0)), 6) if ok_s else 0.0,
            "proj_lon": round(_sanitize_float(getattr(sm, "proj_lon", 0.0)), 6) if ok_s else 0.0,
            "snap_dist_m": round(_sanitize_float(getattr(sm, "snap_dist_m", -1.0), -1.0), 2) if ok_s else -1.0,
        })

    return {
        "n": n,
        "metric_version": int(getattr(mat, "metric_version", 0)),
        "valid": bool(getattr(mat, "valid", True)),
        "recomputed_full": bool(getattr(mat, "recomputed_full", True)),
        "profile_cache_hit": bool(getattr(mat, "profile_cache_hit", False)),
        "time_s": time_out,
        "dist_m": dist_out,
        "cost": cost_out,
        "toll_usd": toll_out,
        "energy_dist_m": energy_out,
        "reachable": reach_out,
        "stops": stops_out,
        "compute_ms": round(_sanitize_float(getattr(mat, "compute_ms", 0.0)), 3),
    }


def _format_batch_item(item: Any, fmt: str, response: Optional[Response]) -> dict:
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


def _serialize_public_matrix_result(
    mat: Any,
    point_ids: List[Optional[str]],
    matrix_id: Optional[str],
    flat: bool,
) -> dict:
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


class CoordsRouteRequest(BaseModel):
    lat_a: float
    lon_a: float
    lat_b: float
    lon_b: float
    mode: int = 1
    profile: Optional[str] = None
    weight_kg: Optional[float] = None
    height_m: Optional[float] = None
    length_m: Optional[float] = None
    axles: Optional[int] = None
    hazmat: bool = False
    avoid_tolls: bool = False
    payment_method: Optional[str] = None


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


def create_map_matrix_app(
    *,
    routing_engine_mod: Any = None,
    cch_ctx: Any = None,
    snap_tree: Any = None,
    weather_grid: Any = None,
    coverage_data: Optional[dict] = None,
    redis_client: Any = None,
    data_dir: Optional[str] = None,
    shared_metric_dir: Optional[str] = None,
    enable_weather_applier: Optional[bool] = None,
    auto_load_on_startup: bool = True,
    toll_schedule: Any = None,
    batching_enabled: Optional[bool] = None,
) -> FastAPI:
    """Create a FastAPI application for map-matrix-service with optional DI for tests."""

    state = MapMatrixState(
        routing_engine_mod=routing_engine_mod,
        cch_ctx=cch_ctx,
        snap_tree=snap_tree,
        weather_grid=weather_grid,
        coverage_data=coverage_data,
        redis_client=redis_client,
        data_dir=data_dir,
        shared_metric_dir=shared_metric_dir,
        enable_weather_applier=enable_weather_applier,
        auto_load_on_startup=auto_load_on_startup,
        toll_schedule=toll_schedule,
        batching_enabled=batching_enabled,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        _startup_load(state)
        try:
            yield
        finally:
            _shutdown_cleanup(state)

    app = FastAPI(
        title="Map-Matrix Service",
        description="CCH Graph / SnapTree / Shared-Metric Matrix & Routing Microservice",
        version="2.0.0",
        default_response_class=JSONResponse,
        lifespan=lifespan,
    )
    app.state.map_matrix = state

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ------------------------------------------------------------------
    # Internal Service Endpoints
    # ------------------------------------------------------------------
    @app.post("/internal/snap-batch", summary="Snap batch GPS points onto CCH network")
    async def internal_snap_batch(request: Request):
        if state.cch_ctx is None or state.snap_tree is None or state.routing_engine is None:
            raise HTTPException(status_code=503, detail="CCH Engine chưa sẵn sàng.")
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"JSON không hợp lệ: {exc}")
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Payload phải là JSON object.")

        points = body.get("points")
        if points is None:
            points = []
        if not isinstance(points, list):
            raise HTTPException(status_code=400, detail="Trường 'points' phải là danh sách.")

        raw_max_d = body.get("max_snap_dist_m", state.max_interior_snap_dist_m)
        max_dist = (
            float(raw_max_d)
            if _is_finite_number(raw_max_d) and float(raw_max_d) > 0.0
            else state.max_interior_snap_dist_m
        )

        results: List[Dict[str, Any]] = []
        for pt in points:
            ok_pt, lat, lon = _extract_lat_lon(pt)
            if not ok_pt:
                results.append({
                    "valid": False,
                    "lat": 0.0,
                    "lon": 0.0,
                    "dist_m": -1.0,
                    "reason": "INVALID_COORDS",
                })
                continue
            results.append(_snap_single_point(state, lat, lon, max_dist))

        return {"ok": True, "results": results}

    @app.post("/internal/matrix-profiles", summary="Compute multi-profile NxN matrices")
    async def internal_matrix_profiles(request: Request):
        if state.cch_ctx is None or state.snap_tree is None or state.routing_engine is None:
            raise HTTPException(status_code=503, detail="CCH Matrix Engine chưa sẵn sàng.")
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"JSON không hợp lệ: {exc}")
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Payload phải là JSON object.")

        stops_raw = body.get("stops")
        if stops_raw is None:
            stops_raw = []
        if not isinstance(stops_raw, list):
            raise HTTPException(status_code=400, detail="Trường 'stops' phải là danh sách.")

        profiles_raw = body.get("profiles")
        if profiles_raw is None:
            profiles_raw = []
        if not isinstance(profiles_raw, list):
            raise HTTPException(status_code=400, detail="Trường 'profiles' phải là danh sách.")

        use_base = bool(body.get("use_base_metric", False))
        _maybe_reload_shared_metric(state, use_base=use_base)

        raw_max_d = body.get("max_snap_dist_m", state.max_interior_snap_dist_m)
        max_dist = (
            float(raw_max_d)
            if _is_finite_number(raw_max_d) and float(raw_max_d) > 0.0
            else state.max_interior_snap_dist_m
        )
        raw_threads = body.get("threads", state.matrix_threads)
        threads = max(1, int(raw_threads)) if _is_finite_number(raw_threads) else state.matrix_threads

        cur_ver = state.current_metric_version()

        if len(stops_raw) == 0:
            out_empty = []
            count = max(1, len(profiles_raw))
            for _ in range(count):
                out_empty.append({
                    "n": 0,
                    "metric_version": cur_ver,
                    "valid": True,
                    "recomputed_full": False,
                    "profile_cache_hit": False,
                    "time_s": [],
                    "dist_m": [],
                    "cost": [],
                    "toll_usd": [],
                    "energy_dist_m": [],
                    "reachable": [],
                    "stops": [],
                    "compute_ms": 0.0,
                })
            return {"ok": True, "metric_version": cur_ver, "matrices": out_empty}

        if len(stops_raw) > 2500:
            raise HTTPException(status_code=400, detail="Số điểm vượt quá giới hạn an toàn (2500 điểm).")

        re_mod = state.routing_engine
        stop_cls = getattr(re_mod, "MatrixStopInput", None)
        stops_in = []
        for pt in stops_raw:
            ok_pt, lat, lon = _extract_lat_lon(pt)
            if not ok_pt:
                # Out-of-bounds sentinel prevents NaN propagation into C++ or JSON.
                lat, lon = 999.0, 999.0
            if stop_cls is not None:
                stops_in.append(stop_cls(lat, lon))
            else:
                stops_in.append((lat, lon))

        def _compute_all_matrices() -> Tuple[List[Dict[str, Any]], int]:
            local_mats: List[Dict[str, Any]] = []
            local_ver = cur_ver
            if not profiles_raw:
                _, default_rates = _build_profile_from_dict(state, {}, 0)
                if hasattr(re_mod, "compute_cch_matrix"):
                    mat = re_mod.compute_cch_matrix(
                        state.cch_ctx, state.snap_tree, stops_in, threads, max_dist, use_base
                    )
                else:
                    prof, default_rates = _build_profile_from_dict(state, {}, 0)
                    mat = re_mod.compute_cch_matrix_for_profile(
                        state.cch_ctx, state.snap_tree, stops_in, prof, threads, max_dist, use_base
                    )
                local_mats.append(_serialize_internal_matrix(mat, default_rates))
                local_ver = int(getattr(mat, "metric_version", local_ver))
            else:
                for idx, p_dict in enumerate(profiles_raw):
                    prof_dict = p_dict if isinstance(p_dict, dict) else {}
                    prof, rates = _build_profile_from_dict(state, prof_dict, idx)
                    if hasattr(re_mod, "compute_cch_matrix_for_profile"):
                        mat = re_mod.compute_cch_matrix_for_profile(
                            state.cch_ctx, state.snap_tree, stops_in, prof, threads, max_dist, use_base
                        )
                    else:
                        mat = re_mod.compute_cch_matrix(
                            state.cch_ctx, state.snap_tree, stops_in, threads, max_dist, use_base
                        )
                    local_mats.append(_serialize_internal_matrix(mat, rates))
                    local_ver = int(getattr(mat, "metric_version", local_ver))
            return local_mats, local_ver

        matrices_out, cur_ver = await asyncio.to_thread(_compute_all_matrices)

        return {"ok": True, "metric_version": int(cur_ver), "matrices": matrices_out}

    @app.post("/internal/route-batch", summary="Compute batch point-to-point routes and polylines")
    async def internal_route_batch(request: Request):
        if state.cch_ctx is None or state.snap_tree is None or state.routing_engine is None:
            raise HTTPException(status_code=503, detail="CCH Engine chưa sẵn sàng.")
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"JSON không hợp lệ: {exc}")
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Payload phải là JSON object.")

        reqs_raw = body.get("requests")
        if reqs_raw is None:
            reqs_raw = []
        if not isinstance(reqs_raw, list):
            raise HTTPException(status_code=400, detail="Trường 'requests' phải là danh sách.")

        all_base = bool(reqs_raw) and all(
            isinstance(r, dict) and bool(r.get("use_base_metric", False)) for r in reqs_raw
        )
        _maybe_reload_shared_metric(state, use_base=all_base)
        cur_ver = state.current_metric_version()

        if not reqs_raw:
            return {"ok": True, "metric_version": cur_ver, "results": []}

        raw_threads = body.get("threads", state.engine_threads)
        threads = max(1, int(raw_threads)) if _is_finite_number(raw_threads) else state.engine_threads
        raw_max_d = body.get("max_snap_dist_m", state.max_interior_snap_dist_m)
        max_dist = (
            float(raw_max_d)
            if _is_finite_number(raw_max_d) and float(raw_max_d) > 0.0
            else state.max_interior_snap_dist_m
        )

        re_mod = state.routing_engine
        use_batch = hasattr(re_mod, "route_batch_cch") and hasattr(re_mod, "BatchRouteReq")

        results_out: List[Optional[Dict[str, Any]]] = [None] * len(reqs_raw)
        valid_indices: List[int] = []
        cpp_reqs: List[Any] = []
        include_coords_flags: List[bool] = []

        for idx, item in enumerate(reqs_raw):
            if not isinstance(item, dict):
                results_out[idx] = {
                    "valid": False,
                    "polyline": "",
                    "distance_m": 0.0,
                    "time_s": 0.0,
                    "error_code": "invalid_request",
                    "metric_version": cur_ver,
                }
                continue
            la, loa = item.get("lat_a"), item.get("lon_a")
            lb, lob = item.get("lat_b"), item.get("lon_b")
            if not (_is_valid_lat_lon(la, loa) and _is_valid_lat_lon(lb, lob)):
                results_out[idx] = {
                    "valid": False,
                    "polyline": "",
                    "distance_m": 0.0,
                    "time_s": 0.0,
                    "error_code": "invalid_coords",
                    "metric_version": cur_ver,
                }
                continue

            inc_poly = bool(item.get("include_polyline", True))
            inc_coords = bool(item.get("include_coords", False))
            use_base = bool(item.get("use_base_metric", False))
            mode = int(item.get("mode", 1)) if _is_finite_number(item.get("mode", 1)) else 1

            if use_batch:
                req_obj = re_mod.BatchRouteReq()
                req_obj.lat_a = float(la)
                req_obj.lon_a = float(loa)
                req_obj.lat_b = float(lb)
                req_obj.lon_b = float(lob)
                req_obj.mode = mode
                req_obj.include_polyline = inc_poly
                req_obj.include_coords = inc_coords
                req_obj.use_base_metric = use_base
                cpp_reqs.append(req_obj)
                valid_indices.append(idx)
                include_coords_flags.append(inc_coords)
            else:
                sa = re_mod.snap_nearest_cch_cached(state.snap_tree, state.cch_ctx, float(la), float(loa))
                sb = re_mod.snap_nearest_cch_cached(state.snap_tree, state.cch_ctx, float(lb), float(lob))
                if (
                    not getattr(sa, "valid", False)
                    or not getattr(sb, "valid", False)
                    or _sanitize_float(sa.dist_m, 1e12) > max_dist
                    or _sanitize_float(sb.dist_m, 1e12) > max_dist
                ):
                    results_out[idx] = {
                        "valid": False,
                        "polyline": "",
                        "distance_m": 0.0,
                        "time_s": 0.0,
                        "error_code": "snap_too_far",
                        "metric_version": cur_ver,
                    }
                    continue
                rt = re_mod.find_shortest_path_cch_endpoints(state.cch_ctx, sa, sb, use_base)
                mver = int(getattr(rt, "metric_version", cur_ver))
                cur_ver = mver
                if not getattr(rt, "valid", False):
                    results_out[idx] = {
                        "valid": False,
                        "polyline": "",
                        "distance_m": 0.0,
                        "time_s": 0.0,
                        "error_code": "no_path",
                        "metric_version": mver,
                    }
                    continue
                poly = ""
                if inc_poly and hasattr(re_mod, "encode_polyline"):
                    poly = str(re_mod.encode_polyline(rt.path_coords))
                entry: Dict[str, Any] = {
                    "valid": True,
                    "polyline": poly,
                    "distance_m": round(_sanitize_float(rt.distance_m), 2),
                    "time_s": round(_sanitize_float(rt.time_s), 2),
                    "error_code": "ok",
                    "metric_version": mver,
                }
                if inc_coords:
                    entry["path_coords"] = list(getattr(rt, "path_coords", []))
                results_out[idx] = entry

        if use_batch and cpp_reqs:
            batch_res = re_mod.route_batch_cch(
                state.cch_ctx, state.snap_tree, cpp_reqs, threads, max_dist
            )
            for orig_idx, item, inc_c in zip(valid_indices, batch_res, include_coords_flags):
                mver = int(getattr(item, "metric_version", cur_ver))
                cur_ver = mver
                if not getattr(item, "valid", False):
                    results_out[orig_idx] = {
                        "valid": False,
                        "polyline": "",
                        "distance_m": 0.0,
                        "time_s": 0.0,
                        "error_code": str(getattr(item, "error_code", "no_path")),
                        "metric_version": mver,
                    }
                else:
                    entry = {
                        "valid": True,
                        "polyline": str(getattr(item, "polyline", "") or ""),
                        "distance_m": round(_sanitize_float(getattr(item, "distance_m", 0.0)), 2),
                        "time_s": round(_sanitize_float(getattr(item, "time_s", 0.0)), 2),
                        "error_code": str(getattr(item, "error_code", "ok") or "ok"),
                        "metric_version": mver,
                    }
                    if inc_c:
                        entry["path_coords"] = list(getattr(item, "path_coords", []))
                    results_out[orig_idx] = entry

        return {
            "ok": True,
            "metric_version": int(cur_ver),
            "results": [r for r in results_out if r is not None],
        }

    # ------------------------------------------------------------------
    # Public Endpoints (preserved compatibility with app/main.py)
    # ------------------------------------------------------------------
    async def _compute_route(
        lat_a: float,
        lon_a: float,
        lat_b: float,
        lon_b: float,
        mode: int,
        fmt: str = "legacy",
        response: Optional[Response] = None,
        metric: str = "current",
    ) -> dict:
        use_base = (metric == "base")
        ctx = state.cch_ctx
        snap = state.snap_tree
        re_mod = state.routing_engine
        if not ctx or not snap or not re_mod:
            raise HTTPException(status_code=503, detail="CCH Engine chưa sẵn sàng hoặc thiếu file data.")

        _maybe_reload_shared_metric(state, use_base=use_base)

        if not (_is_valid_lat_lon(lat_a, lon_a) and _is_valid_lat_lon(lat_b, lon_b)):
            raise HTTPException(status_code=400, detail="Toạ độ không hợp lệ.")

        if hasattr(ctx, "is_within_bounds"):
            if not ctx.is_within_bounds(lat_a, lon_a) or not ctx.is_within_bounds(lat_b, lon_b):
                raise HTTPException(status_code=400, detail="Toạ độ nằm ngoài phạm vi bản đồ phục vụ.")

        rings = state.coverage_data.get("rings") if state.coverage_data else None
        in_cov_a = point_in_coverage(lat_a, lon_a, rings) if rings else True
        in_cov_b = point_in_coverage(lat_b, lon_b, rings) if rings else True

        if state.batching_enabled and hasattr(re_mod, "route_batch_cch") and hasattr(re_mod, "BatchRouteReq"):
            if state.batcher is None:
                def _run_batch(reqs: list) -> list:
                    return re_mod.route_batch_cch(
                        state.cch_ctx,
                        state.snap_tree,
                        reqs,
                        state.engine_threads,
                        state.max_interior_snap_dist_m,
                    )
                state.batcher = SelfClockingBatcher(_run_batch, max_batch=64, max_queue=1024, deadline_s=2.0)

            req_obj = re_mod.BatchRouteReq()
            req_obj.lat_a = lat_a
            req_obj.lon_a = lon_a
            req_obj.lat_b = lat_b
            req_obj.lon_b = lon_b
            req_obj.mode = mode
            req_obj.include_polyline = (fmt == "polyline")
            req_obj.include_coords = (fmt != "polyline")
            req_obj.use_base_metric = use_base
            try:
                item = await state.batcher.submit(req_obj)
            except QueueFullError:
                raise HTTPException(
                    status_code=503,
                    detail="Hệ thống quá tải, vui lòng thử lại.",
                    headers={"Retry-After": "1"},
                )
            except asyncio.TimeoutError:
                raise HTTPException(status_code=504, detail="Hết thời gian chờ xử lý tuyến đường.")
            if item.valid and (
                (not in_cov_a and item.snap_from_dist_m > state.max_snap_dist_m)
                or (not in_cov_b and item.snap_to_dist_m > state.max_snap_dist_m)
            ):
                raise HTTPException(status_code=400, detail="Toạ độ không hợp lệ (snap_too_far).")
            return _format_batch_item(item, fmt, response)

        snap_from = re_mod.snap_nearest_cch_cached(snap, ctx, lat_a, lon_a)
        snap_to = re_mod.snap_nearest_cch_cached(snap, ctx, lat_b, lon_b)
        limit_a = state.max_interior_snap_dist_m if in_cov_a else state.max_snap_dist_m
        limit_b = state.max_interior_snap_dist_m if in_cov_b else state.max_snap_dist_m
        if not snap_from.valid or not snap_to.valid or snap_from.dist_m > limit_a or snap_to.dist_m > limit_b:
            raise HTTPException(status_code=400, detail="Toạ độ không nằm trên bản đồ hoặc quá xa đường đi.")

        route = re_mod.find_shortest_path_cch_endpoints(ctx, snap_from, snap_to, use_base)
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
                "t": round(snap_from.t, 4),
            },
            "snap_to": {
                "lat": snap_to.proj_lat,
                "lon": snap_to.proj_lon,
                "dist_m": round(snap_to.dist_m, 1),
                "t": round(snap_to.t, 4),
            },
        }
        if fmt == "polyline" and hasattr(re_mod, "encode_polyline"):
            out["polyline"] = re_mod.encode_polyline(route.path_coords)
        else:
            out["path_coords"] = route.path_coords
        return out

    @app.post("/route/coords", summary="Tìm đường từ toạ độ GPS")
    async def route_from_coords(
        req: CoordsRouteRequest,
        response: Response,
        format: str = "legacy",
        metric: str = "current",
    ):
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
            return await _compute_route(
                req.lat_a, req.lon_a, req.lat_b, req.lon_b, req.mode, format, response, metric
            )

        ctx = state.cch_ctx
        snap = state.snap_tree
        re_mod = state.routing_engine
        if not ctx or not snap or not re_mod:
            raise HTTPException(status_code=503, detail="CCH Routing engine chưa sẵn sàng")

        use_base = (metric or "current").lower() == "base"
        _maybe_reload_shared_metric(state, use_base=use_base)

        sched = state.get_toll_schedule()
        prof = build_cpp_routing_profile(
            re_mod,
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
        snap_from = re_mod.snap_nearest_cch_for_profile(snap, ctx, prof, req.lat_a, req.lon_a)
        snap_to = re_mod.snap_nearest_cch_for_profile(snap, ctx, prof, req.lat_b, req.lon_b)
        if (
            not snap_from.valid
            or not snap_to.valid
            or snap_from.dist_m > state.max_snap_dist_m
            or snap_to.dist_m > state.max_snap_dist_m
        ):
            raise HTTPException(
                status_code=400,
                detail="Toạ độ không hợp lệ hoặc nằm ngoài mạng đường cho loại xe này.",
            )
        route = re_mod.find_shortest_path_cch_profile(ctx, snap_from, snap_to, prof, use_base)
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
            "tolls_crossed": sched.describe_gantries(
                list(route.gantries_crossed), axles=prof.axles, payment_method=req.payment_method
            ),
            "estimated_fuel_usd": round(float(route.estimated_fuel_usd), 2),
            "generalized_cost_usd": round(float(route.generalized_cost_usd), 2),
            "snap_from": {
                "lat": snap_from.proj_lat,
                "lon": snap_from.proj_lon,
                "dist_m": round(snap_from.dist_m, 1),
                "t": round(snap_from.t, 4),
            },
            "snap_to": {
                "lat": snap_to.proj_lat,
                "lon": snap_to.proj_lon,
                "dist_m": round(snap_to.dist_m, 1),
                "t": round(snap_to.t, 4),
            },
        }
        if (format or "legacy").lower() == "polyline" and hasattr(re_mod, "encode_polyline"):
            out["polyline"] = re_mod.encode_polyline(route.path_coords)
        else:
            out["path_coords"] = route.path_coords
        return out

    @app.post("/route/matrix", summary="Ma trận CCH đa kênh & mở rộng động (N+m)x(N+m)")
    def compute_route_matrix(req: MatrixRequest, response: Response):
        ctx = state.cch_ctx
        snap = state.snap_tree
        re_mod = state.routing_engine
        if not ctx or not snap or not re_mod or not hasattr(re_mod, "compute_cch_matrix"):
            raise HTTPException(status_code=503, detail="CCH Matrix Engine chưa sẵn sàng.")

        use_base = (req.metric == "base")
        _maybe_reload_shared_metric(state, use_base=use_base)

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
        sched = state.get_toll_schedule()

        if req.matrix_id:
            entry = state.matrix_sessions.get(req.matrix_id)
            if entry is None:
                raise HTTPException(status_code=404, detail="Không tìm thấy matrix_id hoặc session đã hết hạn.")
            prev_mat, prev_ids, prev_prof = entry
            new_inputs = [re_mod.MatrixStopInput(p.lat, p.lon) for p in req.new_points]
            use_prof = prev_prof
            if use_prof is None and has_prof_ovr:
                use_prof = build_cpp_routing_profile(
                    re_mod,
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
            if use_prof is not None and hasattr(re_mod, "expand_cch_matrix_for_profile"):
                mat = re_mod.expand_cch_matrix_for_profile(
                    ctx,
                    snap,
                    prev_mat,
                    new_inputs,
                    use_prof,
                    state.matrix_threads,
                    state.max_interior_snap_dist_m,
                    use_base,
                )
            else:
                mat = re_mod.expand_cch_matrix(
                    ctx,
                    snap,
                    prev_mat,
                    new_inputs,
                    state.matrix_threads,
                    state.max_interior_snap_dist_m,
                    use_base,
                )
            all_ids = list(prev_ids) + [p.id for p in req.new_points]
            mid = req.matrix_id
            if req.store_session:
                state.matrix_sessions.move_to_end(mid)
                state.matrix_sessions[mid] = (mat, all_ids, use_prof)
        else:
            if not req.points:
                raise HTTPException(status_code=400, detail="Cần cung cấp danh sách points hoặc matrix_id.")
            if len(req.points) > 2500:
                raise HTTPException(status_code=400, detail="Số điểm vượt quá giới hạn an toàn (2500 điểm).")
            inputs = [re_mod.MatrixStopInput(p.lat, p.lon) for p in req.points]
            saved_prof = None
            if has_prof_ovr and hasattr(re_mod, "compute_cch_matrix_for_profile"):
                saved_prof = build_cpp_routing_profile(
                    re_mod,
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
                mat = re_mod.compute_cch_matrix_for_profile(
                    ctx,
                    snap,
                    inputs,
                    saved_prof,
                    state.matrix_threads,
                    state.max_interior_snap_dist_m,
                    use_base,
                )
            else:
                mat = re_mod.compute_cch_matrix(
                    ctx,
                    snap,
                    inputs,
                    state.matrix_threads,
                    state.max_interior_snap_dist_m,
                    use_base,
                )
            all_ids = [p.id for p in req.points]
            mid = None
            if req.store_session:
                mid = uuid.uuid4().hex[:12]
                state.matrix_sessions[mid] = (mat, all_ids, saved_prof)
                while len(state.matrix_sessions) > state.max_matrix_sessions:
                    state.matrix_sessions.popitem(last=False)

        response.headers["X-Metric-Version"] = str(int(mat.metric_version))
        response.headers["Cache-Control"] = "no-store"
        return _serialize_public_matrix_result(mat, all_ids, mid, req.flat)

    @app.get("/metric", summary="Trạng thái Metric Snapshot hiện hành")
    def get_metric_status():
        _maybe_reload_shared_metric(state)
        ctx = state.cch_ctx
        return {
            "backend": "cch",
            "service": "map-matrix",
            "dynamic_metric_enabled": state.dynamic_metric,
            "version": ctx.metric_version() if ctx and hasattr(ctx, "metric_version") else 0,
            "source": ctx.metric_source() if ctx and hasattr(ctx, "metric_source") else "none",
            "created_unix_ms": ctx.metric_created_unix_ms() if ctx and hasattr(ctx, "metric_created_unix_ms") else 0,
            "shared_metric_dir": state.shared_metric_dir,
            "weather_applier_cycles": state.applier_worker.cycles_applied if state.applier_worker else 0,
        }

    @app.get("/coverage", summary="GeoJSON vùng phủ phục vụ Largest-SCC")
    def get_coverage():
        if not state.coverage_data:
            raise HTTPException(status_code=503, detail="Coverage mask chưa sẵn sàng.")
        return state.coverage_data

    @app.get("/health", summary="Healthcheck của map-matrix-service")
    def health():
        _maybe_reload_shared_metric(state)
        re_mod = state.routing_engine
        ctx = state.cch_ctx
        snap_stats = {"hits": 0, "misses": 0}
        if re_mod is not None and hasattr(re_mod, "get_snap_cache_stats"):
            s = re_mod.get_snap_cache_stats()
            snap_stats = {"hits": s.hits, "misses": s.misses}
        bounds = None
        if ctx is not None and hasattr(ctx, "min_lat"):
            bounds = {
                "min_lat": ctx.min_lat,
                "max_lat": ctx.max_lat,
                "min_lon": ctx.min_lon,
                "max_lon": ctx.max_lon,
            }
        return {
            "status": "ok",
            "service": "map-matrix",
            "backend": "cch",
            "metric_version": ctx.metric_version() if ctx and hasattr(ctx, "metric_version") else 0,
            "cch_loaded": ctx is not None,
            "has_arc_restrictions": bool(getattr(ctx, "has_arc_restrictions", False)) if ctx else False,
            "snap_loaded": state.snap_tree is not None,
            "redis_connected": state.redis_client is not None,
            "shared_metric_dir": state.shared_metric_dir,
            "weather_applier_enabled": state.enable_weather_applier,
            "weather_applier_lock_held": bool(state.applier_worker.lock_held) if state.applier_worker else False,
            "snap_cache": snap_stats,
            "bounds": bounds,
            "largest_scc_nodes": getattr(ctx, "largest_scc_nodes", 0) if ctx else 0,
            "total_nodes": ctx.num_nodes() if (ctx and hasattr(ctx, "num_nodes")) else 0,
        }

    return app


app = create_map_matrix_app()
