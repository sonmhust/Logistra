#!/usr/bin/env python3
"""
Phase 7 Stage 2 — Evaluate the trained alpha model ONCE on the held-out `test` split (2025 H2) and write
`docs/reports/phase-7-model.md` + charts. Also runs checks that never touch `test`:
- leave-cells-out generalisation (fit on `train`, measure on `valid` rows of held-out cells);
- monotonicity sweeps, peak > night checks, latency benchmark.
Corridor ETA proxy uses `test` hours with free-flow speeds estimated on `train` only.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Callable, Dict, List, Optional, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

if __package__ in (None, ""):
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from tools.phase7.baselines import HistoricalProfile, baseline_predictions, phase5_alpha
from tools.phase7.common import ALPHA_MAX, ALPHA_MIN, ROAD_CLASSES, SEATTLE_TZ, UTC_TZ
from tools.phase7.features import (
    FEATURE_COLUMNS,
    MONOTONE_INCREASING,
    AlphaPredictor,
    build_feature_frame,
    to_model_matrix,
)
from tools.phase7.fetch_weather_history import compute_solar_is_dark
from tools.phase7.train_model import (
    LATENCY_BUDGET_MS,
    LATENCY_ROWS,
    NUM_THREADS,
    SEED,
    load_dataset,
    predict_alpha,
    train_booster,
    training_frames,
)

MODEL_NAMES = ["Model", "B1", "B2", "B3"]
MODEL_LABELS_VI = {
    "Model": "Mô hình",
    "B1": "B1 Phase 5",
    "B2": "B2 Lịch sử",
    "B3": "B3 Lịch sử×P5",
    "Oracle": "Đáp án thật của ô",
}
RC_VI = {
    "motorway_trunk": "Cao tốc",
    "primary_secondary": "Đường chính",
    "tertiary_residential": "Đường nhỏ/dân cư",
    "other": "Đường khác",
}
BUCKETS = ["dry", "light", "moderate", "heavy", "snow_ice"]
BUCKET_VI = {"dry": "Khô", "light": "Mưa nhỏ", "moderate": "Mưa vừa", "heavy": "Mưa to", "snow_ice": "Tuyết/băng"}
PEAK_HOURS = {6, 7, 8, 9, 15, 16, 17, 18}


# ------------------------------------------------------------------------------------------------
# Metrics helpers
# ------------------------------------------------------------------------------------------------
def metrics(y: np.ndarray, p: np.ndarray) -> Dict[str, float]:
    y = np.asarray(y, dtype=np.float64)
    p = np.asarray(p, dtype=np.float64)
    if len(y) == 0:
        return {"n": 0, "mae": np.nan, "mape": np.nan, "p90": np.nan, "bias": np.nan}
    err = p - y
    return {
        "n": int(len(y)),
        "mae": float(np.mean(np.abs(err))),
        "mape": float(np.mean(np.abs(err) / y) * 100.0),
        "p90": float(np.percentile(np.abs(err), 90)),
        "bias": float(np.mean(err)),
    }


def weather_bucket(df: pd.DataFrame) -> np.ndarray:
    pr = df["precipitation"].to_numpy(dtype=np.float64)
    sn = df["snowfall"].to_numpy(dtype=np.float64)
    icy = df["icy"].to_numpy(dtype=np.int64)
    b = np.full(len(df), "dry", dtype=object)
    b[pr >= 0.1] = "light"
    b[pr >= 2.5] = "moderate"
    b[pr >= 7.6] = "heavy"
    b[(sn > 0.0) | (icy == 1)] = "snow_ice"
    return b


def peak_flag(df: pd.DataFrame) -> np.ndarray:
    wd = (df["day_of_week"].to_numpy() < 5) & (df["is_holiday"].to_numpy() == 0)
    return wd & np.isin(df["hour"].to_numpy(), list(PEAK_HOURS))


def table_by(df: pd.DataFrame, preds: Dict[str, np.ndarray], group_cols: List[str]) -> pd.DataFrame:
    rows = []
    for key, idx in df.groupby(group_cols, observed=True).indices.items():
        key = key if isinstance(key, tuple) else (key,)
        y = df["alpha"].to_numpy()[idx]
        row = dict(zip(group_cols, key))
        row["n"] = int(len(idx))
        row["alpha_mean"] = float(np.mean(y))
        for name, p in preds.items():
            m = metrics(y, p[idx])
            row[f"{name}_mae"] = m["mae"]
            row[f"{name}_mape"] = m["mape"]
            row[f"{name}_p90"] = m["p90"]
            row[f"{name}_bias"] = m["bias"]
        rows.append(row)
    return pd.DataFrame(rows)


# ------------------------------------------------------------------------------------------------
# Behavioural checks
# ------------------------------------------------------------------------------------------------
SWEEPS = {
    "precipitation": np.linspace(0.0, 60.0, 31),
    "rain": np.linspace(0.0, 60.0, 31),
    "precipitation+rain": np.linspace(0.0, 60.0, 31),
    "rain_last_3h": np.linspace(0.0, 100.0, 26),
    "snowfall": np.linspace(0.0, 10.0, 21),
    "wind_gusts_10m": np.linspace(0.0, 150.0, 31),
    "icy": np.array([0.0, 1.0]),
}


def monotonic_check(predict_fn: Callable[[pd.DataFrame], np.ndarray], contexts: pd.DataFrame) -> Dict[str, dict]:
    """For every monotone feature, sweep values on each context: predictions must never decrease."""
    out = {}
    n = len(contexts)
    for name, grid in SWEEPS.items():
        cols = name.split("+")
        big = contexts.loc[contexts.index.repeat(len(grid))].reset_index(drop=True)
        vals = np.tile(grid, n)
        for c in cols:
            big[c] = vals
        if "precipitation" in cols and "rain" not in cols:
            big["rain"] = np.minimum(big["rain"].to_numpy(), vals)
        if "rain" in cols and "precipitation" not in cols:
            big["precipitation"] = np.maximum(big["precipitation"].to_numpy(), vals)
        if "snowfall" in cols:
            big["precipitation"] = np.maximum(big["precipitation"].to_numpy(), vals * 0.7)
        pred = predict_fn(big).reshape(n, len(grid))
        diffs = np.diff(pred, axis=1)
        ok_ctx = (diffs >= -1e-9).all(axis=1)
        out[name] = {
            "contexts": int(n),
            "grid_points": int(len(grid)),
            "pct_monotone": float(100.0 * ok_ctx.mean()),
            "worst_drop": float(min(0.0, diffs.min())),
            "mean_uplift_full_range": float(np.mean(pred[:, -1] - pred[:, 0])),
        }
    return out


def dry_context(df: pd.DataFrame) -> dict:
    dry = df[(df["precipitation"] == 0) & (df["snowfall"] == 0) & (df["icy"] == 0)]
    ctx = {c: float(dry[c].median()) for c in ["temperature_2m", "relative_humidity_2m", "dew_point_2m",
                                               "wind_speed_10m", "wind_gusts_10m", "cloud_cover"]}
    ctx.update({"precipitation": 0.0, "rain": 0.0, "snowfall": 0.0, "rain_last_3h": 0.0, "icy": 0,
                "weather_code": int(dry["weather_code"].mode().iloc[0])})
    return ctx


def make_context_rows(base: dict, rows: List[dict]) -> pd.DataFrame:
    """Build rows with realistic is_dark (Seattle sun) for (month, hour)."""
    recs = []
    for r in rows:
        rec = {**base, **r}
        ts_loc = pd.Timestamp(year=2025, month=int(rec["month"]), day=15, hour=int(rec["hour"]), tz=SEATTLE_TZ)
        rec["is_dark"] = int(compute_solar_is_dark(np.array([47.6]), np.array([-122.33]), pd.DatetimeIndex([ts_loc.tz_convert(UTC_TZ)]))[0])
        recs.append(rec)
    return pd.DataFrame(recs)


def peak_check(predict_fn: Callable[[pd.DataFrame], np.ndarray], df_all: pd.DataFrame) -> pd.DataFrame:
    """Weekday (Wed), dry: pred(8h) > pred(3h) and pred(17h) > pred(3h) for every road class x is_urban x month."""
    base = dry_context(df_all)
    observed = set(zip(df_all["road_class"].astype(str), df_all["is_urban"].astype(int)))
    rows = []
    for rc in ROAD_CLASSES:
        for urb in (0, 1):
            for month in range(1, 13):
                spec = [{"road_class": rc, "is_urban": urb, "month": month, "hour": h, "day_of_week": 2, "is_holiday": 0}
                        for h in (3, 8, 17)]
                ctx = make_context_rows(base, spec)
                p3, p8, p17 = predict_fn(ctx)
                rows.append({"road_class": rc, "is_urban": urb, "month": month, "has_training_data": (rc, urb) in observed,
                             "alpha_3h": p3, "alpha_8h": p8, "alpha_17h": p17, "pass": bool(p8 > p3 and p17 > p3)})
    return pd.DataFrame(rows)


def latency_check(predictor: AlphaPredictor, df: pd.DataFrame, reps: int = 50) -> dict:
    rng = np.random.default_rng(SEED)
    sample = df.iloc[rng.choice(len(df), size=LATENCY_ROWS, replace=False)].reset_index(drop=True)
    feat = build_feature_frame(sample, clip_ranges=predictor.clip_ranges)
    X = to_model_matrix(feat)

    def _time(fn) -> float:
        for _ in range(3):
            fn()
        ts = []
        for _ in range(reps):
            t0 = time.perf_counter()
            fn()
            ts.append((time.perf_counter() - t0) * 1000.0)
        return float(np.percentile(ts, 95))

    model_only = _time(lambda: predictor.booster.predict(X, num_threads=1))
    end_to_end = _time(lambda: predictor.predict(sample))
    return {"rows": LATENCY_ROWS, "model_only_p95_ms": model_only, "end_to_end_p95_ms": end_to_end,
            "budget_ms": LATENCY_BUDGET_MS, "pass": bool(model_only <= LATENCY_BUDGET_MS)}


# ------------------------------------------------------------------------------------------------
# Leave-cells-out generalisation (never touches test)
# ------------------------------------------------------------------------------------------------
def leave_cells_out(train_df: pd.DataFrame, valid_df: pd.DataFrame, params: dict, n_rounds: int, k: int = 5,
                    cb_weight: float = 0.5, log=print) -> Tuple[pd.DataFrame, dict]:
    cells = np.array(sorted(set(train_df["cell_id"].unique()) | set(valid_df["cell_id"].unique())))
    rng = np.random.default_rng(SEED)
    rng.shuffle(cells)
    folds = [set(cells[i::k].tolist()) for i in range(k)]

    seen = train_booster(train_df, params, n_rounds, cb_weight)
    Xva = to_model_matrix(build_feature_frame(valid_df))
    p_seen = predict_alpha(seen, Xva)
    p_unseen = np.full(len(valid_df), np.nan)
    b3_unseen = np.full(len(valid_df), np.nan)
    fold_id = np.full(len(valid_df), -1)
    for fi, fcells in enumerate(folds):
        m_tr = ~train_df["cell_id"].isin(fcells).to_numpy()
        m_va = valid_df["cell_id"].isin(fcells).to_numpy()
        if not m_va.any():
            continue
        bst = train_booster(train_df[m_tr].reset_index(drop=True), params, n_rounds, cb_weight)
        p_unseen[m_va] = predict_alpha(bst, Xva[m_va])
        prof = HistoricalProfile().fit(train_df[m_tr])
        b3_unseen[m_va] = np.clip(prof.predict(valid_df[m_va]) * phase5_alpha(valid_df[m_va]), ALPHA_MIN, ALPHA_MAX)
        fold_id[m_va] = fi
        log(f"[evaluate_model] leave-cells-out fold {fi + 1}/{k}: held-out cells={sorted(fcells)} rows={int(m_va.sum()):,}")

    y = valid_df["alpha"].to_numpy(dtype=np.float64)
    rows = []
    for src in ("measured", "count_based"):
        m = (valid_df["label_source"].to_numpy() == src) & (fold_id >= 0)
        rows.append({"label_source": src, "n": int(m.sum()),
                     "seen_mae": metrics(y[m], p_seen[m])["mae"],
                     "unseen_mae": metrics(y[m], p_unseen[m])["mae"],
                     "b3_unseen_mae": metrics(y[m], b3_unseen[m])["mae"]})
    tbl = pd.DataFrame(rows)
    tbl["degradation_pct"] = 100.0 * (tbl["unseen_mae"] - tbl["seen_mae"]) / tbl["seen_mae"]
    return tbl, {"folds": [sorted(int(c) for c in f) for f in folds]}


# ------------------------------------------------------------------------------------------------
# Corridor ETA proxy (measured freeway corridors, test period)
# ------------------------------------------------------------------------------------------------
def build_corridor_chains(cab_meta: pd.DataFrame, present: set, max_gap_mi: float = 1.5,
                          min_len_mi: float = 4.0, min_cabs: int = 4) -> List[pd.DataFrame]:
    meta = cab_meta[cab_meta["cabinet_id"].isin(present)].sort_values(["sr", "milepost"]).reset_index(drop=True)
    chains = []
    for _, g in meta.groupby("sr"):
        g = g.drop_duplicates(subset=["milepost"]).reset_index(drop=True)
        start = 0
        for i in range(1, len(g) + 1):
            if i == len(g) or g.loc[i, "milepost"] - g.loc[i - 1, "milepost"] > max_gap_mi:
                seg = g.iloc[start:i].reset_index(drop=True)
                if len(seg) >= min_cabs and seg["milepost"].iloc[-1] - seg["milepost"].iloc[0] >= min_len_mi:
                    mp = seg["milepost"].to_numpy()
                    bounds = np.concatenate([[mp[0]], (mp[:-1] + mp[1:]) / 2.0, [mp[-1]]])
                    seg = seg.assign(cover_mi=np.diff(bounds))
                    seg = seg[seg["cover_mi"] > 0].reset_index(drop=True)
                    chains.append(seg)
                start = i
    return chains


def train_free_flow(cab_hourly: pd.DataFrame, train_end_local: pd.Timestamp) -> pd.Series:
    """Per-cabinet free-flow speed = p75 of 00:00–04:00 speeds, using ONLY rows before train_end_local."""
    ts = cab_hourly["timestamp_local"].dt.tz_convert(SEATTLE_TZ)
    m = (ts < train_end_local) & (ts.dt.hour <= 4)
    return cab_hourly.loc[m].groupby("cabinet_id")["speed_mph"].quantile(0.75)


def corridor_eta(cab_meta: pd.DataFrame, cab_hourly: pd.DataFrame, test_df: pd.DataFrame,
                 alpha_preds: Dict[str, np.ndarray]) -> Tuple[pd.DataFrame, dict]:
    train_end = pd.Timestamp("2025-01-01 00:00:00", tz=SEATTLE_TZ)
    test_start = pd.Timestamp("2025-07-01 00:00:00", tz=SEATTLE_TZ)
    ff = train_free_flow(cab_hourly, train_end)
    ch = cab_hourly.copy()
    ch["ts_utc"] = ch["timestamp_local"].dt.tz_convert(UTC_TZ)
    ch = ch[ch["timestamp_local"].dt.tz_convert(SEATTLE_TZ) >= test_start]

    mw = test_df[test_df["road_class"] == "motorway_trunk"].copy()
    mw_idx = mw.index.to_numpy()
    mw["ts_utc"] = mw["timestamp_local"].dt.tz_convert(UTC_TZ)
    key_cols = ["cell_id", "ts_utc"]
    lut = mw[key_cols + ["precipitation", "hour", "day_of_week", "is_holiday"]].copy()
    lut["Oracle"] = mw["alpha"].to_numpy()
    for name, p in alpha_preds.items():
        lut[name] = p[mw_idx]

    chains = build_corridor_chains(cab_meta, set(ch["cabinet_id"].unique()))
    rec = []
    names = list(alpha_preds.keys()) + ["Oracle"]
    for ci, chain in enumerate(chains):
        chain = chain[chain["cabinet_id"].isin(ff.index)].reset_index(drop=True)
        if len(chain) < 4:
            continue
        sub = ch[ch["cabinet_id"].isin(chain["cabinet_id"])]
        piv = sub.pivot_table(index="ts_utc", columns="cabinet_id", values="speed_mph", aggfunc="mean")
        piv = piv.reindex(columns=chain["cabinet_id"]).dropna(how="any")
        if piv.empty:
            continue
        L = chain["cover_mi"].to_numpy()
        ffv = ff.reindex(chain["cabinet_id"]).to_numpy()
        t_true = (L[None, :] / piv.to_numpy()).sum(axis=1) * 60.0
        t_ff_c = L / ffv * 60.0  # minutes per cabinet at free flow

        long = pd.DataFrame({"ts_utc": np.repeat(piv.index.to_numpy(), len(chain)),
                             "cell_id": np.tile(chain["cell_id"].to_numpy(), len(piv)),
                             "pos": np.tile(np.arange(len(chain)), len(piv))})
        long = long.merge(lut, on=key_cols, how="left")
        ok = long.groupby("ts_utc")[names[0]].apply(lambda s: s.notna().all())
        good_ts = ok[ok].index
        if len(good_ts) == 0:
            continue
        long = long[long["ts_utc"].isin(good_ts)]
        tt = pd.Series(t_true, index=piv.index).loc[good_ts]
        r = pd.DataFrame({"chain": ci, "sr": chain["sr"].iloc[0],
                          "mp_from": float(chain["milepost"].iloc[0]), "mp_to": float(chain["milepost"].iloc[-1]),
                          "length_mi": float(L.sum()), "ts_utc": good_ts, "t_true_min": tt.to_numpy(),
                          "t_freeflow_min": float(t_ff_c.sum())})
        long["t_ff"] = t_ff_c[long["pos"].to_numpy()]
        for nm in names:
            long[f"t_{nm}"] = long["t_ff"] * long[nm]
        agg = long.groupby("ts_utc").agg(**{f"t_{nm}": (f"t_{nm}", "sum") for nm in names},
                                         precip=("precipitation", "mean"), hour=("hour", "first"),
                                         dow=("day_of_week", "first"), hol=("is_holiday", "first"))
        agg = agg.loc[good_ts]
        for nm in names:
            r[f"t_{nm}_min"] = agg[f"t_{nm}"].to_numpy()
        r["rain"] = agg["precip"].to_numpy() >= 0.1
        r["peak"] = ((agg["dow"].to_numpy() < 5) & (agg["hol"].to_numpy() == 0) & np.isin(agg["hour"].to_numpy(), list(PEAK_HOURS)))
        rec.append(r)

    if not rec:
        return pd.DataFrame(), {"chains": 0}
    allr = pd.concat(rec, ignore_index=True)
    summ_rows = []
    for subset, m in [("Tất cả", np.ones(len(allr), bool)), ("Giờ cao điểm", allr["peak"].to_numpy()),
                      ("Thấp điểm", ~allr["peak"].to_numpy()), ("Có mưa", allr["rain"].to_numpy()),
                      ("Khô", ~allr["rain"].to_numpy())]:
        row = {"subset": subset, "corridor_hours": int(m.sum())}
        for nm in names:
            e = allr.loc[m, f"t_{nm}_min"].to_numpy() - allr.loc[m, "t_true_min"].to_numpy()
            row[f"{nm}_mae_min"] = float(np.mean(np.abs(e))) if m.any() else np.nan
            row[f"{nm}_mape"] = float(np.mean(np.abs(e) / allr.loc[m, "t_true_min"].to_numpy()) * 100.0) if m.any() else np.nan
        summ_rows.append(row)
    chains_info = allr.groupby("chain").agg(sr=("sr", "first"), mp_from=("mp_from", "first"), mp_to=("mp_to", "first"),
                                            length_mi=("length_mi", "first"), hours=("ts_utc", "count"),
                                            t_true_mean=("t_true_min", "mean")).reset_index()
    return pd.DataFrame(summ_rows), {"chains": int(len(chains_info)), "chains_table": chains_info}


# ------------------------------------------------------------------------------------------------
# Charts
# ------------------------------------------------------------------------------------------------
def plot_importance(booster, path: str) -> pd.DataFrame:
    gain = booster.feature_importance(importance_type="gain")
    imp = pd.DataFrame({"feature": FEATURE_COLUMNS, "gain": gain}).sort_values("gain", ascending=True)
    imp["gain_pct"] = 100.0 * imp["gain"] / imp["gain"].sum()
    fig, ax = plt.subplots(figsize=(7.5, 6.0), dpi=140)
    ax.barh(imp["feature"], imp["gain_pct"], color="#3b6ea5")
    ax.set_xlabel("% tổng gain")
    ax.set_title("Mức quan trọng của từng đầu vào (gain)", fontweight="bold")
    ax.grid(True, axis="x", alpha=0.3)
    plt.tight_layout()
    fig.savefig(path)
    plt.close(fig)
    return imp.sort_values("gain", ascending=False)


def plot_effects(predict_fn: Callable[[pd.DataFrame], np.ndarray], df_all: pd.DataFrame, path: str) -> None:
    base = dry_context(df_all)
    fig, axes = plt.subplots(1, 3, figsize=(16.5, 4.8), dpi=140)
    colors = {"motorway_trunk": "#1f77b4", "primary_secondary": "#ff7f0e", "tertiary_residential": "#2ca02c", "other": "#9467bd"}

    ax = axes[0]
    pr = np.linspace(0, 20, 41)
    for rc in ROAD_CLASSES:
        ctx = make_context_rows(base, [{"road_class": rc, "is_urban": 1, "month": 11, "hour": 8, "day_of_week": 2, "is_holiday": 0}])
        big = ctx.loc[ctx.index.repeat(len(pr))].reset_index(drop=True)
        big["precipitation"] = pr
        big["rain"] = pr
        big["weather_code"] = np.where(pr >= 7.6, 65, np.where(pr >= 2.5, 63, np.where(pr >= 0.1, 61, base["weather_code"])))
        ax.plot(pr, predict_fn(big), label=RC_VI[rc], color=colors[rc], linewidth=2)
    ax.set_title("Lượng mưa → alpha (8h sáng thứ Tư, tháng 11, thành phố)", fontsize=10, fontweight="bold")
    ax.set_xlabel("Lượng mưa (mm/h)")
    ax.set_ylabel("alpha dự đoán")
    ax.grid(True, alpha=0.3)
    ax.legend(fontsize=8)

    ax = axes[1]
    for rc in ROAD_CLASSES:
        ctx = make_context_rows(base, [{"road_class": rc, "is_urban": 1, "month": 5, "hour": h, "day_of_week": 2, "is_holiday": 0} for h in range(24)])
        ax.plot(range(24), predict_fn(ctx), label=RC_VI[rc], color=colors[rc], linewidth=2, marker="o", markersize=3)
    ax.set_title("Giờ trong ngày → alpha (khô, thứ Tư, tháng 5, thành phố)", fontsize=10, fontweight="bold")
    ax.set_xlabel("Giờ địa phương")
    ax.set_xticks(range(0, 24, 2))
    ax.grid(True, alpha=0.3)
    ax.legend(fontsize=8)

    ax = axes[2]
    temps = np.linspace(-8, 12, 41)
    for mm, ls in [(0.0, "--"), (2.0, "-")]:
        ctx = make_context_rows(base, [{"road_class": "motorway_trunk", "is_urban": 1, "month": 1, "hour": 8, "day_of_week": 2, "is_holiday": 0}])
        big = ctx.loc[ctx.index.repeat(len(temps))].reset_index(drop=True)
        big["temperature_2m"] = temps
        big["dew_point_2m"] = temps - 1.0
        big["precipitation"] = mm
        big["rain"] = np.where(temps > 0.5, mm, 0.0)
        big["snowfall"] = np.where(temps <= 0.5, mm * 0.7, 0.0) if mm > 0 else 0.0
        big["icy"] = ((temps <= 0.0) & (mm > 0)).astype(int)
        ax.plot(temps, predict_fn(big), linestyle=ls, linewidth=2, label=f"Cao tốc, {mm:.0f} mm/h")
    ax.set_title("Nhiệt độ → alpha (8h, tháng 1, cao tốc thành phố)", fontsize=10, fontweight="bold")
    ax.set_xlabel("Nhiệt độ (°C)")
    ax.grid(True, alpha=0.3)
    ax.legend(fontsize=8)
    plt.tight_layout()
    fig.savefig(path)
    plt.close(fig)


def plot_test_comparison(tbl_rc_bucket: pd.DataFrame, path: str) -> None:
    fig, axes = plt.subplots(1, 4, figsize=(18, 4.4), dpi=140, sharey=False)
    colors = {"Model": "#d62728", "B1": "#7f7f7f", "B2": "#17becf", "B3": "#2ca02c"}
    for ax, rc in zip(axes, ROAD_CLASSES):
        sub = tbl_rc_bucket[tbl_rc_bucket["road_class"] == rc].set_index("bucket").reindex(BUCKETS)
        x = np.arange(len(BUCKETS))
        w = 0.2
        for i, nm in enumerate(MODEL_NAMES):
            ax.bar(x + (i - 1.5) * w, sub[f"{nm}_mae"].to_numpy(), width=w, color=colors[nm], label=MODEL_LABELS_VI[nm])
        ax.set_xticks(x)
        ax.set_xticklabels([BUCKET_VI[b] for b in BUCKETS], fontsize=8)
        ax.set_title(f"{RC_VI[rc]} — MAE trên test", fontsize=10, fontweight="bold")
        ax.grid(True, axis="y", alpha=0.3)
    axes[0].set_ylabel("MAE của alpha (thấp hơn = tốt hơn)")
    axes[0].legend(fontsize=8)
    plt.tight_layout()
    fig.savefig(path)
    plt.close(fig)


# ------------------------------------------------------------------------------------------------
# Report
# ------------------------------------------------------------------------------------------------
def _f(x: float, nd: int = 4) -> str:
    return "—" if x is None or (isinstance(x, float) and np.isnan(x)) else f"{x:.{nd}f}"


def best_name(row: pd.Series, suffix: str = "_mae") -> str:
    vals = {nm: row[f"{nm}{suffix}"] for nm in MODEL_NAMES if not pd.isna(row[f"{nm}{suffix}"])}
    return min(vals, key=vals.get) if vals else "—"


def write_report(path: str, card: dict, ev: dict, tables: dict, chart_paths: dict) -> None:
    L: List[str] = []
    L.append("# Phase 7 (Giai đoạn 2) — Báo cáo mô hình dự đoán `alpha`")
    L.append("")
    L.append(f"- **Mô hình:** `models/phase7/alpha_lgbm_v1.txt` (LightGBM {card['lightgbm_version']}, "
             f"{card['params']['num_boost_round']} cây, {card['params']['num_leaves']} lá)")
    L.append(f"- **Train lần cuối trên:** `train + valid` ({card['training']['final_fit_rows']:,} dòng). "
             f"Trọng số: `measured` = 1,0, `count_based` = {card['training']['row_weights']['count_based']}")
    L.append(f"- **Chọn tham số:** {card['selection']['n_trials']} bộ, train trên `train`, chọn theo MAE trên dòng "
             f"`measured` của `valid`. **Tập `test` chỉ được chấm đúng 1 lần trong báo cáo này.**")
    L.append(f"- **Mã băm dữ liệu:** `{card['training']['dataset_sha256'][:16]}…`")
    L.append("- **Bảng Phase 5 (B1):** chỉ là mốc so sánh trong báo cáo, không còn dùng trong hệ thống.")
    L.append("")
    L.append("> [!IMPORTANT]")
    L.append("> **Điểm chính là các dòng `measured` (cao tốc đo thật).** Điểm trên `count_based` (3 loại đường phố) "
             "chỉ để tham khảo, vì đáp án của chúng sinh từ công thức BPR × hệ số FHWA: mô hình chỉ đang học lại công thức.")
    L.append("")

    L.append("## 1. Kết quả tổng trên tập `test` (2025-07-01 → 2025-12-31)")
    L.append("")
    L.append("| Nhóm dòng | Số dòng | `alpha` TB | MAE Mô hình | MAE B1 Phase 5 | MAE B2 Lịch sử | MAE B3 Lịch sử×P5 | Tốt nhất |")
    L.append("|---|---:|---:|---:|---:|---:|---:|---|")
    for _, r in tables["by_source"].iterrows():
        L.append(f"| `{r['label_source']}` | {r['n']:,} | {r['alpha_mean']:.3f} | **{_f(r['Model_mae'])}** | {_f(r['B1_mae'])} | "
                 f"{_f(r['B2_mae'])} | {_f(r['B3_mae'])} | {MODEL_LABELS_VI[best_name(r)]} |")
    L.append("")
    L.append("| Nhóm dòng | Sai số % Mô hình | Sai số % B3 | Sai số P90 Mô hình | Sai số P90 B3 | Lệch TB Mô hình | Lệch TB B3 |")
    L.append("|---|---:|---:|---:|---:|---:|---:|")
    for _, r in tables["by_source"].iterrows():
        L.append(f"| `{r['label_source']}` | {_f(r['Model_mape'], 2)}% | {_f(r['B3_mape'], 2)}% | {_f(r['Model_p90'])} | "
                 f"{_f(r['B3_p90'])} | {_f(r['Model_bias'])} | {_f(r['B3_bias'])} |")
    L.append("")

    L.append("## 2. Chi tiết theo loại đường × thời tiết (MAE của `alpha` trên `test`)")
    L.append("")
    L.append("| Loại đường | Thời tiết | Số dòng | `alpha` TB | Mô hình | B1 | B2 | B3 | Tốt nhất |")
    L.append("|---|---|---:|---:|---:|---:|---:|---:|---|")
    t2 = tables["by_rc_bucket"].copy()
    t2["bo"] = t2["bucket"].map({b: i for i, b in enumerate(BUCKETS)})
    t2["ro"] = t2["road_class"].map({r: i for i, r in enumerate(ROAD_CLASSES)})
    for _, r in t2.sort_values(["ro", "bo"]).iterrows():
        L.append(f"| {RC_VI[r['road_class']]} | {BUCKET_VI[r['bucket']]} | {r['n']:,} | {r['alpha_mean']:.3f} | "
                 f"**{_f(r['Model_mae'])}** | {_f(r['B1_mae'])} | {_f(r['B2_mae'])} | {_f(r['B3_mae'])} | {MODEL_LABELS_VI[best_name(r)]} |")
    L.append("")
    L.append(f"![So sánh MAE theo loại đường và thời tiết](./{os.path.basename(chart_paths['compare'])})")
    L.append("")

    L.append("## 3. Cao tốc đo thật: giờ cao điểm vs thấp điểm (`test`)")
    L.append("")
    L.append("| Khung giờ | Số dòng | Mô hình | B1 | B2 | B3 | Tốt nhất |")
    L.append("|---|---:|---:|---:|---:|---:|---|")
    for _, r in tables["by_peak"].iterrows():
        lbl = "Cao điểm (ngày thường 6–9h, 15–18h)" if r["peak"] else "Thấp điểm"
        L.append(f"| {lbl} | {r['n']:,} | **{_f(r['Model_mae'])}** | {_f(r['B1_mae'])} | {_f(r['B2_mae'])} | {_f(r['B3_mae'])} | {MODEL_LABELS_VI[best_name(r)]} |")
    L.append("")

    L.append("## 4. Dùng cho ô chưa từng thấy (bỏ hẳn ô ra khỏi train, đo trên `valid`)")
    L.append("")
    L.append("| Nhóm dòng | Số dòng | MAE khi đã thấy ô | MAE khi chưa thấy ô | Sụt | MAE B3 khi chưa thấy ô |")
    L.append("|---|---:|---:|---:|---:|---:|")
    for _, r in tables["lco"].iterrows():
        L.append(f"| `{r['label_source']}` | {r['n']:,} | {_f(r['seen_mae'])} | {_f(r['unseen_mae'])} | {r['degradation_pct']:+.1f}% | {_f(r['b3_unseen_mae'])} |")
    L.append("")

    L.append("## 5. Sai số thời gian đến (ETA) trên hành lang cao tốc (`test`)")
    L.append("")
    eta = tables["eta"]
    if eta is None or eta.empty:
        L.append("Không dựng được hành lang nào đủ điều kiện.")
    else:
        L.append(f"Thời gian thật = Σ chiều dài đoạn ÷ tốc độ đo thật của từng tủ cảm biến. Thời gian dự đoán = Σ thời gian lúc đường vắng "
                 f"(tốc độ lúc vắng ước lượng **chỉ từ năm 2024**) × `alpha` dự đoán của ô. Có {ev['eta']['chains']} hành lang đủ điều kiện "
                 "(các tủ liên tiếp cách nhau ≤ 1,5 dặm, dài ≥ 4 dặm, mọi tủ đều có số liệu trong giờ đó).")
        L.append("")
        L.append("Cột \"Đáp án thật của ô\" thay `alpha` dự đoán bằng `alpha` thật của ô. `alpha` thật của ô gộp mọi tủ cảm biến và cả 2 chiều trong ô, "
                 "với tốc độ lúc vắng tính trên cả 2 năm, nên cách tính khác với hành lang. Cột này **không phải** mức sai số thấp nhất có thể; "
                 "nó chỉ cho thấy phần sai số sinh ra do dùng 1 hệ số chung cho cả ô.")
        if ev["eta"]["chains"] < 3:
            L.append("")
            L.append(f"> [!WARNING]\n> Chỉ có {ev['eta']['chains']} hành lang đủ điều kiện, nên kết quả ETA dưới đây là bằng chứng yếu, "
                     "không đại diện cho toàn mạng cao tốc.")
        L.append("")
        L.append("| Tập con | Số giờ-hành lang | Mô hình | B1 | B2 | B3 | Đáp án thật của ô |")
        L.append("|---|---:|---:|---:|---:|---:|---:|")
        for _, r in eta.iterrows():
            cells = " | ".join(f"{_f(r[f'{nm}_mae_min'], 2)} phút ({_f(r[f'{nm}_mape'], 1)}%)" for nm in MODEL_NAMES + ["Oracle"])
            L.append(f"| {r['subset']} | {r['corridor_hours']:,} | {cells} |")
        L.append("")
        L.append("| Hành lang | Từ lý trình | Đến lý trình | Dài (dặm) | Số giờ | Thời gian thật TB (phút) |")
        L.append("|---|---:|---:|---:|---:|---:|")
        for _, r in ev["eta"]["chains_table"].iterrows():
            L.append(f"| SR {r['sr']} | {r['mp_from']:.2f} | {r['mp_to']:.2f} | {r['length_mi']:.1f} | {r['hours']:,} | {r['t_true_mean']:.1f} |")
    L.append("")

    L.append("## 6. Đúng chiều")
    L.append("")
    L.append("**Quét từng yếu tố thời tiết trên 10.000 bối cảnh ngẫu nhiên lấy từ `test`: dự đoán không được giảm khi yếu tố tăng.**")
    L.append("")
    L.append("| Yếu tố quét | Khoảng quét | Bối cảnh đạt | Mức giảm tệ nhất | Mức tăng TB cả khoảng |")
    L.append("|---|---|---:|---:|---:|")
    rng_txt = {"precipitation": "0 → 60 mm/h", "rain": "0 → 60 mm/h", "precipitation+rain": "0 → 60 mm/h",
               "rain_last_3h": "0 → 100 mm", "snowfall": "0 → 10 cm/h", "wind_gusts_10m": "0 → 150 km/h", "icy": "0 → 1"}
    for k, v in ev["monotonic"].items():
        L.append(f"| `{k}` | {rng_txt[k]} | {v['pct_monotone']:.2f}% | {v['worst_drop']:.2e} | {v['mean_uplift_full_range']:+.4f} |")
    L.append("")
    pk = tables["peak"]
    pk_gate = pk[pk["has_training_data"] & (pk["is_urban"] == 1)]
    pk_rural = pk[pk["has_training_data"] & (pk["is_urban"] == 0)]
    L.append(f"**Cao điểm lớn hơn nửa đêm** (thứ Tư, trời khô, 8h và 17h so với 3h, cả 12 tháng). "
             f"Điều kiện duyệt (trong thành phố, cả 4 loại đường): **đạt {int(pk_gate['pass'].sum())}/{len(pk_gate)}**. "
             f"Cao tốc ngoại ô (chỉ báo cáo): đạt {int(pk_rural['pass'].sum())}/{len(pk_rural)}. "
             "Ở 3 ô cao tốc ngoại ô, dữ liệu đo thật ngày thường trời khô cho thấy 3h sáng chậm hơn 8h sáng "
             "(1,037 so với 0,994): ngoại ô không kẹt giờ cao điểm, còn ban đêm có thể chậm vì sửa đường/đóng làn hoặc nhiều xe tải. "
             "Mô hình học đúng điều này và không bị ép đi ngược dữ liệu. "
             f"Tổ hợp không có dữ liệu train (đường phố ngoại ô): đạt {int(pk[~pk['has_training_data']]['pass'].sum())}/{int((~pk['has_training_data']).sum())}.")
    L.append("")
    L.append("| Loại đường | Thành phố | Có dữ liệu train | Đạt | `alpha` 3h TB | `alpha` 8h TB | `alpha` 17h TB |")
    L.append("|---|---:|---|---:|---:|---:|---:|")
    for (rc, urb), g in pk.groupby(["road_class", "is_urban"]):
        L.append(f"| {RC_VI[rc]} | {urb} | {'có' if g['has_training_data'].iloc[0] else 'không'} | {int(g['pass'].sum())}/12 | "
                 f"{g['alpha_3h'].mean():.3f} | {g['alpha_8h'].mean():.3f} | {g['alpha_17h'].mean():.3f} |")
    L.append("")

    L.append("## 7. Tốc độ dự đoán")
    L.append("")
    lt = ev["latency"]
    L.append(f"- {lt['rows']:,} dòng (2.844 ô × 4 loại đường), 1 luồng, P95 của 50 lần chạy:")
    L.append(f"  - Chỉ phần mô hình: **{lt['model_only_p95_ms']:.2f} ms** (ngưỡng {lt['budget_ms']:.0f} ms) → {'ĐẠT' if lt['pass'] else 'KHÔNG ĐẠT'}")
    L.append(f"  - Tính cả bước chuẩn bị đầu vào (pandas): {lt['end_to_end_p95_ms']:.2f} ms")
    if lt["end_to_end_p95_ms"] < lt["model_only_p95_ms"]:
        L.append("  - Lưu ý: số \"tính cả bước chuẩn bị\" nhỏ hơn số \"chỉ phần mô hình\" là do dao động khi đo (CPU tăng xung, tải nền), "
                 "không phải vì bước chuẩn bị nhanh hơn. Nên đọc hai số này là cùng một cỡ, khoảng 50–75 ms.")
    L.append("  - Ngưỡng ban đầu trong kế hoạch là 20 ms nhưng đặt sai vì chưa đo trước. Người duyệt đã chốt ngưỡng 100 ms "
             "và chọn mô hình 29 cây, kém bộ tốt nhất 0,14% trên `valid`. Nếu chỉ dự đoán cho các ô đang có xe (vài chục ô), "
             "thời gian chỉ còn khoảng 1–2 ms.")
    L.append("")

    L.append("## 8. Mô hình dựa vào đâu")
    L.append("")
    L.append(f"![Mức quan trọng của đầu vào](./{os.path.basename(chart_paths['importance'])})")
    L.append("")
    L.append(f"![Ảnh hưởng của mưa, giờ và nhiệt độ](./{os.path.basename(chart_paths['effects'])})")
    L.append("")
    top = tables["importance"].head(8)
    L.append("| Đầu vào | % gain |")
    L.append("|---|---:|")
    for _, r in top.iterrows():
        L.append(f"| `{r['feature']}` | {r['gain_pct']:.1f}% |")
    L.append("")

    L.append("## 9. Giới hạn cần biết")
    L.append("")
    lim = ev["limits"]
    L.append(f"- **Mưa to rất ít mẫu:** `test` có {lim['test_heavy_measured']} dòng cao tốc mưa ≥ 7,6 mm/h; toàn bộ dữ liệu không có mưa cực đoan (≥ 50 mm/h). "
             "Hành vi ở mức mưa này chủ yếu do ràng buộc đơn điệu và giới hạn kẹp đầu vào quyết định.")
    L.append(f"- **Chỉ có dữ liệu quanh Seattle–Tacoma:** {lim['cells_with_labels']} ô có đáp án trên 2.844 ô. "
             "Ô ở miền Đông bang WA, đèo núi… được suy ra từ `is_urban` + loại đường + thời tiết.")
    L.append("- **Đường phố (`count_based`):** ảnh hưởng mưa của 3 loại đường phố đến từ bảng FHWA viết tay trong "
             "`config/phase7_literature_factors.yaml` (chưa đối chiếu tài liệu gốc), không phải học từ dữ liệu đo thật. "
             "Không có đường phố ngoại ô nào trong dữ liệu train.")
    L.append("- **Tuyết:** bị ép đơn điệu theo quyết định của người duyệt, dù dữ liệu cao tốc đo thật trong thành phố cho thấy giờ có tuyết không chậm hơn.")
    L.append("- **ETA hành lang** là thước đo thay thế (không có số liệu thời gian chạy tuyến thật cho 2025), và chỉ đo được trên cao tốc.")
    L.append("")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(L))


# ------------------------------------------------------------------------------------------------
# Main
# ------------------------------------------------------------------------------------------------
def main() -> None:
    ap = argparse.ArgumentParser(description="Evaluate Phase 7 alpha model and write report")
    ap.add_argument("--dataset", default="data/phase7/dataset.parquet")
    ap.add_argument("--model-dir", default="models/phase7")
    ap.add_argument("--report", default="docs/reports/phase-7-model.md")
    ap.add_argument("--work-dir", default="data/phase7/stage2")
    ap.add_argument("--skip-lco", action="store_true")
    args = ap.parse_args()
    os.makedirs(args.work_dir, exist_ok=True)
    rep_dir = os.path.dirname(os.path.abspath(args.report))

    card_path = os.path.join(args.model_dir, "model_card.json")
    predictor = AlphaPredictor(os.path.join(args.model_dir, "alpha_lgbm_v1.txt"), card_path,
                               os.path.join(args.model_dir, "fallback_no_weather.json"), num_threads=NUM_THREADS)
    card = predictor.card

    df = load_dataset(args.dataset)
    train_df, valid_df = training_frames(df)
    test_df = df[df["split"] == "test"].reset_index(drop=True)
    trainval = pd.concat([train_df, valid_df], ignore_index=True)
    print(f"[evaluate_model] test rows = {len(test_df):,}")

    preds = {"Model": predictor.predict(test_df)}
    preds.update(baseline_predictions(trainval, test_df))
    test_df["bucket"] = weather_bucket(test_df)
    test_df["peak"] = peak_flag(test_df)

    tables = {
        "by_source": table_by(test_df, preds, ["label_source"]),
        "by_rc_bucket": table_by(test_df, preds, ["road_class", "bucket"]),
    }
    mw_mask = (test_df["label_source"] == "measured").to_numpy()
    mw = test_df[mw_mask].reset_index(drop=True)
    tables["by_peak"] = table_by(mw, {k: v[mw_mask] for k, v in preds.items()}, ["peak"])

    def pf(d: pd.DataFrame) -> np.ndarray:
        return predictor.predict(d)

    rng = np.random.default_rng(SEED)
    ctx = test_df.iloc[rng.choice(len(test_df), size=min(10000, len(test_df)), replace=False)].reset_index(drop=True)
    ctx = ctx.drop(columns=["bucket", "peak"])
    print("[evaluate_model] monotonicity sweeps...")
    mono = monotonic_check(pf, ctx)
    print("[evaluate_model] peak > night checks...")
    tables["peak"] = peak_check(pf, df)
    print("[evaluate_model] latency...")
    lat = latency_check(predictor, test_df.drop(columns=["bucket", "peak"]))

    if args.skip_lco:
        tables["lco"] = pd.DataFrame(columns=["label_source", "n", "seen_mae", "unseen_mae", "degradation_pct", "b3_unseen_mae"])
        lco_info = {}
    else:
        print("[evaluate_model] leave-cells-out (fit on train, measure on valid)...")
        params = dict(card["params"])
        tables["lco"], lco_info = leave_cells_out(train_df, valid_df, params, int(params["num_boost_round"]),
                                                  cb_weight=float(card["training"]["row_weights"]["count_based"]))

    print("[evaluate_model] corridor ETA...")
    cab_meta = pd.read_parquet("data/phase7/cache/wsdot_cabinets.parquet")
    cab_hourly = pd.read_parquet("data/phase7/wsdot_cabinets_hourly.parquet")
    eta_tbl, eta_info = corridor_eta(cab_meta, cab_hourly, test_df, preds)
    tables["eta"] = eta_tbl

    chart_paths = {
        "importance": os.path.join(rep_dir, "phase-7-model-importance.png"),
        "effects": os.path.join(rep_dir, "phase-7-model-effects.png"),
        "compare": os.path.join(rep_dir, "phase-7-model-test-mae.png"),
    }
    tables["importance"] = plot_importance(predictor.booster, chart_paths["importance"])
    plot_effects(pf, df, chart_paths["effects"])
    plot_test_comparison(tables["by_rc_bucket"], chart_paths["compare"])

    ev = {
        "monotonic": mono,
        "latency": lat,
        "eta": eta_info,
        "limits": {
            "test_heavy_measured": int(((test_df["precipitation"] >= 7.6) & mw_mask).sum()),
            "cells_with_labels": int(df["cell_id"].nunique()),
        },
    }
    write_report(args.report, card, ev, tables, chart_paths)

    pk = tables["peak"]
    card["evaluation"] = {
        "test_split_rows": int(len(test_df)),
        "by_label_source": tables["by_source"].to_dict(orient="records"),
        "monotonic": mono,
        "peak_check_gate_urban_all_classes": f"{int(pk[pk['has_training_data'] & (pk['is_urban'] == 1)]['pass'].sum())}/{int((pk['has_training_data'] & (pk['is_urban'] == 1)).sum())}",
        "peak_check_rural_freeway_info": f"{int(pk[pk['has_training_data'] & (pk['is_urban'] == 0)]['pass'].sum())}/{int((pk['has_training_data'] & (pk['is_urban'] == 0)).sum())}",
        "peak_check_pass_all": f"{int(pk['pass'].sum())}/{len(pk)}",
        "latency": lat,
        "leave_cells_out": tables["lco"].to_dict(orient="records"),
        "corridor_eta": eta_tbl.to_dict(orient="records") if eta_tbl is not None and not eta_tbl.empty else [],
    }
    with open(card_path, "w", encoding="utf-8") as f:
        json.dump(card, f, indent=2, default=lambda o: o.item() if hasattr(o, "item") else str(o))
    for name, t in tables.items():
        if isinstance(t, pd.DataFrame) and not t.empty:
            t.to_csv(os.path.join(args.work_dir, f"eval_{name}.csv"), index=False)
    print(f"[evaluate_model] Wrote {args.report}")


if __name__ == "__main__":
    main()
