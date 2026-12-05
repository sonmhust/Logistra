#!/usr/bin/env python3
"""
Phase 7 Stage 1 — Bước A (+ Dự phòng B): Tải, làm sạch và gộp theo giờ dữ liệu cảm biến cao tốc WSDOT (2024–2025).

Đặc điểm kỹ thuật:
1. Bước 0: Đọc thử 1 ngày (`probe_dat_format`). Nếu định dạng `.DAT` (`NG.1 Format`) không đọc được,
   tự động chuyển sang nguồn dự phòng B (`zhiyongc/Seattle-Loop-Data`).
2. Xử lý cuốn chiếu từng ngày (streaming by day):
   - Tải song song theo HTTP Range (`206 Partial Content`) vào file tạm `.DAT.part`, kiểm tra đúng `File Size` trong header.
   - Giải mã nhị phân các bản ghi `5MSpdTrap` (`type=100`, 7 byte/mẫu × 288 mẫu/ngày).
   - Làm sạch tốc độ: loại bỏ `flag != 1`, `n_periods < 5`, tốc độ `<= 0` hoặc vô lý vật lý `>= 200 mph`,
     nhưng **giữ nguyên tốc độ cao hợp lệ (> 120 mph)**; loại bỏ giờ có ít hơn `min_samples_per_hour` (mặc định 4/12 mẫu);
     loại bỏ cảm biến chết cả ngày.
   - Gộp theo giờ (harmonic mean = tốc độ trung bình không gian chuẩn giao thông) theo từng trạm tủ (`cabinet_id`),
     ghi ra `data/phase7/wsdot_daily/YYYYMMDD.parquet` rồi **xóa ngay file `.DAT` gốc**.
   - Nếu dừng giữa chừng, chạy lại tự động bỏ qua các ngày đã có Parquet hợp lệ.
3. Gán tọa độ `(lat, lon)` và `cell_id` (lưới 0.1° 2.765 ô của Phase 5) từ dịch vụ lý trình chính thức
   `WSDOT MilepostValues MapServer` (nội suy tuyến tính theo `StateRouteNumber` + `SRMP`).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import io
import math
import os
import pickle
import re
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

if __package__ in (None, ""):
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from tools.phase7.common import (
    ManualDownloadRequiredError,
    SEATTLE_TZ,
    USER_AGENT,
    WeatherGridPy,
    http_get_bytes,
    http_get_json,
)

WSDOT_5MIN_BASE = "https://data.wsdot.wa.gov/Traffic/NW/FreewayData/5minute"
WSDOT_MILEPOST_URL = "https://data.wsdot.wa.gov/arcgis/rest/services/Shared/MilepostValues/MapServer/2/query"
SEATTLE_LOOP_FALLBACK_RAW = "https://raw.githubusercontent.com/zhiyongc/Seattle-Loop-Data/master"

CABINET_RE = re.compile(r"^(\d{3})es(\d{5})$", re.IGNORECASE)
MAX_PHYSICAL_SPEED_MPH = 200.0
MIN_VALID_5MIN_SAMPLES_PER_HOUR = 4
MIN_VALID_PERIODS_PER_5MIN = 5  # out of 15 20-sec intervals


def parse_dat_header(data: bytes) -> dict:
    """Parse 512-byte ASCII header of a WSDOT NG.1 5-minute .DAT file."""
    if len(data) < 512:
        raise ValueError(f"DAT file too short ({len(data)} bytes < 512)")
    hdr_txt = data[:512].decode("ascii", errors="replace")
    if "WSDOT TMS Five Minute" not in hdr_txt or "NG.1 Format" not in hdr_txt:
        raise ValueError("Invalid WSDOT 5-minute NG.1 header magic")

    kv: Dict[str, str] = {}
    for line in hdr_txt.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()

    required = ["Number of Names", "Number of Columns", "Header Size", "Name List Size", "Data Size", "File Size"]
    for req in required:
        if req not in kv:
            raise ValueError(f"Missing header field '{req}'")

    parsed = {
        "num_names": int(kv["Number of Names"]),
        "num_cols": int(kv["Number of Columns"]),
        "header_size": int(kv["Header Size"]),
        "name_list_size": int(kv["Name List Size"]),
        "data_size": int(kv["Data Size"]),
        "file_size": int(kv["File Size"]),
        "start_time": kv.get("Data Start Time", ""),
    }
    if parsed["header_size"] != 512 or parsed["name_list_size"] != parsed["num_names"] * 27:
        raise ValueError(f"Unexpected header/name geometry: {parsed}")
    return parsed


def unpack_5m_speed_trap_bytes(raw_bytes: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """
    Vectorized bit-exact unpacker for WSDOT 5-minute speed trap records (`type=100`, 7 bytes/col).
    Input `raw_bytes`: uint8 array of shape [..., 7].
    Returns `(speed_mph, flag, n_periods, volume)` each of shape `[...]`.
    """
    b0 = raw_bytes[..., 0].astype(np.uint16)
    b1 = raw_bytes[..., 1].astype(np.uint16)
    speed_mph = (((b0 & 0x03) << 8) | b1).astype(np.float64) / 10.0
    n_periods = ((raw_bytes[..., 0] >> 2) & 0x0F).astype(np.int8)
    flag = ((raw_bytes[..., 0] >> 6) & 0x03).astype(np.int8)
    vol = (
        raw_bytes[..., 3].astype(np.int32)
        + raw_bytes[..., 4].astype(np.int32)
        + (raw_bytes[..., 5] & 0x7F).astype(np.int32)
        + (raw_bytes[..., 6] & 0x7F).astype(np.int32)
    )
    return speed_mph, flag, n_periods, vol


def clean_5min_speeds_to_hourly(
    speeds_5m: np.ndarray,
    flags_5m: Optional[np.ndarray] = None,
    n_periods_5m: Optional[np.ndarray] = None,
    volumes_5m: Optional[np.ndarray] = None,
    min_samples_per_hour: int = MIN_VALID_5MIN_SAMPLES_PER_HOUR,
    max_physical_mph: float = MAX_PHYSICAL_SPEED_MPH,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Clean 5-minute sensor speeds [N_sensors, 288] and aggregate into 24 hourly space-mean speeds [N_sensors, 24].

    Rules enforced:
    - Drop <= 0, NaN, Inf, and physically impossible speeds >= max_physical_mph (200 mph).
    - KEEP high but physically possible speeds (e.g., 125-190 mph).
    - Drop intervals with sensor error flag (`flags_5m != 1`) or too few 20s sub-periods (`n_periods_5m < 5`).
    - Drop sensors that are dead for the entire day (< min_samples_per_hour valid samples all day).
    - Drop any hour with fewer than `min_samples_per_hour` (default 4/12) valid 5-minute samples.
    - Aggregate valid 5-minute speeds per hour via harmonic mean (weighted by volume when positive).
    Returns `(hourly_speed [N, 24], valid_samples [N, 24], hourly_volume [N, 24])`.
    """
    spd = np.asarray(speeds_5m, dtype=np.float64)
    if spd.ndim == 1:
        spd = spd[None, :]
    n_sensors, n_cols = spd.shape
    if n_cols % 12 != 0:
        raise ValueError(f"Expected columns multiple of 12 (5-min intervals), got {n_cols}")
    n_hours = n_cols // 12

    valid = np.isfinite(spd) & (spd > 0.0) & (spd < max_physical_mph)
    if flags_5m is not None:
        fl = np.asarray(flags_5m)
        if fl.shape != spd.shape:
            fl = np.broadcast_to(fl, spd.shape)
        valid &= fl == 1
    if n_periods_5m is not None:
        np_arr = np.asarray(n_periods_5m)
        if np_arr.shape != spd.shape:
            np_arr = np.broadcast_to(np_arr, spd.shape)
        valid &= np_arr >= MIN_VALID_PERIODS_PER_5MIN

    # Dead sensor all day check: if total valid samples across the day < min_samples_per_hour, invalidate whole row
    alive_sensor = valid.sum(axis=1) >= min_samples_per_hour
    valid &= alive_sensor[:, None]

    if volumes_5m is not None:
        vol = np.asarray(volumes_5m, dtype=np.float64)
        if vol.shape != spd.shape:
            vol = np.broadcast_to(vol, spd.shape).copy()
        vol = np.where(valid & np.isfinite(vol) & (vol > 0.0), vol, 0.0)
    else:
        vol = np.where(valid, 1.0, 0.0)

    # Reshape into [N_sensors, n_hours, 12]
    spd_h = spd.reshape(n_sensors, n_hours, 12)
    val_h = valid.reshape(n_sensors, n_hours, 12)
    vol_h = vol.reshape(n_sensors, n_hours, 12)

    sample_cnt = val_h.sum(axis=2).astype(np.int16)
    hr_vol = vol_h.sum(axis=2)

    # Weights for space-mean (harmonic) speed: use vehicle volume if > 0 in that interval, else 1.0
    w = np.where(val_h, np.where(vol_h > 0.0, vol_h, 1.0), 0.0)
    safe_spd = np.where(val_h, spd_h, 1.0)
    w_sum = w.sum(axis=2)
    pace_sum = (w / safe_spd).sum(axis=2)

    enough = (sample_cnt >= min_samples_per_hour) & (w_sum > 0.0) & (pace_sum > 0.0)
    hr_speed = np.full((n_sensors, n_hours), np.nan, dtype=np.float64)
    hr_speed[enough] = w_sum[enough] / pace_sum[enough]
    hr_vol_out = np.where(enough, hr_vol, 0.0)

    return hr_speed, sample_cnt, hr_vol_out


