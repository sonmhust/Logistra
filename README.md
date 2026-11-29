# SoosleMap — C++ CCH Routing Engine

A high-performance map routing engine for Washington State built on **Customizable Contraction Hierarchies (CCH)**,
with weather-aware travel times, full-coverage SCC filtering, and a planned Dynamic Fleet Dispatch (PDPTW) layer.

## Architecture

```
OSM PBF → osm_parser → database.sqlite
                       ↓
                  cch_preprocessing → cch_topo.bin + cch_metric.bin + snap_tree.bin
                       ↓
                  FastAPI (app/main.py)   ←→   Nginx (gzip + keepalive)
                       ↓
                  Leaflet UI (app/static/index.html)
```

## Phase Status

| Phase | Description | Status |
|-------|-------------|--------|
| P1 | Thread-safe metric, snap cache | ✅ Done |
| P2 | CCH static (Hybrid Triangles + Dijkstra Oracle) | ✅ Done |
| P3 | Dynamic metric, atomic snapshot, parallel customization | ✅ Done |
| P4 | GIL release, continuous batching, Polyline5 | ✅ Done |
| P5 | Weather-aware metric, Leaflet dry vs rain demo | ✅ Done |
| P5+ | Iterative Tarjan SCC, hole-free coverage mask, Nginx gzip/keepalive | ✅ Done |
| P6.1 | Dynamic PDPTW fleet dispatch with commitment | 🔲 Next |
| P7 | ML-based dynamic travel time prediction | 🔲 Planned |

## Key Performance Numbers (Washington State, 13M nodes)

| Metric | Value |
|--------|-------|
| Snap latency (warm) | 0.008 ms |
| Route query — short (1.9 km) | 3.20 ms E2E |
| Route query — long (818 km) | 14.52 ms E2E |
| Payload (Polyline5 + gzip) | ~19 KB (vs 213 KB raw JSON) |
| In-bounds route success rate | 100% (2000/2000) |

## Reports & Plans

| Document | Description |
|----------|-------------|
| [`docs/reports/phase-6.1.md`](docs/reports/phase-6.1.md) | Phase 6.1 — Dynamic Periodic PDPTW with Commitment (business + technical spec) |
| [`OptimizationTechnique.md`](OptimizationTechnique.md) | Full optimization technique log across all phases |
| [`docs/QUESTIONS.md`](docs/QUESTIONS.md) | Open technical questions |

## Running

```bash
docker compose up -d
# API: http://localhost
# Map UI: http://localhost/static/index.html
```

## Data

Washington State OSM data. All routing artifacts in `data/`:
- `cch_topo.bin` — CCH topology (do not rebuild)
- `cch_metric.bin` — CCH edge weights
- `snap_tree.bin` — KD-tree for coordinate snap
- `scc_mask.bin` — Largest SCC bitmask (13,041,446 bytes)
- `database.sqlite` — Geocoding DB (nodes, streets, POIs — Washington only)
