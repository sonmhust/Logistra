#!/usr/bin/env python3
"""
Phase 7 Stage 3 — Build `models/phase7/cell_class_urban.json` from:
  - `data/cch_topo.bin`
  - `data/cch_metric.bin`
  - `data/cch_arc_class.bin`
  - `data/phase7/urban_grid.npz`

For every active `(cell_id, road_class)` pair in the runtime CCH graph:
  - assigns each original MODE_CAR directed edge to `cell_id` by its midpoint (matching C++ `OrigWeatherArc` 1:1),
  - computes exact directed road length (meters) via vectorized Haversine,
  - computes `urban_length_m`, `urban_share`, and binary `is_urban` (`1` if >=50% of road length in that
    `(cell_id, road_class)` lies inside Census 2020 Urban Areas).
Also exports the complete sorted list of road-bearing `cell_id`s for 2-layer spatial weather coverage.
"""

from __future__ import annotations

import argparse
import json
import os
import struct
import sys
from typing import Dict, List

import numpy as np

if __package__ in (None, ""):
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from tools.phase7.build_urban_grid import UrbanGrid
from tools.phase7.common import ROAD_CLASSES, WeatherGridPy, atomic_write_bytes

W_INF = 0x3FFFFFFF
CCH_NO_NODE = 0xFFFFFFFF
CCH_ARC_CLASS_NONE = 255


def _haversine_vec_m(lat1: np.ndarray, lon1: np.ndarray, lat2: np.ndarray, lon2: np.ndarray) -> np.ndarray:
    r_earth = 6371000.0
    p1 = np.radians(lat1)
    p2 = np.radians(lat2)
    dp = np.radians(lat2 - lat1)
    dl = np.radians(lon2 - lon1)
    a = np.sin(0.5 * dp) ** 2 + np.cos(p1) * np.cos(p2) * (np.sin(0.5 * dl) ** 2)
    return 2.0 * r_earth * np.arcsin(np.sqrt(np.clip(a, 0.0, 1.0)))