def localize_wsdot_day_hours(day_date: dt.date, hours: Iterable[int]) -> Dict[int, pd.Timestamp]:
    """
    Convert (date, hour 0..23) of a daily WSDOT file into timezone-aware America/Los_Angeles timestamps.
    - On Spring Forward (e.g. 2024-03-10), hour 2 does not exist -> omitted cleanly!
    - On Fall Back (e.g. 2024-11-03), hour 1 is localized unambiguously to standard time (fold=1, PST)
      for fixed 24-hour daily matrices.
    """
    mapping: Dict[int, pd.Timestamp] = {}
    for h in hours:
        naive = pd.Timestamp(year=day_date.year, month=day_date.month, day=day_date.day, hour=int(h))
        try:
            ts = naive.tz_localize(SEATTLE_TZ, ambiguous=False, nonexistent="raise")
            mapping[int(h)] = ts
        except Exception:
            # NonExistentTimeError on Spring Forward hour 02:00 -> skip nonexistent clock hour
            continue
    return mapping


def parse_dat_bytes_to_cabinet_hourly(
    data: bytes,
    day_date: dt.date,
    cabinet_to_cell: Dict[str, int],
) -> pd.DataFrame:
    """Parse a full WSDOT .DAT byte buffer into hourly cabinet speed rows."""
    hdr = parse_dat_header(data)
    if len(data) != hdr["file_size"]:
        raise ValueError(f"Corrupted/truncated DAT buffer: got {len(data)} bytes, header expects {hdr['file_size']}")

    n_names = hdr["num_names"]
    n_cols = hdr["num_cols"]
    name_start = hdr["header_size"]

    trap_cabinets: List[str] = []
    trap_offsets: List[int] = []

    for i in range(n_names):
        rec = data[name_start + i * 27 : name_start + (i + 1) * 27]
        rtype, col_bytes, off = struct.unpack("<HHI", rec[19:27])
        if rtype != 100 or col_bytes != 7:
            continue
        raw_name = rec[:19].split(b"\x00", 1)[0].decode("ascii", errors="replace")
        cab = raw_name.split(":", 1)[0].lower()
        if cab not in cabinet_to_cell:
            continue
        # Only mainline / HOV / reversible freeway speed traps (_M, _R, AM, MM — skip exit/on ramps _X/_O)
        suffix = raw_name.split(":", 1)[1] if ":" in raw_name else ""
        if len(suffix) >= 5 and suffix[3:5] in ("_X", "_O", "HX", "HO"):
            continue
        if off + n_cols * 7 > len(data):
            raise ValueError(f"Trap {raw_name} offset out of file bounds")
        trap_cabinets.append(cab)
        trap_offsets.append(off)

    if not trap_offsets:
        return pd.DataFrame(columns=["cabinet_id", "cell_id", "timestamp_local", "speed_mph", "veh_count", "n_traps"])

    n_traps = len(trap_offsets)
    raw_3d = np.empty((n_traps, n_cols, 7), dtype=np.uint8)
    for idx, off in enumerate(trap_offsets):
        raw_3d[idx] = np.frombuffer(data, dtype=np.uint8, count=n_cols * 7, offset=off).reshape(n_cols, 7)

    spd_5m, flag_5m, nper_5m, vol_5m = unpack_5m_speed_trap_bytes(raw_3d)
    hr_spd, _, hr_vol = clean_5min_speeds_to_hourly(spd_5m, flag_5m, nper_5m, vol_5m)

    n_hours = hr_spd.shape[1]
    hr_to_ts = localize_wsdot_day_hours(day_date, range(min(24, n_hours)))

    rows = []
    cab_arr = np.array(trap_cabinets)
    unique_cabs = np.unique(cab_arr)

    for cab in unique_cabs:
        m = cab_arr == cab
        sub_spd = hr_spd[m]  # [k, 24]
        sub_vol = hr_vol[m]  # [k, 24]
        cid = cabinet_to_cell[cab]

        for h, ts_loc in hr_to_ts.items():
            valid_t = np.isfinite(sub_spd[:, h]) & (sub_spd[:, h] > 0.0)
            k_valid = int(valid_t.sum())
            if k_valid == 0:
                continue
            s_vals = sub_spd[valid_t, h]
            v_vals = sub_vol[valid_t, h]
            w = np.where(v_vals > 0.0, v_vals, 1.0)
            cab_spd = float(w.sum() / (w / s_vals).sum())
            rows.append((cab, cid, ts_loc, np.float32(cab_spd), int(v_vals.sum()), k_valid))

    return pd.DataFrame(rows, columns=["cabinet_id", "cell_id", "timestamp_local", "speed_mph", "veh_count", "n_traps"])


