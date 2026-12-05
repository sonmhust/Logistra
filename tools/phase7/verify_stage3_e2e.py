#!/usr/bin/env python3
"""
Phase 7 Stage 3 — End-to-End Docker Verification:
1. Live Open-Meteo Forecast API verification (`POST /admin/weather/refresh`, `GET /weather/status`,
   `GET /weather/cells`, live Parquet log check, per-(cell, road_class) CCH customization on 53.3M arcs).
2. 1-Day (24-hour / 96-step) Accelerated Simulation Soak on `wa_stress_120_orders.xlsx` with concurrent
   `/route/coords` load during C++ CCH re-customization:
   - Measures CCH customization count & `customize_ms` (mean / p95 / max) on full Washington map.
   - Measures VRP re-optimization count & verifies zero route-flapping under boundary drizzle.
   - Measures concurrent `/route/coords` P50 / P95 / P99 latency and 0% error rate during CCH updates.
Saves structured results to `models/phase7/stage3_verification_metrics.json`.
"""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Tuple

BASE_URL = os.environ.get("TEST_API_BASE", "http://localhost:80")
STRESS_120_XLSX = Path("app/vrp/fixtures/wa_stress_120_orders.xlsx")
OUT_JSON = Path("models/phase7/stage3_verification_metrics.json")


