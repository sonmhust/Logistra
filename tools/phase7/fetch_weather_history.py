#!/usr/bin/env python3
"""
Phase 7 Stage 1 — Bước C: Tải dữ liệu thời tiết quá khứ theo giờ từ Open-Meteo Archive API
cho đúng các ô bản đồ 0.1° có dữ liệu giao thông (2024–2025).

Đặc điểm kỹ thuật:
- Tải theo múi giờ chuẩn `UTC` từ `2023-12-31` đến `2026-01-01`, sau đó đổi sang `America/Los_Angeles`
  để tránh hoàn toàn lỗi lệch giờ / lặp giờ khi đổi giờ mùa hè - mùa đông (DST).
- Gom nhiều ô vào 1 lần gọi (batching), lưu tiến độ từng ô `data/phase7/weather_cells/cell_XXXX.parquet`,
  tự động chờ và gọi lại (exponential backoff) khi Open-Meteo trả 429 quá tải.
- Xử lý triệt để dữ liệu thiếu (nội suy theo thời gian + ffill/bfill), tính `rain_last_3h`, `is_dark`
  (từ giờ mặt trời mọc/lặn + công thức góc mặt trời NOAA dự phòng), và cờ đóng băng `icy`.
"""

from __future__ import annotations

import argparse
import math
import os
import sys
import time
import urllib.error
import urllib.parse
from typing import Dict, Iterable, List, Optional, Sequence

import numpy as np
import pandas as pd

if __package__ in (None, ""):
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from tools.phase7.common import (
    ManualDownloadRequiredError,
    SEATTLE_TZ,
    UTC_TZ,
    WeatherGridPy,
    http_get_json,
)

OPEN_METEO_ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"

HOURLY_VARS = [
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
]

WEATHER_OUTPUT_COLS = [
    "cell_id",
    "timestamp_local",
    "precipitation",
    "rain",
    "snowfall",
    "rain_last_3h",
    "temperature_2m",
    "relative_humidity_2m",
    "dew_point_2m",
    "wind_speed_10m",
    "wind_gusts_10m",
    "cloud_cover",
    "weather_code",
    "is_dark",
    "icy",
]


def compute_solar_is_dark(lats: np.ndarray, lons: np.ndarray, ts_utc: pd.Series | pd.DatetimeIndex) -> np.ndarray:
    """
    Vectorized NOAA solar elevation formula to determine `is_dark` (1 if sun elevation < -0.833°, else 0).
    Used both as fallback when sunrise/sunset strings are missing and for arbitrary synthetic timestamps.
    """
    dt_idx = pd.DatetimeIndex(ts_utc).tz_convert(UTC_TZ)
    doy = dt_idx.day_of_year.to_numpy(dtype=np.float64)
    hr_utc = (
        dt_idx.hour.to_numpy(dtype=np.float64)
        + dt_idx.minute.to_numpy(dtype=np.float64) / 60.0
        + dt_idx.second.to_numpy(dtype=np.float64) / 3600.0
    )

    gamma = 2.0 * np.pi / 365.0 * (doy - 1.0 + (hr_utc - 12.0) / 24.0)
    eqtime = 229.18 * (
        0.000075
        + 0.001868 * np.cos(gamma)
        - 0.032077 * np.sin(gamma)
        - 0.014615 * np.cos(2.0 * gamma)
        - 0.040849 * np.sin(2.0 * gamma)
    )
    decl = (
        0.006918
        - 0.399912 * np.cos(gamma)
        + 0.070257 * np.sin(gamma)
        - 0.006758 * np.cos(2.0 * gamma)
        + 0.000907 * np.sin(2.0 * gamma)
        - 0.002697 * np.cos(3.0 * gamma)
        + 0.00148 * np.sin(3.0 * gamma)
    )

    lat_rad = np.deg2rad(np.asarray(lats, dtype=np.float64))
    lon_deg = np.asarray(lons, dtype=np.float64)
    time_offset = eqtime + 4.0 * lon_deg
    tst = (hr_utc * 60.0 + time_offset) % 1440.0
    ha_deg = tst / 4.0 - 180.0
    ha_rad = np.deg2rad(ha_deg)

    sin_el = np.sin(lat_rad) * np.sin(decl) + np.cos(lat_rad) * np.cos(decl) * np.cos(ha_rad)
    el_deg = np.rad2deg(np.arcsin(np.clip(sin_el, -1.0, 1.0)))
    return (el_deg < -0.833).astype(np.int8)


