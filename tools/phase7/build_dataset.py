#!/usr/bin/env python3
"""
Phase 7 Stage 1 — Bước 9: Ghép toàn bộ nguồn dữ liệu thành 1 bảng duy nhất `data/phase7/dataset.parquet`,
kiểm tra điều kiện toàn vẹn / chống rò rỉ dữ liệu, và xuất báo cáo `docs/reports/phase-7-data.md` kèm biểu đồ.
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Dict, List, Optional, Tuple

import holidays
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

if __package__ in (None, ""):
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from tools.phase7.build_street_labels import apply_fhwa_weather_factors
from tools.phase7.build_urban_grid import UrbanGrid
from tools.phase7.common import (
    ALPHA_MAX,
    ALPHA_MIN,
    ROAD_CLASSES,
    SEATTLE_TZ,
    UTC_TZ,
    WeatherGridPy,
    load_literature_factors,
)
from tools.phase7.download_wsdot_loops import compute_measured_alpha_from_cabinets
from tools.phase7.fetch_weather_history import clean_and_enrich_weather_df

DATASET_COLUMNS = [
    # Đáp án
    "alpha",
    "label_source",
    # Thời tiết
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
    # Thời gian
    "hour",
    "day_of_week",
    "month",
    "is_holiday",
    # Đường
    "road_class",
    "is_urban",
    # Khóa
    "cell_id",
    "cell_lat",
    "cell_lon",
    "timestamp_local",
    # Chia tập
    "split",
]

FORBIDDEN_LEAKAGE_SUBSTRINGS = (
    "volume",
    "veh_count",
    "density",
    "occupancy",
    "scan_cnt",
    "speed_mph",
    "free_flow",
    "alpha_bpr",
    "vc_ratio",
    "n_traps",
)


def assign_temporal_split(ts_local: pd.Series) -> pd.Series:
    """
    Deterministic temporal split without shuffling:
    - 2024               -> `train`
    - 2025 H1 (Jan..Jun) -> `valid`
    - 2025 H2 (Jul..Dec) -> `test`
    """
    ts_utc = ts_local.dt.tz_convert(UTC_TZ)
    t_2025_h1 = pd.Timestamp("2025-01-01 00:00:00", tz=SEATTLE_TZ).tz_convert(UTC_TZ)
    t_2025_h2 = pd.Timestamp("2025-07-01 00:00:00", tz=SEATTLE_TZ).tz_convert(UTC_TZ)

    split = np.where(
        ts_utc < t_2025_h1,
        "train",
        np.where(ts_utc < t_2025_h2, "valid", "test"),
    )
    return pd.Series(split, index=ts_local.index, dtype="string")


def deduplicate_cabinet_rows(wsdot_cab_df: pd.DataFrame) -> pd.DataFrame:
    """Deduplicate duplicate (cabinet_id, timestamp_local) sensor records cleanly."""
    if wsdot_cab_df.empty:
        return wsdot_cab_df
    df = wsdot_cab_df.copy()
    ts = df["timestamp_local"]
    if getattr(ts.dt, "tz", None) is None:
        ts = pd.to_datetime(ts).dt.tz_localize(SEATTLE_TZ, ambiguous="infer", nonexistent="shift_forward")
    else:
        ts = ts.dt.tz_convert(SEATTLE_TZ)
    ts_utc = ts.dt.tz_convert(UTC_TZ).dt.floor("h")
    df["timestamp_local"] = ts_utc.dt.tz_convert(SEATTLE_TZ)
    df["ts_utc_key"] = ts_utc
    df = df.drop_duplicates(subset=["cabinet_id", "ts_utc_key"], keep="last").drop(columns=["ts_utc_key"])
    return df.reset_index(drop=True)


def compute_cell_urban_lookup(
    cell_ids: List[int],
    urban_grid: UrbanGrid,
    grid: WeatherGridPy,
    wsdot_cab_meta: Optional[pd.DataFrame] = None,
    seattle_streets_meta: Optional[pd.DataFrame] = None,
) -> Dict[Tuple[int, str], int]:
    """
    Determine `is_urban` (0/1) per `(cell_id, road_class)` using exact station coordinates inside the cell
    when available, falling back to cell center lookup in the 0.005° UrbanGrid.
    """
    lookup: Dict[Tuple[int, str], int] = {}

    # Default from cell center
    for cid in cell_ids:
        b = grid.get_cell_bbox(int(cid))
        u_default = urban_grid.is_urban(b.center_lat, b.center_lon)
        for rc in ROAD_CLASSES:
            lookup[(int(cid), rc)] = u_default

    # Refine freeway cells using exact WSDOT cabinet locations
    if wsdot_cab_meta is not None and not wsdot_cab_meta.empty:
        u_vals = urban_grid.is_urban_vec(wsdot_cab_meta["lat"].to_numpy(), wsdot_cab_meta["lon"].to_numpy())
        tmp = pd.DataFrame({"cell_id": wsdot_cab_meta["cell_id"].astype(int), "u": u_vals})
        for cid, grp in tmp.groupby("cell_id"):
            lookup[(int(cid), "motorway_trunk")] = 1 if float(grp["u"].mean()) >= 0.5 else 0

    # Refine street cells using exact SDOT street segment midpoints
    if seattle_streets_meta is not None and not seattle_streets_meta.empty:
        cids_st = grid.get_cell_ids_vec(seattle_streets_meta["lat"].to_numpy(), seattle_streets_meta["lon"].to_numpy())
        u_vals = urban_grid.is_urban_vec(seattle_streets_meta["lat"].to_numpy(), seattle_streets_meta["lon"].to_numpy())
        tmp = pd.DataFrame(
            {
                "cell_id": cids_st,
                "road_class": seattle_streets_meta["road_class"].astype(str),
                "u": u_vals,
            }
        )
        for (cid, rc), grp in tmp.groupby(["cell_id", "road_class"]):
            lookup[(int(cid), str(rc))] = 1 if float(grp["u"].mean()) >= 0.5 else 0

    return lookup


def assemble_dataset(
    wsdot_cab_df: pd.DataFrame,
    street_base_df: pd.DataFrame,
    weather_df: pd.DataFrame,
    urban_grid: UrbanGrid,
    factors_cfg: Optional[dict] = None,
    grid: Optional[WeatherGridPy] = None,
    wsdot_cab_meta: Optional[pd.DataFrame] = None,
    seattle_streets_meta: Optional[pd.DataFrame] = None,
    require_all_road_classes: bool = True,
) -> pd.DataFrame:
    """
    Core pure-Python dataset assembly function (directly testable on synthetic DataFrames or full WA data).
    """
    grid = grid or WeatherGridPy.build()
    cfg = factors_cfg or load_literature_factors()

    # Ensure weather is clean, zero-NaN, and keyed by exact UTC instant to prevent any DST join ambiguity
    wx = clean_and_enrich_weather_df(weather_df, grid=grid, filter_years=None)
    wx["ts_utc_key"] = wx["timestamp_local"].dt.tz_convert(UTC_TZ)
    wx = wx.drop_duplicates(subset=["cell_id", "ts_utc_key"], keep="last")

    # Dry timestamps set for accurate dry-night free-flow speed estimation on WSDOT cabinets
    dry_mask = (wx["precipitation"] == 0.0) & (wx["snowfall"] == 0.0)
    dry_keys = set(
        zip(
            wx.loc[dry_mask, "cell_id"].astype(int).tolist(),
            wx.loc[dry_mask, "timestamp_local"].tolist(),
        )
    )

    # 1. Measured freeway rows (`motorway_trunk`)
    wsdot_clean = deduplicate_cabinet_rows(wsdot_cab_df)
    measured_df = compute_measured_alpha_from_cabinets(wsdot_clean, dry_timestamps_by_cell=dry_keys)
    if not measured_df.empty:
        measured_df["ts_utc_key"] = measured_df["timestamp_local"].dt.tz_convert(UTC_TZ)
        measured_joined = measured_df.drop(columns=["timestamp_local"]).merge(
            wx, on=["cell_id", "ts_utc_key"], how="inner"
        )
    else:
        measured_joined = pd.DataFrame()

    # 2. Count-based non-freeway rows (`primary_secondary`, `tertiary_residential`, `other`)
    if not street_base_df.empty:
        sb = street_base_df.copy()
        ts_sb = sb["timestamp_local"]
        if getattr(ts_sb.dt, "tz", None) is None:
            ts_sb = pd.to_datetime(ts_sb).dt.tz_localize(SEATTLE_TZ, ambiguous="infer", nonexistent="shift_forward")
        else:
            ts_sb = ts_sb.dt.tz_convert(SEATTLE_TZ)
        ts_sb_utc = ts_sb.dt.tz_convert(UTC_TZ).dt.floor("h")
        sb["timestamp_local"] = ts_sb_utc.dt.tz_convert(SEATTLE_TZ)
        sb["ts_utc_key"] = ts_sb_utc
        sb = sb.drop_duplicates(subset=["cell_id", "road_class", "ts_utc_key"], keep="last")

        street_joined = sb.drop(columns=["timestamp_local"]).merge(wx, on=["cell_id", "ts_utc_key"], how="inner")
        if not street_joined.empty:
            street_joined["alpha"] = apply_fhwa_weather_factors(street_joined, cfg)
            street_joined["label_source"] = "count_based"
            street_joined = street_joined.drop(columns=["alpha_bpr"])
    else:
        street_joined = pd.DataFrame()

    parts = [p for p in (measured_joined, street_joined) if not p.empty]
    if not parts:
        raise ValueError("Assembled dataset is empty after joining traffic observations with weather!")

    full = pd.concat(parts, ignore_index=True)

    # Deduplicate on primary key `(road_class, cell_id, ts_utc_key)`
    full = full.sort_values(["ts_utc_key", "cell_id", "road_class"]).drop_duplicates(
        subset=["road_class", "cell_id", "ts_utc_key"], keep="last"
    ).reset_index(drop=True)

    # Clamp alpha strictly to [0.5, 5.0]
    full["alpha"] = np.clip(full["alpha"].to_numpy(dtype=np.float64), ALPHA_MIN, ALPHA_MAX).astype(np.float32)

    # Time features in Seattle local time (`America/Los_Angeles`)
    ts_loc = full["timestamp_local"].dt.tz_convert(SEATTLE_TZ)
    full["timestamp_local"] = ts_loc.astype("datetime64[us, America/Los_Angeles]")
    full["hour"] = ts_loc.dt.hour.astype(np.int8)
    full["day_of_week"] = ts_loc.dt.day_of_week.astype(np.int8)
    full["month"] = ts_loc.dt.month.astype(np.int8)

    years = sorted(set(ts_loc.dt.year.tolist()))
    wa_hols = holidays.country_holidays("US", subdiv="WA", years=years)
    hol_dates = set(wa_hols.keys())
    full["is_holiday"] = pd.Series(ts_loc.dt.date, index=full.index).isin(hol_dates).astype(np.int8)

    # Urban flag from 0.005° UrbanGrid
    active_cids = sorted(full["cell_id"].unique().tolist())
    u_lookup = compute_cell_urban_lookup(
        active_cids,
        urban_grid=urban_grid,
        grid=grid,
        wsdot_cab_meta=wsdot_cab_meta,
        seattle_streets_meta=seattle_streets_meta,
    )
    pair_keys = list(zip(full["cell_id"].astype(int).tolist(), full["road_class"].astype(str).tolist()))
    full["is_urban"] = np.array([u_lookup.get(k, 0) for k in pair_keys], dtype=np.int8)

    # Temporal split
    full["split"] = assign_temporal_split(full["timestamp_local"])

    # Enforce exact column list & types
    full["cell_id"] = full["cell_id"].astype(np.int32)
    centers = {int(c): grid.get_cell_bbox(int(c)) for c in full["cell_id"].unique().tolist()}
    full["cell_lat"] = full["cell_id"].map(lambda c: centers[int(c)].center_lat).astype(np.float64)
    full["cell_lon"] = full["cell_id"].map(lambda c: centers[int(c)].center_lon).astype(np.float64)
    full["label_source"] = full["label_source"].astype("string")
    full["road_class"] = full["road_class"].astype("string")
    full = full[DATASET_COLUMNS].reset_index(drop=True)

    validate_dataset(full, require_all_road_classes=require_all_road_classes)
    return full


def validate_dataset(df: pd.DataFrame, require_all_road_classes: bool = True) -> None:
    """Strict Stage 1 quality gate checks (completeness, bounds, zero NaNs, zero leakage, temporal split)."""
    # 1. Exact columns & zero forbidden leakage columns
    for col in df.columns:
        low = col.lower()
        for bad in FORBIDDEN_LEAKAGE_SUBSTRINGS:
            if bad in low:
                raise AssertionError(f"Data leakage column detected in dataset: '{col}'")

    missing_cols = [c for c in DATASET_COLUMNS if c not in df.columns]
    if missing_cols:
        raise AssertionError(f"Missing required dataset columns: {missing_cols}")

    if df.empty:
        raise AssertionError("Dataset is empty")

    # 2. Zero nulls across ALL columns
    null_counts = df.isna().sum()
    bad_nulls = null_counts[null_counts > 0].to_dict()
    if bad_nulls:
        raise AssertionError(f"Null/NaN values remain in dataset: {bad_nulls}")

    # 3. Alpha bounds [0.5, 5.0]
    a_min, a_max = float(df["alpha"].min()), float(df["alpha"].max())
    if a_min < ALPHA_MIN - 1e-6 or a_max > ALPHA_MAX + 1e-6:
        raise AssertionError(f"alpha out of [0.5, 5.0] bounds: min={a_min}, max={a_max}")

    # 4. Label sources valid
    bad_src = set(df["label_source"].unique().tolist()) - {"measured", "count_based"}
    if bad_src:
        raise AssertionError(f"Unexpected label_source values: {bad_src}")

    # 5. All 4 road classes present when building full dataset
    present_rc = set(df["road_class"].unique().tolist())
    if require_all_road_classes and set(ROAD_CLASSES) - present_rc:
        raise AssertionError(f"Missing road classes: {set(ROAD_CLASSES) - present_rc}")

    # 6. Primary key uniqueness `(road_class, cell_id, timestamp_local)`
    ts_u = df["timestamp_local"].dt.tz_convert(UTC_TZ)
    dup_cnt = int(pd.DataFrame({"rc": df["road_class"], "cid": df["cell_id"], "t": ts_u}).duplicated().sum())
    if dup_cnt > 0:
        raise AssertionError(f"Found {dup_cnt} duplicate (road_class, cell_id, timestamp_local) rows")

    # 7. Zero timestamp overlap across splits (`train`, `valid`, `test`)
    split_sets = {
        sp: set(ts_u[df["split"] == sp].tolist())
        for sp in ("train", "valid", "test")
        if (df["split"] == sp).any()
    }
    sp_names = list(split_sets.keys())
    for i in range(len(sp_names)):
        for j in range(i + 1, len(sp_names)):
            inter = split_sets[sp_names[i]] & split_sets[sp_names[j]]
            if inter:
                raise AssertionError(
                    f"Temporal leakage between '{sp_names[i]}' and '{sp_names[j]}': {len(inter)} shared timestamps"
                )
    if "train" in split_sets and "valid" in split_sets and split_sets["train"] and split_sets["valid"]:
        if max(split_sets["train"]) >= min(split_sets["valid"]):
            raise AssertionError("train max timestamp >= valid min timestamp")
    if "valid" in split_sets and "test" in split_sets and split_sets["valid"] and split_sets["test"]:
        if max(split_sets["valid"]) >= min(split_sets["test"]):
            raise AssertionError("valid max timestamp >= test min timestamp")


def write_data_report(
    df: pd.DataFrame,
    report_md_path: str = "docs/reports/phase-7-data.md",
    chart_png_path: str = "docs/reports/phase-7-alpha-rain-vs-dry.png",
) -> None:
    """Generate visual chart (Dry vs Rain alpha) and comprehensive Vietnamese Markdown report."""
    os.makedirs(os.path.dirname(os.path.abspath(report_md_path)), exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(chart_png_path)), exist_ok=True)

    # --- 1. Plot chart: Hourly alpha Dry vs Rain + Weather bucket comparison ---
    fig, axes = plt.subplots(1, 2, figsize=(13.5, 5.2), dpi=140)

    # Panel A: Hourly profile (Dry vs Rain >= 2.5 mm/h) for Freeway (measured) & Primary/Secondary (count_based)
    ax0 = axes[0]
    for rc, label_vi, color in [
        ("motorway_trunk", "Cao tốc (WSDOT đo thật)", "#1f77b4"),
        ("primary_secondary", "Đường chính (SDOT + FHWA)", "#d95f02"),
    ]:
        sub = df[df["road_class"] == rc]
        if sub.empty:
            continue
        dry_hr = sub[sub["precipitation"] == 0.0].groupby("hour")["alpha"].mean()
        wet_hr = sub[sub["precipitation"] >= 2.5].groupby("hour")["alpha"].mean()
        if not dry_hr.empty:
            ax0.plot(dry_hr.index, dry_hr.values, linestyle="--", linewidth=1.8, color=color, label=f"{label_vi} — Khô")
        if not wet_hr.empty:
            ax0.plot(wet_hr.index, wet_hr.values, linestyle="-", marker="o", markersize=3.5, linewidth=2.2, color=color, label=f"{label_vi} — Mưa vừa/to")

    ax0.set_title("Hệ số thời gian chạy xe (alpha) theo giờ: Khô vs Mưa", fontsize=11, fontweight="bold")
    ax0.set_xlabel("Giờ địa phương Seattle (0–23)")
    ax0.set_ylabel("Trung bình alpha (1.0 = đường vắng)")
    ax0.set_xticks(range(0, 24, 2))
    ax0.grid(True, alpha=0.3)
    ax0.legend(fontsize=8.5, loc="upper left")

    # Panel B: Mean alpha across weather regimes for all 4 road classes
    ax1 = axes[1]
    conds = [
        ("Khô ráo\n(0 mm)", (df["precipitation"] == 0.0) & (df["snowfall"] == 0.0) & (df["icy"] == 0)),
        ("Mưa nhỏ\n(0.1–2.5)", (df["precipitation"] >= 0.1) & (df["precipitation"] < 2.5) & (df["snowfall"] == 0.0)),
        ("Mưa vừa\n(2.5–7.6)", (df["precipitation"] >= 2.5) & (df["precipitation"] < 7.6) & (df["snowfall"] == 0.0)),
        ("Mưa to\n(>=7.6 mm)", (df["precipitation"] >= 7.6) & (df["snowfall"] == 0.0)),
        ("Tuyết / Băng\n(snow/icy)", (df["snowfall"] > 0.0) | (df["icy"] == 1)),
    ]
    x = np.arange(len(conds))
    width = 0.19
    rc_labels = {
        "motorway_trunk": "Cao tốc",
        "primary_secondary": "Đường chính",
        "tertiary_residential": "Đường nhỏ/Dân cư",
        "other": "Đường khác",
    }
    colors = ["#1f77b4", "#ff7f0e", "#2ca02c", "#9467bd"]
    for idx, rc in enumerate(ROAD_CLASSES):
        vals = []
        for _, cmask in conds:
            s = df.loc[(df["road_class"] == rc) & cmask, "alpha"]
            vals.append(float(s.mean()) if len(s) > 0 else np.nan)
        ax1.bar(x + (idx - 1.5) * width, vals, width=width, label=rc_labels[rc], color=colors[idx], alpha=0.9)

    ax1.set_title("Trung bình alpha theo mức thời tiết & cấp đường", fontsize=11, fontweight="bold")
    ax1.set_xticks(x)
    ax1.set_xticklabels([c[0] for c in conds], fontsize=8.5)
    ax1.set_ylabel("Trung bình alpha")
    ax1.set_ylim(bottom=0.9)
    ax1.grid(True, axis="y", alpha=0.3)
    ax1.legend(fontsize=8.5)

    plt.tight_layout()
    fig.savefig(chart_png_path)
    plt.close(fig)

    # --- 2. Compute summary statistics for Markdown report ---
    total_rows = len(df)
    n_cells = int(df["cell_id"].nunique())
    t_min = df["timestamp_local"].min()
    t_max = df["timestamp_local"].max()

    split_tbl = (
        df.groupby("split", observed=True)
        .agg(
            rows=("alpha", "count"),
            cells=("cell_id", "nunique"),
            t_start=("timestamp_local", "min"),
            t_end=("timestamp_local", "max"),
            alpha_mean=("alpha", "mean"),
            alpha_p95=("alpha", lambda s: float(np.percentile(s, 95))),
        )
        .reindex(["train", "valid", "test"])
    )

    rc_tbl = (
        df.groupby(["road_class", "label_source"], observed=True)
        .agg(
            rows=("alpha", "count"),
            cells=("cell_id", "nunique"),
            urban_pct=("is_urban", lambda s: 100.0 * float(s.mean())),
            alpha_dry=("alpha", lambda s: float(s[df.loc[s.index, "precipitation"] == 0.0].mean())),
            alpha_rain=("alpha", lambda s: float(s[df.loc[s.index, "precipitation"] >= 2.5].mean())),
            alpha_p95=("alpha", lambda s: float(np.percentile(s, 95))),
            alpha_max=("alpha", "max"),
        )
        .reset_index()
    )

    n_dry = int((df["precipitation"] == 0.0).sum())
    n_light = int(((df["precipitation"] >= 0.1) & (df["precipitation"] < 2.5)).sum())
    n_mod = int(((df["precipitation"] >= 2.5) & (df["precipitation"] < 7.6)).sum())
    n_heavy = int((df["precipitation"] >= 7.6).sum())
    n_snow = int((df["snowfall"] > 0.0).sum())
    n_icy = int((df["icy"] == 1).sum())
    n_hol = int((df["is_holiday"] == 1).sum())
    n_urban = int((df["is_urban"] == 1).sum())
    n_rural = int((df["is_urban"] == 0).sum())

    hours_cov = int(df["hour"].nunique())
    dow_cov = int(df["day_of_week"].nunique())
    months_cov = int(df["month"].nunique())

    rel_chart = os.path.basename(chart_png_path)
    lines = [
        "# Phase 7 (Giai đoạn 1) — Báo cáo Dữ liệu Huấn luyện (`dataset.parquet`)",
        "",
        f"- **File dữ liệu đầu ra:** `data/phase7/dataset.parquet`",
        f"- **Tổng số dòng:** `{total_rows:,}` dòng (`1 loại đường × 1 ô 0.1° × 1 giờ`)",
        f"- **Số ô bản đồ có dữ liệu:** `{n_cells}` / `2,765` ô lưới Washington `0.1°`",
        f"- **Khoảng thời gian (giờ Seattle `America/Los_Angeles`):** `{t_min}` → `{t_max}`",
        f"- **Độ phủ thời gian:** `{hours_cov}/24` giờ × `{dow_cov}/7` thứ × `{months_cov}/12` tháng",
        f"- **Số ô trống (NaN/Null) trên toàn bộ 24 cột:** `0`",
        "",
        "---",
        "",
        "## 1. Thống kê theo tập chia thời gian (`split`)",
        "",
        "| Tập (`split`) | Số dòng | Tỷ lệ | Số ô | Từ thời điểm | Đến thời điểm | `alpha` TB | `alpha` P95 |",
        "|---|---:|---:|---:|---|---|---:|---:|",
    ]
    for sp in ("train", "valid", "test"):
        if sp not in split_tbl.index or pd.isna(split_tbl.loc[sp, "rows"]):
            continue
        r = split_tbl.loc[sp]
        pct = 100.0 * float(r["rows"]) / total_rows
        lines.append(
            f"| `{sp}` | {int(r['rows']):,} | {pct:.1f}% | {int(r['cells'])} | `{r['t_start']}` | `{r['t_end']}` | {r['alpha_mean']:.3f} | {r['alpha_p95']:.3f} |"
        )

    lines.extend(
        [
            "",
            "## 2. Thống kê theo loại đường (`road_class`) & nguồn đáp án (`label_source`)",
            "",
            "| Loại đường (`road_class`) | Nguồn nhãn | Số dòng | Số ô | Tỷ lệ đô thị | `alpha` Khô (0 mm) | `alpha` Mưa (>=2.5 mm/h) | `alpha` P95 | `alpha` Max |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for _, r in rc_tbl.iterrows():
        lines.append(
            f"| `{r['road_class']}` | `{r['label_source']}` | {int(r['rows']):,} | {int(r['cells'])} | "
            f"{r['urban_pct']:.1f}% | {r['alpha_dry']:.3f} | {r['alpha_rain']:.3f} | {r['alpha_p95']:.3f} | {r['alpha_max']:.3f} |"
        )

    lines.extend(
        [
            "",
            "## 3. Độ phong phú thời tiết, ngày lễ & không gian",
            "",
            "| Nhóm điều kiện | Số dòng mẫu | Tỷ lệ |",
            "|---|---:|---:|",
            f"| Khô ráo (`precipitation == 0 mm`) | {n_dry:,} | {100.0 * n_dry / total_rows:.2f}% |",
            f"| Mưa nhỏ (`0.1 – 2.5 mm/h`) | {n_light:,} | {100.0 * n_light / total_rows:.2f}% |",
            f"| Mưa vừa (`2.5 – 7.6 mm/h`) | {n_mod:,} | {100.0 * n_mod / total_rows:.2f}% |",
            f"| Mưa to (`>= 7.6 mm/h`) | {n_heavy:,} | {100.0 * n_heavy / total_rows:.2f}% |",
            f"| Có tuyết rơi (`snowfall > 0`) | {n_snow:,} | {100.0 * n_snow / total_rows:.2f}% |",
            f"| Đường nguy cơ đóng băng (`icy == 1`) | {n_icy:,} | {100.0 * n_icy / total_rows:.2f}% |",
            f"| Ngày lễ bang WA & Liên bang (`is_holiday == 1`) | {n_hol:,} | {100.0 * n_hol / total_rows:.2f}% |",
            f"| Trong thành phố (`is_urban == 1`) | {n_urban:,} | {100.0 * n_urban / total_rows:.2f}% |",
            f"| Ngoại ô / Nông thôn (`is_urban == 0`) | {n_rural:,} | {100.0 * n_rural / total_rows:.2f}% |",
            "",
            "## 4. Biểu đồ trực quan `alpha` lúc mưa vs khô",
            "",
            f"![Biểu đồ alpha lúc mưa vs khô](./{rel_chart})",
            "",
            "## 5. Kiểm tra chống rò rỉ & tính sẵn sàng cho Giai đoạn 2",
            "",
            "- **Không rò rỉ đầu vào:** Các cột lưu lượng xe (`veh_count`, `volume`), mật độ, tốc độ tức thời đều đã bị loại bỏ hoàn toàn khỏi `dataset.parquet` (chỉ dùng nội bộ lúc tính đáp án `alpha`).",
            "- **Chia tập nghiêm ngặt theo thời gian:** `train` (năm 2024), `valid` (6 tháng đầu 2025), `test` (6 tháng cuối 2025) tách rời tuyệt đối theo mốc thời gian thực UTC.",
            "- **Xử lý múi giờ & DST:** Toàn bộ chuỗi thời gian ghép qua khóa UTC chuẩn trước khi đổi về `America/Los_Angeles`, xử lý chính xác ngày mất giờ tháng 3 và lặp giờ tháng 11.",
            "",
        ]
    )

    with open(report_md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print(f"[build_dataset] Wrote report -> {report_md_path} and chart -> {chart_png_path}")


def build_dataset_pipeline(
    wsdot_parquet: str = "data/phase7/wsdot_cabinets_hourly.parquet",
    street_parquet: str = "data/phase7/street_base.parquet",
    weather_parquet: str = "data/phase7/weather_history.parquet",
    urban_npz: str = "data/phase7/urban_grid.npz",
    factors_yaml: str = "config/phase7_literature_factors.yaml",
    out_parquet: str = "data/phase7/dataset.parquet",
    report_md: str = "docs/reports/phase-7-data.md",
    chart_png: str = "docs/reports/phase-7-alpha-rain-vs-dry.png",
) -> pd.DataFrame:
    wsdot_df = pd.read_parquet(wsdot_parquet)
    street_df = pd.read_parquet(street_parquet)
    weather_df = pd.read_parquet(weather_parquet)
    ug = UrbanGrid.load(urban_npz)
    cfg = load_literature_factors(factors_yaml)

    cache_dir = os.path.join(os.path.dirname(os.path.abspath(out_parquet)), "cache")
    cab_meta_path = os.path.join(cache_dir, "wsdot_cabinets.parquet")
    st_meta_path = os.path.join(cache_dir, "seattle_streets.parquet")
    cab_meta = pd.read_parquet(cab_meta_path) if os.path.isfile(cab_meta_path) else None
    st_meta = pd.read_parquet(st_meta_path) if os.path.isfile(st_meta_path) else None

    df = assemble_dataset(
        wsdot_cab_df=wsdot_df,
        street_base_df=street_df,
        weather_df=weather_df,
        urban_grid=ug,
        factors_cfg=cfg,
        wsdot_cab_meta=cab_meta,
        seattle_streets_meta=st_meta,
        require_all_road_classes=True,
    )

    os.makedirs(os.path.dirname(os.path.abspath(out_parquet)), exist_ok=True)
    tmp_out = f"{out_parquet}.tmp"
    df.to_parquet(tmp_out, index=False)
    os.replace(tmp_out, out_parquet)
    print(f"[build_dataset] Saved final dataset ({len(df):,} rows, {len(df.columns)} cols) -> {out_parquet}")

    write_data_report(df, report_md_path=report_md, chart_png_path=chart_png)
    return df


def main() -> None:
    parser = argparse.ArgumentParser(description="Assemble final Phase 7 dataset.parquet and data report")
    parser.add_argument("--wsdot", default="data/phase7/wsdot_cabinets_hourly.parquet")
    parser.add_argument("--street", default="data/phase7/street_base.parquet")
    parser.add_argument("--weather", default="data/phase7/weather_history.parquet")
    parser.add_argument("--urban", default="data/phase7/urban_grid.npz")
    parser.add_argument("--factors", default="config/phase7_literature_factors.yaml")
    parser.add_argument("--out", default="data/phase7/dataset.parquet")
    parser.add_argument("--report", default="docs/reports/phase-7-data.md")
    parser.add_argument("--chart", default="docs/reports/phase-7-alpha-rain-vs-dry.png")
    args = parser.parse_args()

    build_dataset_pipeline(
        wsdot_parquet=args.wsdot,
        street_parquet=args.street,
        weather_parquet=args.weather,
        urban_npz=args.urban,
        factors_yaml=args.factors,
        out_parquet=args.out,
        report_md=args.report,
        chart_png=args.chart,
    )


if __name__ == "__main__":
    main()