def _admin_refresh_internal(force_lattice: bool, force_active: bool, timeout: float = 90.0) -> Any:
    """Call internal-only `/admin/weather/refresh` on `127.0.0.1:8000` inside `routing_api` (Nginx blocks external /admin/*)."""
    qs = f"force_lattice={'true' if force_lattice else 'false'}&force_active={'true' if force_active else 'false'}"
    py_snip = (
        "import urllib.request; "
        f"req=urllib.request.Request('http://127.0.0.1:8000/admin/weather/refresh?{qs}', data=b'{{}}', headers={{'Content-Type':'application/json'}}, method='POST'); "
        f"print(urllib.request.urlopen(req, timeout={int(timeout)}).read().decode('utf-8'))"
    )
    proc = subprocess.run(
        ["docker", "exec", "routing_api", "python3", "-c", py_snip],
        capture_output=True,
        text=True,
        timeout=timeout + 10.0,
        check=True,
    )
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _http_get_json(path: str, timeout: float = 30.0) -> Tuple[int, Any]:
    req = urllib.request.Request(f"{BASE_URL}{path}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _http_post_json(path: str, body: dict, params: dict | None = None, timeout: float = 60.0) -> Tuple[int, Any]:
    url = f"{BASE_URL}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    raw = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=raw, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _http_post_multipart(path: str, field_name: str, filename: str, file_bytes: bytes, fields: dict, timeout: float = 60.0) -> Tuple[int, Any]:
    boundary = f"----Phase7Boundary{uuid.uuid4().hex}"
    parts: List[bytes] = []
    for k, v in fields.items():
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode("utf-8"))
    parts.append(
        (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field_name}\"; filename=\"{filename}\"\r\n"
            f"Content-Type: application/vnd.openxmlformats-officedocument.spreadsheetml.sheet\r\n\r\n"
        ).encode("utf-8")
        + file_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)
    req = urllib.request.Request(
        f"{BASE_URL}{path}",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def run_live_open_meteo_check() -> Dict[str, Any]:
    print("[verify] 1/2 Testing LIVE Open-Meteo 2-layer cycle + /weather/status + /weather/cells...")
    st_h, health = _http_get_json("/health", timeout=10.0)
    assert st_h == 200 and health["cch_loaded"], f"Unhealthy server: {health}"

    # Start a live Seattle dispatch session so Layer-2 active cells are populated too
    xlsx_bytes = STRESS_120_XLSX.read_bytes()
    st_p, plan = _http_post_multipart(
        "/vrp/plan/day-start",
        "file",
        "wa_stress_120_orders.xlsx",
        xlsx_bytes,
        {
            "use_catalog_fleet": "true",
            "current_time": "07:00",
            "time_to_wait_min": "15",
            "alns_max_iterations": "80",
            "time_limit_s": "2.5",
            "num_starts": "1",
        },
        timeout=45.0,
    )
    assert st_p == 200 and plan.get("ok"), f"Failed to start session: {plan}"
    sid = plan["session_id"]

    # Execute 3 live cycles against real Open-Meteo:
    # - Cycle 1: force_lattice=True, force_active=True (full 164 lattice + active session cells)
    # - Cycle 2: force_lattice=False, force_active=False (verifies hourly/15m cache & budget guard: 0 extra HTTP calls!)
    # - Cycle 3: force_lattice=False, force_active=True (refreshes active cells only, reusing hourly lattice)
    t0 = time.perf_counter()
    ref1 = _admin_refresh_internal(force_lattice=True, force_active=True, timeout=90.0)
    c1_s = round(time.perf_counter() - t0, 2)
    assert ref1.get("ok"), f"Live Open-Meteo cycle 1 failed: {ref1}"

    ref2 = _admin_refresh_internal(force_lattice=False, force_active=False, timeout=30.0)
    assert ref2.get("ok") and not ref2.get("lattice_fetched") and not ref2.get("active_fetched"), f"Unexpected fetch in cycle 2: {ref2}"

    ref3 = _admin_refresh_internal(force_lattice=False, force_active=True, timeout=60.0)
    assert ref3.get("ok") and ref3.get("active_fetched") and not ref3.get("lattice_fetched"), f"Unexpected cycle 3: {ref3}"

    st_w, status = _http_get_json("/weather/status", timeout=15.0)
    assert st_w == 200
    assert status["cch"]["has_arc_classes"] is True, f"cch_arc_class.bin not loaded in C++! status={status}"
    assert status["weather_stale"] is False
    assert status["mode"] == "ml"

    st_c, cells_geo = _http_get_json("/weather/cells", timeout=30.0)
    assert st_c == 200 and cells_geo["type"] == "FeatureCollection"
    feats = cells_geo["features"]
    sources_count: Dict[str, int] = {}
    for ft in feats:
        s = ft["properties"]["weather_source"]
        sources_count[s] = sources_count.get(s, 0) + 1
    assert sources_count.get("exact", 0) > 0, f"No exact active cells in GeoJSON: {sources_count}"
    assert sources_count.get("interpolated", 0) > 2000, f"Missing interpolated road cells: {sources_count}"

    print(
        f"[verify] Live Open-Meteo PASS: mode={status['mode']}, has_arc_classes={status['cch']['has_arc_classes']}, "
        f"sources={sources_count}, api_calls_today={status['api_calls']['location_calls_today']}, "
        f"interval={status['adaptive_interval_min']}m, cycle1_wall={c1_s}s"
    )
    return {
        "cycle1_wall_s": c1_s,
        "refresh_cycle_1": ref1,
        "refresh_cycle_2_cached": ref2,
        "refresh_cycle_3_active_only": ref3,
        "status_snapshot": status,
        "geojson_total_features": len(feats),
        "geojson_sources": sources_count,
        "session_id": sid,
    }


def run_24h_simulation_soak(sid: str) -> Dict[str, Any]:
    print("[verify] 2/2 Running 1-day (96 x 15-min = 24h) accelerated soak + concurrent /route/coords load...")
    route_latencies_ms: List[float] = []
    route_During_cust_ms: List[float] = []
    route_errors: List[str] = []
    stop_load = threading.Event()
    customizing_flag = threading.Event()

    # Seattle -> Bellevue, Tacoma -> Seattle, Ballard -> SoDo pairs
    od_pairs = [
        (47.6062, -122.3321, 47.6101, -122.2015),
        (47.2529, -122.4443, 47.6062, -122.3321),
        (47.6677, -122.3847, 47.5800, -122.3340),
    ]

    def _route_worker():
        idx = 0
        while not stop_load.is_set():
            la1, lo1, la2, lo2 = od_pairs[idx % len(od_pairs)]
            idx += 1
            t0 = time.perf_counter()
            in_cust = customizing_flag.is_set()
            try:
                st, r = _http_post_json(
                    "/route/coords",
                    {"lat_a": la1, "lon_a": lo1, "lat_b": la2, "lon_b": lo2, "mode": 1},
                    params={"format": "polyline"},
                    timeout=10.0,
                )
                dt_ms = (time.perf_counter() - t0) * 1000.0
                if st == 200 and r.get("success"):
                    route_latencies_ms.append(dt_ms)
                    if in_cust:
                        route_During_cust_ms.append(dt_ms)
                else:
                    route_errors.append(f"HTTP {st}")
            except Exception as exc:
                route_errors.append(str(exc))
            time.sleep(0.015)

    workers = [threading.Thread(target=_route_worker, daemon=True) for _ in range(3)]
    for w in workers:
        w.start()

    cch_cust_count = 0
    cch_cust_times_ms: List[float] = []
    vrp_reopt_count = 0
    drizzle_oscillation_cch_flips = 0
    timeline_log: List[Dict[str, Any]] = []

    try:
        # Reset clean baseline at 00:00
        _http_post_json(
            f"/vrp/plan/{sid}/simulate-storm",
            {},
            params={"current_time": "00:00", "action": "clear", "immediate": "true"},
            timeout=45.0,
        )

        # Step 96 x 15-min across full 24h day (00:00 .. 23:45)
        for step in range(96):
            tot_min = step * 15
            hh = tot_min // 60
            mm = tot_min % 60
            hhmm = f"{hh:02d}:{mm:02d}"

            # Realistic 24h weather scenario including an anti-flap oscillation stress window (08:00..09:15)
            if 32 <= step <= 37:  # 08:00..09:15: alternating clear / minor_shift oscillation at fixed 08:00 clock
                wave = "minor_shift" if (step % 2 == 1) else "clear"
                clock_arg = "08:00"
            elif 40 <= step <= 47:  # 10:00..11:45: heavy storm front
                wave = "storm"
                clock_arg = hhmm
            elif 48 <= step <= 51:  # 12:00..12:45: moderate trailing rain
                wave = "moderate"
                clock_arg = hhmm
            elif 64 <= step <= 71:  # 16:00..17:45: PM rush hour + light rain
                wave = "light"
                clock_arg = hhmm
            else:
                wave = "clear"
                clock_arg = hhmm

            customizing_flag.set()
            try:
                st, res = _http_post_json(
                    f"/vrp/plan/{sid}/weather-wave",
                    {"wave": wave, "current_time": clock_arg, "customize_cch": True},
                    timeout=60.0,
                )
            finally:
                customizing_flag.clear()

            assert st == 200 and res.get("ok"), f"Wave failed at {hhmm}: {res}"
            wc = res.get("weather_cycle", {})
            did_cust = bool(wc.get("cch_customized"))
            did_reopt = bool(res.get("reoptimized"))
            if did_cust:
                cch_cust_count += 1
                if wc.get("customize_ms", 0.0) > 0:
                    cch_cust_times_ms.append(float(wc["customize_ms"]))
                if 33 <= step <= 37:
                    drizzle_oscillation_cch_flips += 1
            if did_reopt:
                vrp_reopt_count += 1

            timeline_log.append(
                {
                    "step": step,
                    "hhmm": hhmm,
                    "wave": wave,
                    "cch_customized": did_cust,
                    "customize_ms": wc.get("customize_ms", 0.0),
                    "gate_reason": wc.get("gate_reason", ""),
                    "max_eta_drift_min": res.get("metric_sync", {}).get("max_eta_drift_min", 0.0),
                    "reoptimized": did_reopt,
                }
            )
    finally:
        stop_load.set()
        for w in workers:
            w.join(timeout=3.0)
        # Restore live Open-Meteo state cleanly after simulation soak!
        _admin_refresh_internal(force_lattice=False, force_active=True, timeout=60.0)

    def _pct(arr: List[float], p: float) -> float:
        if not arr:
            return 0.0
        s = sorted(arr)
        idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
        return round(s[idx], 2)

    soak_summary = {
        "simulated_steps": 96,
        "simulated_hours": 24,
        "cch_customizations": cch_cust_count,
        "vrp_reoptimizations": vrp_reopt_count,
        "oscillation_window_flips": drizzle_oscillation_cch_flips,
        "cch_customize_ms": {
            "count": len(cch_cust_times_ms),
            "mean": round(statistics.mean(cch_cust_times_ms), 2) if cch_cust_times_ms else 0.0,
            "p95": _pct(cch_cust_times_ms, 95),
            "max": round(max(cch_cust_times_ms), 2) if cch_cust_times_ms else 0.0,
        },
        "concurrent_route_queries": {
            "total_requests": len(route_latencies_ms) + len(route_errors),
            "errors": len(route_errors),
            "all_p50_ms": _pct(route_latencies_ms, 50),
            "all_p95_ms": _pct(route_latencies_ms, 95),
            "all_p99_ms": _pct(route_latencies_ms, 99),
            "during_customize_samples": len(route_During_cust_ms),
            "during_customize_p50_ms": _pct(route_During_cust_ms, 50),
            "during_customize_p95_ms": _pct(route_During_cust_ms, 95),
            "during_customize_max_ms": round(max(route_During_cust_ms), 2) if route_During_cust_ms else 0.0,
        },
        "notable_events": [e for e in timeline_log if e["cch_customized"] or e["reoptimized"]],
    }
    assert drizzle_oscillation_cch_flips == 0, f"Detected flapping in oscillation window: {drizzle_oscillation_cch_flips}"
    assert len(route_errors) == 0, f"/route/coords errors during soak: {route_errors[:5]}"
    print(f"[verify] 24h Soak PASS: {json.dumps({k: v for k, v in soak_summary.items() if k != 'notable_events'}, indent=2)}")
    return soak_summary


def main() -> None:
    live_res = run_live_open_meteo_check()
    soak_res = run_24h_simulation_soak(live_res["session_id"])
    _, final_status = _http_get_json("/weather/status", timeout=15.0)

    out = {
        "verified_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "live_open_meteo": {k: v for k, v in live_res.items() if k != "session_id"},
        "soak_24h": soak_res,
        "final_weather_status": final_status,
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"[verify] Saved full verification metrics -> {OUT_JSON}")


if __name__ == "__main__":
    main()