def clean_and_enrich_weather_df(
    raw_df: pd.DataFrame,
    grid: Optional[WeatherGridPy] = None,
    filter_years: Optional[Tuple[int, int]] = None,
) -> pd.DataFrame:
    """
    Clean raw hourly weather rows per `cell_id`, fill missing hours, compute `rain_last_3h`,
    `is_dark`, and `icy`, and ensure zero NaNs across all weather columns.
    """
    grid = grid or WeatherGridPy.build()
    if raw_df.empty:
        return pd.DataFrame(columns=WEATHER_OUTPUT_COLS)

    df = raw_df.copy()
    # Normalize timestamp to UTC first, then deduplicate and reindex hourly per cell_id
    if "timestamp_utc" in df.columns:
        ts_u = pd.to_datetime(df["timestamp_utc"], utc=True)
    elif "timestamp_local" in df.columns:
        ts_l = df["timestamp_local"]
        if getattr(ts_l.dt, "tz", None) is None:
            ts_l = pd.to_datetime(ts_l).dt.tz_localize(SEATTLE_TZ, ambiguous="infer", nonexistent="shift_forward")
        ts_u = ts_l.dt.tz_convert(UTC_TZ)
    else:
        raise ValueError("Weather DataFrame must contain `timestamp_utc` or `timestamp_local`")

    df["ts_utc"] = ts_u.dt.floor("h")
    df["cell_id"] = df["cell_id"].astype(np.int32)
    df = df.sort_values(["cell_id", "ts_utc"]).drop_duplicates(subset=["cell_id", "ts_utc"], keep="last")

    cleaned_parts: List[pd.DataFrame] = []
    cont_defaults = {
        "temperature_2m": 10.0,
        "relative_humidity_2m": 75.0,
        "dew_point_2m": 6.0,
        "wind_speed_10m": 5.0,
        "wind_gusts_10m": 8.0,
        "cloud_cover": 50.0,
    }

    for cid, grp in df.groupby("cell_id", sort=False):
        full_utc = pd.date_range(grp["ts_utc"].min(), grp["ts_utc"].max(), freq="1h", tz=UTC_TZ)
        g = grp.set_index("ts_utc").reindex(full_utc)
        g["cell_id"] = np.int32(cid)

        # Precipitation-family columns: NaN -> 0.0, clamp >= 0 (preserve extreme > 50 mm/h!)
        for pcol in ("precipitation", "rain", "snowfall"):
            if pcol not in g.columns:
                g[pcol] = 0.0
            vals = pd.to_numeric(g[pcol], errors="coerce").fillna(0.0).to_numpy(dtype=np.float64)
            g[pcol] = np.maximum(vals, 0.0)

        # Ensure precipitation >= rain when both rain and snow occur simultaneously
        g["precipitation"] = np.maximum(g["precipitation"].to_numpy(), g["rain"].to_numpy())

        # Rolling sum of 3 strictly preceding hours [t-3h, t-2h, t-1h]
        prec_s = pd.Series(g["precipitation"].to_numpy(dtype=np.float64), index=g.index)
        rain_3h = (
            prec_s.shift(1, fill_value=0.0)
            + prec_s.shift(2, fill_value=0.0)
            + prec_s.shift(3, fill_value=0.0)
        )
        g["rain_last_3h"] = np.maximum(rain_3h.to_numpy(dtype=np.float64), 0.0)

        # Continuous meteorological variables: time-interpolate gaps, then ffill/bfill, then default
        for ccol, dval in cont_defaults.items():
            if ccol not in g.columns:
                g[ccol] = dval
            s = pd.to_numeric(g[ccol], errors="coerce")
            s = s.interpolate(method="linear", limit=12).ffill().bfill().fillna(dval)
            g[ccol] = s.to_numpy(dtype=np.float64)

        g["relative_humidity_2m"] = np.clip(g["relative_humidity_2m"].to_numpy(), 0.0, 100.0)
        g["cloud_cover"] = np.clip(g["cloud_cover"].to_numpy(), 0.0, 100.0)
        g["wind_speed_10m"] = np.maximum(g["wind_speed_10m"].to_numpy(), 0.0)
        g["wind_gusts_10m"] = np.maximum(g["wind_gusts_10m"].to_numpy(), g["wind_speed_10m"].to_numpy())

        # Weather code: ffill/bfill -> 0
        if "weather_code" not in g.columns:
            g["weather_code"] = 0
        wc = pd.to_numeric(g["weather_code"], errors="coerce").ffill().bfill().fillna(0)
        g["weather_code"] = wc.to_numpy(dtype=np.int16)

        # is_dark: preserve explicit valid 0/1 if already supplied without NaN, else compute via NOAA solar angle
        bbox = grid.get_cell_bbox(int(cid))
        solar_dark = compute_solar_is_dark(
            np.full(len(g), bbox.center_lat),
            np.full(len(g), bbox.center_lon),
            g.index,
        )
        if "is_dark" in g.columns:
            dk = pd.to_numeric(g["is_dark"], errors="coerce")
            g["is_dark"] = np.where(dk.isna(), solar_dark, dk.fillna(0).astype(np.int8))
        else:
            g["is_dark"] = solar_dark

        # icy: temperature <= 0.0°C AND any moisture (precipitation, rain, snowfall, or residual wet road rain_last_3h)
        temp_v = g["temperature_2m"].to_numpy()
        has_moisture = (
            (g["precipitation"].to_numpy() > 0.0)
            | (g["rain"].to_numpy() > 0.0)
            | (g["snowfall"].to_numpy() > 0.0)
            | (g["rain_last_3h"].to_numpy() > 0.0)
        )
        g["icy"] = ((temp_v <= 0.0) & has_moisture).astype(np.int8)

        g["timestamp_local"] = g.index.tz_convert(SEATTLE_TZ)
        g = g.reset_index(drop=True)

        if filter_years is not None:
            y0, y1 = filter_years
            yrs = g["timestamp_local"].dt.year
            g = g[(yrs >= y0) & (yrs <= y1)].reset_index(drop=True)

        for fcol in (
            "precipitation",
            "rain",
            "snowfall",
            "rain_last_3h",
            "temperature_2m",
            "relative_humidity_2m",
            "dew_point_2m",
            "wind_speed_10m",
            "wind_gusts_10m",
            "cloud_cover",
        ):
            g[fcol] = g[fcol].astype(np.float32)
        g["weather_code"] = g["weather_code"].astype(np.int16)
        g["is_dark"] = g["is_dark"].astype(np.int8)
        g["icy"] = g["icy"].astype(np.int8)

        cleaned_parts.append(g[WEATHER_OUTPUT_COLS])

    return pd.concat(cleaned_parts, ignore_index=True) if cleaned_parts else pd.DataFrame(columns=WEATHER_OUTPUT_COLS)


