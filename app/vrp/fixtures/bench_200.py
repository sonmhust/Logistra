"""Quick benchmark script for wa_stress_200_orders.xlsx"""
import time, json, sys
sys.path.insert(0, "/app")
import tests.test_vrp_stage2b1 as t2b1
t2b1.BASE_URL = "http://nginx"

# Wait for API
import urllib.request
for i in range(40):
    try:
        if urllib.request.urlopen("http://127.0.0.1:8000/health", timeout=2).status == 200:
            print("API ready after", round(i*0.5, 1), "s")
            break
    except Exception:
        time.sleep(0.5)

with open("app/vrp/fixtures/wa_stress_200_orders.xlsx", "rb") as f:
    data = f.read()
print(f"File size: {len(data)/1024:.1f} KB")

t0 = time.perf_counter()
st, plan = t2b1._http_post_multipart(
    "/vrp/plan/day-start",
    "file", "wa_stress_200_orders.xlsx", data,
    {"use_catalog_fleet": "false", "current_time": "07:00",
     "time_to_wait_min": "15", "alns_max_iterations": "400", "time_limit_s": "15.0"},
    timeout=90,
)
wall = round(time.perf_counter() - t0, 3)
print("HTTP:", st, " wall_s:", wall)
print("solve_ms:", plan.get("solve_ms"))
print("Summary:", json.dumps(plan.get("summary"), indent=2))
print()
print(f"{'Vehicle':<18}  {'Plate':<14}  {'Stops':>5}  {'km':>7}")
for r in sorted(plan.get("routes", []), key=lambda x: -len(x.get("stops", []))):
    vid   = r["vehicle_id"]
    plate = r.get("license_plate", "")
    stops = len(r.get("stops", []))
    km    = r.get("total_dist_km", 0)
    if stops:
        print(f"{vid:<18}  {plate:<14}  {stops:5d}  {km:7.1f}")
print()
# Vehicles with 0 stops (unused)
unused = [r["vehicle_id"] for r in plan.get("routes", []) if not r.get("stops")]
print("Unused vehicles:", unused)
