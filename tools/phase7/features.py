"""
Phase 7 Stage 2/3 — Feature contract re-exported from `app.weather.alpha_model`
so offline training/evaluation scripts (`tools/phase7/*`) and the online FastAPI server (`app/*`)
share a single source of truth.
"""

from __future__ import annotations

import os
import sys

if __package__ in (None, ""):
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from app.weather.alpha_model import (  # noqa: F401
    ALPHA_MAX,
    ALPHA_MIN,
    AlphaPredictor,
    CATEGORICAL_FEATURES,
    FALLBACK_DAY_TYPES,
    FEATURE_COLUMNS,
    FORBIDDEN_FEATURES,
    FORBIDDEN_SUBSTRINGS,
    MONOTONE_INCREASING,
     MissingWeatherError,
    NUMERIC_FEATURES,
    OTHER_ROAD_CODE,
    ROAD_CLASSES,
    ROAD_CLASS_CODES,
    ROAD_INPUT_COLUMNS,
    ResilientAlphaModel,
    TIME_INPUT_COLUMNS,
    WEATHER_INPUT_COLUMNS,
    alpha_to_speed_mult,
    assert_feature_contract,
    build_feature_frame,
    categorical_indices,
    compute_clip_ranges,
    day_type_of,
    encode_road_class,
    monotone_constraint_vector,
    to_model_matrix,
)