def fetch_wsdot_mileposts(cache_parquet: str = "data/phase7/cache/wsdot_mileposts.parquet") -> pd.DataFrame:
    """Download WSDOT 1-Mile LRS mileposts (StateRouteNumber, SRMP, Latitude, Longitude) and cache."""
    if cache_parquet and os.path.isfile(cache_parquet):
        return pd.read_parquet(cache_parquet)

    cnt_q = urllib.parse.urlencode({"where": "1=1", "returnCountOnly": "true", "f": "json"})
    total = int(http_get_json(f"{WSDOT_MILEPOST_URL}?{cnt_q}").get("count", 0))
    if total <= 0:
        raise RuntimeError("WSDOT MilepostValues returned 0 rows")

    page_size = 2000
    all_rows = []
    for off in range(0, total, page_size):
        q = urllib.parse.urlencode(
            {
                "where": "1=1",
                "outFields": "StateRouteNumber,SRMP,Latitude,Longitude,RelRouteType,AheadBackInd",
                "returnGeometry": "false",
                "orderByFields": "OBJECTID ASC",
                "resultOffset": off,
                "resultRecordCount": page_size,
                "f": "json",
            }
        )
        res = http_get_json(f"{WSDOT_MILEPOST_URL}?{q}", timeout=60.0)
        for feat in res.get("features", []):
            a = feat.get("attributes") or {}
            sr = str(a.get("StateRouteNumber") or "").strip()
            srmp = a.get("SRMP")
            lat = a.get("Latitude")
            lon = a.get("Longitude")
            rel = str(a.get("RelRouteType") or "").strip()
            if not sr or srmp is None or lat is None or lon is None:
                continue
            # Keep mainline routes (RelRouteType == "")
            if rel != "":
                continue
            all_rows.append(
                {
                    "sr": sr.zfill(3),
                    "srmp": float(srmp),
                    "lat": float(lat),
                    "lon": float(lon),
                }
            )

    df = (
        pd.DataFrame(all_rows)
        .groupby(["sr", "srmp"], as_index=False)
        .agg(lat=("lat", "mean"), lon=("lon", "mean"))
        .sort_values(["sr", "srmp"])
        .reset_index(drop=True)
    )
    if cache_parquet:
        os.makedirs(os.path.dirname(os.path.abspath(cache_parquet)), exist_ok=True)
        df.to_parquet(cache_parquet, index=False)
    print(f"[download_wsdot_loops] Cached {len(df):,} WSDOT LRS mileposts -> {cache_parquet}")
    return df


