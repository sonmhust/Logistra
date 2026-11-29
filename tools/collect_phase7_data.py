#!/usr/bin/env python3
"""
Script thu thập dữ liệu thực tế cho Phase 7 (AI dự đoán tốc độ theo mưa & giờ):
1. Đọc WSDOT_ACCESS_CODE từ .env (hoặc biến môi trường).
2. Gọi WSDOT TravelTimes API (163 tuyến đường Washington -> nhãn tốc độ & travel time thực tế).
3. Gọi Open-Meteo Forecast API (lượng mưa, nhiệt độ, gió, độ ẩm, tầm nhìn tại Seattle/Washington).
4. Ghi nối (append) vào data/collected/wsdot_weather_log.jsonl theo từng lần chạy.

Cách dùng:
- Chạy 1 lần thử nghiệm:  python tools/collect_phase7_data.py --once
- Chạy vòng lặp nền mỗi 10 phút: python tools/collect_phase7_data.py --interval 600
"""

import argparse
import json
import os
import time
import urllib.request
from datetime import datetime, timezone


def load_env_file(env_path: str = ".env") -> None:
    if not os.path.isfile(env_path):
        return
    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip()
            if k and k not in os.environ:
                os.environ[k] = v


def fetch_json(url: str, timeout_s: float = 15.0):
    req = urllib.request.Request(url, headers={"User-Agent": "SoosleMap-Collector/1.0"})
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8"))


def collect_once(access_code: str, out_path: str) -> dict:
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    ts_utc = datetime.now(timezone.utc).isoformat()

    wsdot_url = (
        "https://wsdot.wa.gov/Traffic/api/TravelTimes/TravelTimesREST.svc/"
        f"GetTravelTimesAsJson?AccessCode={access_code}"
    )
    travel_times = fetch_json(wsdot_url)

    # Thời tiết đa tín hiệu tại tâm Seattle (47.6062, -122.3321)
    meteo_url = (
        "https://api.open-meteo.com/v1/forecast?"
        "latitude=47.6062&longitude=-122.3321"
        "&current=temperature_2m,relative_humidity_2m,precipitation,rain,snowfall,"
        "cloud_cover,surface_pressure,wind_speed_10m,wind_gusts_10m"
        "&timezone=America%2FLos_Angeles"
    )
    weather = fetch_json(meteo_url)

    record = {
        "timestamp_utc": ts_utc,
        "weather_seattle_current": weather.get("current", {}),
        "wsdot_travel_times_count": len(travel_times) if isinstance(travel_times, list) else 0,
        "wsdot_travel_times": [
            {
                "id": item.get("TravelTimeID"),
                "name": item.get("Name"),
                "distance_mi": item.get("Distance"),
                "current_min": item.get("CurrentTime"),
                "avg_min": item.get("AverageTime"),
                "start": item.get("StartPoint"),
                "end": item.get("EndPoint"),
            }
            for item in (travel_times if isinstance(travel_times, list) else [])
        ],
    }

    with open(out_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")

    return {
        "timestamp_utc": ts_utc,
        "routes_logged": record["wsdot_travel_times_count"],
        "precipitation_mm": record["weather_seattle_current"].get("precipitation"),
        "out_path": out_path,
    }


def main():
    parser = argparse.ArgumentParser(description="Collect WSDOT + Open-Meteo data for Phase 7")
    parser.add_argument("--once", action="store_true", help="Collect one snapshot and exit")
    parser.add_argument("--interval", type=int, default=600, help="Loop interval in seconds (default 600s)")
    parser.add_argument("--out", default="data/collected/wsdot_weather_log.jsonl", help="Output JSONL path")
    args = parser.parse_args()

    load_env_file()
    code = os.environ.get("WSDOT_ACCESS_CODE", "")
    if not code:
        raise SystemExit("ERROR: WSDOT_ACCESS_CODE missing in .env or environment.")

    while True:
        try:
            summary = collect_once(code, args.out)
            print(f"[collect] {summary}")
        except Exception as exc:
            print(f"[collect] ERROR: {exc}")
        if args.once:
            break
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
