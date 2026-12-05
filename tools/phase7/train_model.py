#!/usr/bin/env python3
"""
Phase 7 Stage 2 — Train the LightGBM alpha model.

Protocol (no test leakage):
1. Random search (~24 configs) trained on `train` (2024), early-stopped & selected on the `measured`
   rows of `valid` (2025 H1), subject to a latency budget (11,376 rows <= 20 ms p95, 1 thread).
2. Final model retrained on `train + valid` with the selected params and the selected number of trees.
3. `test` (2025 H2) is NEVER touched here — only by evaluate_model.py, exactly once.

Target: log(alpha). Prediction: clip(exp(raw), 0.5, 5.0).
Monotone non-decreasing constraints: precipitation, rain, rain_last_3h, snowfall, wind_gusts_10m, icy.
Row weights: measured = 1.0, count_based = 0.5 (formula-derived labels).
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import sys
import time
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

if __package__ in (None, ""):
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

import lightgbm as lgb

from tools.phase7.baselines import HistoricalProfile
from tools.phase7.common import ALPHA_MAX, ALPHA_MIN, RUNTIME_GRID_COLS, RUNTIME_GRID_ROWS
from tools.phase7.features import (
    CATEGORICAL_FEATURES,
    FEATURE_COLUMNS,
    MONOTONE_INCREASING,
    assert_feature_contract,
    build_feature_frame,
    categorical_indices,
    compute_clip_ranges,
    monotone_constraint_vector,
    to_model_matrix,
)

SEED = 42
NUM_THREADS = 8
DEFAULT_COUNT_BASED_WEIGHT = 0.5
LATENCY_ROWS = RUNTIME_GRID_ROWS * RUNTIME_GRID_COLS * 4  # 2,844 cells x 4 road classes = 11,376
LATENCY_BUDGET_MS = 100.0  # user decision 2026-12-04: full grid (11,376 rows), 1 thread, p95
MAX_ROUNDS = 4000
EARLY_STOP = 150

PARAM_SPACE = {
    "num_leaves": [31, 63, 127, 255],
    "learning_rate": [0.03, 0.05, 0.08, 0.12],
    "min_data_in_leaf": [50, 200, 500, 1500],
    "feature_fraction": [0.7, 0.85, 1.0],
    "bagging_fraction": [0.7, 0.85, 1.0],
    "lambda_l2": [0.0, 1.0, 5.0, 20.0],
    "max_depth": [-1, 8, 12],
}


def file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_dataset(path: str = "data/phase7/dataset.parquet") -> pd.DataFrame:
    df = pd.read_parquet(path)
    for c in ("road_class", "label_source", "split"):
        df[c] = df[c].astype(str)
    return df


def training_frames(df: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Return (train, valid). The test split is excluded by construction."""
    train = df[df["split"] == "train"].reset_index(drop=True)
    valid = df[df["split"] == "valid"].reset_index(drop=True)
    return train, valid


def sample_weights(df: pd.DataFrame, count_based_weight: float = DEFAULT_COUNT_BASED_WEIGHT) -> np.ndarray:
    return np.where(df["label_source"].astype(str).to_numpy() == "count_based", float(count_based_weight), 1.0)


def log_target(df: pd.DataFrame) -> np.ndarray:
    return np.log(np.clip(df["alpha"].to_numpy(dtype=np.float64), ALPHA_MIN, ALPHA_MAX))


def base_params(seed: int = SEED, num_threads: int = NUM_THREADS) -> dict:
    return {
        "objective": "regression",
        "metric": "l1",
        "monotone_constraints": monotone_constraint_vector(),
        "monotone_constraints_method": "intermediate",
        "deterministic": True,
        "force_row_wise": True,
        "num_threads": int(num_threads),
        "seed": int(seed),
        "bagging_seed": int(seed),
        "feature_fraction_seed": int(seed),
        "data_random_seed": int(seed),
        "max_bin": 255,
        "cat_smooth": 10.0,
        "verbose": -1,
    }