def build_cabinet_cell_lookup(
    sample_dat_bytes: bytes,
    mileposts_df: pd.DataFrame,
    grid: Optional[WeatherGridPy] = None,
) -> Tuple[Dict[str, int], pd.DataFrame]:
    """Map every `RRResMMMMM` cabinet in WSDOT .DAT to `(lat, lon, cell_id)` via linear SRMP interpolation."""
    grid = grid or WeatherGridPy.build()
    hdr = parse_dat_header(sample_dat_bytes)
    n_names = hdr["num_names"]
    name_start = hdr["header_size"]

    cabs = set()
    for i in range(n_names):
        rec = sample_dat_bytes[name_start + i * 27 : name_start + (i + 1) * 27]
        raw_name = rec[:19].split(b"\x00", 1)[0].decode("ascii", errors="replace")
        cabs.add(raw_name.split(":", 1)[0].lower())

    sr_groups = {sr: grp for sr, grp in mileposts_df.groupby("sr")}
    cab_rows = []
    for cab in sorted(cabs):
        m = CABINET_RE.match(cab)
        if not m:
            continue
        sr = m.group(1)
        mp = int(m.group(2)) / 100.0
        grp = sr_groups.get(sr)
        if grp is None or grp.empty:
            continue
        srmps = grp["srmp"].to_numpy(dtype=np.float64)
        lats = grp["lat"].to_numpy(dtype=np.float64)
        lons = grp["lon"].to_numpy(dtype=np.float64)
        # Skip wildly out-of-range milepost (> 5 miles beyond route endpoints)
        if mp < srmps[0] - 5.0 or mp > srmps[-1] + 5.0:
            continue
        lat = float(np.interp(mp, srmps, lats))
        lon = float(np.interp(mp, srmps, lons))
        if not grid.in_bounds(lat, lon):
            continue
        cid = grid.get_cell_id(lat, lon)
        cab_rows.append({"cabinet_id": cab, "sr": sr, "milepost": mp, "lat": lat, "lon": lon, "cell_id": cid})

    cab_df = pd.DataFrame(cab_rows)
    lookup = dict(zip(cab_df["cabinet_id"].tolist(), cab_df["cell_id"].tolist()))
    return lookup, cab_df


