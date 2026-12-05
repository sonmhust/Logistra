#!/usr/bin/env python3
"""
Phase 7 Stage 3 — Calibrate statewide 2-layer spatial weather interpolation (`models/phase7/weather_lattice.json`).

Workflow:
1. Load all 2,292 road-bearing cells and 5,878 `(cell_id, road_class)` pairs from `models/phase7/cell_class_urban.json`.
2. Download two disjoint 14-day hourly Open-Meteo Archive slices across ALL 2,292 road cells
   (1.0 quota weight per location; batched 50 cells/request; resumable per-batch checkpoints in
   `data/phase7/interpolation_cache/`):
     - Train slice : 2025-11-16 .. 2025-11-29 (336 hours x 2,292 cells)
     - Holdout test: 2025-12-05 .. 2025-12-18 (336 hours x 2,292 cells, PNW atmospheric river + snow + rain shadow)
3. Evaluate lattice spacings (`0.3°`, `0.4°`, `0.5°`) and compare:
     - (A) `knn_idw`: K-nearest inverse-distance weighting (`K=6, p=1.5`)
     - (B) `knn_ridge`: Per-cell local regression on K-nearest lattice points shrunk toward the `knn_idw` prior
       (non-negative zero-intercept weights for precipitation family; intercept + prior-shrunk ridge for continuous fields)
4. Measure held-out **`alpha` MAE** (running the real Stage 2 `AlphaPredictor` on interpolated weather vs
   exact ground-truth cell weather across all 5,878 `(cell, road_class)` pairs), plus wet-hour `alpha` MAE,
   non-lattice `alpha` MAE, precipitation MAE, and temperature MAE.
5. Export the winning `0.4°` specification + full benchmark report to `models/phase7/weather_lattice.json`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from typing import Any, Dict, List, Sequence, Tuple

import holidays
import numpy as np
import pandas as pd

if __package__ in (None, ""):
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from app.weather.alpha_model import AlphaPredictor
from app.weather.interpolation import (
    CONTINUOUS_MET_VARS,
    INTERPOLATED_NUMERIC_VARS,
    PRECIP_FAMILY_VARS,
    WeatherInterpolator,
    build_coarse_lattice_from_road_cells,
    compute_knn_idw_weights,
)
from tools.phase7.common import SEATTLE_TZ, UTC_TZ, atomic_write_bytes, http_get_json
from tools.phase7.fetch_weather_history import HOURLY_VARS, OPEN_METEO_ARCHIVE_URL, compute_solar_is_dark

TRAIN_START = "2025-11-16"
TRAIN_END = "2025-11-29"
TEST_START = "2025-12-05"
TEST_END = "2025-12-18"


def _fetch_archive_slice_matrix(
    slice_name: str,
    start_date: str,
    end_date: str,
    cell_centers: Sequence[Tuple[int, float, float]],
    cache_dir: str = "data/phase7/interpolation_cache",
    batch_size: int = 50,
) -> Tuple[pd.DatetimeIndex, Dict[str, np.ndarray]]:
    """
    Fetch hourly Open-Meteo Archive arrays for `cell_centers` over `[start_date, end_date]` in UTC,
    returning `(utc_times [T], data_by_var {var: float32[N, T]})` including `rain_last_3h`.
    Resumable at 50-cell batch granularity.
    """
    os.makedirs(cache_dir, exist_ok=True)
    merged_cache = os.path.join(cache_dir, f"{slice_name}_{start_date}_{end_date}_n{len(cell_centers)}.npz")
    if os.path.isfile(merged_cache):
        z = np.load(merged_cache, allow_pickle=False)
        times = pd.to_datetime(z["times_utc"].astype(str), utc=True)
        data = {k: z[k].astype(np.float64) for k in list(HOURLY_VARS) + ["rain_last_3h"]}
        print(f"[calibrate] Loaded cached {slice_name} slice ({len(cell_centers)} cells x {len(times)}h) from {merged_cache}")
        return times, data

    n_cells = len(cell_centers)
    n_batches = (n_cells + batch_size - 1) // batch_size
    times_ref: List[str] | None = None
    batch_arrays: List[Dict[str, np.ndarray]] = []

    for b_idx in range(n_batches):
        b_path = os.path.join(cache_dir, f"{slice_name}_{start_date}_{end_date}_b{b_idx:03d}.npz")
        chunk = cell_centers[b_idx * batch_size : (b_idx + 1) * batch_size]
        if os.path.isfile(b_path):
            bz = np.load(b_path, allow_pickle=False)
            b_times = bz["times_utc"].astype(str).tolist()
            if times_ref is None:
                times_ref = b_times
            batch_arrays.append({v: bz[v] for v in HOURLY_VARS})
            continue

        lats = ",".join(f"{la:.4f}" for _, la, _ in chunk)
        lons = ",".join(f"{lo:.4f}" for _, _, lo in chunk)
        q = urllib.parse.urlencode(
            {
                "latitude": lats,
                "longitude": lons,
                "start_date": start_date,
                "end_date": end_date,
                "hourly": ",".join(HOURLY_VARS),
                "temperature_unit": "celsius",
                "wind_speed_unit": "kmh",
                "precipitation_unit": "mm",
                "timezone": "UTC",
            }
        )
        url = f"{OPEN_METEO_ARCHIVE_URL}?{q}"
        payload = http_get_json(url, timeout=60.0, max_retries=6)
        items = payload if isinstance(payload, list) else [payload]
        if len(items) != len(chunk):
            raise RuntimeError(f"Batch {b_idx}: expected {len(chunk)} items, got {len(items)}")

        b_times = items[0]["hourly"]["time"]
        if times_ref is None:
            times_ref = b_times
        t_len = len(b_times)
        b_dict: Dict[str, np.ndarray] = {v: np.zeros((len(chunk), t_len), dtype=np.float32) for v in HOURLY_VARS}
        for r_i, it in enumerate(items):
            hr = it["hourly"]
            for v in HOURLY_VARS:
                s = pd.Series(hr.get(v, [np.nan] * t_len), dtype=np.float64)
                if v in ("precipitation", "rain", "snowfall"):
                    arr = np.maximum(s.fillna(0.0).to_numpy(), 0.0)
                elif v == "weather_code":
                    arr = s.ffill().bfill().fillna(0.0).to_numpy()
                else:
                    arr = s.interpolate(limit=6).ffill().bfill().fillna(0.0).to_numpy()
                b_dict[v][r_i, :] = arr.astype(np.float32)

        np.savez_compressed(b_path, times_utc=np.array(b_times, dtype="U20"), **b_dict)
        batch_arrays.append(b_dict)
        if (b_idx + 1) % 10 == 0 or (b_idx + 1) == n_batches:
            print(f"[calibrate] {slice_name}: fetched batch {b_idx + 1}/{n_batches} ({min((b_idx + 1) * batch_size, n_cells)}/{n_cells} cells)")
        time.sleep(0.25)

    assert times_ref is not None
    full_vars: Dict[str, np.ndarray] = {}
    for v in HOURLY_VARS:
        full_vars[v] = np.concatenate([ bd[v] for bd in batch_arrays ], axis=0).astype(np.float32)

    # Enforce precip >= rain and compute exact rain_last_3h [N, T]
    full_vars["precipitation"] = np.maximum(full_vars["precipitation"], full_vars["rain"])
    p = full_vars["precipitation"].astype(np.float64)
    r3 = np.zeros_like(p)
    r3[:, 1:] += p[:, :-1]
    r3[:, 2:] += p[:, :-2]
    r3[:, 3:] += p[:, :-3]
    full_vars["rain_last_3h"] = r3.astype(np.float32)

    np.savez_compressed(merged_cache, times_utc=np.array(times_ref, dtype="U20"), **full_vars)
    times_idx = pd.to_datetime(times_ref, utc=True)
    return times_idx, {k: v.astype(np.float64) for k, v in full_vars.items()}


def _fit_nonneg_prior_ridge(
    X: np.ndarray,
    y: np.ndarray,
    w_prior: np.ndarray,
    l2_reg: float = 25.0,
) -> np.ndarray:
    """
    Solve `min_{w >= 0} ||X w - y||_2^2 + l2_reg * ||w - w_prior||_2^2` for small K (K <= 8)
    via projected coordinate descent initialized at `w_prior`.
    Guarantees non-negative weights (so dry lattice -> 0.0 precip) and shrinks smoothly to `w_prior`
    when signal variance is tiny.
    """
    k = X.shape[1]
    gram = X.T @ X + l2_reg * np.eye(k, dtype=np.float64)
    rhs = X.T @ y + l2_reg * w_prior
    w = w_prior.copy().astype(np.float64)
    diag = np.maximum(np.diag(gram), 1e-9)
    for _ in range(40):
        prev = w.copy()
        for j in range(k):
            r_j = rhs[j] - (gram[j, :] @ w - gram[j, j] * w[j])
            w[j] = max(0.0, r_j / diag[j])
        if np.max(np.abs(w - prev)) < 1e-6:
            break
    # Cap total gain to [0.0, 2.5] to guard against extreme extrapolation
    s = float(w.sum())
    if s > 2.5:
        w *= 2.5 / s
    return w


def _fit_continuous_prior_ridge(
    X: np.ndarray,
    y: np.ndarray,
    w_prior: np.ndarray,
    l2_w: float = 50.0,
    l2_b: float = 5.0,
) -> Tuple[np.ndarray, float]:
    """
    Closed-form solution to `min_{w, b} ||X w + b - y||_2^2 + l2_w ||w - w_prior||_2^2 + l2_b b^2`.
    Substituting `w = w_prior + delta`: `r = y - X w_prior`, solve `[X, 1]` ridge on `r`!
    """
    t_len, k = X.shape
    r = y - X @ w_prior
    A = np.empty((t_len, k + 1), dtype=np.float64)
    A[:, :k] = X
    A[:, k] = 1.0
    reg = np.diag(np.append(np.full(k, l2_w, dtype=np.float64), l2_b))
    theta = np.linalg.solve(A.T @ A + reg, A.T @ r)
    w = w_prior + theta[:k]
    b = float(theta[k])
    return w, b


def fit_learned_models(
    train_vars: Dict[str, np.ndarray],
    lattice_cell_indices: np.ndarray,
    knn_idx: np.ndarray,
    idw_weights: np.ndarray,
    exact_lattice_pos: np.ndarray,
) -> Dict[str, Dict[str, Any]]:
    """
    Fit per-cell `knn_ridge` weights on `train_vars` (skipping first 3 warmup hours).
    `train_vars[var]` has shape `[N_cells, T]`; `lattice_cell_indices` maps `lattice_pos -> cell_row`.
    """
    n_t, k = knn_idx.shape
    learned: Dict[str, Dict[str, Any]] = {}

    for var in INTERPOLATED_NUMERIC_VARS:
        mat = train_vars[var][:, 3:]  # [N_cells, T_eff]
        lat_mat = mat[lattice_cell_indices, :]  # [M_lat, T_eff]
        w_out = np.zeros((n_t, k), dtype=np.float64)
        b_out = np.zeros(n_t, dtype=np.float64)

        is_precip = var in PRECIP_FAMILY_VARS
        for i in range(n_t):
            if exact_lattice_pos[i] >= 0:
                w_out[i] = idw_weights[i]
                b_out[i] = 0.0
                continue
            X = lat_mat[knn_idx[i], :].T  # [T_eff, K]
            y = mat[i, :]  # [T_eff]
            if is_precip:
                w_out[i] = _fit_nonneg_prior_ridge(X, y, idw_weights[i], l2_reg=30.0)
                b_out[i] = 0.0
            else:
                w_i, b_i = _fit_continuous_prior_ridge(X, y, idw_weights[i], l2_w=60.0, l2_b=8.0)
                w_out[i] = w_i
                b_out[i] = b_i

        learned[var] = {
            "weights": [[round(float(x), 6) for x in row] for row in w_out],
            "bias": [round(float(b), 6) for b in b_out],
        }
    return learned


def evaluate_interpolator_on_holdout(
    interp: WeatherInterpolator,
    predictor: AlphaPredictor,
    test_times_utc: pd.DatetimeIndex,
    test_vars: Dict[str, np.ndarray],
    cell_centers: Sequence[Tuple[int, float, float]],
    pairs: Sequence[dict],
    sample_hours: int = 72,
) -> Dict[str, float]:
    """
    Evaluate `interp` on the held-out slice by comparing `AlphaPredictor` outputs under
    interpolated cell weather vs exact ground-truth cell weather across all 5,878 `(cell, road_class)` pairs.
    """
    cid_to_row = {int(cid): i for i, (cid, _, _) in enumerate(cell_centers)}
    lats_arr = np.array([la for _, la, _ in cell_centers], dtype=np.float64)
    lons_arr = np.array([lo for _, _, lo in cell_centers], dtype=np.float64)
    lat_cell_rows = np.array([cid_to_row[cid] for cid in interp.lattice_cell_ids], dtype=np.int32)
    is_non_lattice_cell = interp.exact_lattice_pos < 0

    pair_cell_rows = np.array([cid_to_row[int(p["cell_id"])] for p in pairs], dtype=np.int32)
    pair_rc = [str(p["road_class"]) for p in pairs]
    pair_urb = np.array([int(p["is_urban"]) for p in pairs], dtype=np.int32)
    pair_non_lat = is_non_lattice_cell[pair_cell_rows]

    valid_t = np.arange(3, len(test_times_utc))
    if len(valid_t) > sample_hours:
        eval_t_indices = np.linspace(3, len(test_times_utc) - 1, sample_hours, dtype=int)
    else:
        eval_t_indices = valid_t

    wa_holidays = holidays.country_holidays("US", subdiv="WA", years=[2025, 2026])

    abs_alpha_errs: List[np.ndarray] = []
    abs_alpha_errs_nonlat: List[np.ndarray] = []
    abs_alpha_errs_wet: List[np.ndarray] = []
    precip_errs: List[np.ndarray] = []
    temp_errs: List[np.ndarray] = []

    n_pairs = len(pairs)
    for t_idx in eval_t_indices:
        ts_u = test_times_utc[int(t_idx)].to_pydatetime()
        ts_loc = pd.Timestamp(ts_u).tz_convert(SEATTLE_TZ)
        hr_loc = int(ts_loc.hour)
        dow_loc = int(ts_loc.day_of_week)
        mon_loc = int(ts_loc.month)
        hol_loc = 1 if ts_loc.date() in wa_holidays else 0

        # Build lattice input dict from ground-truth lattice cells at t_idx
        lat_weather: Dict[int, Dict[str, float]] = {}
        for pos, lid in enumerate(interp.lattice_ids):
            c_row = int(lat_cell_rows[pos])
            lat_weather[lid] = {v: float(test_vars[v][c_row, t_idx]) for v in list(HOURLY_VARS) + ["rain_last_3h"]}

        interp_by_cid = interp.interpolate(lat_weather, now_utc=ts_u)

        # Ground-truth arrays across all 2,292 cells at t_idx
        gt_precip = test_vars["precipitation"][:, t_idx]
        gt_rain = test_vars["rain"][:, t_idx]
        gt_snow = test_vars["snowfall"][:, t_idx]
        gt_r3 = test_vars["rain_last_3h"][:, t_idx]
        gt_temp = test_vars["temperature_2m"][:, t_idx]
        gt_rh = np.clip(test_vars["relative_humidity_2m"][:, t_idx], 0.0, 100.0)
        gt_dew = test_vars["dew_point_2m"][:, t_idx]
        gt_ws = np.maximum(test_vars["wind_speed_10m"][:, t_idx], 0.0)
        gt_wg = np.maximum(test_vars["wind_gusts_10m"][:, t_idx], gt_ws)
        gt_cc = np.clip(test_vars["cloud_cover"][:, t_idx], 0.0, 100.0)
        gt_wc = np.clip(np.round(test_vars["weather_code"][:, t_idx]), 0, 99)
        gt_dark = compute_solar_is_dark(lats_arr, lons_arr, pd.DatetimeIndex([ts_u] * len(cell_centers)))
        gt_icy = ((gt_temp <= 0.0) & ((gt_precip > 0.0) | (gt_rain > 0.0) | (gt_snow > 0.0) | (gt_r3 > 0.0))).astype(np.float64)

        in_precip = np.array([interp_by_cid[cid]["precipitation"] for cid, _, _ in cell_centers], dtype=np.float64)
        in_temp = np.array([interp_by_cid[cid]["temperature_2m"] for cid, _, _ in cell_centers], dtype=np.float64)
        precip_errs.append(np.abs(in_precip[is_non_lattice_cell] - gt_precip[is_non_lattice_cell]))
        temp_errs.append(np.abs(in_temp[is_non_lattice_cell] - gt_temp[is_non_lattice_cell]))

        def _make_pair_df(src_cell_dicts: Dict[int, Dict[str, float]] | None) -> pd.DataFrame:
            if src_cell_dicts is None:
                return pd.DataFrame(
                    {
                        "precipitation": gt_precip[pair_cell_rows],
                        "rain": gt_rain[pair_cell_rows],
                        "snowfall": gt_snow[pair_cell_rows],
                        "rain_last_3h": gt_r3[pair_cell_rows],
                        "temperature_2m": gt_temp[pair_cell_rows],
                        "relative_humidity_2m": gt_rh[pair_cell_rows],
                        "dew_point_2m": gt_dew[pair_cell_rows],
                        "wind_speed_10m": gt_ws[pair_cell_rows],
                        "wind_gusts_10m": gt_wg[pair_cell_rows],
                        "cloud_cover": gt_cc[pair_cell_rows],
                        "weather_code": gt_wc[pair_cell_rows],
                        "is_dark": gt_dark[pair_cell_rows],
                        "icy": gt_icy[pair_cell_rows],
                        "hour": np.full(n_pairs, hr_loc, dtype=np.int32),
                        "day_of_week": np.full(n_pairs, dow_loc, dtype=np.int32),
                        "month": np.full(n_pairs, mon_loc, dtype=np.int32),
                        "is_holiday": np.full(n_pairs, hol_loc, dtype=np.int32),
                        "road_class": pair_rc,
                        "is_urban": pair_urb,
                    }
                )
            cids = [int(p["cell_id"]) for p in pairs]
            cols = {
                k: np.array([src_cell_dicts[c][k] for c in cids], dtype=np.float64)
                for k in (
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
                )
            }
            cols["hour"] = np.full(n_pairs, hr_loc, dtype=np.int32)
            cols["day_of_week"] = np.full(n_pairs, dow_loc, dtype=np.int32)
            cols["month"] = np.full(n_pairs, mon_loc, dtype=np.int32)
            cols["is_holiday"] = np.full(n_pairs, hol_loc, dtype=np.int32)
            cols["road_class"] = pair_rc
            cols["is_urban"] = pair_urb
            return pd.DataFrame(cols)

        alpha_gt = predictor.predict(_make_pair_df(None))
        alpha_in = predictor.predict(_make_pair_df(interp_by_cid))
        diff = np.abs(alpha_in - alpha_gt)
        abs_alpha_errs.append(diff)
        abs_alpha_errs_nonlat.append(diff[pair_non_lat])
        wet_mask = gt_precip[pair_cell_rows] >= 0.5
        if np.any(wet_mask):
            abs_alpha_errs_wet.append(diff[wet_mask])

    all_diff = np.concatenate(abs_alpha_errs)
    nonlat_diff = np.concatenate(abs_alpha_errs_nonlat)
    wet_diff = np.concatenate(abs_alpha_errs_wet) if abs_alpha_errs_wet else np.zeros(1)
    p_err = np.concatenate(precip_errs)
    t_err = np.concatenate(temp_errs)

    return {
        "alpha_mae_all": round(float(np.mean(all_diff)), 6),
        "alpha_p95_err_all": round(float(np.percentile(all_diff, 95)), 6),
        "alpha_max_err_all": round(float(np.max(all_diff)), 6),
        "alpha_mae_non_lattice": round(float(np.mean(nonlat_diff)), 6),
        "alpha_mae_wet_ge_0p5mm": round(float(np.mean(wet_diff)), 6),
        "precip_mae_mm_h_non_lattice": round(float(np.mean(p_err)), 4),
        "temp_mae_c_non_lattice": round(float(np.mean(t_err)), 4),
        "evaluated_pair_hours": int(len(all_diff)),
    }


def build_spec_for_stride(
    *,
    stride: int,
    method: str,
    cell_centers: Sequence[Tuple[int, float, float]],
    min_lat: float,
    min_lon: float,
    base_step_deg: float,
    train_vars: Dict[str, np.ndarray],
    k_neighbors: int = 6,
    idw_power: float = 1.5,
) -> Dict[str, Any]:
    lat_pts = build_coarse_lattice_from_road_cells(
        cell_centers,
        min_lat=min_lat,
        min_lon=min_lon,
        base_step_deg=base_step_deg,
        stride=stride,
    )
    t_lats = np.array([p[1] for p in cell_centers], dtype=np.float64)
    t_lons = np.array([p[2] for p in cell_centers], dtype=np.float64)
    l_lats = np.array([p[1] for p in lat_pts], dtype=np.float64)
    l_lons = np.array([p[2] for p in lat_pts], dtype=np.float64)
    knn_idx, knn_w = compute_knn_idw_weights(t_lats, t_lons, l_lats, l_lons, k=k_neighbors, power=idw_power)

    cid_to_row = {int(cid): i for i, (cid, _, _) in enumerate(cell_centers)}
    l_cid_to_pos = {int(cid): i for i, (cid, _, _) in enumerate(lat_pts)}
    exact_pos = np.array([l_cid_to_pos.get(int(cid), -1) for cid, _, _ in cell_centers], dtype=np.int32)
    lat_cell_rows = np.array([cid_to_row[int(cid)] for cid, _, _ in lat_pts], dtype=np.int32)

    spec: Dict[str, Any] = {
        "schema_version": 1,
        "selected_method": method,
        "lattice_step_deg": round(base_step_deg * stride, 4),
        "stride": int(stride),
        "k_neighbors": int(knn_idx.shape[1]),
        "idw_power": float(idw_power),
        "lattice_points": [
            {"lattice_id": i, "cell_id": int(cid), "lat": round(la, 6), "lon": round(lo, 6)}
            for i, (cid, la, lo) in enumerate(lat_pts)
        ],
        "targets": [
            {
                "cell_id": int(cid),
                "lat": round(la, 6),
                "lon": round(lo, 6),
                "exact_lattice_index": int(exact_pos[row_i]),
                "neighbor_indices": [int(x) for x in knn_idx[row_i]],
                "idw_weights": [round(float(w), 6) for w in knn_w[row_i]],
            }
            for row_i, (cid, la, lo) in enumerate(cell_centers)
        ],
    }
    if method == "knn_ridge":
        spec["learned_models"] = fit_learned_models(train_vars, lat_cell_rows, knn_idx, knn_w, exact_pos)
    return spec


def calibrate_weather_interpolation(
    cell_urban_path: str = "models/phase7/cell_class_urban.json",
    out_path: str = "models/phase7/weather_lattice.json",
    cache_dir: str = "data/phase7/interpolation_cache",
    target_stride: int = 4,
    k_neighbors: int = 6,
) -> Dict[str, Any]:
    with open(cell_urban_path, "r", encoding="utf-8") as f:
        meta = json.load(f)

    grid_cfg = meta["grid"]
    road_cells: List[int] = [int(c) for c in meta["road_cells"]]
    cells_dict = meta["cells"]
    pairs = meta["pairs"]

    cell_centers: List[Tuple[int, float, float]] = [
        (cid, float(cells_dict[str(cid)]["center_lat"]), float(cells_dict[str(cid)]["center_lon"]))
        for cid in road_cells
    ]

    print(f"[calibrate] Fetching/loading Archive train ({TRAIN_START}..{TRAIN_END}) & holdout ({TEST_START}..{TEST_END}) for {len(cell_centers)} road cells...")
    _train_times, train_vars = _fetch_archive_slice_matrix("train", TRAIN_START, TRAIN_END, cell_centers, cache_dir=cache_dir)
    test_times, test_vars = _fetch_archive_slice_matrix("holdout", TEST_START, TEST_END, cell_centers, cache_dir=cache_dir)

    predictor = AlphaPredictor(num_threads=4)
    benchmarks: List[Dict[str, Any]] = []
    candidate_specs_at_target: Dict[str, Dict[str, Any]] = {}

    for stride in (3, 4, 5):
        for method in ("knn_idw", "knn_ridge"):
            t0 = time.perf_counter()
            spec = build_spec_for_stride(
                stride=stride,
                method=method,
                cell_centers=cell_centers,
                min_lat=float(grid_cfg["min_lat"]),
                min_lon=float(grid_cfg["min_lon"]),
                base_step_deg=float(grid_cfg["cell_size_deg"]),
                train_vars=train_vars,
                k_neighbors=k_neighbors,
            )
            interp = WeatherInterpolator(spec)
            metrics = evaluate_interpolator_on_holdout(
                interp,
                predictor,
                test_times,
                test_vars,
                cell_centers,
                pairs,
                sample_hours=72,
            )
            elapsed = time.perf_counter() - t0
            n_lat = len(spec["lattice_points"])
            row = {
                "stride": stride,
                "lattice_step_deg": round(float(grid_cfg["cell_size_deg"]) * stride, 2),
                "lattice_points": n_lat,
                "daily_calls_hourly": n_lat * 24,
                "method": method,
                "eval_seconds": round(elapsed, 2),
                **metrics,
            }
            benchmarks.append(row)
            print(
                f"[calibrate] step={row['lattice_step_deg']:.1f}° ({n_lat} pts, {n_lat*24}/day) | {method:9s} "
                f"-> alpha_MAE={row['alpha_mae_all']:.5f} (non-lat={row['alpha_mae_non_lattice']:.5f}, "
                f"wet={row['alpha_mae_wet_ge_0p5mm']:.5f}, p95={row['alpha_p95_err_all']:.5f}) | "
                f"precip_MAE={row['precip_mae_mm_h_non_lattice']:.3f} mm/h | temp_MAE={row['temp_mae_c_non_lattice']:.3f} °C"
            )
            if stride == target_stride:
                candidate_specs_at_target[method] = spec

    # Pick the method with strictly lower held-out alpha MAE at target_stride (0.4°)
    target_rows = [b for b in benchmarks if b["stride"] == target_stride]
    best_row = min(target_rows, key=lambda r: (r["alpha_mae_all"], r["alpha_mae_wet_ge_0p5mm"]))
    best_method = str(best_row["method"])
    chosen_spec = candidate_specs_at_target[best_method]

    # Attach full calibration provenance & comparison table
    chosen_spec["calibration_report"] = {
        "train_slice_utc": [TRAIN_START, TRAIN_END],
        "holdout_slice_utc": [TEST_START, TEST_END],
        "road_cells_count": len(cell_centers),
        "cell_class_pairs_count": len(pairs),
        "selected_stride": target_stride,
        "selected_lattice_step_deg": chosen_spec["lattice_step_deg"],
        "selected_lattice_points": len(chosen_spec["lattice_points"]),
        "selected_daily_calls_hourly": len(chosen_spec["lattice_points"]) * 24,
        "selected_method": best_method,
        "selected_metrics": best_row,
        "benchmarks": benchmarks,
    }

    atomic_write_bytes(out_path, json.dumps(chosen_spec, separators=(",", ":")).encode("utf-8"))
    size_mb = os.path.getsize(out_path) / (1024.0 * 1024.0)
    print(
        f"[calibrate] Selected `{best_method}` @ {chosen_spec['lattice_step_deg']}° "
        f"({len(chosen_spec['lattice_points'])} lattice points = {len(chosen_spec['lattice_points']) * 24} calls/day, "
        f"holdout alpha MAE = {best_row['alpha_mae_all']:.5f}) -> {out_path} ({size_mb:.2f} MB)"
    )
    return chosen_spec


def main() -> None:
    ap = argparse.ArgumentParser(description="Calibrate statewide spatial weather interpolation for Phase 7 Stage 3")
    ap.add_argument("--cell-urban", default="models/phase7/cell_class_urban.json")
    ap.add_argument("--out", default="models/phase7/weather_lattice.json")
    ap.add_argument("--cache-dir", default="data/phase7/interpolation_cache")
    ap.add_argument("--stride", type=int, default=4)
    ap.add_argument("--k-neighbors", type=int, default=6)
    args = ap.parse_args()
    calibrate_weather_interpolation(
        cell_urban_path=args.cell_urban,
        out_path=args.out,
        cache_dir=args.cache_dir,
        target_stride=args.stride,
        k_neighbors=args.k_neighbors,
    )


if __name__ == "__main__":
    main()