def sample_param_grid(n_trials: int, seed: int = SEED) -> List[dict]:
    rng = np.random.default_rng(seed)
    trials = [
        {"num_leaves": 63, "learning_rate": 0.05, "min_data_in_leaf": 200, "feature_fraction": 0.85,
         "bagging_fraction": 0.85, "lambda_l2": 1.0, "max_depth": -1}
    ]
    seen = {json.dumps(trials[0], sort_keys=True)}
    while len(trials) < n_trials:
        p = {k: (v[int(rng.integers(len(v)))]) for k, v in PARAM_SPACE.items()}
        p = {k: (float(v) if isinstance(v, (float, np.floating)) else int(v)) for k, v in p.items()}
        key = json.dumps(p, sort_keys=True)
        if key in seen:
            continue
        seen.add(key)
        trials.append(p)
    for p in trials:
        p["bagging_freq"] = 1 if p["bagging_fraction"] < 1.0 else 0
    return trials


def make_dataset(X: np.ndarray, y: np.ndarray, w: Optional[np.ndarray] = None, reference=None) -> lgb.Dataset:
    return lgb.Dataset(
        X,
        label=y,
        weight=w,
        feature_name=list(FEATURE_COLUMNS),
        categorical_feature=categorical_indices(),
        reference=reference,
        free_raw_data=False,
        params={"max_bin": 255, "verbose": -1},
    )


def predict_alpha(booster: lgb.Booster, X: np.ndarray, num_iteration: Optional[int] = None, num_threads: int = NUM_THREADS) -> np.ndarray:
    raw = booster.predict(X, num_iteration=num_iteration, num_threads=num_threads)
    return np.clip(np.exp(raw), ALPHA_MIN, ALPHA_MAX)


def measure_latency_ms(booster: lgb.Booster, X: np.ndarray, num_iteration: Optional[int] = None, reps: int = 30) -> float:
    """p95 wall time (ms) to predict X with a single thread."""
    for _ in range(3):
        booster.predict(X, num_iteration=num_iteration, num_threads=1)
    times = []
    for _ in range(reps):
        t0 = time.perf_counter()
        booster.predict(X, num_iteration=num_iteration, num_threads=1)
        times.append((time.perf_counter() - t0) * 1000.0)
    return float(np.percentile(times, 95))


def latency_matrix(df: pd.DataFrame, n_rows: int = LATENCY_ROWS, seed: int = SEED) -> np.ndarray:
    rng = np.random.default_rng(seed)
    idx = rng.choice(len(df), size=n_rows, replace=len(df) < n_rows)
    return to_model_matrix(build_feature_frame(df.iloc[idx].reset_index(drop=True)))


def run_search(
    train_df: pd.DataFrame,
    valid_df: pd.DataFrame,
    n_trials: int = 24,
    count_based_weight: float = DEFAULT_COUNT_BASED_WEIGHT,
    latency_budget_ms: float = LATENCY_BUDGET_MS,
    max_rounds: int = MAX_ROUNDS,
    seed: int = SEED,
    num_threads: int = NUM_THREADS,
    log=print,
) -> Tuple[dict, pd.DataFrame]:
    if (train_df["split"] == "test").any() or (valid_df["split"] == "test").any():
        raise AssertionError("Test rows must never enter hyper-parameter search")

    Xtr = to_model_matrix(build_feature_frame(train_df))
    ytr = log_target(train_df)
    wtr = sample_weights(train_df, count_based_weight)
    dtrain = make_dataset(Xtr, ytr, wtr)

    vm = valid_df[valid_df["label_source"] == "measured"].reset_index(drop=True)
    Xvm = to_model_matrix(build_feature_frame(vm))
    yvm = log_target(vm)
    dvalid = make_dataset(Xvm, yvm, None, reference=dtrain)
    Xva_all = to_model_matrix(build_feature_frame(valid_df))
    alpha_va_all = valid_df["alpha"].to_numpy(dtype=np.float64)
    alpha_vm = vm["alpha"].to_numpy(dtype=np.float64)
    X_lat = latency_matrix(valid_df, seed=seed)

    rows = []
    for i, p in enumerate(sample_param_grid(n_trials, seed)):
        params = {**base_params(seed, num_threads), **p}
        t0 = time.time()
        booster = lgb.train(
            params,
            dtrain,
            num_boost_round=max_rounds,
            valid_sets=[dvalid],
            valid_names=["valid_measured"],
            callbacks=[lgb.early_stopping(EARLY_STOP, verbose=False)],
        )
        best_it = int(booster.best_iteration or max_rounds)
        mae_m = float(np.mean(np.abs(predict_alpha(booster, Xvm, best_it, num_threads) - alpha_vm)))
        mae_all = float(np.mean(np.abs(predict_alpha(booster, Xva_all, best_it, num_threads) - alpha_va_all)))
        lat = measure_latency_ms(booster, X_lat, best_it)
        rows.append({"trial": i, **p, "best_iteration": best_it, "valid_mae_measured": mae_m,
                     "valid_mae_all": mae_all, "latency_p95_ms": lat, "train_seconds": time.time() - t0})
        log(f"[train_model] trial {i + 1:02d}/{n_trials}: mae_measured={mae_m:.5f} mae_all={mae_all:.5f} "
            f"trees={best_it} latency_p95={lat:.1f}ms ({time.time() - t0:.0f}s) {p}")

    trials = pd.DataFrame(rows)
    return select_best(trials, latency_budget_ms, log), trials


