"""
Phase 7 Stage 3 — Spatial weather interpolation (Layer 1 coarse lattice -> all 2,292 road cells)
and Layer 2 exact active-cell override.

Supports two interpolation families calibrated offline in `tools/phase7/calibrate_weather_interpolation.py`:
- `knn_idw`: K-nearest lattice neighbors weighted by inverse Haversine distance (`1 / d^p`), with exact
  pass-through (`weight = 1.0`) whenever a target cell coincides with a lattice point (`d < 1e-6 km`).
- `knn_ridge`: Per-cell local regression on K-nearest lattice neighbors shrunk toward the `knn_idw` prior
  (zero-intercept non-negative weights for precipitation/rain/snow/rain_last_3h so dry lattice -> 0.0 mm;
  intercept-enabled weights for continuous thermal/wind/cloud fields to capture elevation lapse rates
  and rain-shadow gradients across the Cascades).

Binary/categorical fields (`is_dark`, `icy`, `weather_code`) are NEVER linearly averaged:
- `weather_code` comes from the dominant/nearest neighbor and is reconciled with interpolated precip/snow;
- `is_dark` and `icy` are recomputed via `finalize_weather_record` using exact training formulas.
"""

from __future__ import annotations

import json
import math
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from app.weather.provider import finalize_weather_record

PRECIP_FAMILY_VARS: Tuple[str, ...] = (
    "precipitation",
    "rain",
    "snowfall",
    "rain_last_3h",
)

CONTINUOUS_MET_VARS: Tuple[str, ...] = (
    "temperature_2m",
    "relative_humidity_2m",
    "dew_point_2m",
    "wind_speed_10m",
    "wind_gusts_10m",
    "cloud_cover",
)

INTERPOLATED_NUMERIC_VARS: Tuple[str, ...] = PRECIP_FAMILY_VARS + CONTINUOUS_MET_VARS


def haversine_matrix_km(
    lats_a: np.ndarray,
    lons_a: np.ndarray,
    lats_b: np.ndarray,
    lons_b: np.ndarray,
) -> np.ndarray:
    """Pairwise Haversine distance matrix in km of shape `(len(a), len(b))`."""
    r_km = 6371.0
    p1 = np.radians(np.asarray(lats_a, dtype=np.float64))[:, None]
    p2 = np.radians(np.asarray(lats_b, dtype=np.float64))[None, :]
    dp = p2 - p1
    dl = np.radians(np.asarray(lons_b, dtype=np.float64))[None, :] - np.radians(np.asarray(lons_a, dtype=np.float64))[:, None]
    a = np.sin(0.5 * dp) ** 2 + np.cos(p1) * np.cos(p2) * (np.sin(0.5 * dl) ** 2)
    return 2.0 * r_km * np.arcsin(np.sqrt(np.clip(a, 0.0, 1.0)))


def build_coarse_lattice_from_road_cells(
    cell_centers: Sequence[Tuple[int, float, float]],
    *,
    min_lat: float,
    min_lon: float,
    base_step_deg: float = 0.1,
    stride: int = 4,
) -> List[Tuple[int, float, float]]:
    """
    Select actual road-bearing cell centers on a regular `stride x stride` subgrid (e.g. `stride=4` -> `0.4°`),
    choosing in each coarse block the road cell closest to the block centroid.
    Because every lattice point IS an actual road cell center `(cell_id, center_lat, center_lon)`,
    those 164 road cells get zero-distance exact pass-through!
    """
    blocks: Dict[Tuple[int, int], List[Tuple[int, float, float]]] = {}
    for cid, lat, lon in cell_centers:
        r = int(math.floor((float(lat) - min_lat) / base_step_deg + 1e-9))
        c = int(math.floor((float(lon) - min_lon) / base_step_deg + 1e-9))
        br, bc = r // stride, c // stride
        blocks.setdefault((br, bc), []).append((int(cid), float(lat), float(lon)))

    selected: List[Tuple[int, float, float]] = []
    for (br, bc) in sorted(blocks.keys()):
        pts = blocks[(br, bc)]
        mean_lat = sum(p[1] for p in pts) / len(pts)
        mean_lon = sum(p[2] for p in pts) / len(pts)
        best = min(pts, key=lambda p: (p[1] - mean_lat) ** 2 + (p[2] - mean_lon) ** 2)
        selected.append(best)
    return selected