def _parse_single_open_meteo_payload(cell_id: int, payload: dict, grid: WeatherGridPy) -> pd.DataFrame:
    hourly = payload.get("hourly") or {}
    times = hourly.get("time") or []
    if not times:
        raise RuntimeError(f"Empty hourly payload for cell_id={cell_id}")

    # Open-Meteo returns ISO strings like "2024-01-01T00:00" in UTC when timezone=UTC
    ts_utc = pd.to_datetime(times, utc=True)
    data_dict: Dict[str, object] = {
        "cell_id": np.full(len(ts_utc), int(cell_id), dtype=np.int32),
        "timestamp_utc": ts_utc,
    }
    for var in HOURLY_VARS:
        arr = hourly.get(var)
        data_dict[var] = arr if arr is not None else [np.nan] * len(ts_utc)

    # Parse daily sunrise/sunset in UTC if provided to determine exact is_dark
    daily = payload.get("daily") or {}
    sunrises = daily.get("sunrise") or []
    sunsets = daily.get("sunset") or []
    if sunrises and sunsets and len(sunrises) == len(sunsets):
        sr_utc = pd.to_datetime(sunrises, utc=True)
        ss_utc = pd.to_datetime(sunsets, utc=True)
        # An hour `t` is daylight if there exists a day interval [sr_i, ss_i] containing `t + 30min`
        mid_utc = ts_utc + pd.Timedelta(minutes=30)
        sr_ns = sr_utc.asi8
        ss_ns = ss_utc.asi8
        m_ns = mid_utc.asi8
        idx = np.searchsorted(sr_ns, m_ns, side="right") - 1
        is_daylight = (idx >= 0) & (m_ns <= ss_ns[np.maximum(idx, 0)])
        data_dict["is_dark"] = (~is_daylight).astype(np.int8)

    raw_df = pd.DataFrame(data_dict)
    return clean_and_enrich_weather_df(raw_df, grid=grid, filter_years=(2024, 2025))


