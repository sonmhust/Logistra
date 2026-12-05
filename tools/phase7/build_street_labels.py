#!/usr/bin/env python3
"""
Phase 7 Stage 1 — Bước D + E: Tạo nhãn `count_based` cho đường phố ngoài cao tốc
(`primary_secondary`, `tertiary_residential`, `other`) từ:
- Nguồn D: Số xe đếm theo giờ thật của Seattle SDOT (`data/raw/seattle/*.csv`)
- Nguồn E: Lớp bản đồ phố Seattle (`Seattle_Streets_1` FeatureServer — nối bằng `COMPKEY`)
- Công thức độ trễ theo lưu lượng BPR (Bureau of Public Roads / HCM) + hệ số mưa/tuyết FHWA
  (`config/phase7_literature_factors.yaml`).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import math
import os
import sys
import urllib.parse
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import holidays
import numpy as np
import pandas as pd

if __package__ in (None, ""):
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from tools.phase7.common import (
    ALPHA_MAX,
    ALPHA_MIN,
    ManualDownloadRequiredError,
    SEATTLE_TZ,
    UTC_TZ,
    WeatherGridPy,
    http_get_json,
    load_literature_factors,
)

SEATTLE_STREETS_QUERY_URL = (
    "https://services.arcgis.com/ZOyb2t4B0UYuYNYH/arcgis/rest/services/"
    "Seattle_Streets_1/FeatureServer/0/query"
)


def classify_sdot_street(artclass: Optional[float | int], streettype: Optional[str]) -> str:
    """Map SDOT (ARTCLASS, STREETTYPE) -> Phase 5/7 canonical road_class."""
    if artclass is not None and not (isinstance(artclass, float) and math.isnan(artclass)):
        ac = int(artclass)
        if ac in (4, 5):
            return "motorway_trunk"
        if ac in (1, 2, 9):
            return "primary_secondary"
        if ac == 3:
            return "tertiary_residential"
    st = (streettype or "").strip().lower()
    if "neighborhood" in st or "residential" in st:
        return "tertiary_residential"
    return "other"


def _extract_polyline_midpoint(paths: list) -> Tuple[float, float]:
    """Extract (lat, lon) midpoint from GeoJSON/Esri paths [[[lon, lat], ...], ...]."""
    pts = [pt for path in (paths or []) for pt in (path or []) if len(pt) >= 2]
    if not pts:
        return (math.nan, math.nan)
    mid = len(pts) // 2
    if len(pts) >= 2 and mid > 0:
        lon = 0.5 * (float(pts[mid - 1][0]) + float(pts[mid][0]))
        lat = 0.5 * (float(pts[mid - 1][1]) + float(pts[mid][1]))
        return (lat, lon)
    return (float(pts[0][1]), float(pts[0][0]))


def fetch_seattle_streets(cache_parquet: str = "data/phase7/cache/seattle_streets.parquet") -> pd.DataFrame:
    """Download Seattle_Streets_1 (COMPKEY, ARTCLASS, STREETTYPE, midpoint lat/lon) and cache to Parquet."""
    if cache_parquet and os.path.isfile(cache_parquet):
        return pd.read_parquet(cache_parquet)

    try:
        cnt_q = urllib.parse.urlencode({"where": "COMPKEY IS NOT NULL", "returnCountOnly": "true", "f": "json"})
        total_cnt = int(http_get_json(f"{SEATTLE_STREETS_QUERY_URL}?{cnt_q}").get("count", 0))
        if total_cnt <= 0:
            raise RuntimeError("Seattle_Streets_1 returned count=0")

        page_size = 2000
        offsets = list(range(0, total_cnt, page_size))

        def _fetch_page(off: int) -> List[dict]:
            q = urllib.parse.urlencode(
                {
                    "where": "COMPKEY IS NOT NULL",
                    "outFields": "COMPKEY,ARTCLASS,ARTDESCRIPT,STREETTYPE,SPEEDLIMIT,SURFACEWIDTH",
                    "returnGeometry": "true",
                    "outSR": "4326",
                    "orderByFields": "OBJECTID ASC",
                    "resultOffset": off,
                    "resultRecordCount": page_size,
                    "f": "json",
                }
            )
            res = http_get_json(f"{SEATTLE_STREETS_QUERY_URL}?{q}", timeout=60.0)
            if "error" in res:
                raise RuntimeError(str(res["error"]))
            rows = []
            for feat in res.get("features", []):
                att = feat.get("attributes") or {}
                ck = att.get("COMPKEY")
                if ck is None:
                    continue
                geom = feat.get("geometry") or {}
                lat, lon = _extract_polyline_midpoint(geom.get("paths") or [])
                if not (math.isfinite(lat) and math.isfinite(lon)):
                    continue
                ac = att.get("ARTCLASS")
                st = att.get("STREETTYPE")
                rows.append(
                    {
                        "compkey": int(ck),
                        "artclass": int(ac) if ac is not None else 0,
                        "streettype": str(st) if st is not None else "",
                        "speedlimit": float(att["SPEEDLIMIT"]) if att.get("SPEEDLIMIT") is not None else math.nan,
                        "surfacewidth": float(att["SURFACEWIDTH"]) if att.get("SURFACEWIDTH") is not None else math.nan,
                        "lat": lat,
                        "lon": lon,
                        "road_class": classify_sdot_street(ac, st),
                    }
                )
            return rows

        all_rows: List[dict] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            for page_rows in pool.map(_fetch_page, offsets):
                all_rows.extend(page_rows)

        df = pd.DataFrame(all_rows).drop_duplicates(subset=["compkey"], keep="first").reset_index(drop=True)
    except Exception as exc:
        raise ManualDownloadRequiredError(
            source_name="Seattle Street Network GIS (Nguồn E)",
            web_url="https://data-seattlecitygis.opendata.arcgis.com/datasets/SeattleCityGIS::seattle-streets",
            target_filename=cache_parquet,
            detail=str(exc),
        ) from exc

    if cache_parquet:
        os.makedirs(os.path.dirname(os.path.abspath(cache_parquet)), exist_ok=True)
        df.to_parquet(cache_parquet, index=False)
    print(f"[build_street_labels] Cached {len(df):,} Seattle street segments -> {cache_parquet}")
    return df


def _clean_num_series(s: pd.Series) -> pd.Series:
    if pd.api.types.is_numeric_dtype(s):
        return pd.to_numeric(s, errors="coerce")
    return pd.to_numeric(s.astype(str).str.replace(",", "", regex=False).str.strip(), errors="coerce")


def compute_station_bpr_profiles(
    studies_df: pd.DataFrame,
    bins_df: pd.DataFrame,
    streets_df: pd.DataFrame,
    factors_cfg: dict,
    grid: Optional[WeatherGridPy] = None,
) -> Tuple[pd.DataFrame, pd.DataFrame, dict]:
    """
    Join SDOT traffic count studies + hourly bins with Seattle Streets on COMPKEY,
    compute BPR congestion alpha per (study, weekday, hour), and return:
      1) exact_2024_2025_df: exact (cell_id, road_class, date_str, hour, alpha_bpr) measured in 2024-2025
      2) profile_df: empirical (cell_id, road_class, day_of_week, is_holiday, hour, alpha_bpr)
      3) stats: matching & cleaning summary dict
    """
    grid = grid or WeatherGridPy.build()
    bpr_cfg = factors_cfg["bpr_parameters"]
    min_alpha = float(factors_cfg["alpha_bounds"]["min_alpha"])
    max_alpha = float(factors_cfg["alpha_bounds"]["max_alpha"])

    st = studies_df.copy()
    st["study_id"] = _clean_num_series(st["STUDY_ID"])
    st["compkey"] = _clean_num_series(st["COMPKEY"])
    st["dir_id"] = _clean_num_series(st["TRAFFIC_FLOW_DIR_ID"]).fillna(0).astype(int)
    st = st.dropna(subset=["study_id", "compkey"]).copy()
    st["study_id"] = st["study_id"].astype(np.int64)
    st["compkey"] = st["compkey"].astype(np.int64)
    st["start_dt"] = pd.to_datetime(st["START_DATE"], format="%Y %b %d %I:%M:%S %p", errors="coerce")
    st["end_dt"] = pd.to_datetime(st["END_DATE"], format="%Y %b %d %I:%M:%S %p", errors="coerce")

    total_studies = len(st)
    streets_clean = streets_df[["compkey", "lat", "lon", "road_class"]].drop_duplicates(subset=["compkey"])
    st_matched = st.merge(streets_clean, on="compkey", how="inner")
    matched_studies = len(st_matched)
    unmatched_studies = total_studies - matched_studies

    # Exclude motorway_trunk (covered by measured WSDOT speed traps)
    st_matched = st_matched[st_matched["road_class"].isin(["primary_secondary", "tertiary_residential", "other"])].copy()
    if st_matched.empty:
        empty_exact = pd.DataFrame(columns=["cell_id", "road_class", "date_local", "hour", "alpha_bpr"])
        empty_prof = pd.DataFrame(columns=["cell_id", "road_class", "day_of_week", "is_holiday", "hour", "alpha_bpr"])
        return empty_exact, empty_prof, {
            "total_studies": total_studies,
            "matched_studies": matched_studies,
            "unmatched_studies": unmatched_studies,
            "non_freeway_studies": 0,
        }

    st_matched["cell_id"] = grid.get_cell_ids_vec(st_matched["lat"].to_numpy(), st_matched["lon"].to_numpy())

    bn = bins_df.copy()
    bn["study_id"] = _clean_num_series(bn["STUDY_ID"])
    bn["sdot_weekday"] = _clean_num_series(bn["WEEKDAY"])
    bn = bn.dropna(subset=["study_id", "sdot_weekday"]).copy()
    bn["study_id"] = bn["study_id"].astype(np.int64)
    bn["sdot_weekday"] = bn["sdot_weekday"].astype(int)
    bn = bn[(bn["sdot_weekday"] >= 1) & (bn["sdot_weekday"] <= 7)].copy()

    hr_cols = [f"HR{i:02d}_TOTAL" for i in range(1, 25)]
    for hc in hr_cols:
        bn[hc] = _clean_num_series(bn[hc])

    # Keep only bins matching our non-freeway matched studies
    merged = bn.merge(
        st_matched[["study_id", "compkey", "dir_id", "cell_id", "road_class", "start_dt", "end_dt"]],
        on="study_id",
        how="inner",
    )
    if merged.empty:
        empty_exact = pd.DataFrame(columns=["cell_id", "road_class", "date_local", "hour", "alpha_bpr"])
        empty_prof = pd.DataFrame(columns=["cell_id", "road_class", "day_of_week", "is_holiday", "hour", "alpha_bpr"])
        return empty_exact, empty_prof, {
            "total_studies": total_studies,
            "matched_studies": matched_studies,
            "unmatched_studies": unmatched_studies,
            "non_freeway_studies": len(st_matched),
        }

    vols = merged[hr_cols].to_numpy(dtype=np.float64)
    # Invalid negative counts -> NaN; drop rows where >4 hours are missing or all zeros
    vols[vols < 0.0] = np.nan
    valid_row = (np.isnan(vols).sum(axis=1) <= 4) & (np.nanmax(np.nan_to_num(vols, nan=0.0), axis=1) > 0.0)
    merged = merged.loc[valid_row].reset_index(drop=True)
    vols = vols[valid_row]
    # Fill isolated missing hour within an active day by 0.0
    vols = np.nan_to_num(vols, nan=0.0)

    # Compute per-(compkey, dir_id) capacity C_station and night free-flow baseline V_night
    station_key = merged["compkey"].to_numpy() * 100 + merged["dir_id"].to_numpy()
    rc_arr = merged["road_class"].to_numpy()

    a_arr = np.empty(len(merged), dtype=np.float64)
    b_arr = np.empty(len(merged), dtype=np.float64)
    c_floor = np.empty(len(merged), dtype=np.float64)
    u_ratio = np.empty(len(merged), dtype=np.float64)
    for rc_name, params in bpr_cfg.items():
        m = rc_arr == rc_name
        a_arr[m] = float(params["a"])
        b_arr[m] = float(params["b"])
        c_floor[m] = float(params["default_directional_capacity_vph"])
        u_ratio[m] = float(params["p98_utilization_ratio"])

    # Group by station_key using pandas for fast p98 per station
    row_p98 = np.percentile(vols, 98, axis=1)
    row_night = np.median(vols[:, 1:5], axis=1)  # 01:00..04:00 local time
    st_grp = pd.DataFrame({"skey": station_key, "p98": row_p98, "night": row_night}).groupby("skey")
    skey_p98 = st_grp["p98"].quantile(0.90)
    skey_night = st_grp["night"].median()

    st_p98_mapped = pd.Series(station_key).map(skey_p98).to_numpy(dtype=np.float64)
    st_night_mapped = pd.Series(station_key).map(skey_night).to_numpy(dtype=np.float64)

    cap = np.maximum(c_floor, st_p98_mapped / np.maximum(u_ratio, 0.1))
    base_mult = 1.0 + a_arr * np.power(np.clip(st_night_mapped / cap, 0.0, 1.5), b_arr)
    # Compute BPR alpha [N_rows, 24]: relative to nighttime free-flow baseline, clipped to [min_alpha, max_alpha]
    vc_ratio = np.clip(vols / cap[:, None], 0.0, 2.2)
    raw_mult = 1.0 + a_arr[:, None] * np.power(vc_ratio, b_arr[:, None])
    alpha_mat = np.clip(raw_mult / base_mult[:, None], max(1.0, min_alpha), max_alpha)

    # Convert SDOT WEEKDAY (1=Sun, 2=Mon, ..., 7=Sat) -> Python day_of_week (0=Mon .. 6=Sun)
    sdot_wd = merged["sdot_weekday"].to_numpy()
    py_dow = np.where(sdot_wd == 1, 6, sdot_wd - 2).astype(np.int8)
    is_hol = (merged["HOLIDAY_YN"].astype(str).str.upper().str.strip() == "Y").astype(np.int8).to_numpy()
    study_year = merged["start_dt"].dt.year.fillna(0).astype(int).to_numpy()

    # Build long table efficiently for aggregation
    n_r = len(merged)
    hours_grid = np.tile(np.arange(24, dtype=np.int8), n_r)
    long_df = pd.DataFrame(
        {
            "cell_id": np.repeat(merged["cell_id"].to_numpy(dtype=np.int32), 24),
            "road_class": np.repeat(rc_arr, 24),
            "day_of_week": np.repeat(py_dow, 24),
            "is_holiday": np.repeat(is_hol, 24),
            "year": np.repeat(study_year, 24),
            "hour": hours_grid,
            "alpha_bpr": alpha_mat.reshape(-1).astype(np.float32),
            "vol_weight": np.maximum(vols.reshape(-1), 1.0).astype(np.float32),
        }
    )

    # Prefer recent studies (2018+) per (cell_id, road_class) when available, else all years
    recent_mask = long_df["year"] >= 2018
    recent_pairs = set(
        zip(long_df.loc[recent_mask, "cell_id"].tolist(), long_df.loc[recent_mask, "road_class"].tolist())
    )
    keep_for_prof = recent_mask | (
        ~pd.Series(list(zip(long_df["cell_id"], long_df["road_class"]))).isin(recent_pairs).to_numpy()
    )
    prof_src = long_df.loc[keep_for_prof].copy()
    prof_src["wa"] = prof_src["alpha_bpr"] * prof_src["vol_weight"]

    prof_grp = (
        prof_src.groupby(["cell_id", "road_class", "day_of_week", "is_holiday", "hour"], as_index=False)
        .agg(wa_sum=("wa", "sum"), w_sum=("vol_weight", "sum"))
    )
    prof_grp["alpha_bpr"] = (prof_grp["wa_sum"] / prof_grp["w_sum"]).astype(np.float32)
    profile_df = prof_grp[["cell_id", "road_class", "day_of_week", "is_holiday", "hour", "alpha_bpr"]]

    # Also extract exact calendar dates for studies overlapping 2024-01-01..2025-12-31
    m_2425 = (
        merged["start_dt"].notna()
        & merged["end_dt"].notna()
        & (merged["end_dt"] >= pd.Timestamp("2024-01-01"))
        & (merged["start_dt"] <= pd.Timestamp("2025-12-31 23:59:59"))
    )
    exact_rows = []
    if m_2425.any():
        sub = merged.loc[m_2425].reset_index(drop=True)
        sub_alpha = alpha_mat[m_2425.to_numpy()]
        sub_vols = vols[m_2425.to_numpy()]
        sub_dow = py_dow[m_2425.to_numpy()]
        for idx in range(len(sub)):
            s_d = max(sub.loc[idx, "start_dt"].normalize(), pd.Timestamp("2024-01-01"))
            e_d = min(sub.loc[idx, "end_dt"].normalize(), pd.Timestamp("2025-12-31"))
            if s_d > e_d:
                continue
            target_dow = int(sub_dow[idx])
            dates = pd.date_range(s_d, e_d, freq="D")
            match_dates = dates[dates.day_of_week == target_dow]
            if len(match_dates) == 0:
                continue
            cid = int(sub.loc[idx, "cell_id"])
            rc = str(sub.loc[idx, "road_class"])
            for d in match_dates:
                d_str = d.strftime("%Y-%m-%d")
                for h in range(24):
                    exact_rows.append((cid, rc, d_str, h, float(sub_alpha[idx, h]), max(float(sub_vols[idx, h]), 1.0)))

    if exact_rows:
        ex_df = pd.DataFrame(exact_rows, columns=["cell_id", "road_class", "date_local", "hour", "alpha_bpr", "w"])
        ex_df["wa"] = ex_df["alpha_bpr"] * ex_df["w"]
        ex_agg = ex_df.groupby(["cell_id", "road_class", "date_local", "hour"], as_index=False).agg(
            wa_sum=("wa", "sum"), w_sum=("w", "sum")
        )
        ex_agg["alpha_bpr"] = (ex_agg["wa_sum"] / ex_agg["w_sum"]).astype(np.float32)
        exact_2024_2025_df = ex_agg[["cell_id", "road_class", "date_local", "hour", "alpha_bpr"]]
    else:
        exact_2024_2025_df = pd.DataFrame(columns=["cell_id", "road_class", "date_local", "hour", "alpha_bpr"])

    stats = {
        "total_studies": int(total_studies),
        "matched_studies": int(matched_studies),
        "unmatched_studies": int(unmatched_studies),
        "non_freeway_studies": int(len(st_matched)),
        "valid_study_weekday_rows": int(n_r),
        "active_cell_road_pairs": int(profile_df[["cell_id", "road_class"]].drop_duplicates().shape[0]),
        "exact_2024_2025_cell_hours": int(len(exact_2024_2025_df)),
    }
    return exact_2024_2025_df, profile_df, stats


def build_seattle_hourly_timeline(start_utc: str = "2024-01-01 08:00:00", end_utc: str = "2026-01-01 07:00:00") -> pd.DatetimeIndex:
    """
    Generate exact hourly timestamps in America/Los_Angeles covering 2024-01-01 00:00 PST
    through 2025-12-31 23:00 PST (automatically handling Spring Forward & Fall Back via UTC!).
    """
    utc_idx = pd.date_range(start=start_utc, end=end_utc, freq="1h", tz=UTC_TZ)
    loc_idx = utc_idx.tz_convert(SEATTLE_TZ)
    # Keep strictly years 2024 and 2025 in Seattle local time
    mask = (loc_idx.year >= 2024) & (loc_idx.year <= 2025)
    return loc_idx[mask]


def expand_street_base_2024_2025(
    exact_df: pd.DataFrame,
    profile_df: pd.DataFrame,
    timeline_local: Optional[pd.DatetimeIndex] = None,
) -> pd.DataFrame:
    """
    Expand empirical street BPR profiles across the 2024-2025 Seattle timeline,
    overriding with exact 2024-2025 study measurements wherever available.
    """
    if profile_df.empty:
        return pd.DataFrame(columns=["cell_id", "road_class", "timestamp_local", "alpha_bpr"])

    tl = timeline_local if timeline_local is not None else build_seattle_hourly_timeline()
    wa_holidays = holidays.country_holidays("US", subdiv="WA", years=sorted(set(tl.year.tolist())))

    dates_local = [ts.strftime("%Y-%m-%d") for ts in tl]
    is_hol_arr = np.array([1 if ts.date() in wa_holidays else 0 for ts in tl], dtype=np.int8)
    tl_df = pd.DataFrame(
        {
            "timestamp_local": tl,
            "date_local": dates_local,
            "day_of_week": tl.day_of_week.astype(np.int8),
            "is_holiday": is_hol_arr,
            "hour": tl.hour.astype(np.int8),
        }
    )

    # Ensure holiday fallback: if a (cell_id, road_class) didn't have a study on a holiday,
    # fall back cleanly to its Sunday (day_of_week=6, is_holiday=0) profile!
    non_hol = profile_df[profile_df["is_holiday"] == 0][
        ["cell_id", "road_class", "day_of_week", "hour", "alpha_bpr"]
    ].copy()
    sun_fallback = non_hol[non_hol["day_of_week"] == 6][["cell_id", "road_class", "hour", "alpha_bpr"]].rename(
        columns={"alpha_bpr": "alpha_sun"}
    )

    pairs = profile_df[["cell_id", "road_class"]].drop_duplicates().reset_index(drop=True)
    # Cross join pairs x timeline_local
    pairs["_k"] = 1
    tl_df["_k"] = 1
    grid_tl = pairs.merge(tl_df, on="_k").drop(columns=["_k"])

    # Join (cell_id, road_class, day_of_week, is_holiday, hour)
    grid_tl = grid_tl.merge(
        profile_df,
        on=["cell_id", "road_class", "day_of_week", "is_holiday", "hour"],
        how="left",
    )
    # Fallback 1: holiday -> Sunday profile of same (cell_id, road_class, hour)
    if grid_tl["alpha_bpr"].isna().any():
        grid_tl = grid_tl.merge(sun_fallback, on=["cell_id", "road_class", "hour"], how="left")
        grid_tl["alpha_bpr"] = grid_tl["alpha_bpr"].fillna(grid_tl["alpha_sun"])
        grid_tl = grid_tl.drop(columns=["alpha_sun"])

    # Fallback 2: any remaining missing (e.g., rare weekday gap) -> same (cell_id, road_class, hour) median, then 1.0
    if grid_tl["alpha_bpr"].isna().any():
        hr_med = non_hol.groupby(["cell_id", "road_class", "hour"], as_index=False)["alpha_bpr"].median().rename(
            columns={"alpha_bpr": "alpha_hrmed"}
        )
        grid_tl = grid_tl.merge(hr_med, on=["cell_id", "road_class", "hour"], how="left")
        grid_tl["alpha_bpr"] = grid_tl["alpha_bpr"].fillna(grid_tl["alpha_hrmed"]).fillna(1.0)
        grid_tl = grid_tl.drop(columns=["alpha_hrmed"])

    # Override with exact 2024-2025 study measurements where available
    if not exact_df.empty:
        ex = exact_df.rename(columns={"alpha_bpr": "alpha_exact"})
        grid_tl = grid_tl.merge(ex, on=["cell_id", "road_class", "date_local", "hour"], how="left")
        has_ex = grid_tl["alpha_exact"].notna()
        grid_tl.loc[has_ex, "alpha_bpr"] = grid_tl.loc[has_ex, "alpha_exact"]
        grid_tl = grid_tl.drop(columns=["alpha_exact"])

    grid_tl["alpha_bpr"] = grid_tl["alpha_bpr"].astype(np.float32)
    return grid_tl[["cell_id", "road_class", "timestamp_local", "alpha_bpr"]].reset_index(drop=True)


def apply_fhwa_weather_factors(df: pd.DataFrame, factors_cfg: Optional[dict] = None) -> pd.Series:
    """
    Given a DataFrame containing `road_class`, `alpha_bpr`, and hourly weather features,
    compute final `alpha = clip(alpha_bpr / speed_factor, 0.5, 5.0)` using FHWA factors.
    Guarantees monotonicity: heavier precipitation/snow/ice never produces a smaller multiplier.
    """
    cfg = factors_cfg or load_literature_factors()
    min_a = float(cfg["alpha_bounds"]["min_alpha"])
    max_a = float(cfg["alpha_bounds"]["max_alpha"])
    th = cfg["rain_thresholds_mm_h"]
    fhwa_tbl = cfg["fhwa_speed_factors"]
    sec = cfg["secondary_weather_penalties"]

    n = len(df)
    spd_factor = np.ones(n, dtype=np.float64)

    rc_arr = df["road_class"].to_numpy()
    rain = np.maximum(df["rain"].to_numpy(dtype=np.float64), df["precipitation"].to_numpy(dtype=np.float64))
    snow = df["snowfall"].to_numpy(dtype=np.float64)
    rain3h = df["rain_last_3h"].to_numpy(dtype=np.float64)
    icy = df["icy"].to_numpy(dtype=np.int8)
    gust = df["wind_gusts_10m"].to_numpy(dtype=np.float64)
    temp = df["temperature_2m"].to_numpy(dtype=np.float64)
    dew = df["dew_point_2m"].to_numpy(dtype=np.float64)
    rh = df["relative_humidity_2m"].to_numpy(dtype=np.float64)
    dark = df["is_dark"].to_numpy(dtype=np.int8)

    for rc_name, tbl in fhwa_tbl.items():
        m = rc_arr == rc_name
        if not np.any(m):
            continue
        f_rc = np.full(int(m.sum()), float(tbl["dry"]), dtype=np.float64)
        r_m = rain[m]
        s_m = snow[m]
        r3_m = rain3h[m]
        icy_m = icy[m]

        # Residual wet pavement when current hour is dry
        f_rc = np.where((r_m < th["light"]) & (s_m <= 0.0) & (r3_m >= 1.5), float(tbl["wet_pavement_residual"]), f_rc)

        # Rain tiers (monotonically decreasing speed_factor -> monotonically increasing alpha)
        f_rc = np.where(r_m >= th["light"], np.minimum(f_rc, float(tbl["rain_light"])), f_rc)
        f_rc = np.where(r_m >= th["moderate"], np.minimum(f_rc, float(tbl["rain_moderate"])), f_rc)
        f_rc = np.where(r_m >= th["heavy"], np.minimum(f_rc, float(tbl["rain_heavy"])), f_rc)
        f_rc = np.where(r_m >= th["extreme"], np.minimum(f_rc, float(tbl["rain_extreme"])), f_rc)

        # Snow tiers (snowfall in cm/h from Open-Meteo; >0 = light snow, >=1.0 cm/h = heavy snow)
        f_rc = np.where(s_m > 0.0, np.minimum(f_rc, float(tbl["snow_light"])), f_rc)
        f_rc = np.where(s_m >= 1.0, np.minimum(f_rc, float(tbl["snow_heavy"])), f_rc)

        # Icy road condition (temp <= 0°C + moisture)
        f_rc = np.where(icy_m == 1, np.minimum(f_rc, float(tbl["icy"])), f_rc)

        spd_factor[m] = f_rc

    # Secondary FHWA penalties (high wind gusts, dense fog, wet night visibility)
    spd_factor = np.where(
        gust >= float(sec["high_wind_gust_kmh_threshold"]),
        spd_factor * float(sec["high_wind_speed_factor"]),
        spd_factor,
    )
    is_fog = (np.abs(temp - dew) <= float(sec["fog_dewpoint_spread_c"])) & (rh >= float(sec["fog_humidity_min_pct"]))
    spd_factor = np.where(is_fog, spd_factor * float(sec["fog_speed_factor"]), spd_factor)
    is_wet_dark = (dark == 1) & ((rain >= th["light"]) | (snow > 0.0) | (icy == 1))
    spd_factor = np.where(is_wet_dark, spd_factor * float(sec["dark_wet_extra_factor"]), spd_factor)

    alpha_bpr = df["alpha_bpr"].to_numpy(dtype=np.float64)
    alpha = np.clip(alpha_bpr / np.maximum(spd_factor, 0.1), min_a, max_a)
    return pd.Series(alpha.astype(np.float32), index=df.index, name="alpha")


def build_street_labels(
    studies_csv: str = "data/raw/seattle/Traffic_Counts_by_Study_20261129.csv",
    bins_csv: str = "data/raw/seattle/Traffic_Count_Studies_by_Hour_Bins_20261129.csv",
    factors_path: str = "config/phase7_literature_factors.yaml",
    out_parquet: str = "data/phase7/street_base.parquet",
) -> pd.DataFrame:
    if not os.path.isfile(studies_csv) or not os.path.isfile(bins_csv):
        raise ManualDownloadRequiredError(
            source_name="Seattle SDOT Traffic Counts (Nguồn D)",
            web_url="https://data.seattle.gov/Transportation/Traffic-Count-Studies-by-Hour-Bins/38fv-523m",
            target_filename=f"{studies_csv} & {bins_csv}",
            detail="Missing local CSV files in data/raw/seattle",
        )

    factors_cfg = load_literature_factors(factors_path)
    cache_streets = os.path.join(os.path.dirname(os.path.abspath(out_parquet)), "cache", "seattle_streets.parquet")
    streets_df = fetch_seattle_streets(cache_parquet=cache_streets)

    print("[build_street_labels] Loading Seattle traffic counts CSVs...")
    studies_df = pd.read_csv(studies_csv, low_memory=False)
    bins_df = pd.read_csv(bins_csv, low_memory=False)

    exact_df, profile_df, stats = compute_station_bpr_profiles(studies_df, bins_df, streets_df, factors_cfg)
    print(f"[build_street_labels] Station join & BPR stats: {stats}")

    expanded_df = expand_street_base_2024_2025(exact_df, profile_df)
    os.makedirs(os.path.dirname(os.path.abspath(out_parquet)), exist_ok=True)
    expanded_df.to_parquet(out_parquet, index=False)
    print(
        f"[build_street_labels] Wrote {len(expanded_df):,} street base rows across "
        f"{expanded_df['cell_id'].nunique()} cells & classes {sorted(expanded_df['road_class'].unique().tolist())} -> {out_parquet}"
    )
    return expanded_df


def main() -> None:
    parser = argparse.ArgumentParser(description="Build count_based street congestion base labels (Sources D + E)")
    parser.add_argument("--studies-csv", default="data/raw/seattle/Traffic_Counts_by_Study_20261129.csv")
    parser.add_argument("--bins-csv", default="data/raw/seattle/Traffic_Count_Studies_by_Hour_Bins_20261129.csv")
    parser.add_argument("--factors", default="config/phase7_literature_factors.yaml")
    parser.add_argument("--out", default="data/phase7/street_base.parquet")
    args = parser.parse_args()
    build_street_labels(args.studies_csv, args.bins_csv, args.factors, args.out)


if __name__ == "__main__":
    main()
