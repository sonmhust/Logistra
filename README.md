# FleetDispatch

> Real-time dynamic fleet dispatch and weather-aware pickup-and-delivery routing engine (DP-PDPTW-C) powered by Customizable Contraction Hierarchies (CCH) and a C++ hybrid solver.

---

## Overview

**FleetDispatch** solves the **Dynamic Pickup & Delivery Problem with Time Windows and Commitment** on real-world road networks (Washington State, USA). It plans start-of-day routes for heterogeneous fleets and continuously adapts schedules as new orders, urgent requests, and weather/traffic disruptions arrive throughout the day.

---

## Key Capabilities

### 1. Start-of-Day Planning
- **6-Sheet Excel Ingestion & Validation:** Parses `Locations`, `Depots`, `Vehicles`, `Orders`, `OrderItems`, and `Rules` with strict schema, foreign-key, and cargo-balance checks.
- **5-Tier Address Geocoding & Graph Snapping:** Resolves coordinates via provided coordinates, driver-confirmed locations, USPS-normalized OSM POI matching, address-range interpolation, and street-midpoint review flags—snapping every stop to the road network's largest strongly connected component.
- **Dual-Channel CCH Matrix:** Computes parallel travel-time (`time_s`) and distance (`dist_m`) matrices across heterogeneous vehicle constraints (weight, volume, pallets, time windows, and specialized equipment such as `reefer`, `liftgate`, or `hazmat`).

### 2. Intraday Rolling-Horizon Dispatch
- **30-Minute Commitment Freeze:** Locks completed stops, active en-route legs, stops within the upcoming commitment horizon, and in-transit cargo (pinned to its current vehicle).
- **Cost-Benefit Order Gate:** Evaluates incoming standard and urgent orders in real time—inserting feasible requests via $O(m)$ incremental matrix expansion or deferring infeasible ones with explicit reason codes (`OVER_CAPACITY`, `TW_INFEASIBLE`, `VEHICLE_INCOMPATIBLE`, `MARGINAL_COST_EXCEEDS_EXPRESS_FEE`).
- **Hybrid C++ Solver:** Combines *k-Regret Insertion*, *Adaptive Large Neighborhood Search (ALNS)*, *Pickup-Delivery Local Search (PD-LS)*, and *AGES* perturbation with route-stability penalties.

### 3. Live Weather & Speed-Multiplier Adaptation
- **Weather-Aware Routing:** Applies cell-level speed multipliers from live weather rules or external ML/DL speed-prediction feeds (`POST /vrp/plan/{session_id}/apply-speed-multipliers`).
- **ETA Drift Guard:** Continuously monitors schedule drift and triggers early re-optimization only when ETA drift exceeds threshold (`>= 10 min`) or new time-window violations occur, preventing unnecessary route jitter.

### 4. Interactive Dispatch Console
- Multi-vehicle route map with live polyline rendering (dashed completed legs vs. solid upcoming legs) and smooth vehicle simulation.
- Per-vehicle cargo capacity load bars, Gantt timeline with frozen/active/late states, urgent order insertion modal, and live storm simulation toggle.

---

## Tech Stack

| Layer | Technology |
| :--- | :--- |
| **Routing & VRP Core** | C++17, pybind11, Bucket-CCH, ALNS / k-Regret / PD-LS |
| **Backend API** | Python 3.10, FastAPI, Uvicorn, SQLite (WAL), Redis |
| **Frontend** | Vanilla JS, Leaflet, OpenStreetMap |
| **Infrastructure** | Docker, Docker Compose, Nginx |

---

## Quick Start

### Prerequisites
- [Docker](https://docs.docker.com/get-docker/) & Docker Compose

### 1. Clone the repository
```bash
git clone https://github.com/sonmhust/FleetDispatch.git
cd FleetDispatch
```

### 2. Configure environment
Create a `.env` file in the project root (if needed for custom ports or API keys):
```bash
touch .env
```

### 3. Build and start services
```bash
docker compose up -d --build
```

Once `routing_api`, `routing_nginx`, and `routing_redis` are running:
- **Dispatch Dashboard:** `http://localhost/`
- **API Health Check:** `http://localhost/health`
- **API Docs (Swagger):** `http://localhost/docs`