def fetch_weather_for_cells(
    cell_ids: Sequence[int],
    start_date_utc: str = "2023-12-31",
    end_date_utc: str = "2026-01-01",
    cell_cache_dir: str = "data/phase7/weather_cells",
    out_parquet: str = "data/phase7/weather_history.parquet",
    batch_size: int = 6,
) -> pd.DataFrame:
    """
    Fetch historical hourly weather from Open-Meteo Archive API for unique `cell_ids`,
    caching per cell and handling 429 backoff automatically.
    """
    grid = WeatherGridPy.build()
    unique_cids = sorted({int(c) for c in cell_ids})
    os.makedirs(cell_cache_dir, exist_ok=True)

    def _cell_cache_path(cid: int) -> str:
        # Khóa cache theo cả cell_id LẪN tọa độ tâm ô, để đổi lưới không bao giờ dùng nhầm thời tiết của ô khác
        b = grid.get_cell_bbox(cid)
        return os.path.join(cell_cache_dir, f"cell_{cid:04d}_{b.center_lat:.4f}_{b.center_lon:.4f}.parquet")

    todo_cids = [cid for cid in unique_cids if not os.path.isfile(_cell_cache_path(cid))]
    print(
        f"[fetch_weather_history] Active cells: {len(unique_cids)} | Cached: {len(unique_cids) - len(todo_cids)} | To fetch: {len(todo_cids)}"
    )

    for b_start in range(0, len(todo_cids), batch_size):
        batch = todo_cids[b_start : b_start + batch_size]
        bboxes = [grid.get_cell_bbox(cid) for cid in batch]
        lats_str = ",".join(f"{b.center_lat:.4f}" for b in bboxes)
        lons_str = ",".join(f"{b.center_lon:.4f}" for b in bboxes)

        params = urllib.parse.urlencode(
            {
                "latitude": lats_str,
                "longitude": lons_str,
                "start_date": start_date_utc,
                "end_date": end_date_utc,
                "hourly": ",".join(HOURLY_VARS),
                "daily": "sunrise,sunset",
                "timezone": "UTC",
            }
        )
        url = f"{OPEN_METEO_ARCHIVE_URL}?{params}"

        payload = None
        for attempt in range(6):
            try:
                payload = http_get_json(url, timeout=90.0, max_retries=2)
                break
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    wait_s = min(90.0, 12.0 * (2**attempt))
                    print(f"[fetch_weather_history] Open-Meteo 429 rate-limit; sleeping {wait_s:.0f}s...", flush=True)
                    time.sleep(wait_s)
                    continue
                if attempt == 5:
                    raise ManualDownloadRequiredError(
                        source_name="Open-Meteo Historical Weather API (Nguồn C)",
                        web_url="https://open-meteo.com/en/docs/historical-weather-api",
                        target_filename=out_parquet,
                        detail=str(e),
                    ) from e
                time.sleep(4.0 * (attempt + 1))
            except Exception as e:
                if attempt == 5:
                    raise ManualDownloadRequiredError(
                        source_name="Open-Meteo Historical Weather API (Nguồn C)",
                        web_url="https://open-meteo.com/en/docs/historical-weather-api",
                        target_filename=out_parquet,
                        detail=str(e),
                    ) from e
                time.sleep(4.0 * (attempt + 1))

        items = payload if isinstance(payload, list) else [payload]
        if len(items) != len(batch):
            raise RuntimeError(f"Expected {len(batch)} weather payloads, got {len(items)}")

        for cid, item in zip(batch, items):
            cell_df = _parse_single_open_meteo_payload(cid, item, grid)
            cpath = _cell_cache_path(cid)
            tmp_p = f"{cpath}.tmp"
            cell_df.to_parquet(tmp_p, index=False)
            os.replace(tmp_p, cpath)

        print(
            f"[fetch_weather_history] Saved batch {b_start + len(batch)}/{len(todo_cids)} cells",
            flush=True,
        )
        if b_start + batch_size < len(todo_cids):
            time.sleep(1.5)

    parts = [pd.read_parquet(_cell_cache_path(cid)) for cid in unique_cids]
    full_df = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=WEATHER_OUTPUT_COLS)
    os.makedirs(os.path.dirname(os.path.abspath(out_parquet)), exist_ok=True)
    full_df.to_parquet(out_parquet, index=False)
    print(
        f"[fetch_weather_history] Wrote {len(full_df):,} cell-hour weather rows ({len(unique_cids)} cells) -> {out_parquet}"
    )
    return full_df