def download_dat_file_parallel_ranges(
    url: str,
    dest_path: str,
    n_ranges: int = 16,
    timeout: float = 45.0,
    max_retries: int = 4,
) -> bytes:
    """
    Download a ~15 MB WSDOT .DAT file to `dest_path` using parallel HTTP Range requests
    to overcome per-socket BDP throttling (~0.07 MB/s -> ~1.6+ MB/s per file),
    verifying exact Content-Length and NG.1 header `File Size`.
    """
    os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
    part_path = f"{dest_path}.part"

    last_err: Optional[Exception] = None
    for attempt in range(max_retries):
        try:
            req_h = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req_h, timeout=timeout) as r:
                cl_str = r.headers.get("Content-Length")
                accept_ranges = (r.headers.get("Accept-Ranges") or "").lower()
                total_len = int(cl_str) if cl_str else 0

            if total_len <= 512 or "bytes" not in accept_ranges or n_ranges <= 1:
                raw, _ = http_get_bytes(url, timeout=max(timeout, 120.0), max_retries=2)
            else:
                step = (total_len + n_ranges - 1) // n_ranges
                ranges = [(i, i * step, min(total_len - 1, (i + 1) * step - 1)) for i in range(n_ranges)]

                def _get_chunk(rng: Tuple[int, int, int]) -> Tuple[int, bytes]:
                    idx, s_b, e_b = rng
                    chunk, _ = http_get_bytes(
                        url,
                        headers={"Range": f"bytes={s_b}-{e_b}"},
                        timeout=timeout,
                        max_retries=3,
                        backoff_base=1.5,
                    )
                    expected = e_b - s_b + 1
                    if len(chunk) != expected:
                        raise IOError(f"Range {s_b}-{e_b} returned {len(chunk)} != {expected} bytes")
                    return idx, chunk

                with concurrent.futures.ThreadPoolExecutor(max_workers=n_ranges) as pool:
                    chunks = sorted(pool.map(_get_chunk, ranges), key=lambda x: x[0])
                raw = b"".join(c[1] for c in chunks)

            hdr = parse_dat_header(raw)
            if len(raw) != hdr["file_size"]:
                raise IOError(f"Size mismatch: got {len(raw)} vs header {hdr['file_size']}")

            with open(part_path, "wb") as f:
                f.write(raw)
            os.replace(part_path, dest_path)
            return raw
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise FileNotFoundError(f"404 Not Found: {url}") from e
            last_err = e
        except Exception as e:
            last_err = e
        finally:
            if os.path.exists(part_path):
                try:
                    os.remove(part_path)
                except OSError:
                    pass
        if attempt < max_retries - 1:
            time.sleep(2.0 * (attempt + 1))

    raise RuntimeError(f"Failed to download valid DAT from {url}: {last_err}")


def is_valid_daily_checkpoint(parquet_path: str) -> bool:
    """Verify a daily checkpoint Parquet file exists and is non-corrupted."""
    if not os.path.isfile(parquet_path) or os.path.getsize(parquet_path) < 100:
        return False
    try:
        meta = pq.read_metadata(parquet_path)
        return meta.num_columns >= 5
    except Exception:
        return False


def compute_measured_alpha_from_cabinets(
    cab_hourly_df: pd.DataFrame,
    dry_timestamps_by_cell: Optional[set] = None,
) -> pd.DataFrame:
    """
    Compute free-flow speed per cabinet (typical nighttime 00:00..04:00 speed, preferring dry nights)
    and aggregate `alpha = clip(V_free / V_actual, 0.5, 5.0)` to `(cell_id, timestamp_local)`.
    """
    if cab_hourly_df.empty:
        return pd.DataFrame(columns=["cell_id", "road_class", "timestamp_local", "alpha", "label_source"])

    df = cab_hourly_df.copy()
    hours = df["timestamp_local"].dt.hour
    is_night = (hours >= 0) & (hours <= 4)

    if dry_timestamps_by_cell:
        keys = pd.Series(list(zip(df["cell_id"].tolist(), df["timestamp_local"].tolist())), index=df.index)
        is_dry_night = is_night & keys.isin(dry_timestamps_by_cell)
    else:
        is_dry_night = is_night

    # Per-cabinet free-flow speed: median of nighttime (00:00-04:00) dry hours (fallback: all nighttime, then p85 all hours)
    ff_dry = df.loc[is_dry_night].groupby("cabinet_id")["speed_mph"].quantile(0.75)
    ff_night = df.loc[is_night].groupby("cabinet_id")["speed_mph"].quantile(0.75)
    ff_all = df.groupby("cabinet_id")["speed_mph"].quantile(0.85)

    cab_ff = ff_all.copy()
    cab_ff.update(ff_night)
    cab_ff.update(ff_dry)
    # Guard against 0/NaN free-flow
    cab_ff = cab_ff.where(cab_ff > 5.0, np.nan)

    df["free_flow_mph"] = df["cabinet_id"].map(cab_ff)
    df = df.dropna(subset=["free_flow_mph", "speed_mph"]).copy()
    df = df[(df["free_flow_mph"] > 0.0) & (df["speed_mph"] > 0.0)].copy()

    df["alpha_cab"] = np.clip(df["free_flow_mph"] / df["speed_mph"], 0.5, 5.0)
    df["w"] = np.maximum(df["veh_count"].to_numpy(dtype=np.float64), 10.0)
    df["wa"] = df["alpha_cab"] * df["w"]

    agg = df.groupby(["cell_id", "timestamp_local"], as_index=False).agg(
        wa_sum=("wa", "sum"),
        w_sum=("w", "sum"),
    )
    agg["alpha"] = np.clip(agg["wa_sum"] / agg["w_sum"], 0.5, 5.0).astype(np.float32)
    agg["road_class"] = "motorway_trunk"
    agg["label_source"] = "measured"
    return agg[["cell_id", "road_class", "timestamp_local", "alpha", "label_source"]]


