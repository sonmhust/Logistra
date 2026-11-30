"""
Offline Oracle Teacher & Convergence Benchmark on wa_stress_200_orders.xlsx.
Measures cost, vehicles_used, fixed_cost_sum, travel_cost_sum across time budgets
(5s, 15s, 30s, 60s, 120s, 300s) and multi-seed runs to establish the Oracle lower bound.
"""
import json
import sys
import time
import urllib.request

sys.path.insert(0, "/app")
import tests.test_vrp_stage2b1 as t2b1

t2b1.BASE_URL = "http://nginx"


def wait_api():
    for _ in range(40):
        try:
            if urllib.request.urlopen("http://127.0.0.1:8000/health", timeout=2).status == 200:
                return True
        except Exception:
            time.sleep(0.5)
    raise RuntimeError("API not healthy")


def run_budget(data: bytes, time_limit_s: float, iters: int = 100000):
    t0 = time.perf_counter()
    st, plan = t2b1._http_post_multipart(
        "/vrp/plan/day-start",
        "file",
        "wa_stress_200_orders.xlsx",
        data,
        {
            "use_catalog_fleet": "false",
            "current_time": "07:00",
            "time_to_wait_min": "15",
            "alns_max_iterations": str(iters),
            "time_limit_s": str(time_limit_s),
        },
        timeout=max(60, int(time_limit_s) + 60),
    )
    wall = round(time.perf_counter() - t0, 2)
    s = plan["summary"]
    return {
        "time_limit_s": time_limit_s,
        "wall_s": wall,
        "solve_ms": plan.get("solve_ms"),
        "iters_done": plan.get("alns_iterations_done"),
        "served": s["served_orders"],
        "total_orders": s["total_orders"],
        "vehicles_used": s["vehicles_used"],
        "total_cost": s["total_cost"],
        "fixed_cost": s["fixed_cost_sum"],
        "travel_cost": s["travel_cost_sum"],
        "late_penalty": s["late_penalty_sum"],
    }


if __name__ == "__main__":
    wait_api()
    with open("app/vrp/fixtures/wa_stress_200_orders.xlsx", "rb") as f:
        data = f.read()

    budgets = [15.0, 30.0, 60.0]
    results = []
    print(f"{'Budget':>7} | {'Wall':>6} | {'Iters':>6} | {'Veh':>4} | {'Served':>7} | {'Fixed$':>8} | {'Travel$':>9} | {'Total$':>9}")
    print("-" * 78)
    for b in budgets:
        r = run_budget(data, b, iters=200000)
        results.append(r)
        print(
            f"{r['time_limit_s']:6.0f}s | {r['wall_s']:5.1f}s | {r['iters_done']:6d} | "
            f"{r['vehicles_used']:4d} | {r['served']:3d}/{r['total_orders']:3d} | "
            f"{r['fixed_cost']:8.1f} | {r['travel_cost']:9.2f} | {r['total_cost']:9.2f}",
            flush=True,
        )