def select_best(trials: pd.DataFrame, latency_budget_ms: float = LATENCY_BUDGET_MS, log=print) -> dict:
    """Lowest valid MAE (measured rows) among configs within the latency budget."""
    ok = trials[trials["latency_p95_ms"] <= latency_budget_ms]
    if ok.empty:
        log(f"[train_model] WARNING: no config met the {latency_budget_ms} ms budget; picking the fastest config.")
        best_row = trials.sort_values(["latency_p95_ms", "valid_mae_measured"]).iloc[0]
    else:
        best_row = ok.sort_values("valid_mae_measured").iloc[0]
    best = {k: best_row[k] for k in list(PARAM_SPACE.keys()) + ["bagging_freq"]}
    best = {k: (int(v) if k in ("num_leaves", "min_data_in_leaf", "max_depth", "bagging_freq") else float(v)) for k, v in best.items()}
    best["num_boost_round"] = int(best_row["best_iteration"])
    best["valid_mae_measured"] = float(best_row["valid_mae_measured"])
    best["valid_mae_all"] = float(best_row["valid_mae_all"])
    best["latency_p95_ms_search"] = float(best_row["latency_p95_ms"])
    best["trial"] = int(best_row["trial"])
    best["latency_budget_ms"] = float(latency_budget_ms)
    return best


def train_booster(
    df: pd.DataFrame,
    params: dict,
    num_boost_round: int,
    count_based_weight: float = DEFAULT_COUNT_BASED_WEIGHT,
    seed: int = SEED,
    num_threads: int = NUM_THREADS,
) -> lgb.Booster:
    X = to_model_matrix(build_feature_frame(df))
    ds = make_dataset(X, log_target(df), sample_weights(df, count_based_weight))
    p = {k: v for k, v in params.items() if k in PARAM_SPACE or k == "bagging_freq"}
    return lgb.train({**base_params(seed, num_threads), **p}, ds, num_boost_round=int(num_boost_round))