def discover_active_cells(
    wsdot_parquet: str = "data/phase7/wsdot_cabinets_hourly.parquet",
    wsdot_cab_cache: str = "data/phase7/cache/wsdot_cabinets.parquet",
    street_parquet: str = "data/phase7/street_base.parquet",
) -> List[int]:
    cids = set()
    for p in (wsdot_parquet, wsdot_cab_cache, street_parquet):
        if os.path.isfile(p):
            s = pd.read_parquet(p, columns=["cell_id"])["cell_id"].unique().tolist()
            cids.update(int(x) for x in s)
    return sorted(cids)


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch 2024-2025 hourly weather history for active WA grid cells")
    parser.add_argument("--wsdot-parquet", default="data/phase7/wsdot_cabinets_hourly.parquet")
    parser.add_argument("--street-parquet", default="data/phase7/street_base.parquet")
    parser.add_argument("--cache-dir", default="data/phase7/weather_cells")
    parser.add_argument("--out", default="data/phase7/weather_history.parquet")
    parser.add_argument("--batch-size", type=int, default=6)
    args = parser.parse_args()

    cids = discover_active_cells(wsdot_parquet=args.wsdot_parquet, street_parquet=args.street_parquet)
    if not cids:
        raise SystemExit("ERROR: No active cell_ids found yet. Run build_street_labels.py / download_wsdot_loops.py first.")
    fetch_weather_for_cells(
        cell_ids=cids,
        cell_cache_dir=args.cache_dir,
        out_parquet=args.out,
        batch_size=args.batch_size,
    )


if __name__ == "__main__":
    main()