def build_cell_class_urban(
    topo_path: str = "data/cch_topo.bin",
    metric_path: str = "data/cch_metric.bin",
    arc_class_path: str = "data/cch_arc_class.bin",
    urban_grid_path: str = "data/phase7/urban_grid.npz",
    out_path: str = "models/phase7/cell_class_urban.json",
) -> dict:
    # 1. Read needed arrays from cch_topo.bin
    with open(topo_path, "rb") as f:
        hdr = f.read(32)
        magic, ver, n_nodes, n_arcs, _lt, _ml, _nt = struct.unpack("<4s5IQ", hdr)
        if magic != b"CCHT" or ver != 1:
            raise ValueError(f"Invalid cch_topo.bin header in {topo_path}")
        lat_r = np.fromfile(f, dtype=np.float64, count=n_nodes)
        lon_r = np.fromfile(f, dtype=np.float64, count=n_nodes)
        # Skip order (n_nodes * 4), rank (n_nodes * 4), up_offsets ((n_nodes + 1) * 4)
        skip_bytes = (n_nodes + n_nodes + (n_nodes + 1)) * 4
        f.seek(skip_bytes, os.SEEK_CUR)
        up_tail = np.fromfile(f, dtype=np.uint32, count=n_arcs)
        up_head = np.fromfile(f, dtype=np.uint32, count=n_arcs)

    # 2. Read mu, md, mid_u, mid_d from cch_metric.bin
    with open(metric_path, "rb") as f:
        mhdr = f.read(24)
        mmagic, mver, _mseq, marcs, _pruned = struct.unpack("<4sIQII", mhdr)
        if mmagic != b"CCHM" or mver != 1 or marcs != n_arcs:
            raise ValueError(f"Invalid or mismatched cch_metric.bin: marcs={marcs} vs n_arcs={n_arcs}")
        mu = np.fromfile(f, dtype=np.uint32, count=n_arcs)
        md = np.fromfile(f, dtype=np.uint32, count=n_arcs)
        mid_u = np.fromfile(f, dtype=np.uint32, count=n_arcs)
        mid_d = np.fromfile(f, dtype=np.uint32, count=n_arcs)

    # 3. Read class_u, class_d from cch_arc_class.bin
    with open(arc_class_path, "rb") as f:
        achdr = f.read(24)
        acmagic, acver, ac_nodes, ac_arcs, topo_ck = struct.unpack("<4s3IQ", achdr)
        if acmagic != b"CCAC" or acver != 1:
            raise ValueError(f"Invalid cch_arc_class.bin header in {arc_class_path}")
        if ac_nodes != n_nodes or ac_arcs != n_arcs:
            raise ValueError(f"cch_arc_class.bin size mismatch: ({ac_nodes},{ac_arcs}) vs ({n_nodes},{n_arcs})")
        class_u = np.fromfile(f, dtype=np.uint8, count=n_arcs)
        class_d = np.fromfile(f, dtype=np.uint8, count=n_arcs)

    min_lat, max_lat = float(lat_r.min()), float(lat_r.max())
    min_lon, max_lon = float(lon_r.min()), float(lon_r.max())
    grid = WeatherGridPy.build(min_lat, max_lat, min_lon, max_lon, 0.1)
    ug = UrbanGrid.load(urban_grid_path)

    # Also track all cells containing any graph node OR original car edge midpoint
    node_cids = grid.get_cell_ids_vec(lat_r, lon_r)
    node_cell_set = set(np.unique(node_cids).astype(int).tolist())

    # 4. Extract original MODE_CAR directed arcs (both upward & downward)
    orig_u_mask = (mid_u == CCH_NO_NODE) & (mu < W_INF) & (class_u < 4)
    orig_d_mask = (mid_d == CCH_NO_NODE) & (md < W_INF) & (class_d < 4)

    u_idx = np.concatenate([up_tail[orig_u_mask], up_head[orig_d_mask]])
    v_idx = np.concatenate([up_head[orig_u_mask], up_tail[orig_d_mask]])
    rc_arr = np.concatenate([class_u[orig_u_mask], class_d[orig_d_mask]]).astype(np.int32)

    lat1, lon1 = lat_r[u_idx], lon_r[u_idx]
    lat2, lon2 = lat_r[v_idx], lon_r[v_idx]
    mid_lat = 0.5 * (lat1 + lat2)
    mid_lon = 0.5 * (lon1 + lon2)

    edge_cids = grid.get_cell_ids_vec(mid_lat, mid_lon)
    dist_m = _haversine_vec_m(lat1, lon1, lat2, lon2)
    urb_flag = ug.is_urban_vec(mid_lat, mid_lon).astype(np.float64)
    urb_dist_m = dist_m * urb_flag

    n_cells = grid.num_cells()
    n_slots = n_cells * 4
    slot_idx = edge_cids.astype(np.int64) * 4 + rc_arr.astype(np.int64)

    tot_len = np.bincount(slot_idx, weights=dist_m, minlength=n_slots)
    urb_len = np.bincount(slot_idx, weights=urb_dist_m, minlength=n_slots)
    arc_cnt = np.bincount(slot_idx, minlength=n_slots)

    pairs: List[dict] = []
    edge_cell_set = set()
    class_totals_km: Dict[str, float] = {rc: 0.0 for rc in ROAD_CLASSES}

    for cid in range(n_cells):
        for rc_code, rc_name in enumerate(ROAD_CLASSES):
            s = cid * 4 + rc_code
            cnt = int(arc_cnt[s])
            t_m = float(tot_len[s])
            if cnt <= 0 or t_m <= 0.0:
                continue
            u_m = float(urb_len[s])
            share = u_m / t_m
            is_urb = 1 if u_m >= 0.5 * t_m else 0
            edge_cell_set.add(cid)
            class_totals_km[rc_name] += t_m / 1000.0
            pairs.append(
                {
                    "cell_id": cid,
                    "road_class": rc_name,
                    "road_class_code": rc_code,
                    "is_urban": is_urb,
                    "urban_share": round(share, 4),
                    "road_length_m": round(t_m, 1),
                    "arc_count": cnt,
                }
            )

    road_cells = sorted(node_cell_set | edge_cell_set)
    cell_meta: Dict[str, dict] = {}
    for cid in road_cells:
        box = grid.get_cell_bbox(cid)
        c_tot = float(tot_len[cid * 4 : cid * 4 + 4].sum())
        c_urb = float(urb_len[cid * 4 : cid * 4 + 4].sum())
        c_is_urb = int(1 if (c_tot > 0 and c_urb >= 0.5 * c_tot) else ug.is_urban(box.center_lat, box.center_lon))
        cell_meta[str(cid)] = {
            "center_lat": round(box.center_lat, 6),
            "center_lon": round(box.center_lon, 6),
            "is_urban": c_is_urb,
            "road_length_m": round(c_tot, 1),
        }

    payload = {
        "schema_version": 1,
        "grid": {
            "min_lat": round(grid.min_lat, 7),
            "max_lat": round(grid.max_lat, 7),
            "min_lon": round(grid.min_lon, 7),
            "max_lon": round(grid.max_lon, 7),
            "cell_size_deg": grid.cell_size_deg,
            "rows": grid.rows,
            "cols": grid.cols,
            "num_cells": n_cells,
        },
        "topology": {
            "num_nodes": int(n_nodes),
            "num_arcs": int(n_arcs),
            "topo_checksum_u64": int(topo_ck),
            "original_car_directed_arcs": int(len(u_idx)),
        },
        "summary": {
            "road_cells_count": len(road_cells),
            "edge_cells_count": len(edge_cell_set),
            "node_cells_count": len(node_cell_set),
            "cell_class_pairs_count": len(pairs),
            "road_length_km_by_class": {k: round(v, 2) for k, v in class_totals_km.items()},
        },
        "road_cells": road_cells,
        "cells": cell_meta,
        "pairs": pairs,
    }

    atomic_write_bytes(out_path, json.dumps(payload, indent=2).encode("utf-8"))
    print(
        f"[build_cell_class_urban] Exported {len(pairs):,} (cell, road_class) pairs across "
        f"{len(road_cells):,} road cells (out of {n_cells:,} grid cells) -> {out_path}"
    )
    print(f"[build_cell_class_urban] Road km by class: {payload['summary']['road_length_km_by_class']}")
    return payload


def main() -> None:
    ap = argparse.ArgumentParser(description="Build models/phase7/cell_class_urban.json from CCH + UrbanGrid")
    ap.add_argument("--topo", default="data/cch_topo.bin")
    ap.add_argument("--metric", default="data/cch_metric.bin")
    ap.add_argument("--arc-class", default="data/cch_arc_class.bin")
    ap.add_argument("--urban-grid", default="data/phase7/urban_grid.npz")
    ap.add_argument("--out", default="models/phase7/cell_class_urban.json")
    args = ap.parse_args()
    build_cell_class_urban(args.topo, args.metric, args.arc_class, args.urban_grid, args.out)


if __name__ == "__main__":
    main()