def build_model_card(
    dataset_path: str,
    trainval_df: pd.DataFrame,
    best: dict,
    count_based_weight: float,
    n_trials: int,
) -> dict:
    feat = build_feature_frame(trainval_df)
    assert_feature_contract(FEATURE_COLUMNS)
    return {
        "model_name": "phase7_alpha_lgbm",
        "model_version": "v1",
        "created_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "lightgbm_version": lgb.__version__,
        "target": "log(alpha); prediction = clip(exp(raw), 0.5, 5.0); alpha = free-flow speed / actual speed",
        "features": {
            "columns": list(FEATURE_COLUMNS),
            "categorical": list(CATEGORICAL_FEATURES),
            "road_class_codes": {"motorway_trunk": 0, "primary_secondary": 1, "tertiary_residential": 2, "other": 3},
            "monotone_increasing": list(MONOTONE_INCREASING),
            "monotone_constraints_vector": monotone_constraint_vector(),
            "clip_ranges": compute_clip_ranges(feat),
            "derived": {"dew_point_spread": "temperature_2m - dew_point_2m"},
        },
        "training": {
            "dataset_path": dataset_path,
            "dataset_sha256": file_sha256(dataset_path),
            "final_fit_splits": ["train", "valid"],
            "final_fit_rows": int(len(trainval_df)),
            "row_weights": {"measured": 1.0, "count_based": float(count_based_weight)},
            "seed": SEED,
            "num_threads": NUM_THREADS,
            "deterministic": True,
        },
        "selection": {
            "search_fit_split": "train",
            "selection_split": "valid (label_source == measured)",
            "selection_metric": "MAE of alpha",
            "latency_budget_ms_p95_1thread": LATENCY_BUDGET_MS,
            "latency_rows": LATENCY_ROWS,
            "n_trials": int(n_trials),
            "test_split_used": False,
        },
        "params": {**{k: best[k] for k in list(PARAM_SPACE.keys()) + ["bagging_freq"]},
                   "num_boost_round": best["num_boost_round"],
                   "monotone_constraints_method": "intermediate"},
        "search_result": {k: best[k] for k in ("trial", "valid_mae_measured", "valid_mae_all", "latency_p95_ms_search")},
        "evaluation": None,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Train Phase 7 LightGBM alpha model")
    ap.add_argument("--dataset", default="data/phase7/dataset.parquet")
    ap.add_argument("--out-dir", default="models/phase7")
    ap.add_argument("--work-dir", default="data/phase7/stage2")
    ap.add_argument("--trials", type=int, default=24)
    ap.add_argument("--count-based-weight", type=float, default=DEFAULT_COUNT_BASED_WEIGHT)
    ap.add_argument("--latency-budget-ms", type=float, default=LATENCY_BUDGET_MS,
                    help="p95 single-thread budget for 11,376 rows; configs above it are not selectable")
    ap.add_argument("--reuse-search", action="store_true",
                    help="Re-select from an existing work-dir/search_trials.csv instead of re-running the search")
    args = ap.parse_args()

    os.makedirs(args.out_dir, exist_ok=True)
    os.makedirs(args.work_dir, exist_ok=True)

    df = load_dataset(args.dataset)
    train_df, valid_df = training_frames(df)
    print(f"[train_model] train={len(train_df):,} valid={len(valid_df):,} (test rows held out: {int((df['split'] == 'test').sum()):,})")

    trials_csv = os.path.join(args.work_dir, "search_trials.csv")
    if args.reuse_search and os.path.isfile(trials_csv):
        trials = pd.read_csv(trials_csv)
        best = select_best(trials, args.latency_budget_ms)
        print(f"[train_model] Re-selected from {trials_csv} ({len(trials)} trials) with budget {args.latency_budget_ms} ms")
    else:
        best, trials = run_search(train_df, valid_df, n_trials=args.trials, count_based_weight=args.count_based_weight,
                                  latency_budget_ms=args.latency_budget_ms)
        trials.to_csv(trials_csv, index=False)
    with open(os.path.join(args.work_dir, "best_params.json"), "w", encoding="utf-8") as f:
        json.dump(best, f, indent=2)
    print(f"[train_model] Selected trial {best['trial']}: {best}")

    trainval = pd.concat([train_df, valid_df], ignore_index=True)
    booster = train_booster(trainval, best, best["num_boost_round"], args.count_based_weight)
    model_path = os.path.join(args.out_dir, "alpha_lgbm_v1.txt")
    booster.save_model(model_path)

    card = build_model_card(args.dataset, trainval, best, args.count_based_weight, len(trials))
    card["selection"]["latency_budget_ms_p95_1thread"] = float(args.latency_budget_ms)
    with open(os.path.join(args.out_dir, "model_card.json"), "w", encoding="utf-8") as f:
        json.dump(card, f, indent=2)

    fallback = HistoricalProfile().fit(trainval)
    fallback.save(os.path.join(args.out_dir, "fallback_no_weather.json"))
    print(f"[train_model] Saved model -> {model_path}, model_card.json, fallback_no_weather.json ({len(fallback.table)} rows)")


if __name__ == "__main__":
    main()
