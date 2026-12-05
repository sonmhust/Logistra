"""
Phase 7 Stage 3 — Training-aligned Open-Meteo hourly weather provider + offline FixtureProvider.

Fetches the exact 10 hourly Open-Meteo variables used in Stage 1/2 training (same units: mm, cm, km/h, %, °C)
with `past_hours=4&forecast_hours=2&timezone=UTC` so `rain_last_3h`, `is_dark`, and `icy` are computed
identically to `tools/phase7/fetch_weather_history.py`.
Includes batching (up to 50 locations/request), HTTP 429 `Retry-After` backoff, and UTC daily call accounting.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("sooslemap.weather.provider")

HOURLY_API_VARIABLES: Tuple[str, ...] = (
    "precipitation",
    "rain",
    "snowfall",
    "temperature_2m",
    "relative_humidity_2m",
    "dew_point_2m",
    "wind_speed_10m",
    "wind_gusts_10m",
    "cloud_cover",
    "weather_code",
)

# Realistic meteorological presets for simulation waves (fed into the real LightGBM model)
SYNTHETIC_WEATHER_WAVES: Dict[str, Dict[str, float]] = {
    "clear": {
        "precipitation": 0.0,
        "rain": 0.0,
        "snowfall": 0.0,
        "rain_last_3h": 0.0,
        "temperature_2m": 15.0,
        "relative_humidity_2m": 60.0,
        "dew_point_2m": 7.2,
        "wind_speed_10m": 8.0,
        "wind_gusts_10m": 14.0,
        "cloud_cover": 20.0,
        "weather_code": 0,
    },
    "minor_shift": {
        "precipitation": 0.2,
        "rain": 0.2,
        "snowfall": 0.0,
        "rain_last_3h": 0.2,
        "temperature_2m": 13.5,
        "relative_humidity_2m": 78.0,
        "dew_point_2m": 9.8,
        "wind_speed_10m": 11.0,
        "wind_gusts_10m": 18.0,
        "cloud_cover": 75.0,
        "weather_code": 51,
    },
    "light": {
        "precipitation": 1.8,
        "rain": 1.8,
        "snowfall": 0.0,
        "rain_last_3h": 3.5,
        "temperature_2m": 10.5,
        "relative_humidity_2m": 88.0,
        "dew_point_2m": 8.6,
        "wind_speed_10m": 16.0,
        "wind_gusts_10m": 28.0,
        "cloud_cover": 92.0,
        "weather_code": 61,
    },
    "moderate": {
        "precipitation": 5.0,
        "rain": 5.0,
        "snowfall": 0.0,
        "rain_last_3h": 11.0,
        "temperature_2m": 8.5,
        "relative_humidity_2m": 93.0,
        "dew_point_2m": 7.4,
        "wind_speed_10m": 24.0,
        "wind_gusts_10m": 42.0,
        "cloud_cover": 98.0,
        "weather_code": 63,
    },
    "heavy": {
        "precipitation": 12.0,
        "rain": 12.0,
        "snowfall": 0.0,
        "rain_last_3h": 26.0,
        "temperature_2m": 7.0,
        "relative_humidity_2m": 96.0,
        "dew_point_2m": 6.4,
        "wind_speed_10m": 32.0,
        "wind_gusts_10m": 58.0,
        "cloud_cover": 100.0,
        "weather_code": 65,
    },
    "storm": {
        "precipitation": 18.0,
        "rain": 18.0,
        "snowfall": 0.5,
        "rain_last_3h": 38.0,
        "temperature_2m": 3.0,
        "relative_humidity_2m": 98.0,
        "dew_point_2m": 2.7,
        "wind_speed_10m": 40.0,
        "wind_gusts_10m": 72.0,
        "cloud_cover": 100.0,
        "weather_code": 95,
    },
    "snow_ice": {
        "precipitation": 4.5,
        "rain": 0.5,
        "snowfall": 2.5,
        "rain_last_3h": 8.0,
        "temperature_2m": -2.0,
        "relative_humidity_2m": 95.0,
        "dew_point_2m": -2.7,
        "wind_speed_10m": 26.0,
        "wind_gusts_10m": 48.0,
        "cloud_cover": 100.0,
        "weather_code": 75,
    },
}


def compute_solar_is_dark_scalar(lat: float, lon: float, ts_utc: datetime) -> int:
    """
    Exact scalar counterpart of `tools/phase7/fetch_weather_history.py::compute_solar_is_dark`.
    Returns 1 if NOAA solar elevation < -0.833°, else 0.
    """
    dt = ts_utc.astimezone(timezone.utc)
    doy = float(dt.timetuple().tm_yday)
    hr_utc = dt.hour + dt.minute / 60.0 + dt.second / 3600.0

    gamma = 2.0 * math.pi / 365.0 * (doy - 1.0 + (hr_utc - 12.0) / 24.0)
    eqtime = 229.18 * (
        0.000075
        + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2.0 * gamma)
        - 0.040849 * math.sin(2.0 * gamma)
    )
    decl = (
        0.006918
        - 0.399912 * math.cos(gamma)
        + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2.0 * gamma)
        + 0.000907 * math.sin(2.0 * gamma)
        - 0.002697 * math.cos(3.0 * gamma)
        + 0.00148 * math.sin(3.0 * gamma)
    )

    lat_rad = math.radians(float(lat))
    time_offset = eqtime + 4.0 * float(lon)
    tst = (hr_utc * 60.0 + time_offset) % 1440.0
    ha_rad = math.radians(tst / 4.0 - 180.0)

    sin_el = math.sin(lat_rad) * math.sin(decl) + math.cos(lat_rad) * math.cos(decl) * math.cos(ha_rad)
    sin_el = max(-1.0, min(1.0, sin_el))
    el_deg = math.degrees(math.asin(sin_el))
    return 1 if el_deg < -0.833 else 0


def compute_icy_flag(
    temperature_2m: float,
    precipitation: float,
    rain: float,
    snowfall: float,
    rain_last_3h: float,
) -> int:
    """Exact Stage 1/2 `icy` definition: temp <= 0.0°C AND any current/recent moisture."""
    has_moisture = (precipitation > 0.0) or (rain > 0.0) or (snowfall > 0.0) or (rain_last_3h > 0.0)
    return 1 if (temperature_2m <= 0.0 and has_moisture) else 0


def finalize_weather_record(
    raw: Dict[str, Any],
    lat: float,
    lon: float,
    ts_utc: datetime,
) -> Dict[str, float]:
    """
    Enforce physical bounds + compute `is_dark` and `icy` using exact Stage 1/2 formulas.
    Returns a clean dict containing all 13 `WEATHER_INPUT_COLUMNS`.
    """
    rain = max(0.0, float(raw.get("rain", raw.get("precipitation", 0.0)) or 0.0))
    precip = max(rain, max(0.0, float(raw.get("precipitation", rain) or 0.0)))
    snow = max(0.0, float(raw.get("snowfall", 0.0) or 0.0))
    rain3h = max(0.0, float(raw.get("rain_last_3h", 0.0) or 0.0))

    temp = float(raw.get("temperature_2m", 12.0) if raw.get("temperature_2m") is not None else 12.0)
    rh = min(100.0, max(0.0, float(raw.get("relative_humidity_2m", 70.0) if raw.get("relative_humidity_2m") is not None else 70.0)))
    dew = float(raw.get("dew_point_2m", temp - 4.0) if raw.get("dew_point_2m") is not None else (temp - 4.0))
    wspd = max(0.0, float(raw.get("wind_speed_10m", 6.0) if raw.get("wind_speed_10m") is not None else 6.0))
    wgust = max(wspd, float(raw.get("wind_gusts_10m", wspd) if raw.get("wind_gusts_10m") is not None else wspd))
    cloud = min(100.0, max(0.0, float(raw.get("cloud_cover", 40.0) if raw.get("cloud_cover") is not None else 40.0)))
    wcode = int(min(99, max(0, round(float(raw.get("weather_code", 0) or 0)))))

    if "is_dark" in raw and raw["is_dark"] is not None:
        is_dark = 1 if int(raw["is_dark"]) != 0 else 0
    else:
        is_dark = compute_solar_is_dark_scalar(lat, lon, ts_utc)

    icy = compute_icy_flag(temp, precip, rain, snow, rain3h)

    return {
        "precipitation": precip,
        "rain": rain,
        "snowfall": snow,
        "rain_last_3h": rain3h,
        "temperature_2m": temp,
        "relative_humidity_2m": rh,
        "dew_point_2m": dew,
        "wind_speed_10m": wspd,
        "wind_gusts_10m": wgust,
        "cloud_cover": cloud,
        "weather_code": float(wcode),
        "is_dark": float(is_dark),
        "icy": float(icy),
    }


def build_wave_weather_record(
    preset_or_overrides: str | Dict[str, Any],
    lat: float,
    lon: float,
    ts_utc: datetime,
) -> Dict[str, float]:
    """Construct a complete 13-variable weather dict from a preset name ('storm', 'light', ...) or dict."""
    if isinstance(preset_or_overrides, str):
        key = preset_or_overrides.strip().lower()
        base = dict(SYNTHETIC_WEATHER_WAVES.get(key, SYNTHETIC_WEATHER_WAVES["clear"]))
    else:
        base = dict(SYNTHETIC_WEATHER_WAVES["clear"])
        base.update(preset_or_overrides)
    return finalize_weather_record(base, lat, lon, ts_utc)


def _parse_iso_utc(s: str) -> datetime:
    txt = s.strip()
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    dt = datetime.fromisoformat(txt)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_open_meteo_hourly_item(
    item: Dict[str, Any],
    lat: float,
    lon: float,
    target_utc: datetime,
) -> Dict[str, float]:
    """
    Parse one location object returned by Open-Meteo Forecast API (`hourly={...}`, `timezone=UTC`)
    at `target_utc` (floored to the hour) and compute `rain_last_3h`, `is_dark`, and `icy`.
    """
    hourly = item.get("hourly") or {}
    times_raw = hourly.get("time") or []
    if not times_raw:
        raise ValueError("Open-Meteo response missing hourly.time")

    t_floor = target_utc.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    parsed_times = [_parse_iso_utc(t) for t in times_raw]

    # Pick exact matching hour, else latest hour <= t_floor, else index 0
    idx = None
    for i, pt in enumerate(parsed_times):
        if pt == t_floor:
            idx = i
            break
    if idx is None:
        le_indices = [i for i, pt in enumerate(parsed_times) if pt <= t_floor]
        idx = le_indices[-1] if le_indices else 0

    t_sel = parsed_times[idx]
    time_to_idx = {pt: i for i, pt in enumerate(parsed_times)}

    def _val_at(col: str, i: int, default: float = 0.0) -> float:
        arr = hourly.get(col)
        if not arr or i < 0 or i >= len(arr) or arr[i] is None:
            # Nearest non-null neighbor fallback within the returned window
            if arr:
                for step in range(1, len(arr)):
                    for cand in (i - step, i + step):
                        if 0 <= cand < len(arr) and arr[cand] is not None:
                            return float(arr[cand])
            return default
        return float(arr[i])

    # Rolling sum of 3 strictly preceding hours [t-3h, t-2h, t-1h]
    rain_3h = 0.0
    for h_back in (1, 2, 3):
        t_prev = t_sel - timedelta(hours=h_back)
        p_idx = time_to_idx.get(t_prev)
        if p_idx is not None:
            rain_3h += max(0.0, _val_at("precipitation", p_idx, 0.0))

    raw = {
        "precipitation": _val_at("precipitation", idx, 0.0),
        "rain": _val_at("rain", idx, 0.0),
        "snowfall": _val_at("snowfall", idx, 0.0),
        "rain_last_3h": rain_3h,
        "temperature_2m": _val_at("temperature_2m", idx, 10.0),
        "relative_humidity_2m": _val_at("relative_humidity_2m", idx, 75.0),
        "dew_point_2m": _val_at("dew_point_2m", idx, 6.0),
        "wind_speed_10m": _val_at("wind_speed_10m", idx, 5.0),
        "wind_gusts_10m": _val_at("wind_gusts_10m", idx, 8.0),
        "cloud_cover": _val_at("cloud_cover", idx, 50.0),
        "weather_code": _val_at("weather_code", idx, 0.0),
    }
    return finalize_weather_record(raw, lat, lon, t_sel)


class WeatherProvider(ABC):
    """Interface for hourly cell/point weather providers."""

    @abstractmethod
    def fetch_hourly_weather(
        self,
        locations: Sequence[Tuple[int, float, float]],
        *,
        now_utc: Optional[datetime] = None,
        tier: str = "active",
    ) -> Dict[int, Dict[str, float]]:
        """Given `(id, lat, lon)` items, return `{id: {13 weather features}}`."""
        raise NotImplementedError

    def fetch_precipitation(self, cell_centers: List[Tuple[int, float, float]]) -> Dict[int, float]:
        """Legacy helper returning `{id: precipitation_mm_h}`."""
        full = self.fetch_hourly_weather(cell_centers, tier="legacy")
        return {cid: float(w["precipitation"]) for cid, w in full.items()}

    def call_stats(self, now_utc: Optional[datetime] = None) -> Dict[str, Any]:
        return {
            "utc_date": (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%d"),
            "location_calls_today": 0,
            "location_calls_by_tier": {"lattice": 0, "active": 0, "other": 0},
            "http_requests_today": 0,
        }


class FixtureProvider(WeatherProvider):
    """Offline deterministic weather provider reading JSON fixtures (supports full 13-var or mm/h JSON)."""

    def __init__(self, fixture_path: str):
        self.fixture_path = fixture_path
        self._lock = threading.Lock()
        self._utc_date = ""
        self._calls_by_tier = {"lattice": 0, "active": 0, "other": 0}

    def _roll_day(self, now_u: datetime) -> None:
        d = now_u.strftime("%Y-%m-%d")
        if d != self._utc_date:
            self._utc_date = d
            self._calls_by_tier = {"lattice": 0, "active": 0, "other": 0}

    @staticmethod
    def _mm_to_dict(mm_h: float) -> Dict[str, Any]:
        if mm_h <= 0.0:
            return dict(SYNTHETIC_WEATHER_WAVES["clear"])
        wcode = 61 if mm_h < 2.5 else (63 if mm_h < 7.6 else 65)
        return {
            "precipitation": mm_h,
            "rain": mm_h,
            "snowfall": 0.0,
            "rain_last_3h": mm_h * 2.0,
            "temperature_2m": 10.0,
            "relative_humidity_2m": min(98.0, 75.0 + mm_h * 1.5),
            "dew_point_2m": 8.0,
            "wind_speed_10m": 12.0 + min(30.0, mm_h),
            "wind_gusts_10m": 20.0 + min(45.0, mm_h * 1.5),
            "cloud_cover": 95.0,
            "weather_code": wcode,
        }

    def fetch_hourly_weather(
        self,
        locations: Sequence[Tuple[int, float, float]],
        *,
        now_utc: Optional[datetime] = None,
        tier: str = "active",
    ) -> Dict[int, Dict[str, float]]:
        t_u = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with self._lock:
            self._roll_day(t_u)
            t_key = tier if tier in self._calls_by_tier else "other"
            self._calls_by_tier[t_key] += len(locations)

        with open(self.fixture_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        default_weather = data.get("default_weather")
        if not isinstance(default_weather, dict):
            default_weather = self._mm_to_dict(float(data.get("default_mm_h", 0.0)))

        raw_by_id: Dict[int, Dict[str, Any]] = {
            int(cid): dict(default_weather) for cid, _, _ in locations
        }

        cell_overrides = data.get("cells", {})
        for k, val in cell_overrides.items():
            cid = int(k)
            if cid in raw_by_id:
                if isinstance(val, dict):
                    raw_by_id[cid].update(val)
                else:
                    raw_by_id[cid] = self._mm_to_dict(float(val))

        for zone in data.get("zones", []):
            min_lat = float(zone["min_lat"])
            max_lat = float(zone["max_lat"])
            min_lon = float(zone["min_lon"])
            max_lon = float(zone["max_lon"])
            z_weather = zone.get("weather")
            if not isinstance(z_weather, dict):
                z_weather = self._mm_to_dict(float(zone.get("mm_h", 0.0)))
            for cid, lat, lon in locations:
                icid = int(cid)
                if min_lat <= lat <= max_lat and min_lon <= lon <= max_lon:
                    if float(z_weather.get("precipitation", 0.0)) >= float(raw_by_id[icid].get("precipitation", 0.0)):
                        raw_by_id[icid] = dict(z_weather)

        return {
            int(cid): finalize_weather_record(raw_by_id[int(cid)], float(lat), float(lon), t_u)
            for cid, lat, lon in locations
        }

    def call_stats(self, now_utc: Optional[datetime] = None) -> Dict[str, Any]:
        t_u = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with self._lock:
            self._roll_day(t_u)
            tot = sum(self._calls_by_tier.values())
            return {
                "utc_date": self._utc_date,
                "location_calls_today": tot,
                "location_calls_by_tier": dict(self._calls_by_tier),
                "http_requests_today": 0,
            }


class OpenMeteoProvider(WeatherProvider):
    """
    Fetches training-identical hourly meteorological inputs from Open-Meteo Forecast API.
    Batches up to 50 coordinates per HTTP request, honors 429 `Retry-After`, and counts
    daily location-calls by tier in UTC.
    """

    BASE_URL = "https://api.open-meteo.com/v1/forecast"

    def __init__(
        self,
        timeout_s: float = 12.0,
        max_retries: int = 3,
        batch_coords: int = 50,
        sleep_fn: Callable[[float], None] = time.sleep,
        urlopen_fn: Callable[..., Any] = urllib.request.urlopen,
    ):
        self.timeout_s = float(timeout_s)
        self.max_retries = int(max_retries)
        self.batch_coords = max(1, min(50, int(batch_coords)))
        self.sleep_fn = sleep_fn
        self.urlopen_fn = urlopen_fn

        self._lock = threading.Lock()
        self._utc_date: str = ""
        self._calls_by_tier: Dict[str, int] = {"lattice": 0, "active": 0, "other": 0}
        self._http_requests_today: int = 0

    def _roll_day_locked(self, now_u: datetime) -> None:
        d = now_u.strftime("%Y-%m-%d")
        if d != self._utc_date:
            self._utc_date = d
            self._calls_by_tier = {"lattice": 0, "active": 0, "other": 0}
            self._http_requests_today = 0

    def build_forecast_url(self, chunk: Sequence[Tuple[int, float, float]]) -> str:
        lats = ",".join(f"{float(lat):.4f}" for _, lat, _ in chunk)
        lons = ",".join(f"{float(lon):.4f}" for _, _, lon in chunk)
        hourly_csv = ",".join(HOURLY_API_VARIABLES)
        return (
            f"{self.BASE_URL}?latitude={lats}&longitude={lons}"
            f"&hourly={hourly_csv}"
            f"&past_hours=4&forecast_hours=2"
            f"&temperature_unit=celsius&wind_speed_unit=kmh&precipitation_unit=mm"
            f"&timezone=UTC"
        )

    def fetch_hourly_weather(
        self,
        locations: Sequence[Tuple[int, float, float]],
        *,
        now_utc: Optional[datetime] = None,
        tier: str = "active",
    ) -> Dict[int, Dict[str, float]]:
        if not locations:
            return {}
        t_u = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        t_key = tier if tier in ("lattice", "active") else "other"

        result: Dict[int, Dict[str, float]] = {}
        for i in range(0, len(locations), self.batch_coords):
            chunk = locations[i : i + self.batch_coords]
            url = self.build_forecast_url(chunk)
            payload = self._get_with_retry(url, now_u=t_u, loc_count=len(chunk), tier=t_key)

            if isinstance(payload, list):
                if len(payload) != len(chunk):
                    raise ValueError(f"Open-Meteo returned {len(payload)} items for {len(chunk)} locations")
                for (cid, lat, lon), item in zip(chunk, payload):
                    result[int(cid)] = parse_open_meteo_hourly_item(item, float(lat), float(lon), t_u)
            elif isinstance(payload, dict) and len(chunk) == 1:
                cid, lat, lon = chunk[0]
                result[int(cid)] = parse_open_meteo_hourly_item(payload, float(lat), float(lon), t_u)
            else:
                raise ValueError("Unexpected Open-Meteo JSON root structure")
        return result

    def _get_with_retry(self, url: str, *, now_u: datetime, loc_count: int, tier: str) -> Any:
        last_err: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            with self._lock:
                self._roll_day_locked(now_u)
                self._http_requests_today += 1
                self._calls_by_tier[tier] = self._calls_by_tier.get(tier, 0) + int(loc_count)
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "SoosleMap-Phase7-Weather/1.0"})
                with self.urlopen_fn(req, timeout=self.timeout_s) as resp:
                    raw = resp.read()
                data = json.loads(raw.decode("utf-8"))
                if isinstance(data, dict) and data.get("error"):
                    raise RuntimeError(f"Open-Meteo API error: {data.get('reason', data)}")
                return data
            except urllib.error.HTTPError as exc:
                last_err = exc
                if exc.code == 429 and attempt < self.max_retries:
                    ra = exc.headers.get("Retry-After") if exc.headers else None
                    wait_s = float(ra) if (ra and str(ra).strip().isdigit()) else min(60.0, 2.0 ** (attempt + 1))
                    logger.warning("Open-Meteo HTTP 429; waiting %.1fs before retry %d/%d", wait_s, attempt + 1, self.max_retries)
                    self.sleep_fn(wait_s)
                    continue
                if exc.code in (500, 502, 503, 504) and attempt < self.max_retries:
                    self.sleep_fn(1.0 * (2 ** attempt))
                    continue
                break
            except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
                last_err = exc
                if attempt < self.max_retries:
                    self.sleep_fn(0.5 * (2 ** attempt))
                    continue
                break
        raise RuntimeError(f"Open-Meteo fetch failed after {self.max_retries + 1} attempts: {last_err}")

    def call_stats(self, now_utc: Optional[datetime] = None) -> Dict[str, Any]:
        t_u = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with self._lock:
            self._roll_day_locked(t_u)
            tot = sum(self._calls_by_tier.values())
            return {
                "utc_date": self._utc_date,
                "location_calls_today": tot,
                "location_calls_by_tier": dict(self._calls_by_tier),
                "http_requests_today": self._http_requests_today,
            }
