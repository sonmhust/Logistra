# FleetDispatch

FleetDispatch plans and updates pickup-and-delivery routes for commercial truck fleets across Washington State (`13.04M` road nodes, `53.28M` CCH arcs). It solves the Dynamic Pickup and Delivery Problem with Time Windows and Commitment (`DP-PDPTW-C`), adjusting schedules during the day as new orders and weather slowdowns arrive while keeping stops within the next 30 minutes locked for drivers on the road.

## How it works

### Routing, zero-copy `mmap`, and truck rules
The C++17 routing core uses directed Customizable Contraction Hierarchies (CCH) with `4096-byte` page-aligned read-only memory mapping (`cch_topo.bin` v2 Hot/Cold layout, `snap_tree.bin`, and binary sidecars). Road topology is preprocessed once offline; edge weights across all `53.28M` arcs update in about 5 to 8 seconds using 12 P-core threads and swap in via `std::atomic` snapshots while queries keep running.

Routes respect OpenStreetMap truck limits (`maxheight`, `maxweight`, `maxlength`, `hgv=no`, `hgv=destination`, and `hazmat=no` such as the SR-99 tunnel) and directional time-of-day WSDOT tolls on SR-520, SR-99, Tacoma Narrows (eastbound only), I-405 ETL, and SR-167 HOT. For fleet planning, the matrix engine keeps up to 3 compact vehicle road maps (`406.5 MiB` each) warm in RAM via `Aging-LFU`, extracts `time_s`, `dist_m`, `energy_dist_m`, and `toll_usd` by unpacking winning ancestor arcs (`FlatAuxArcCache`, `10 MiB`), and expands `(N+m) x (N+m)` matrices incrementally from cached traces. The full stack runs in a single container at `~3.9 - 4.1 GiB` RAM.

### Dispatch solver and intraday commitment
Dispatchers upload daily Excel workbooks (`Locations`, `Depots`, `Orders`, `OrderItems`, `Rules`) alongside a persistent SQLite WAL fleet catalog. A 5-tier Washington geocoder resolves addresses locally through provided coordinates, driver-confirmed dock coordinates, USPS-normalized OSM FTS5 search (`445K` POIs), TIGER/Line house-number interpolation, and street midpoints, then snaps valid stops to the road network's largest strongly connected component.

The C++ solver pairs `k-Regret` insertion with multi-start `ALNS + LAHC`, pickup-delivery local search (`M1..M4`), and fleet reduction. Precomputed `SegDesc` route segments evaluate 4D capacity, hard and soft time windows, load-dependent fuel (`L_empty + beta_load * ton`), and deduplicated dock fees in `O(1)`. During an active shift, stops within the next 30 minutes and cargo already on board stay locked. Urgent orders insert in `~2 ms` when marginal cost fits within the express fee, and weather updates re-optimize only vehicles whose ETA drifts by `>= 10 min` or violates a time window.

### Weather slowdown model and active-corridor gate
A LightGBM model (`alpha`, 29 trees with physical monotonicity constraints) predicts road-class slowdown factors from `716K` WSDOT loop-detector and Open-Meteo records (`24.8%` lower highway MAE than static rain tables). Live weather covers `2,292` road-bearing grid cells through two-layer `knn_ridge` spatial interpolation within the free Open-Meteo daily quota. An active-corridor gate (`Polyline5` route trace + 2-cell halo) skips C++ graph customization when storms hit outside active fleet corridors and syncs deferred regions lazily on demand, backed by B3/B2 historical tables when external data is unavailable.

## Stack

| Layer | Components |
| :--- | :--- |
| Routing and VRP core | C++17, `pybind11` (GIL-free), Zero-Copy `mmap`, Directed CCH, Bucket-CCH 4-Channel Matrix, ALNS / LAHC / k-Regret |
| Traffic and weather ML | LightGBM (`monotone_constraints`), `knn_ridge` spatial interpolation, Active-Corridor Gate, Open-Meteo API |
| Backend API | Python 3.10, FastAPI, Uvicorn (`--workers 1`, `uvloop`), SQLite (FTS5 + WAL), Redis (`route_epoch` + geometry cache) |
| Frontend and proxy | Vanilla JS (ES modules), Leaflet (`Polyline5`), SSE / WebSocket (`~180 B` signals), Nginx (`gzip` + `keepalive`), Docker Compose |

## Running locally

```bash
cp .env.example .env 2>/dev/null || touch .env
docker compose up -d --build
```

When `routing_api`, `routing_nginx`, and `routing_redis` are up:
- Dispatch console: `http://localhost/`
- Fleet catalog: `http://localhost/fleet`
- Health check: `http://localhost/health`
- API docs (Swagger): `http://localhost/docs`

## Documentation (2 Audience Tracks)

Start at the central portal: **[`docs/README.md`](./docs/README.md)**

1. **For Clients, Fleet Managers & Operations (Non-Tech, plain business Vietnamese):**
   - Product Overview: [`docs/non-tech/00-tong-quan-san-pham.md`](./docs/non-tech/00-tong-quan-san-pham.md)
   - Module 1 (Road Map, Truck Rules & WSDOT Tolls): [`docs/non-tech/01-ban-do-va-luat-xe-tai.md`](./docs/non-tech/01-ban-do-va-luat-xe-tai.md)
   - Module 2 (Daily Scheduling & Live Dispatch): [`docs/non-tech/02-xep-lich-va-dieu-phoi-dong.md`](./docs/non-tech/02-xep-lich-va-dieu-phoi-dong.md)
   - Module 3 (Weather Tracking & Speed Forecasting): [`docs/non-tech/03-thoi-tiet-va-du-bao-toc-do.md`](./docs/non-tech/03-thoi-tiet-va-du-bao-toc-do.md)
   - Module 4 (Live Dispatch Console & Server Footprint): [`docs/non-tech/04-van-hanh-va-giao-dien.md`](./docs/non-tech/04-van-hanh-va-giao-dien.md)

2. **For Developers & Systems Engineers:**
   - Architecture Overview: [`docs/developer/00-architecture-overview.md`](./docs/developer/00-architecture-overview.md)
   - Module 1 (CCH Core, Zero-Copy `mmap` & Multi-Profile Matrix): [`docs/developer/01-routing-and-matrix-engine.md`](./docs/developer/01-routing-and-matrix-engine.md)
   - Module 2 (DP-PDPTW-C Solver & 5-Tier USPS Geocoding): [`docs/developer/02-vrp-solver-and-geocoding.md`](./docs/developer/02-vrp-solver-and-geocoding.md)
   - Module 3 (LightGBM `alpha`, `knn_ridge` & Corridor Gate): [`docs/developer/03-weather-ml-and-corridor-gate.md`](./docs/developer/03-weather-ml-and-corridor-gate.md)
   - Module 4 (1-Worker Serving, GIL-Free Bridge & Live UI): [`docs/developer/04-serving-bridge-and-frontend.md`](./docs/developer/04-serving-bridge-and-frontend.md)

3. **Benchmarks, Optimization Handbook & Engineering Logs:**
   - Measured benchmarks & A/B memory profiles: [`bench/README.md`](./bench/README.md)
   - 13-technique engineering cheat-sheet: [`OptimizationTechnique.md`](./OptimizationTechnique.md)
   - Deployment & data volume setup: [`docs/deployment.md`](./docs/deployment.md)
   - Academic reference papers: [`docs/papers/README.md`](./docs/papers/README.md)
   - Historical phase reports (`Phase 0` to `Phase 7.5`): [`docs/reports/README.md`](./docs/reports/README.md)
