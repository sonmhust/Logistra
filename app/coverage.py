import json
import math
import os
from collections import defaultdict, deque
from typing import List, Tuple


def _fill_interior_holes(grid: List[List[bool]]) -> int:
    """Flood-fill False cells from the outer grid border; any unreachable False cell is an interior hole -> fill True."""
    rows = len(grid)
    cols = len(grid[0]) if rows > 0 else 0
    if rows == 0 or cols == 0:
        return 0

    exterior = [[False] * cols for _ in range(rows)]
    q = deque()

    for r in range(rows):
        for c in (0, cols - 1):
            if not grid[r][c] and not exterior[r][c]:
                exterior[r][c] = True
                q.append((r, c))
    for c in range(cols):
        for r in (0, rows - 1):
            if not grid[r][c] and not exterior[r][c]:
                exterior[r][c] = True
                q.append((r, c))

    while q:
        r, c = q.popleft()
        for dr, dc in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nr, nc = r + dr, c + dc
            if 0 <= nr < rows and 0 <= nc < cols and not grid[nr][nc] and not exterior[nr][nc]:
                exterior[nr][nc] = True
                q.append((nr, nc))

    filled = 0
    for r in range(rows):
        for c in range(cols):
            if not grid[r][c] and not exterior[r][c]:
                grid[r][c] = True
                filled += 1
    return filled


def point_in_ring(lat: float, lon: float, ring: List[List[float]]) -> bool:
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        yi, xi = ring[i]
        yj, xj = ring[j]
        if ((yi > lat) != (yj > lat)) and (lon < (xj - xi) * (lat - yi) / (yj - yi + 1e-15) + xi):
            inside = not inside
        j = i
    return inside


def point_in_coverage(lat: float, lon: float, rings: List[List[List[float]]]) -> bool:
    cnt = 0
    for r in rings:
        if point_in_ring(lat, lon, r):
            cnt += 1
    return (cnt % 2) == 1


def _trace_grid_rings(
    grid: List[List[bool]],
    min_lat: float,
    min_lon: float,
    step_lat: float,
    step_lon: float,
) -> List[List[List[float]]]:
    """Extract simplified closed polygon rings around True cells in a 2D boolean grid."""
    rows = len(grid)
    cols = len(grid[0]) if rows > 0 else 0
    if rows == 0 or cols == 0:
        return []

    def is_true(r: int, c: int) -> bool:
        return 0 <= r < rows and 0 <= c < cols and grid[r][c]

    # Directed edges (u -> v) in integer grid coordinates (ir, ic) keeping True cells on the LEFT.
    adj = defaultdict(list)
    for r in range(rows):
        for c in range(cols):
            if not grid[r][c]:
                continue
            if not is_true(r + 1, c):
                adj[(r + 1, c + 1)].append((r + 1, c))  # top: leftwards
            if not is_true(r - 1, c):
                adj[(r, c)].append((r, c + 1))          # bottom: rightwards
            if not is_true(r, c - 1):
                adj[(r + 1, c)].append((r, c))          # left: downwards
            if not is_true(r, c + 1):
                adj[(r, c + 1)].append((r + 1, c + 1))  # right: upwards

    # Turn-preference map at degree-4 vertices (keep True on left -> turn left when possible)
    # Direction vector (dr, dc): left turn is (-dc, dr)
    def pick_next(prev_pt: Tuple[int, int], cur_pt: Tuple[int, int]) -> Tuple[int, int]:
        cands = adj[cur_pt]
        if len(cands) == 1:
            return cands.pop(0)
        dr = cur_pt[0] - prev_pt[0]
        dc = cur_pt[1] - prev_pt[1]
        left_dir = (-dc, dr)
        for i, nxt in enumerate(cands):
            if (nxt[0] - cur_pt[0], nxt[1] - cur_pt[1]) == left_dir:
                return cands.pop(i)
        return cands.pop(0)

    rings: List[List[List[float]]] = []
    # Iterate deterministically over all remaining start edges
    keys = sorted(adj.keys())
    for start in keys:
        while adj[start]:
            nxt = adj[start].pop(0)
            raw = [start]
            prev_pt, cur_pt = start, nxt
            while cur_pt != start:
                raw.append(cur_pt)
                if not adj[cur_pt]:
                    break
                nxt_pt = pick_next(prev_pt, cur_pt)
                prev_pt, cur_pt = cur_pt, nxt_pt

            if cur_pt != start or len(raw) < 4:
                continue

            # Simplify collinear consecutive grid vertices
            simplified: List[Tuple[int, int]] = []
            n = len(raw)
            for i in range(n):
                p_prev = raw[(i - 1) % n]
                p_cur = raw[i]
                p_next = raw[(i + 1) % n]
                if (p_prev[0] == p_cur[0] == p_next[0]) or (p_prev[1] == p_cur[1] == p_next[1]):
                    continue
                simplified.append(p_cur)

            if len(simplified) >= 4:
                latlon_ring = [
                    [
                        round(min_lat + ir * step_lat, 5),
                        round(min_lon + ic * step_lon, 5),
                    ]
                    for (ir, ic) in simplified
                ]
                rings.append(latlon_ring)

    # Sort largest rings first by vertex count / span
    rings.sort(key=len, reverse=True)
    return rings


def build_or_load_coverage_mask(
    routing_engine,
    cch_ctx,
    snap,
    cache_path: str,
    max_snap_dist_m: float = 4800.0,
    step_lat: float = 0.035,
    step_lon: float = 0.045,
) -> dict:
    """Load cached coverage rings or compute them from Largest-SCC snap probes."""
    if os.path.exists(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and data.get("version") == 2 and data.get("rings"):
                return data
        except Exception:
            pass

    min_lat = float(cch_ctx.min_lat)
    max_lat = float(cch_ctx.max_lat)
    min_lon = float(cch_ctx.min_lon)
    max_lon = float(cch_ctx.max_lon)

    rows = max(1, int(math.ceil((max_lat - min_lat) / step_lat)))
    cols = max(1, int(math.ceil((max_lon - min_lon) / step_lon)))

    grid: List[List[bool]] = [[False] * cols for _ in range(rows)]
    active_cells = 0
    for r in range(rows):
        lat = min_lat + (r + 0.5) * step_lat
        for c in range(cols):
            lon = min_lon + (c + 0.5) * step_lon
            sr = routing_engine.snap_nearest_cch_cached(snap, cch_ctx, lat, lon)
            ok = bool(sr.valid and sr.dist_m <= max_snap_dist_m)
            grid[r][c] = ok
            if ok:
                active_cells += 1

    filled_holes = _fill_interior_holes(grid)
    active_cells += filled_holes
    rings = _trace_grid_rings(grid, min_lat, min_lon, step_lat, step_lon)
    payload = {
        "version": 2,
        "max_snap_dist_m": max_snap_dist_m,
        "step_lat": step_lat,
        "step_lon": step_lon,
        "rows": rows,
        "cols": cols,
        "active_cells": active_cells,
        "filled_interior_cells": filled_holes,
        "rings": rings,
    }
    try:
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump(payload, f)
    except Exception:
        pass
    return payload
