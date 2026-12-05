#!/usr/bin/env python3
"""
Phase 7 Stage 1 — Bước F: Xây dựng bảng tra đô thị / nông thôn (UrbanGrid 0.005° ~ 500 m).

Nguồn dữ liệu:
1. Tự động tải từ dịch vụ chính thức U.S. Census Bureau TIGERweb 2020 Urban Areas
   (https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/Urban/MapServer/0)
   cho khung bang Washington [-124.8, 45.5, -116.9, 49.0].
2. Cũng hỗ trợ đọc trực tiếp shapefile cục bộ (`tl_2020_us_uac20.shp` / `.zip`) bằng `pyshp`
   nếu truyền `--shapefile`.

Xử lý hình học:
- Hỗ trợ đầy đủ đa giác nhiều vòng (MultiPolygon) VÀ vùng đô thị có "lỗ" ở giữa
  (hồ Washington, Lake Sammamish, công viên lớn) theo quy tắc chẵn-lẻ (even-odd ray casting).
- Vẽ lên lưới 0.005° (~500 m), lưu gọn thành `data/phase7/urban_grid.npz`.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import urllib.parse
from typing import Iterable, List, Sequence, Tuple

import numpy as np
import shapefile  # pyshp

if __package__ in (None, ""):
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from tools.phase7.common import (
    ManualDownloadRequiredError,
    WA_MAX_LAT,
    WA_MAX_LON,
    WA_MIN_LAT,
    WA_MIN_LON,
    http_get_json,
)

TIGERWEB_URBAN_URL = "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/Urban/MapServer/0/query"
DEFAULT_STEP_DEG = 0.005


def rasterize_polygons_even_odd(
    polygons_rings: Sequence[Sequence[Sequence[Tuple[float, float]]]],
    min_lat: float = WA_MIN_LAT,
    max_lat: float = WA_MAX_LAT,
    min_lon: float = WA_MIN_LON,
    max_lon: float = WA_MAX_LON,
    step_deg: float = DEFAULT_STEP_DEG,
) -> Tuple[np.ndarray, int, int]:
    """
    Rasterize a list of polygons onto a 2D uint8 grid [rows, cols] at cell centers.
    Each polygon is a sequence of rings, where each ring is a sequence of (lon, lat) vertices.
    Uses the even-odd rule per polygon so interior holes (lakes, parks) evaluate to 0!
    """
    rows = max(1, int(math.ceil(round((max_lat - min_lat) / step_deg, 9))))
    cols = max(1, int(math.ceil(round((max_lon - min_lon) / step_deg, 9))))
    grid = np.zeros((rows, cols), dtype=np.uint8)

    cell_lats = min_lat + (np.arange(rows, dtype=np.float64) + 0.5) * step_deg
    cell_lons = min_lon + (np.arange(cols, dtype=np.float64) + 0.5) * step_deg

    for rings in polygons_rings:
        if not rings:
            continue
        # Bounding box of this polygon across all its rings
        all_lons = [pt[0] for ring in rings for pt in ring]
        all_lats = [pt[1] for ring in rings for pt in ring]
        if not all_lons:
            continue

        p_min_lat, p_max_lat = min(all_lats), max(all_lats)
        p_min_lon, p_max_lon = min(all_lons), max(all_lons)
        if p_max_lat < min_lat or p_min_lat > max_lat or p_max_lon < min_lon or p_min_lon > max_lon:
            continue

        r0 = max(0, int(math.floor((p_min_lat - min_lat) / step_deg)))
        r1 = min(rows - 1, int(math.ceil((p_max_lat - min_lat) / step_deg)))
        c0 = max(0, int(math.floor((p_min_lon - min_lon) / step_deg)))
        c1 = min(cols - 1, int(math.ceil((p_max_lon - min_lon) / step_deg)))
        if r0 > r1 or c0 > c1:
            continue

        sub_lats = cell_lats[r0 : r1 + 1]  # (nr,)
        sub_lons = cell_lons[c0 : c1 + 1]  # (nc,)
        parity = np.zeros((len(sub_lats), len(sub_lons)), dtype=np.uint8)

        # Vectorized scanline ray-casting per ring
        for ring in rings:
            n_pts = len(ring)
            if n_pts < 3:
                continue
            pts = np.asarray(ring, dtype=np.float64)
            x0, y0 = pts[:-1, 0], pts[:-1, 1]
            x1, y1 = pts[1:, 0], pts[1:, 1]
            # Close ring if needed
            if x0[0] != x1[-1] or y0[0] != y1[-1]:
                x0 = np.append(x0, pts[-1, 0])
                y0 = np.append(y0, pts[-1, 1])
                x1 = np.append(x1, pts[0, 0])
                y1 = np.append(y1, pts[0, 1])

            for r_idx, y in enumerate(sub_lats):
                cond = (y0 > y) != (y1 > y)
                if not np.any(cond):
                    continue
                x_int = x0[cond] + (y - y0[cond]) * (x1[cond] - x0[cond]) / (y1[cond] - y0[cond])
                # For each x in sub_lons, count intersections strictly to the right (x < x_int)
                x_int_sorted = np.sort(x_int)
                # Number of x_int > sub_lons == len(x_int) - searchsorted(x_int_sorted, sub_lons, side='right')
                crossings = len(x_int_sorted) - np.searchsorted(x_int_sorted, sub_lons, side="right")
                parity[r_idx, :] ^= (crossings & 1).astype(np.uint8)

        grid[r0 : r1 + 1, c0 : c1 + 1] |= parity

    return grid, rows, cols


class UrbanGrid:
    """Fast O(1) lookup grid for Census Urban Areas."""

    def __init__(
        self,
        mask: np.ndarray,
        min_lat: float = WA_MIN_LAT,
        max_lat: float = WA_MAX_LAT,
        min_lon: float = WA_MIN_LON,
        max_lon: float = WA_MAX_LON,
        step_deg: float = DEFAULT_STEP_DEG,
    ):
        self.mask = np.asarray(mask, dtype=np.uint8)
        self.rows, self.cols = self.mask.shape
        self.min_lat = float(min_lat)
        self.max_lat = float(max_lat)
        self.min_lon = float(min_lon)
        self.max_lon = float(max_lon)
        self.step_deg = float(step_deg)

    def save(self, path: str) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        np.savez_compressed(
            path,
            mask=self.mask,
            meta=np.array([self.min_lat, self.max_lat, self.min_lon, self.max_lon, self.step_deg], dtype=np.float64),
        )

    @classmethod
    def load(cls, path: str) -> "UrbanGrid":
        d = np.load(path)
        min_la, max_la, min_lo, max_lo, step = d["meta"].tolist()
        return cls(d["mask"], min_la, max_la, min_lo, max_lo, step)

    def is_urban(self, lat: float, lon: float) -> int:
        """Return 1 if (lat, lon) falls inside a Census Urban Area cell, 0 otherwise (including out-of-bounds)."""
        la, lo = float(lat), float(lon)
        if la < self.min_lat or la > self.max_lat or lo < self.min_lon or lo > self.max_lon:
            return 0
        r = int(math.floor((la - self.min_lat) / self.step_deg + 1e-12))
        c = int(math.floor((lo - self.min_lon) / self.step_deg + 1e-12))
        if r == self.rows:
            r = self.rows - 1
        if c == self.cols:
            c = self.cols - 1
        if r < 0 or r >= self.rows or c < 0 or c >= self.cols:
            return 0
        return int(self.mask[r, c])

    def is_urban_vec(self, lats: Iterable[float], lons: Iterable[float]) -> np.ndarray:
        la = np.asarray(lats, dtype=np.float64)
        lo = np.asarray(lons, dtype=np.float64)
        out = np.zeros(la.shape, dtype=np.int8)
        in_b = (
            np.isfinite(la)
            & np.isfinite(lo)
            & (la >= self.min_lat)
            & (la <= self.max_lat)
            & (lo >= self.min_lon)
            & (lo <= self.max_lon)
        )
        if not np.any(in_b):
            return out
        r = np.floor((la[in_b] - self.min_lat) / self.step_deg + 1e-12).astype(np.int64)
        c = np.floor((lo[in_b] - self.min_lon) / self.step_deg + 1e-12).astype(np.int64)
        r = np.clip(r, 0, self.rows - 1)
        c = np.clip(c, 0, self.cols - 1)
        out[in_b] = self.mask[r, c].astype(np.int8)
        return out


def load_polygons_from_shapefile(shp_or_zip_path: str) -> List[List[List[Tuple[float, float]]]]:
    """Read polygon rings (including holes) from a Census TIGER shapefile or zip via pyshp."""
    polygons: List[List[List[Tuple[float, float]]]] = []
    with shapefile.Reader(shp_or_zip_path) as sf:
        for shape in sf.iterShapes():
            if not shape.points:
                continue
            parts = list(shape.parts) + [len(shape.points)]
            rings = []
            for i in range(len(parts) - 1):
                ring = [(float(p[0]), float(p[1])) for p in shape.points[parts[i] : parts[i + 1]]]
                rings.append(ring)
            polygons.append(rings)
    return polygons


def fetch_polygons_from_tigerweb(
    min_lat: float = WA_MIN_LAT,
    max_lat: float = WA_MAX_LAT,
    min_lon: float = WA_MIN_LON,
    max_lon: float = WA_MAX_LON,
    cache_json_path: str | None = None,
) -> List[List[List[Tuple[float, float]]]]:
    """Fetch 2020 Census Urban Area polygons (with interior holes) intersecting WA from TIGERweb."""
    if cache_json_path and os.path.isfile(cache_json_path):
        with open(cache_json_path, "r", encoding="utf-8") as f:
            cached = json.load(f)
        return cached["polygons"]

    polygons: List[List[List[Tuple[float, float]]]] = []
    offset = 0
    page_size = 50  # Polygons can have thousands of vertices; fetch in safe pages

    try:
        while True:
            params = urllib.parse.urlencode(
                {
                    "geometry": f"{min_lon},{min_lat},{max_lon},{max_lat}",
                    "geometryType": "esriGeometryEnvelope",
                    "inSR": "4326",
                    "spatialRel": "esriSpatialRelIntersects",
                    "outFields": "GEOID,NAME",
                    "returnGeometry": "true",
                    "outSR": "4326",
                    "resultOffset": offset,
                    "resultRecordCount": page_size,
                    "f": "json",
                }
            )
            data = http_get_json(f"{TIGERWEB_URBAN_URL}?{params}", timeout=60.0)
            if "error" in data:
                raise RuntimeError(str(data["error"]))
            feats = data.get("features", [])
            for feat in feats:
                geom = feat.get("geometry") or {}
                rings = geom.get("rings") or []
                if rings:
                    polygons.append([[(float(p[0]), float(p[1])) for p in r] for r in rings])
            if not data.get("exceededTransferLimit") or len(feats) == 0:
                break
            offset += len(feats)
    except Exception as exc:
        raise ManualDownloadRequiredError(
            source_name="Census TIGER 2020 Urban Areas (Nguồn F)",
            web_url="https://www.census.gov/cgi-bin/geo/shapefiles/index.php?year=2020&layergroup=Urban+Areas",
            target_filename="data/raw/tl_2020_us_uac20.zip",
            detail=str(exc),
        ) from exc

    if cache_json_path:
        os.makedirs(os.path.dirname(os.path.abspath(cache_json_path)), exist_ok=True)
        with open(cache_json_path, "w", encoding="utf-8") as f:
            json.dump({"count": len(polygons), "polygons": polygons}, f)

    return polygons


def build_urban_grid(
    out_path: str = "data/phase7/urban_grid.npz",
    shapefile_path: str | None = None,
    step_deg: float = DEFAULT_STEP_DEG,
) -> UrbanGrid:
    local_default_zip = "data/raw/tl_2020_us_uac20.zip"
    if shapefile_path and os.path.exists(shapefile_path):
        polygons = load_polygons_from_shapefile(shapefile_path)
    elif os.path.exists(local_default_zip):
        polygons = load_polygons_from_shapefile(local_default_zip)
    else:
        cache_path = os.path.join(os.path.dirname(os.path.abspath(out_path)), "cache", "tiger2020_wa_urban.json")
        polygons = fetch_polygons_from_tigerweb(cache_json_path=cache_path)

    mask, _, _ = rasterize_polygons_even_odd(
        polygons,
        min_lat=WA_MIN_LAT,
        max_lat=WA_MAX_LAT,
        min_lon=WA_MIN_LON,
        max_lon=WA_MAX_LON,
        step_deg=step_deg,
    )
    ug = UrbanGrid(mask, WA_MIN_LAT, WA_MAX_LAT, WA_MIN_LON, WA_MAX_LON, step_deg)
    ug.save(out_path)
    urban_cells = int(ug.mask.sum())
    total_cells = int(ug.mask.size)
    print(
        f"[build_urban_grid] Built {ug.rows}x{ug.cols} ({total_cells:,} cells @ {step_deg}°): "
        f"{urban_cells:,} urban cells ({100.0 * urban_cells / total_cells:.2f}%) from {len(polygons)} Census Urban Areas -> {out_path}"
    )
    return ug


def main() -> None:
    parser = argparse.ArgumentParser(description="Build 0.005° Census 2020 Urban Area lookup grid for WA")
    parser.add_argument("--out", default="data/phase7/urban_grid.npz", help="Output .npz path")
    parser.add_argument("--shapefile", default=None, help="Optional local TIGER UAC .shp or .zip path")
    parser.add_argument("--step-deg", type=float, default=DEFAULT_STEP_DEG, help="Grid resolution in degrees")
    args = parser.parse_args()
    build_urban_grid(out_path=args.out, shapefile_path=args.shapefile, step_deg=args.step_deg)


if __name__ == "__main__":
    main()