def fallback_seattle_loop_2015(out_parquet: str, grid: Optional[WeatherGridPy] = None) -> pd.DataFrame:
    """
    Fallback Source B (`zhiyongc/Seattle-Loop-Data`) if WSDOT .DAT format cannot be parsed.
    """
    print("[download_wsdot_loops] Falling back to Source B: GitHub zhiyongc/Seattle-Loop-Data...")
    grid = grid or WeatherGridPy.build()
    try:
        meta_csv, _ = http_get_bytes(f"{SEATTLE_LOOP_FALLBACK_RAW}/Loop_Seattle_2015_reach_list.csv", timeout=60.0)
        spd_pkl, _ = http_get_bytes(f"{SEATTLE_LOOP_FALLBACK_RAW}/speed_matrix_2015", timeout=120.0)
    except Exception as exc:
        raise ManualDownloadRequiredError(
            source_name="Seattle-Loop-Data Fallback (Nguồn B)",
            web_url="https://github.com/zhiyongc/Seattle-Loop-Data",
            target_filename="data/raw/speed_matrix_2015",
            detail=str(exc),
        ) from exc

    meta_df = pd.read_csv(io.BytesIO(meta_csv))
    spd_mat = pickle.loads(spd_pkl, encoding="latin1")
    # Convert 2015 5-min matrix into hourly cabinet format mapped onto 2024 timestamps as emergency fallback
    vals = np.asarray(spd_mat.values, dtype=np.float64).T  # [N_loops, N_5min]
    n_days = vals.shape[1] // 288
    lat_col = next((c for c in meta_df.columns if "lat" in c.lower()), meta_df.columns[-2])
    lon_col = next((c for c in meta_df.columns if "lon" in c.lower()), meta_df.columns[-1])
    cids = grid.get_cell_ids_vec(meta_df[lat_col].to_numpy(), meta_df[lon_col].to_numpy())

    rows = []
    base_date = dt.date(2024, 1, 1)
    for d in range(min(n_days, 365)):
        day_spd, _, _ = clean_5min_speeds_to_hourly(vals[:, d * 288 : (d + 1) * 288])
        hr_map = localize_wsdot_day_hours(base_date + dt.timedelta(days=d), range(24))
        for i in range(len(cids)):
            cab = f"loop2015_{i:04d}"
            cid = int(cids[i])
            for h, ts in hr_map.items():
                if np.isfinite(day_spd[i, h]):
                    rows.append((cab, cid, ts, np.float32(day_spd[i, h]), 100, 1))
    out_df = pd.DataFrame(rows, columns=["cabinet_id", "cell_id", "timestamp_local", "speed_mph", "veh_count", "n_traps"])
    os.makedirs(os.path.dirname(os.path.abspath(out_parquet)), exist_ok=True)
    out_df.to_parquet(out_parquet, index=False)
    return out_df


