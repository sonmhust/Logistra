"""
Phase 7 Stage 2/3 — Reference baselines for Stage 2 evaluation & B2/B3 fallback re-exports.
"""

from __future__ import annotations

import os
import sys
from typing import Dict, Optional

import numpy as np
import pandas as pd

if __package__ in (None, ""):
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from app.weather.alpha_model import (  # noqa: F401
    ALPHA_MAX,
    ALPHA_MIN,
    FALLBACK_DAY_TYPES,
    HistoricalProfile,
    PHASE5_CLASS_MAP,
    ROAD_CLASSES,
    day_type_of,
    load_phase5_rules,
    phase5_alpha,
)


def baseline_predictions(fit_df: pd.DataFrame, eval_df: pd.DataFrame, rules: Optional[dict] = None) -> Dict[str, np.ndarray]:
    """Return {'B1': ..., 'B2': ..., 'B3': ...} alpha predictions on eval_df, with B2 fitted on fit_df."""
    b1 = phase5_alpha(eval_df, rules)
    prof = HistoricalProfile().fit(fit_df)
    b2 = prof.predict(eval_df)
    b3 = np.clip(b2 * b1, ALPHA_MIN, ALPHA_MAX)
    return {"B1": b1, "B2": b2, "B3": b3}
