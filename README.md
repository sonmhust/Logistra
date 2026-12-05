# FleetDispatch

> Real-time dynamic fleet dispatch and weather-aware pickup-and-delivery routing engine (**DP-PDPTW-C**) on Washington State's road network (`13.04M` nodes, `53.28M` CCH arcs), powered by C++17 Customizable Contraction Hierarchies, an `O(1)` segment-concatenation hybrid solver, and LightGBM traffic-slowdown forecasting.

---

## Key Capabilities

### 1. Generalized-Cost & Truck-Safe Routing (C++17 CCH)
- **Directed CCH & Lock-Free Metric Updates:** Separates road-network topology preprocessing from weight customization (~5s parallel DAG-level update across 53.28M arcs) with zero-downtime `std::atomic` snapshot swapping.
- **OSM Truck Restrictions & WSDOT Tolls:** Enforces physical/legal constraints (`maxheight`, `maxweight`, `maxlength`, `hgv=no`, `hgv=destination`, `hazmat=no` such as the SR-99 tunnel) and directional time-of-day WSDOT bridge/tunnel tolls (SR-520, SR-99, Tacoma Narrows EB-only, I-405 ETL, SR-167 HOT).
- **Sparse Multi-Channel Matrix Engine:** Extracts `time_s`, `dist_m`, `energy_dist_m`, and `toll_usd` matrices per vehicle profile via ancestor-only sparse unpacking (`< 10 MB` temporary RAM) and `(N+m) × (N+m)` trace-cached incremental expansion.

### 2. Dynamic Rolling-Horizon PDPTW Dispatch
- **Excel Manifest & 5-Tier Washington Geocoder:** Validates daily order sheets (`Locations`, `Depots`, `Orders`, `OrderItems`, `Rules`) plus fleet type catalogs, resolving addresses through provided coords, SQLite WAL driver confirmations, USPS-normalized OSM FTS5 matching, TIGER/Line house-number interpolation, and Largest-SCC road snapping.
- **Load-Dependent `O(1)` Hybrid Solver:** Combines *k-Regret Insertion*, *Multi-Start ALNS + LAHC*, *PD-Local Search (`M1–M4`)*, and *AGES* over precomputed `SegDesc` segments supporting 4D capacity, hard/soft time windows, relative load-dependent fuel (`L_empty + beta_load * ton`), and dock-fee deduplication.
- **30-Minute Commitment Freeze & Scoped Re-optimization:** Protects upcoming driver stops and in-transit cargo, gates intraday urgent orders against express fees, and restricts weather re-routing to vehicles experiencing meaningful ETA drift (`>= 10 min` or new TW violations).

### 3. Live Weather & Traffic Slowdown Prediction
- **LightGBM `alpha` Model:** Trained on `716K` WSDOT loop-detector & Open-Meteo records with physical monotonicity constraints, paired with two-layer `knn_ridge` spatial weather interpolation across `2,292` road-bearing grid cells, 3-tier anti-flap gating, and B3/B2 fallback ladders.

---

## Documentation & Benchmarks

- **Phase-by-Phase Engineering Reports:** [`docs/reports/`](./docs/reports/README.md) (`Phase 0` → `Phase 7.4`)
- **Benchmarks & Memory Profiles:** [`bench/`](./bench/README.md)
- **Deployment Notes:** [`docs/deployment.md`](./docs/deployment.md)
- **Reference Papers Index:** [`docs/papers/`](./docs/papers/README.md)

---

## Tech Stack

| Layer | Technology |
| :--- | :--- |
| **Routing & VRP Core** | C++17, pybind11 (GIL-free), Directed CCH, Bucket-CCH Matrix, ALNS / LAHC / k-Regret |
| **Traffic & Weather ML** | LightGBM, `knn_ridge` Spatial Interpolation, Open-Meteo API |
| **Backend API** | Python 3.10, FastAPI, Uvicorn (`--workers 1`, `uvloop`), SQLite (FTS5 + WAL), Redis |
| **Frontend & Proxy** | Vanilla JS (ES modules), Leaflet (`Polyline5`), Nginx (`gzip` + `keepalive`), Docker Compose |

---

## Quick Start

```bash
cp .env.example .env 2>/dev/null || touch .env
docker compose up -d --build
```

Once `routing_api`, `routing_nginx`, and `routing_redis` are healthy:
- **Dispatch Console:** `http://localhost/`
- **Fleet Catalog:** `http://localhost/fleet`
- **Health Check:** `http://localhost/health`
- **Swagger API Docs:** `http://localhost/docs`
