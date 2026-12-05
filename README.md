# FleetDispatch

FleetDispatch plans and updates pickup-and-delivery routes for commercial fleets across Washington State (`13.04M` road nodes, `53.28M` CCH arcs). It solves the Dynamic Pickup and Delivery Problem with Time Windows and Commitment (`DP-PDPTW-C`), adjusting schedules during the day as new orders and weather slowdowns arrive without disturbing stops that drivers are already approaching.

## How it works

### Routing and vehicle constraints
The C++17 routing core uses directed Customizable Contraction Hierarchies (CCH). Road topology is preprocessed once offline; edge weights across all `53.28M` arcs update in about 5 seconds using parallel DAG-level customization and swap in via `std::atomic` snapshots while queries keep running.

Routes respect OpenStreetMap truck limits (`maxheight`, `maxweight`, `maxlength`, `hgv=no`, `hgv=destination`, and `hazmat=no` such as the SR-99 tunnel) and directional time-of-day WSDOT tolls on SR-520, SR-99, Tacoma Narrows (eastbound only), I-405 ETL, and SR-167 HOT. For fleet planning, the matrix engine extracts `time_s`, `dist_m`, `energy_dist_m`, and `toll_usd` per vehicle profile by unpacking only ancestor arcs (`< 10 MB` temporary RAM), and expands `(N+m) × (N+m)` matrices incrementally from cached search traces.

### Dispatch solver and intraday freeze
Dispatchers upload daily Excel workbooks (`Locations`, `Depots`, `Orders`, `OrderItems`, `Rules`) alongside a fleet type catalog. A 5-tier Washington geocoder resolves addresses through provided coordinates, SQLite WAL driver confirmations, USPS-normalized OSM FTS5 search, TIGER/Line house-number interpolation, and street midpoints, then snaps valid stops to the road network's largest strongly connected component.

The C++ solver pairs k-Regret insertion with multi-start ALNS + LAHC, pickup-delivery local search (`M1–M4`), and AGES ejection. Precomputed `SegDesc` route segments evaluate 4D capacity, hard and soft time windows, load-dependent fuel (`L_empty + beta_load * ton`), and deduplicated dock fees in `O(1)`. During an active shift, stops within the next 30 minutes and cargo already on board stay locked. New urgent orders are inserted only when their marginal cost fits within the express fee, and weather updates trigger route re-optimization only for vehicles whose ETA drifts by `>= 10 min` or violates a time window.

### Weather and traffic slowdown model
A LightGBM model (`alpha`, 29 trees with monotonicity constraints) predicts road-class slowdown factors from `716K` WSDOT loop-detector and Open-Meteo records. Live weather covers `2,292` road-bearing grid cells through two-layer `knn_ridge` spatial interpolation, filtered by a 3-tier anti-flap gate with historical B3/B2 fallback tables when the API or model is unavailable.

## Stack

| Layer | Components |
| :--- | :--- |
| Routing and VRP core | C++17, `pybind11` (GIL-free), Directed CCH, Bucket-CCH Matrix, ALNS / LAHC / k-Regret |
| Traffic and weather ML | LightGBM, `knn_ridge` spatial interpolation, Open-Meteo API |
| Backend API | Python 3.10, FastAPI, Uvicorn (`--workers 1`, `uvloop`), SQLite (FTS5 + WAL), Redis |
| Frontend and proxy | Vanilla JS (ES modules), Leaflet (`Polyline5`), Nginx (`gzip` + `keepalive`), Docker Compose |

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

## Documentation

- Engineering reports (`Phase 0` through `Phase 7.4`): [`docs/reports/`](./docs/reports/README.md)
- Benchmarks and memory profiles: [`bench/`](./bench/README.md)
- Deployment notes: [`docs/deployment.md`](./docs/deployment.md)
- Reference papers: [`docs/papers/`](./docs/papers/README.md)
