"""
Phase 7 Stage 3 — Single source of truth for the `alpha` feature contract, LightGBM predictor,
3-retry resilient loader with automatic per-cycle recovery, and B3 / B2 fallback tables.

Modes:
- `ml`: LightGBM model (`models/phase7/alpha_lgbm_v1.txt` + `model_card.json`)
- `fallback_b3`: Historical time-of-day profile (B2) x Phase 5 rain factor (B1) — used when the model
  fails after 3 retries while weather data is fresh (<= 60 min).
- `fallback_b2`: Historical time-of-day profile (`models/phase7/fallback_no_weather.json`) — used when
  weather is missing or stale (> 60 min).
- `disabled`: Kill-switch `PHASE7_ML_ENABLED=0` -> `alpha = 1.0` everywhere.
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
import yaml

logger = logging.getLogger("sooslemap.weather.alpha_model")

ALPHA_MIN: float = 0.5
ALPHA_MAX: float = 5.0

ROAD_CLASSES: Tuple[str, ...] = (
    "motorway_trunk",
    "primary_secondary",
    "tertiary_residential",
    "other",
)

# Raw weather inputs that MUST be present (non-null) at inference time
WEATHER_INPUT_COLUMNS: List[str] = [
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
TIME_INPUT_COLUMNS: List[str] = ["hour", "day_of_week", "month", "is_holiday"]
ROAD_INPUT_COLUMNS: List[str] = ["road_class", "is_urban"]

# Exact model column order (contract written into model_card.json)
FEATURE_COLUMNS: List[str] = [
    "precipitation",
    "rain",
    "snowfall",
    "rain_last_3h",
    "temperature_2m",
    "relative_humidity_2m",
    "dew_point_2m",
    "dew_point_spread",
    "wind_speed_10m",
    "wind_gusts_10m",
    "cloud_cover",
    "weather_code",
    "is_dark",
    "icy",
    "hour",
    "day_of_week",
    "month",
    "is_holiday",
    "road_class",
    "is_urban",
]

CATEGORICAL_FEATURES: List[str] = ["weather_code", "road_class"]

MONOTONE_INCREASING: List[str] = [
    "precipitation",
    "rain",
    "rain_last_3h",
    "snowfall",
    "wind_gusts_10m",
    "icy",
]

FORBIDDEN_FEATURES: List[str] = [
    "cell_id",
    "cell_lat",
    "cell_lon",
    "label_source",
    "timestamp_local",
    "split",
    "alpha",
]
FORBIDDEN_SUBSTRINGS = (
    "volume",
    "veh_count",
    "density",
    "occupancy",
    "speed_mph",
    "free_flow",
    "alpha_bpr",
    "n_traps",
)

ROAD_CLASS_CODES: Dict[str, int] = {rc: i for i, rc in enumerate(ROAD_CLASSES)}
ROAD_CLASS_ALIASES: Dict[str, str] = {
    "motorway": "motorway_trunk",
    "motorway_trunk": "motorway_trunk",
    "primary": "primary_secondary",
    "primary_secondary": "primary_secondary",
    "residential": "tertiary_residential",
    "tertiary_residential": "tertiary_residential",
    "other": "other",
}
OTHER_ROAD_CODE: int = ROAD_CLASS_CODES["other"]

NUMERIC_FEATURES: List[str] = [c for c in FEATURE_COLUMNS if c not in CATEGORICAL_FEATURES]
FALLBACK_DAY_TYPES = ("weekday", "weekend", "holiday")

DEFAULT_PHASE5_RULES: Dict[str, Any] = {
    "thresholds_mm_h": {
        "light": 0.1,
        "moderate": 2.5,
        "heavy": 7.6,
        "extreme": 50.0,
    },
    "speed_multipliers": {
        "motorway_trunk": {"none": 1.00, "light": 0.97, "moderate": 0.92, "heavy": 0.85, "extreme": 0.75},
        "primary_secondary": {"none": 1.00, "light": 0.95, "moderate": 0.88, "heavy": 0.78, "extreme": 0.65},
        "tertiary_residential": {"none": 1.00, "light": 0.95, "moderate": 0.87, "heavy": 0.75, "extreme": 0.60},
        "flood_prone": {"none": 1.00, "light": 1.00, "moderate": 0.80, "heavy": 0.40, "extreme": "closed"},
    },
}

PHASE5_CLASS_MAP: Dict[str, str] = {
    "motorway_trunk": "motorway_trunk",
    "primary_secondary": "primary_secondary",
    "tertiary_residential": "tertiary_residential",
    "other": "tertiary_residential",
}


class MissingWeatherError(ValueError):
    """Raised when weather inputs are missing or null; caller must fall back to B2."""


def monotone_constraint_vector(feature_columns: Sequence[str] = FEATURE_COLUMNS) -> List[int]:
    return [1 if c in MONOTONE_INCREASING else 0 for c in feature_columns]


def categorical_indices(feature_columns: Sequence[str] = FEATURE_COLUMNS) -> List[int]:
    return [i for i, c in enumerate(feature_columns) if c in CATEGORICAL_FEATURES]


def encode_road_class(values: Iterable[Any]) -> np.ndarray:
    """Map road_class strings (or int codes 0..3) to C++ enum codes; unknown/missing -> other (3)."""
    out = []
    for v in values:
        if isinstance(v, (int, np.integer)) and 0 <= int(v) <= 3:
            out.append(int(v))
            continue
        s = "" if v is None or (isinstance(v, float) and np.isnan(v)) else str(v).strip().lower()
        canon = ROAD_CLASS_ALIASES.get(s, s)
        out.append(ROAD_CLASS_CODES.get(canon, OTHER_ROAD_CODE))
    return np.asarray(out, dtype=np.int32)


def day_type_of(day_of_week: Iterable[int], is_holiday: Iterable[int]) -> np.ndarray:
    """0 = weekday, 1 = weekend (Sat/Sun), 2 = holiday (takes precedence)."""
    dow = np.asarray(list(day_of_week), dtype=np.int64)
    hol = np.asarray(list(is_holiday), dtype=np.int64)
    return np.where(hol == 1, 2, np.where(dow >= 5, 1, 0)).astype(np.int8)


def compute_clip_ranges(feat_df: pd.DataFrame) -> Dict[str, List[float]]:
    """Per numeric feature [min, max] observed in training data; used to clamp inference inputs."""
    return {c: [float(feat_df[c].min()), float(feat_df[c].max())] for c in NUMERIC_FEATURES}


def build_feature_frame(df: pd.DataFrame, clip_ranges: Optional[Dict[str, Sequence[float]]] = None) -> pd.DataFrame:
    """
    Validate + encode raw rows into the exact model feature frame (column order = FEATURE_COLUMNS).
    - Missing weather columns or any null weather value -> MissingWeatherError (no silent imputation).
    - Unknown road_class -> 'other'.
    - Numeric inputs outside training range -> clipped to [train_min, train_max] when clip_ranges given.
    """
    missing_cols = [c for c in WEATHER_INPUT_COLUMNS if c not in df.columns]
    if missing_cols:
        raise MissingWeatherError(f"Missing weather columns: {missing_cols}")
    null_weather = [c for c in WEATHER_INPUT_COLUMNS if df[c].isna().any()]
    if null_weather:
        raise MissingWeatherError(f"Null weather values in columns: {null_weather}")
    missing_other = [c for c in TIME_INPUT_COLUMNS + ROAD_INPUT_COLUMNS if c not in df.columns]
    if missing_other:
        raise ValueError(f"Missing time/road columns: {missing_other}")
    if df[TIME_INPUT_COLUMNS + ["is_urban"]].isna().any().any():
        raise ValueError("Null values in time/is_urban columns")

    out = pd.DataFrame(index=df.index)
    for c in WEATHER_INPUT_COLUMNS:
        out[c] = pd.to_numeric(df[c], errors="raise").astype(np.float64)
    out["dew_point_spread"] = out["temperature_2m"] - out["dew_point_2m"]
    for c in TIME_INPUT_COLUMNS:
        out[c] = pd.to_numeric(df[c], errors="raise").astype(np.float64)
    out["road_class"] = encode_road_class(df["road_class"].tolist())
    out["is_urban"] = pd.to_numeric(df["is_urban"], errors="raise").clip(0, 1).astype(np.float64)

    if clip_ranges:
        for c, (lo, hi) in clip_ranges.items():
            if c in out.columns and c not in CATEGORICAL_FEATURES:
                out[c] = out[c].clip(float(lo), float(hi))

    out["weather_code"] = out["weather_code"].round().clip(0, 99).astype(np.int32)
    out["road_class"] = out["road_class"].astype(np.int32)
    return out[FEATURE_COLUMNS]


def to_model_matrix(feat_df: pd.DataFrame) -> np.ndarray:
    """Dense float64 matrix in FEATURE_COLUMNS order (categoricals as integer-valued floats)."""
    return feat_df[FEATURE_COLUMNS].to_numpy(dtype=np.float64)


def assert_feature_contract(feature_columns: Sequence[str]) -> None:
    for c in feature_columns:
        if c in FORBIDDEN_FEATURES:
            raise AssertionError(f"Forbidden model feature: {c}")
        low = c.lower()
        for bad in FORBIDDEN_SUBSTRINGS:
            if bad in low:
                raise AssertionError(f"Leakage feature: {c}")


def load_phase5_rules(path: str = "config/weather_rules.yaml") -> dict:
    if path and os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as f:
            loaded = yaml.safe_load(f)
            if isinstance(loaded, dict) and "thresholds_mm_h" in loaded and "speed_multipliers" in loaded:
                return loaded
    return DEFAULT_PHASE5_RULES


def _phase5_level(mm_h: np.ndarray, th: dict) -> np.ndarray:
    lvl = np.full(mm_h.shape, "none", dtype=object)
    lvl[mm_h >= th["light"]] = "light"
    lvl[mm_h >= th["moderate"]] = "moderate"
    lvl[mm_h >= th["heavy"]] = "heavy"
    lvl[mm_h >= th["extreme"]] = "extreme"
    return lvl


def phase5_alpha(df: pd.DataFrame, rules: Optional[dict] = None) -> np.ndarray:
    """B1: alpha = 1 / Phase 5 speed multiplier (rain-only; used for report & B3 fallback)."""
    rules = rules or load_phase5_rules()
    th = rules["thresholds_mm_h"]
    tbl = rules["speed_multipliers"]
    mm = pd.to_numeric(df["precipitation"], errors="coerce").fillna(0.0).to_numpy(dtype=np.float64)
    lvl = _phase5_level(mm, th)
    raw_rc = df["road_class"].astype(str).str.strip().str.lower().to_numpy()
    rc = np.array([ROAD_CLASS_ALIASES.get(r, r) for r in raw_rc], dtype=object)
    sp = np.ones(len(df), dtype=np.float64)
    for rc_name, p5_name in PHASE5_CLASS_MAP.items():
        m = rc == rc_name
        if not np.any(m):
            continue
        row = tbl[p5_name]
        vals = np.array([row.get(l, 1.0) for l in lvl[m]], dtype=object)
        vals = np.array([0.4 if v == "closed" else float(v) for v in vals], dtype=np.float64)
        sp[m] = np.clip(vals, 0.2, 1.0)
    return np.clip(1.0 / sp, ALPHA_MIN, ALPHA_MAX)


class HistoricalProfile:
    """B2 / fallback table: mean alpha by (road_class, is_urban, day_type, hour) with hierarchical backoff."""

    KEY = ["road_class", "is_urban", "day_type", "hour"]

    def __init__(self, table: Optional[Dict[Tuple[str, int, int, int], float]] = None, min_count: int = 30):
        self.table: Dict[Tuple[str, int, int, int], float] = table or {}
        self.min_count = int(min_count)

    def fit(self, df: pd.DataFrame) -> "HistoricalProfile":
        d = pd.DataFrame(
            {
                "road_class": df["road_class"].astype(str).to_numpy(),
                "is_urban": df["is_urban"].astype(int).to_numpy(),
                "day_type": day_type_of(df["day_of_week"], df["is_holiday"]),
                "hour": df["hour"].astype(int).to_numpy(),
                "alpha": df["alpha"].astype(np.float64).to_numpy(),
            }
        )
        full = d.groupby(self.KEY)["alpha"].agg(["mean", "count"])
        lvl1 = d.groupby(["road_class", "day_type", "hour"])["alpha"].agg(["mean", "count"])
        lvl2 = d.groupby(["road_class", "hour"])["alpha"].agg(["mean", "count"])
        lvl3 = d.groupby(["hour"])["alpha"].mean()

        table: Dict[Tuple[str, int, int, int], float] = {}
        for rc in ROAD_CLASSES:
            for urb in (0, 1):
                for dt_i in range(len(FALLBACK_DAY_TYPES)):
                    for h in range(24):
                        val = None
                        k = (rc, urb, dt_i, h)
                        if k in full.index and full.loc[k, "count"] >= self.min_count:
                            val = float(full.loc[k, "mean"])
                        elif (rc, dt_i, h) in lvl1.index and lvl1.loc[(rc, dt_i, h), "count"] >= self.min_count:
                            val = float(lvl1.loc[(rc, dt_i, h), "mean"])
                        elif (rc, h) in lvl2.index and lvl2.loc[(rc, h), "count"] >= self.min_count:
                            val = float(lvl2.loc[(rc, h), "mean"])
                        elif h in lvl3.index:
                            val = float(lvl3.loc[h])
                        else:
                            val = 1.0
                        table[k] = float(np.clip(val, ALPHA_MIN, ALPHA_MAX))
        self.table = table
        return self

    def predict(self, df: pd.DataFrame) -> np.ndarray:
        if not self.table:
            return np.ones(len(df), dtype=np.float64)
        raw_rc = df["road_class"].astype(str).str.strip().str.lower().to_numpy()
        rc = np.array([ROAD_CLASS_ALIASES.get(r, r) for r in raw_rc], dtype=object)
        rc = np.where(np.isin(rc, ROAD_CLASSES), rc, "other")
        urb = pd.to_numeric(df["is_urban"], errors="coerce").fillna(0).astype(int).clip(0, 1).to_numpy()
        dty = day_type_of(df["day_of_week"], df["is_holiday"])
        hr = pd.to_numeric(df["hour"], errors="coerce").fillna(0).astype(int).clip(0, 23).to_numpy()
        return np.array(
            [self.table.get((str(r), int(u), int(t), int(h)), 1.0) for r, u, t, h in zip(rc, urb, dty, hr)],
            dtype=np.float64,
        )

    def to_json_dict(self) -> dict:
        rows = [
            {"road_class": k[0], "is_urban": k[1], "day_type": FALLBACK_DAY_TYPES[k[2]], "hour": k[3], "alpha": round(v, 6)}
            for k, v in sorted(self.table.items())
        ]
        return {
            "description": "Phase 7 fallback: mean alpha by road_class x is_urban x day_type x hour, no weather. "
            "Used when weather is stale (>60 min) or the model fails.",
            "key": self.KEY,
            "day_types": list(FALLBACK_DAY_TYPES),
            "min_count": self.min_count,
            "rows": rows,
        }

    def save(self, path: str) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.to_json_dict(), f, indent=1)

    @classmethod
    def load(cls, path: str) -> "HistoricalProfile":
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        dts = list(d["day_types"])
        table = {
            (r["road_class"], int(r["is_urban"]), dts.index(r["day_type"]), int(r["hour"])): float(r["alpha"])
            for r in d["rows"]
        }
        return cls(table=table, min_count=int(d.get("min_count", 30)))


class AlphaPredictor:
    """Online predictor: model + feature contract + clip ranges + historical fallback table."""

    def __init__(
        self,
        model_path: str = "models/phase7/alpha_lgbm_v1.txt",
        card_path: str = "models/phase7/model_card.json",
        fallback_path: Optional[str] = "models/phase7/fallback_no_weather.json",
        num_threads: int = 1,
    ):
        import lightgbm as lgb

        if not os.path.isfile(card_path):
            raise FileNotFoundError(f"Model card not found: {card_path}")
        if not os.path.isfile(model_path):
            raise FileNotFoundError(f"Model file not found: {model_path}")

        with open(card_path, "r", encoding="utf-8") as f:
            self.card = json.load(f)
        feats = self.card["features"]["columns"]
        if list(feats) != FEATURE_COLUMNS:
            raise ValueError(f"Model card feature order {feats} != code contract {FEATURE_COLUMNS}")
        assert_feature_contract(feats)
        self.clip_ranges = self.card["features"]["clip_ranges"]
        self.booster = lgb.Booster(model_file=model_path)
        if self.booster.num_trees() <= 0:
            raise ValueError(f"Loaded LightGBM booster has 0 trees: {model_path}")
        self.num_threads = int(num_threads)
        self.fallback: Optional[HistoricalProfile] = None
        if fallback_path and os.path.isfile(fallback_path):
            self.fallback = HistoricalProfile.load(fallback_path)

    def predict_from_features(self, feat_df: pd.DataFrame) -> np.ndarray:
        raw = self.booster.predict(to_model_matrix(feat_df), num_threads=self.num_threads)
        vals = np.exp(np.asarray(raw, dtype=np.float64))
        if not np.all(np.isfinite(vals)):
            raise RuntimeError("Non-finite prediction returned by LightGBM booster")
        return np.clip(vals, ALPHA_MIN, ALPHA_MAX)

    def predict(self, df: pd.DataFrame) -> np.ndarray:
        """Raises MissingWeatherError when weather is unavailable -> caller uses predict_fallback()."""
        feat = build_feature_frame(df, clip_ranges=self.clip_ranges)
        return self.predict_from_features(feat)

    def predict_fallback(self, df: pd.DataFrame) -> np.ndarray:
        if self.fallback is None:
            raise RuntimeError("Fallback table not loaded")
        return self.fallback.predict(df)


def alpha_to_speed_mult(alpha: np.ndarray | float) -> np.ndarray | float:
    """Convert travel-time multiplier `alpha` [0.5, 5.0] -> CCH `speed_mult = clamp(1 / alpha, 0.2, 1.5)`."""
    if np.isscalar(alpha):
        a = max(float(alpha), 1e-6)
        return float(min(1.5, max(0.2, 1.0 / a)))
    arr = np.maximum(np.asarray(alpha, dtype=np.float64), 1e-6)
    return np.clip(1.0 / arr, 0.2, 1.5)


class ResilientAlphaModel:
    """
    Production wrapper around `AlphaPredictor` implementing:
    - 3 retries with (2s, 4s, 8s) backoff on model load or runtime prediction error;
    - automatic fallback to B3 (`HistoricalProfile` x Phase 5 rain factor) when weather is fresh;
    - automatic fallback to B2 (`HistoricalProfile`) when weather is missing or stale (> 60 min);
    - self-healing reload check (`try_reload_once()`) on every subsequent cycle when degraded;
    - `PHASE7_ML_ENABLED=0` kill-switch.
    """

    def __init__(
        self,
        model_path: str = "models/phase7/alpha_lgbm_v1.txt",
        card_path: str = "models/phase7/model_card.json",
        fallback_path: str = "models/phase7/fallback_no_weather.json",
        phase5_rules_path: str = "config/weather_rules.yaml",
        num_threads: int = 1,
        enabled: Optional[bool] = None,
        retry_delays_s: Sequence[float] = (2.0, 4.0, 8.0),
        sleep_fn: Callable[[float], None] = time.sleep,
        auto_load: bool = True,
    ):
        self.model_path = model_path
        self.card_path = card_path
        self.fallback_path = fallback_path
        self.phase5_rules_path = phase5_rules_path
        self.num_threads = int(num_threads)
        if enabled is None:
            env_v = os.getenv("PHASE7_ML_ENABLED", "1").strip().lower()
            self.enabled = env_v not in ("0", "false", "no", "off")
        else:
            self.enabled = bool(enabled)

        self.retry_delays_s = tuple(float(x) for x in retry_delays_s)
        self.sleep_fn = sleep_fn

        self.predictor: Optional[AlphaPredictor] = None
        self.b2_profile: HistoricalProfile = (
            HistoricalProfile.load(fallback_path) if (fallback_path and os.path.isfile(fallback_path)) else HistoricalProfile()
        )
        self.phase5_rules: dict = load_phase5_rules(phase5_rules_path)

        self.mode: str = "disabled" if not self.enabled else "uninitialized"
        self.model_version: str = "none"
        self.load_failures: int = 0
        self.predict_failures: int = 0
        self.last_retry_count: int = 0
        self.last_error: Optional[str] = None

        if auto_load:
            self.load_with_retries()

    def _load_once(self) -> AlphaPredictor:
        pred = AlphaPredictor(
            model_path=self.model_path,
            card_path=self.card_path,
            fallback_path=self.fallback_path,
            num_threads=self.num_threads,
        )
        return pred

    def load_with_retries(self) -> bool:
        """Try initial load + up to 3 retries spaced by `retry_delays_s` (2s, 4s, 8s)."""
        if not self.enabled:
            self.predictor = None
            self.mode = "disabled"
            self.model_version = "disabled"
            return False

        retries_used = 0
        max_retries = len(self.retry_delays_s)
        for attempt in range(max_retries + 1):
            try:
                pred = self._load_once()
                self.predictor = pred
                self.model_version = str(pred.card.get("model_version") or pred.card.get("version") or "alpha_lgbm_v1")
                self.mode = "ml"
                self.last_retry_count = retries_used
                self.last_error = None
                return True
            except Exception as exc:
                self.load_failures += 1
                self.last_error = str(exc)
                logger.warning(
                    "AlphaPredictor load failed (attempt %d/%d): %s",
                    attempt + 1,
                    max_retries + 1,
                    exc,
                )
                if attempt < max_retries:
                    retries_used += 1
                    self.sleep_fn(self.retry_delays_s[attempt])

        self.predictor = None
        self.last_retry_count = retries_used
        self.mode = "fallback_b3"
        self.model_version = "fallback_b3"
        logger.error(
            "AlphaPredictor failed after %d retries; activating fallback B3 (error=%s)",
            retries_used,
            self.last_error,
        )
        return False

    def try_reload_once(self) -> bool:
        """Single non-blocking reload check run on subsequent cycles when degraded so server self-heals."""
        if not self.enabled:
            self.mode = "disabled"
            return False
        if self.predictor is not None:
            return True
        try:
            pred = self._load_once()
            self.predictor = pred
            self.model_version = str(pred.card.get("model_version") or pred.card.get("version") or "alpha_lgbm_v1")
            self.mode = "ml"
            self.last_error = None
            logger.info("AlphaPredictor self-recovered to ML mode (%s)", self.model_version)
            return True
        except Exception as exc:
            self.load_failures += 1
            self.last_error = str(exc)
            return False

    def predict_b2(self, df: pd.DataFrame) -> np.ndarray:
        return self.b2_profile.predict(df)

    def predict_b3(self, df: pd.DataFrame) -> np.ndarray:
        b2 = self.b2_profile.predict(df)
        b1 = phase5_alpha(df, self.phase5_rules)
        return np.clip(b2 * b1, ALPHA_MIN, ALPHA_MAX)

    def predict_frame(self, df: pd.DataFrame, *, weather_stale: bool = False) -> Tuple[np.ndarray, str]:
        """
        Predict `alpha` for every row in `df` and return `(alpha_array, effective_mode)`.
        Never raises on model failure or missing weather: degrades gracefully to B3 or B2.
        """
        n = len(df)
        if n == 0:
            return np.empty(0, dtype=np.float64), (self.mode if self.enabled else "disabled")

        if not self.enabled:
            self.mode = "disabled"
            return np.ones(n, dtype=np.float64), "disabled"

        if weather_stale:
            return self.predict_b2(df), "fallback_b2"

        # If currently degraded, try a single reload on this cycle to auto-recover
        if self.predictor is None:
            self.try_reload_once()

        if self.predictor is not None:
            try:
                feat = build_feature_frame(df, clip_ranges=self.predictor.clip_ranges)
            except MissingWeatherError:
                return self.predict_b2(df), "fallback_b2"

            # Runtime booster prediction with 3-retry resilience
            max_retries = len(self.retry_delays_s)
            for attempt in range(max_retries + 1):
                try:
                    preds = self.predictor.predict_from_features(feat)
                    self.mode = "ml"
                    return preds, "ml"
                except Exception as exc:
                    self.predict_failures += 1
                    self.last_error = str(exc)
                    logger.warning(
                        "AlphaPredictor runtime predict failed (attempt %d/%d): %s",
                        attempt + 1,
                        max_retries + 1,
                        exc,
                    )
                    if attempt < max_retries:
                        self.sleep_fn(self.retry_delays_s[attempt])
                        try:
                            self.predictor = self._load_once()
                        except Exception as reload_exc:
                            self.load_failures += 1
                            self.last_error = str(reload_exc)

            # Exhausted 3 retries at runtime -> degrade to B3
            self.predictor = None
            self.mode = "fallback_b3"
            self.model_version = "fallback_b3"

        # Degraded fallback path: B3 if precipitation is available, else B2
        if "precipitation" in df.columns and not df["precipitation"].isna().any():
            self.mode = "fallback_b3"
            return self.predict_b3(df), "fallback_b3"
        self.mode = "fallback_b2"
        return self.predict_b2(df), "fallback_b2"

    def status_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "mode": self.mode,
            "model_version": self.model_version,
            "model_loaded": self.predictor is not None,
            "load_failures": self.load_failures,
            "predict_failures": self.predict_failures,
            "last_retry_count": self.last_retry_count,
            "last_error": self.last_error,
        }