def compute_knn_idw_weights(
    target_lats: np.ndarray,
    target_lons: np.ndarray,
    lattice_lats: np.ndarray,
    lattice_lons: np.ndarray,
    k: int = 4,
    power: float = 1.5,
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Compute KNN inverse-distance weights for `N` target cells from `M` lattice points.
    Returns `(knn_idx [N, K], knn_weights [N, K])` where rows sum to 1.0 and exact matches (`d < 1e-6 km`)
    receive `[1.0, 0.0, ...]`.
    """
    n_t = len(target_lats)
    n_l = len(lattice_lats)
    if n_l == 0:
        raise ValueError("Lattice cannot be empty")
    k_eff = max(1, min(int(k), n_l))
    d_km = haversine_matrix_km(target_lats, target_lons, lattice_lats, lattice_lons)

    knn_idx = np.argsort(d_km, axis=1)[:, :k_eff].astype(np.int32)
    knn_d = np.take_along_axis(d_km, knn_idx, axis=1)

    weights = np.zeros((n_t, k_eff), dtype=np.float64)
    exact_mask = knn_d[:, 0] < 1e-6
    weights[exact_mask, 0] = 1.0

    non_exact = ~exact_mask
    if np.any(non_exact):
        inv = 1.0 / np.power(np.maximum(knn_d[non_exact], 1e-4), float(power))
        inv_sum = np.sum(inv, axis=1, keepdims=True)
        weights[non_exact] = inv / np.maximum(inv_sum, 1e-12)

    return knn_idx, weights


def _reconcile_weather_code(dom_code: int, precip: float, snow: float) -> int:
    """Keep categorical WMO weather_code physically consistent with interpolated precipitation/snow."""
    code = int(min(99, max(0, dom_code)))
    if snow >= 0.2:
        if code not in (71, 73, 75, 77, 85, 86):
            return 73 if snow >= 1.0 else 71
        return code
    if precip >= 0.1:
        # Ensure wet cells don't report clear/cloudy 0..3 when rain is interpolated >= 0.1 mm/h
        if code in (0, 1, 2, 3):
            if precip < 1.0:
                return 51
            if precip < 4.0:
                return 61
            return 63
        return code
    # Dry interpolated cell (< 0.1 mm/h and < 0.2 cm/h snow): demote rain/snow codes to overcast (3)
    if code >= 51:
        return 3
    return code


class WeatherInterpolator:
    """
    Fast vectorized runtime interpolator mapping coarse lattice weather `{lattice_id: weather_dict}`
    to all 2,292 road-bearing cells `{cell_id: weather_dict}`, plus Layer-2 exact override merging.
    """

    def __init__(self, spec: Dict[str, Any]):
        self.spec = spec
        self.method: str = str(spec.get("selected_method", "knn_idw"))
        self.lattice_step_deg: float = float(spec.get("lattice_step_deg", 0.4))

        lat_pts = spec["lattice_points"]
        self.lattice_ids: List[int] = [int(p["lattice_id"]) for p in lat_pts]
        self.lattice_cell_ids: List[int] = [int(p["cell_id"]) for p in lat_pts]
        self.lattice_lats = np.array([float(p["lat"]) for p in lat_pts], dtype=np.float64)
        self.lattice_lons = np.array([float(p["lon"]) for p in lat_pts], dtype=np.float64)
        self._lat_id_to_pos: Dict[int, int] = {lid: i for i, lid in enumerate(self.lattice_ids)}

        targets = spec["targets"]
        self.target_cell_ids: List[int] = [int(t["cell_id"]) for t in targets]
        self.target_lats = np.array([float(t["lat"]) for t in targets], dtype=np.float64)
        self.target_lons = np.array([float(t["lon"]) for t in targets], dtype=np.float64)
        self._cid_to_row: Dict[int, int] = {cid: i for i, cid in enumerate(self.target_cell_ids)}

        n_t = len(targets)
        k = int(spec["k_neighbors"])
        self.k = k
        self.knn_idx = np.array([t["neighbor_indices"] for t in targets], dtype=np.int32)
        self.idw_weights = np.array([t["idw_weights"] for t in targets], dtype=np.float64)
        self.exact_lattice_pos: np.ndarray = np.array(
            [int(t.get("exact_lattice_index", -1)) for t in targets], dtype=np.int32
        )

        # Per-variable linear weights [N, K] + bias [N] (defaults to pure IDW with 0 bias)
        self.var_weights: Dict[str, np.ndarray] = {}
        self.var_bias: Dict[str, np.ndarray] = {}
        learned = spec.get("learned_models") or {}
        for var in INTERPOLATED_NUMERIC_VARS:
            if self.method == "knn_ridge" and var in learned:
                vspec = learned[var]
                w = np.asarray(vspec["weights"], dtype=np.float64)
                b = np.asarray(vspec["bias"], dtype=np.float64)
                if w.shape == (n_t, k) and b.shape == (n_t,):
                    self.var_weights[var] = w
                    self.var_bias[var] = b
                    continue
            self.var_weights[var] = self.idw_weights
            self.var_bias[var] = np.zeros(n_t, dtype=np.float64)

    @classmethod
    def load(cls, path: str = "models/phase7/weather_lattice.json") -> "WeatherInterpolator":
        with open(path, "r", encoding="utf-8") as f:
            return cls(json.load(f))

    @classmethod
    def from_cell_centers_idw(
        cls,
        cell_centers: Sequence[Tuple[int, float, float]],
        *,
        min_lat: float,
        min_lon: float,
        base_step_deg: float = 0.1,
        stride: int = 4,
        k: int = 4,
        power: float = 1.5,
    ) -> "WeatherInterpolator":
        """Build an instant pure-KNN IDW interpolator directly from road cell centers (useful in unit tests)."""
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
        knn_idx, knn_w = compute_knn_idw_weights(t_lats, t_lons, l_lats, l_lons, k=k, power=power)

        l_cid_to_idx = {p[0]: i for i, p in enumerate(lat_pts)}
        spec = {
            "schema_version": 1,
            "selected_method": "knn_idw",
            "lattice_step_deg": round(base_step_deg * stride, 4),
            "k_neighbors": int(knn_idx.shape[1]),
            "idw_power": float(power),
            "lattice_points": [
                {"lattice_id": i, "cell_id": int(cid), "lat": round(la, 6), "lon": round(lo, 6)}
                for i, (cid, la, lo) in enumerate(lat_pts)
            ],
            "targets": [
                {
                    "cell_id": int(cid),
                    "lat": round(la, 6),
                    "lon": round(lo, 6),
                    "exact_lattice_index": int(l_cid_to_idx.get(int(cid), -1)),
                    "neighbor_indices": [int(x) for x in knn_idx[row_i]],
                    "idw_weights": [round(float(w), 6) for w in knn_w[row_i]],
                }
                for row_i, (cid, la, lo) in enumerate(cell_centers)
            ],
        }
        return cls(spec)

    def lattice_locations(self) -> List[Tuple[int, float, float]]:
        """Return `[(lattice_id, lat, lon), ...]` suitable for `WeatherProvider.fetch_hourly_weather`."""
        return [
            (int(lid), float(la), float(lo))
            for lid, la, lo in zip(self.lattice_ids, self.lattice_lats, self.lattice_lons)
        ]

    def interpolate(
        self,
        lattice_weather: Dict[int, Dict[str, float]],
        *,
        now_utc: Optional[datetime] = None,
    ) -> Dict[int, Dict[str, float]]:
        """
        Interpolate coarse lattice weather `{lattice_id: weather_dict}` to all target road cells.
        Guarantees:
        - exact lattice pass-through when a cell coincides with a lattice point;
        - physical bounds (`precip >= rain >= 0`, `humidity/cloud in [0, 100]`, `gust >= wind >= 0`);
        - recomputed `is_dark` and `icy` + reconciled `weather_code`.
        """
        t_u = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        n_l = len(self.lattice_ids)
        n_t = len(self.target_cell_ids)
        if n_t == 0:
            return {}

        # Assemble [n_l] arrays per variable; if a lattice point is temporarily missing, fill from nearest present lattice point
        present_pos = [pos for lid, pos in self._lat_id_to_pos.items() if lid in lattice_weather]
        if not present_pos:
            raise ValueError("lattice_weather has no matching lattice_id entries")

        full_lat_records: List[Dict[str, float]] = [{}] * n_l
        if len(present_pos) == n_l:
            for lid, pos in self._lat_id_to_pos.items():
                full_lat_records[pos] = lattice_weather[lid]
        else:
            p_arr = np.array(present_pos, dtype=np.int32)
            d_fill = haversine_matrix_km(
                self.lattice_lats,
                self.lattice_lons,
                self.lattice_lats[p_arr],
                self.lattice_lons[p_arr],
            )
            nearest_p = p_arr[np.argmin(d_fill, axis=1)]
            pos_to_lid = {pos: lid for lid, pos in self._lat_id_to_pos.items()}
            for pos in range(n_l):
                lid = pos_to_lid[pos]
                if lid in lattice_weather:
                    full_lat_records[pos] = lattice_weather[lid]
                else:
                    full_lat_records[pos] = lattice_weather[pos_to_lid[int(nearest_p[pos])]]

        interp_cols: Dict[str, np.ndarray] = {}
        for var in INTERPOLATED_NUMERIC_VARS:
            l_vals = np.array([float(r.get(var, 0.0)) for r in full_lat_records], dtype=np.float64)
            nbr_vals = l_vals[self.knn_idx]  # [n_t, k]
            vals = np.sum(nbr_vals * self.var_weights[var], axis=1) + self.var_bias[var]
            # Exact pass-through for cells that ARE lattice points
            ex_mask = self.exact_lattice_pos >= 0
            if np.any(ex_mask):
                vals[ex_mask] = l_vals[self.exact_lattice_pos[ex_mask]]
            interp_cols[var] = vals

        l_wcodes = np.array([int(round(float(r.get("weather_code", 0.0)))) for r in full_lat_records], dtype=np.int32)
        dom_nbr = self.knn_idx[np.arange(n_t), np.argmax(self.idw_weights, axis=1)]
        dom_codes = l_wcodes[dom_nbr]
        ex_mask = self.exact_lattice_pos >= 0
        if np.any(ex_mask):
            dom_codes[ex_mask] = l_wcodes[self.exact_lattice_pos[ex_mask]]

        out: Dict[int, Dict[str, float]] = {}
        for i, cid in enumerate(self.target_cell_ids):
            if self.exact_lattice_pos[i] >= 0:
                # Exact lattice cell: preserve exact weather_code and values
                raw_rec = dict(full_lat_records[int(self.exact_lattice_pos[i])])
                out[cid] = finalize_weather_record(raw_rec, float(self.target_lats[i]), float(self.target_lons[i]), t_u)
                continue

            precip_i = max(0.0, float(interp_cols["precipitation"][i]))
            rain_i = max(0.0, float(interp_cols["rain"][i]))
            precip_i = max(precip_i, rain_i)
            snow_i = max(0.0, float(interp_cols["snowfall"][i]))
            wcode_i = _reconcile_weather_code(int(dom_codes[i]), precip_i, snow_i)

            raw_rec = {
                "precipitation": precip_i,
                "rain": rain_i,
                "snowfall": snow_i,
                "rain_last_3h": max(0.0, float(interp_cols["rain_last_3h"][i])),
                "temperature_2m": float(interp_cols["temperature_2m"][i]),
                "relative_humidity_2m": float(interp_cols["relative_humidity_2m"][i]),
                "dew_point_2m": float(interp_cols["dew_point_2m"][i]),
                "wind_speed_10m": float(interp_cols["wind_speed_10m"][i]),
                "wind_gusts_10m": float(interp_cols["wind_gusts_10m"][i]),
                "cloud_cover": float(interp_cols["cloud_cover"][i]),
                "weather_code": float(wcode_i),
            }
            out[cid] = finalize_weather_record(raw_rec, float(self.target_lats[i]), float(self.target_lons[i]), t_u)
        return out

    @staticmethod
    def merge_with_exact(
        interpolated: Dict[int, Dict[str, float]],
        exact_active: Dict[int, Dict[str, float]],
    ) -> Tuple[Dict[int, Dict[str, float]], Dict[int, str]]:
        """
        Merge Layer-1 interpolated road-cell weather with Layer-2 exact active-cell weather.
        Exact active cells strictly override interpolated values.
        Returns `(merged_weather_by_cell, source_by_cell)`.
        """
        merged: Dict[int, Dict[str, float]] = {}
        sources: Dict[int, str] = {}
        for cid, w in interpolated.items():
            merged[int(cid)] = dict(w)
            sources[int(cid)] = "interpolated"
        for cid, w in exact_active.items():
            merged[int(cid)] = dict(w)
            sources[int(cid)] = "exact"
        return merged, sources
