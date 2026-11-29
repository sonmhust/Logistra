import concurrent.futures
import json
import random
import sys
import urllib.error
import urllib.request
from typing import List, Tuple

BASE_URL = sys.argv[1] if len(sys.argv) > 1 else "http://localhost"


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
    # Even-odd rule matching Leaflet fillRule='evenodd'
    cnt = 0
    for r in rings:
        if point_in_ring(lat, lon, r):
            cnt += 1
    return (cnt % 2) == 1


def call_route(lat_a: float, lon_a: float, lat_b: float, lon_b: float) -> Tuple[bool, str]:
    data = json.dumps({
        "lat_a": lat_a,
        "lon_a": lon_a,
        "lat_b": lat_b,
        "lon_b": lon_b,
        "mode": 1,
        "format": "polyline",
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{BASE_URL}/route/coords",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            return bool(body.get("success")), "ok"
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="ignore")
        if "snap_too_far" in detail:
            return False, "snap_too_far"
        if "out_of_bounds" in detail or "ngoài phạm vi" in detail:
            return False, "out_of_bounds"
        if "Không tìm thấy" in detail or "no_path" in detail:
            return False, "no_path"
        return False, f"http_{e.code}"
    except Exception as ex:
        return False, f"err_{type(ex).__name__}"


def main():
    cov = json.loads(urllib.request.urlopen(f"{BASE_URL}/coverage", timeout=15).read().decode("utf-8"))
    health = json.loads(urllib.request.urlopen(f"{BASE_URL}/health", timeout=15).read().decode("utf-8"))
    rings = cov["rings"]
    b = health["bounds"]
    print(f"Coverage rings={len(rings)}, active_cells={cov['active_cells']}, grid={cov['rows']}x{cov['cols']}")

    pts = [
        ("Vancouver Island B", 48.84303, -124.49832),
        ("Oregon A", 45.75219, -117.65555),
        ("Seattle Space Needle", 47.6205, -122.3493),
        ("Pike Place", 47.6097, -122.3422),
        ("Spokane", 47.6588, -117.4260),
    ]
    for name, la, lo in pts:
        print(f"  {name:22s}: in_bright={point_in_coverage(la, lo, rings)}")

    rng = random.Random(42)
    inside_pts: List[Tuple[float, float]] = []
    outside_pts: List[Tuple[float, float]] = []

    while len(inside_pts) < 2000 or len(outside_pts) < 1000:
        la = rng.uniform(b["min_lat"] - 0.1, b["max_lat"] + 0.1)
        lo = rng.uniform(b["min_lon"] - 0.1, b["max_lon"] + 0.1)
        if point_in_coverage(la, lo, rings):
            if len(inside_pts) < 2000:
                inside_pts.append((la, lo))
        else:
            if len(outside_pts) < 1000:
                outside_pts.append((la, lo))

    in_pairs = [
        (inside_pts[i][0], inside_pts[i][1], inside_pts[(i + 17) % 2000][0], inside_pts[(i + 17) % 2000][1])
        for i in range(2000)
    ]
    out_pairs = [
        (outside_pts[i][0], outside_pts[i][1], 47.6097, -122.3422)
        for i in range(1000)
    ]

    in_ok = 0
    in_errs = {}
    out_ok = 0
    out_errs = {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        for ok, ec in pool.map(lambda p: call_route(*p), in_pairs):
            if ok:
                in_ok += 1
            else:
                in_errs[ec] = in_errs.get(ec, 0) + 1

        for ok, ec in pool.map(lambda p: call_route(*p), out_pairs):
            if ok:
                out_ok += 1
            else:
                out_errs[ec] = out_errs.get(ec, 0) + 1

    print(f"Inside bright region (2000 pairs): success={in_ok}/2000 ({100.0*in_ok/2000:.2f}%), errors={in_errs}")
    print(f"Outside gray region  (1000 pts)  : success={out_ok}/1000 ({100.0*out_ok/1000:.2f}%), errors={out_errs}")


if __name__ == "__main__":
    main()