def download_and_aggregate_wsdot(
    start_date: str = "2024-01-01",
    end_date: str = "2025-12-31",
    daily_dir: str = "data/phase7/wsdot_daily",
    tmp_dir: str = "data/phase7/tmp_wsdot",
    out_parquet: str = "data/phase7/wsdot_cabinets_hourly.parquet",
    day_workers: int = 3,
    ranges_per_file: int = 16,
) -> pd.DataFrame:
    """
    Stream-download, clean, aggregate by hour, and delete raw .DAT files across `start_date..end_date`.
    Resumes cleanly from `daily_dir/YYYYMMDD.parquet`.
    """
    os.makedirs(daily_dir, exist_ok=True)
    os.makedirs(tmp_dir, exist_ok=True)
    cache_dir = os.path.join(os.path.dirname(os.path.abspath(out_parquet)), "cache")
    os.makedirs(cache_dir, exist_ok=True)

    d_start = dt.date.fromisoformat(start_date)
    d_end = dt.date.fromisoformat(end_date)
    all_days: List[dt.date] = []
    cur = d_start
    while cur <= d_end:
        all_days.append(cur)
        cur += dt.timedelta(days=1)

    grid = WeatherGridPy.build()
    mileposts_df = fetch_wsdot_mileposts(os.path.join(cache_dir, "wsdot_mileposts.parquet"))

    # Step 0: Probe 1 day (`d_start`) to validate .DAT format & build cabinet -> cell_id lookup
    cab_cache_parquet = os.path.join(cache_dir, "wsdot_cabinets.parquet")
    probe_day = all_days[0]
    probe_ymd = probe_day.strftime("%Y%m%d")
    probe_url = f"{WSDOT_5MIN_BASE}/DATA{probe_day.year}/{probe_ymd}.DAT"
    probe_dat_path = os.path.join(tmp_dir, f"{probe_ymd}.DAT")

    try:
        if os.path.isfile(cab_cache_parquet):
            cab_df = pd.read_parquet(cab_cache_parquet)
            # cell_id luôn được tính lại từ lat/lon theo lưới hiện hành (cache cũ có thể lưu cell_id của lưới khác)
            in_b = np.array([grid.in_bounds(la, lo) for la, lo in zip(cab_df["lat"], cab_df["lon"])], dtype=bool)
            cab_df = cab_df.loc[in_b].reset_index(drop=True)
            new_cells = grid.get_cell_ids_vec(cab_df["lat"].to_numpy(), cab_df["lon"].to_numpy())
            if not np.array_equal(cab_df["cell_id"].to_numpy(dtype=np.int64), new_cells.astype(np.int64)):
                cab_df["cell_id"] = new_cells
                cab_df.to_parquet(cab_cache_parquet, index=False)
                print(f"[download_wsdot_loops] Re-keyed {len(cab_df)} cabinets to current WeatherGrid ({grid.num_cells()} cells).")
            cabinet_to_cell = dict(zip(cab_df["cabinet_id"].tolist(), cab_df["cell_id"].tolist()))
            # Still verify 512-byte header online if day 0 isn't already checkpointed
            probe_ckpt = os.path.join(daily_dir, f"{probe_ymd}.parquet")
            if not is_valid_daily_checkpoint(probe_ckpt):
                hdr_bytes, _ = http_get_bytes(probe_url, headers={"Range": "bytes=0-511"}, timeout=30.0)
                parse_dat_header(hdr_bytes)
        else:
            print(f"[download_wsdot_loops] Step 0 Probe: downloading {probe_url} ...")
            try:
                probe_raw = download_dat_file_parallel_ranges(
                    probe_url, probe_dat_path, n_ranges=ranges_per_file
                )
                cabinet_to_cell, cab_df = build_cabinet_cell_lookup(probe_raw, mileposts_df, grid)
                if not cabinet_to_cell:
                    raise RuntimeError("0 cabinets matched WSDOT mileposts")
                cab_df.to_parquet(cab_cache_parquet, index=False)
                day0_df = parse_dat_bytes_to_cabinet_hourly(probe_raw, probe_day, cabinet_to_cell)
                if day0_df.empty:
                    raise RuntimeError("Probe day produced 0 valid hourly speed rows")
                day0_ckpt = os.path.join(daily_dir, f"{probe_ymd}.parquet")
                tmp_pq = f"{day0_ckpt}.tmp"
                day0_df.to_parquet(tmp_pq, index=False)
                os.replace(tmp_pq, day0_ckpt)
                print(
                    f"[download_wsdot_loops] Probe OK! {len(cabinet_to_cell)} cabinets across "
                    f"{cab_df['cell_id'].nunique()} grid cells; {probe_ymd} -> {len(day0_df):,} cabinet-hours."
                )
            finally:
                if os.path.exists(probe_dat_path):
                    os.remove(probe_dat_path)
    except Exception as probe_exc:
        print(f"[download_wsdot_loops] WARNING: WSDOT .DAT probe failed ({probe_exc}). Switching to Fallback B...")
        return fallback_seattle_loop_2015(out_parquet, grid)

    # Filter remaining missing days (resumable!)
    todo_days = [
        d for d in all_days if not is_valid_daily_checkpoint(os.path.join(daily_dir, f"{d.strftime('%Y%m%d')}.parquet"))
    ]
    done_initial = len(all_days) - len(todo_days)
    print(
        f"[download_wsdot_loops] Total days: {len(all_days)} | Already checkpointed: {done_initial} | Remaining: {len(todo_days)}"
    )

    def _process_one_day(d: dt.date) -> Tuple[str, int, str]:
        ymd = d.strftime("%Y%m%d")
        ckpt = os.path.join(daily_dir, f"{ymd}.parquet")
        if is_valid_daily_checkpoint(ckpt):
            return (ymd, -1, "cached")
        url = f"{WSDOT_5MIN_BASE}/DATA{d.year}/{ymd}.DAT"
        dat_path = os.path.join(tmp_dir, f"{ymd}.DAT")
        try:
            raw = download_dat_file_parallel_ranges(url, dat_path, n_ranges=ranges_per_file)
            df_day = parse_dat_bytes_to_cabinet_hourly(raw, d, cabinet_to_cell)
            del raw
            tmp_pq = f"{ckpt}.tmp.{os.getpid()}"
            df_day.to_parquet(tmp_pq, index=False)
            os.replace(tmp_pq, ckpt)
            return (ymd, len(df_day), "ok")
        except FileNotFoundError:
            # Rare missing day on WSDOT server -> write empty valid checkpoint so we don't re-request 404 forever
            empty_df = pd.DataFrame(
                columns=["cabinet_id", "cell_id", "timestamp_local", "speed_mph", "veh_count", "n_traps"]
            )
            empty_df["cell_id"] = empty_df["cell_id"].astype(np.int32)
            empty_df["speed_mph"] = empty_df["speed_mph"].astype(np.float32)
            empty_df["veh_count"] = empty_df["veh_count"].astype(np.int32)
            empty_df["n_traps"] = empty_df["n_traps"].astype(np.int32)
            empty_df.to_parquet(ckpt, index=False)
            return (ymd, 0, "missing_404")
        finally:
            if os.path.exists(dat_path):
                try:
                    os.remove(dat_path)
                except OSError:
                    pass

    if todo_days:
        t0 = time.time()
        completed = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, day_workers)) as pool:
            futs = {pool.submit(_process_one_day, d): d for d in todo_days}
            for fut in concurrent.futures.as_completed(futs):
                d = futs[fut]
                ymd, nrows, status = fut.result()
                completed += 1
                if completed == 1 or completed % 10 == 0 or completed == len(todo_days):
                    elapsed = time.time() - t0
                    rate = completed / max(elapsed, 0.1)
                    eta_min = (len(todo_days) - completed) / max(rate, 1e-6) / 60.0
                    print(
                        f"[download_wsdot_loops] [{completed}/{len(todo_days)}] {ymd}: {status} ({nrows} rows) | "
                        f"rate={rate * 60:.1f} days/min | ETA={eta_min:.1f} min",
                        flush=True,
                    )

    # Concatenate all daily checkpoints cleanly
    daily_files = sorted(
        os.path.join(daily_dir, f"{d.strftime('%Y%m%d')}.parquet")
        for d in all_days
        if is_valid_daily_checkpoint(os.path.join(daily_dir, f"{d.strftime('%Y%m%d')}.parquet"))
    )
    parts = [pd.read_parquet(p) for p in daily_files]
    parts = [p for p in parts if not p.empty]
    full_df = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(
        columns=["cabinet_id", "cell_id", "timestamp_local", "speed_mph", "veh_count", "n_traps"]
    )
    if not full_df.empty:
        # Checkpoint theo ngày có thể được ghi với lưới cũ -> luôn gán lại cell_id theo tủ cảm biến
        full_df["cell_id"] = full_df["cabinet_id"].map(cabinet_to_cell)
        full_df = full_df.dropna(subset=["cell_id"]).reset_index(drop=True)
        full_df["cell_id"] = full_df["cell_id"].astype(np.int32)
    os.makedirs(os.path.dirname(os.path.abspath(out_parquet)), exist_ok=True)
    full_df.to_parquet(out_parquet, index=False)
    print(
        f"[download_wsdot_loops] Saved {len(full_df):,} cabinet-hour rows across "
        f"{full_df['cell_id'].nunique()} cells -> {out_parquet}"
    )
    return full_df


def main() -> None:
    parser = argparse.ArgumentParser(description="Stream-download & aggregate WSDOT 5-min loop speeds (2024-2025)")
    parser.add_argument("--start-date", default="2024-01-01")
    parser.add_argument("--end-date", default="2025-12-31")
    parser.add_argument("--daily-dir", default="data/phase7/wsdot_daily")
    parser.add_argument("--tmp-dir", default="data/phase7/tmp_wsdot")
    parser.add_argument("--out", default="data/phase7/wsdot_cabinets_hourly.parquet")
    parser.add_argument("--day-workers", type=int, default=3)
    parser.add_argument("--ranges", type=int, default=16)
    args = parser.parse_args()
    download_and_aggregate_wsdot(
        start_date=args.start_date,
        end_date=args.end_date,
        daily_dir=args.daily_dir,
        tmp_dir=args.tmp_dir,
        out_parquet=args.out,
        day_workers=args.day_workers,
        ranges_per_file=args.ranges,
    )


if __name__ == "__main__":
    main()
