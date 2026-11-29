# Phase 6.1 — Dynamic Periodic PDPTW with Commitment  
## Detailed Business & Technical Specification  
*Washington State Fleet Operations · SoosleMap Engine*

**Version:** 1.0  
**Date:** 2026-11-29  
**Status:** Approved for Implementation  
**Supersedes:** `docs/plan_phase6.md` (Many-to-Many CCH Matrix + simple CVRP)

---

## Table of Contents

1. [Executive Summary](#1-executive-summary)
2. [Business Context & Operational Model](#2-business-context--operational-model)
3. [Problem Formalization](#3-problem-formalization--dynamic-periodic-pdptw-with-commitment)
4. [Input Data Specification (XLSX)](#4-input-data-specification-xlsx)
5. [Geocoding Architecture — Washington State](#5-geocoding-architecture--washington-state)
6. [Algorithm Architecture](#6-algorithm-architecture)
7. [CCH Matrix Engine Integration](#7-cch-matrix-engine-integration)
8. [Verification & Simulation Roadmap D0–D3](#8-verification--simulation-roadmap-d0d3)
9. [Hardware & Deployment](#9-hardware--deployment)
10. [Open Questions & Risks](#10-open-questions--risks)

---

## 1. Executive Summary

Phase 6.1 replaces the vague Phase 6 (static CVRP fleet planner) with a production-grade **Dynamic Periodic Pickup & Delivery Problem with Time Windows and Commitment** (DP-PDPTW-C) system.

**Core capability:** A logistics dispatcher receives a daily order manifest plus a continuous stream of new orders throughout the day. Every 10–15 minutes, the system:
1. Decides whether to **accept, defer, or reject** each pending new order (with machine-generated reason).
2. **Re-optimizes** the unfrozen portion of all vehicle routes in one pass.
3. Presents the new plan for dispatcher approval (or auto-approves if change delta is below threshold).

**What makes this different from a simple CVRP:**

| Dimension | Simple CVRP (old Phase 6) | Phase 6.1 DP-PDPTW-C |
|-----------|--------------------------|----------------------|
| Order structure | Single delivery point | Shipment pair (pickup → delivery, same vehicle) |
| Demand timing | Known at day-start | Rolling arrivals throughout day |
| Replanning | One shot | Periodic cycles (10–15 min) |
| Frozen constraints | None | Commitment zone (30 min horizon) |
| Plan stability | Unconstrained | ≤ k=2 stops changed/vehicle/cycle |
| Fleet | Homogeneous | Heterogeneous + vehicle-order compatibility |
| Cost metric | Distance only | Monetary: fixed + hourly + per-km + penalties |
| Travel time | Static | Dynamic (Phase 7 ML model feeds updates) |

---

## 2. Business Context & Operational Model

### 2.1 Day-Start Planning

At shift start (e.g., 06:00), the dispatcher uploads the daily XLSX manifest (see §4). The system:
- Geocodes all locations (§5).
- Builds the initial CCH distance/time matrix (§7).
- Solves the full PDPTW to produce **Route v0** — an ordered stop list per vehicle.
- Sends each driver their assigned route via the driver app (login by plate number).

### 2.2 In-Day Dynamic Order Arrival

New orders arrive continuously from customers or dispatch operators. At each **re-optimization cycle** (default: every 10 minutes, configurable via `Rules.cycle_minutes`):

```
┌─────────────────────────────────────────────────────────┐
│ CYCLE ENGINE (every cycle_minutes)                      │
│                                                         │
│  1. Collect new orders from queue                       │
│  2. For each new order:                                 │
│     a. Can it fit in any vehicle within TW? → ACCEPT    │
│     b. No feasible vehicle now, may fit next cycle?     │
│        → DEFER (up to max_defer_cycles)                 │
│     c. Structurally infeasible (TW expired, no compat.) │
│        → REJECT + reason code                           │
│  3. Re-optimize unfrozen portion of all routes          │
│  4. Compute plan delta (stops changed per vehicle)      │
│  5a. Delta ≤ auto_approve_threshold → publish silently  │
│  5b. Delta > threshold → push for dispatcher approval   │
└─────────────────────────────────────────────────────────┘
```

**Reject reason codes** (returned in API response and driver app):

| Code | Meaning |
|------|---------|
| `TW_EXPIRED` | Pickup time window has passed |
| `NO_CAPACITY` | No vehicle can carry this load in any dimension |
| `NO_COMPAT` | No compatible vehicle (refrigeration / lift gate / hazmat) |
| `GEOFENCE` | Delivery address outside permitted service area |
| `MAX_DEFER` | Deferred too many cycles without successful insertion |

### 2.3 Commitment / Freezing

The **commitment horizon** (default: 30 minutes ahead of now, configurable via `Rules.commitment_horizon_minutes`) defines what cannot be re-optimized:

| Frozen category | Rule |
|----------------|------|
| Completed stops | Permanently frozen |
| Stop currently being served | Frozen |
| Stops within commitment horizon | Frozen (vehicle is en route) |
| Goods already loaded on vehicle | **Hard-pinned** to that vehicle — cannot be re-assigned |
| Stops beyond commitment horizon | Free to re-sequence / re-assign |

Modeling: each vehicle's frozen prefix is treated as a **virtual sub-route** starting from the last confirmed position. The optimizer only touches the unfrozen suffix. Driver ETA for frozen stops is preserved.

### 2.4 Stability Constraints

To avoid disruptive plan churn (drivers receiving new instructions every cycle):

- **Stop-change limit:** At most `k = Rules.max_changes_per_vehicle` (default: 2) stops may change position per vehicle per cycle (not counting newly accepted orders added to end).
- **Penalty term in objective:** Each stop whose position changes relative to the previous published plan incurs a soft penalty `λ_change`. This penalizes unnecessary shuffling even when the hard limit allows it.
- **Dispatcher review:** When the aggregate change exceeds `auto_approve_threshold`, the system pauses for human approval before publishing to drivers.

### 2.5 Driver Interface

Drivers log in to the mobile app using **plate number** (or driver account linked to an assigned vehicle for the day). Per stop, the driver sees:

- Address + coordinates + map pin
- Action: **PICKUP** or **DELIVERY**
- Item list (from `OrderItems` sheet): item name, quantity, dimensions, special handling
- Loaded weight / volume after this stop (running tally shown on screen)
- ETA (live-updated each cycle)
- Notes (fragile, temperature, floor access, etc.)

---

## 3. Problem Formalization — Dynamic Periodic PDPTW with Commitment

### 3.1 Notation

| Symbol | Meaning |
|--------|---------|
| $V$ | Set of vehicles |
| $O^t$ | Set of accepted orders known at cycle $t$ |
| $r = (p_r, d_r)$ | Order $r$: pickup node $p_r$, delivery node $d_r$ |
| $[a_i, b_i]$ | Time window at node $i$ |
| $q_r^{(k)}$ | Demand of order $r$ in dimension $k$ (weight, volume, pallets, …) |
| $C_v^{(k)}$ | Capacity of vehicle $v$ in dimension $k$ |
| $\tau_{ij}^t$ | Travel time from $i$ to $j$ at cycle $t$ (from CCH + Phase 7 weights) |
| $\delta_{ij}^t$ | Travel distance (meters) from $i$ to $j$ at cycle $t$ (from CCH) |
| $F_v^t$ | Frozen prefix of vehicle $v$'s route at cycle $t$ |
| $\pi_v$ | Unfrozen suffix (optimization variable) |

### 3.2 Hard Constraints

1. **Pairing:** For every order $r$, $p_r$ and $d_r$ are served by the **same** vehicle.
2. **Precedence:** $p_r$ is visited before $d_r$ on the same route.
3. **Capacity:** At every node $i$ on vehicle $v$'s route, the cumulative load in every dimension $k$ is within $[0, C_v^{(k)}]$.
4. **Time windows:** Arrival at node $i$ satisfies $a_i \le \text{arr}_i \le b_i$ (hard; waiting is allowed, lateness is not for hard TW orders).
5. **Vehicle-order compatibility:** Vehicle $v$ can serve order $r$ only if $v$ has all features required by $r$ (see §4.4).
6. **Shift hours:** A vehicle's route must start and end within its shift window.
7. **Commitment integrity:** Frozen prefix $F_v^t$ is immutable; loaded goods stay on their assigned vehicle.
8. **Permitted roads:** Routes use only edges accessible to vehicle class (weight limit, height, hazmat) — enforced via node filtering in CCH snap.

### 3.3 Objective Function

$$\min \sum_{r \notin O^t} P_{\text{unserved}} \cdot w_r + \sum_{v \in V} \left[ C_{\text{fixed},v} \cdot \mathbb{1}[\text{used}] + C_{\text{hour},v} \cdot T_v + C_{\text{km},v} \cdot D_v \right] + \sum_i P_{\text{late}} \cdot \max(0, \text{arr}_i - b_i^{\text{soft}}) + \lambda_{\text{change}} \cdot \Delta_{\text{stops}}$$

Where:
- $P_{\text{unserved}}$: penalty per unserved order (high, relative to delivery value)
- $C_{\text{fixed},v}$: fixed daily cost of using vehicle $v$
- $C_{\text{hour},v}$: hourly operating cost of $v$
- $T_v$: total route duration of $v$ (hours)
- $C_{\text{km},v}$: per-km cost of $v$ (**requires distance metric in CCH engine — see §7.1**)
- $D_v$: total route distance of $v$ (km)
- $P_{\text{late}}$: penalty per minute late (soft time window violations only)
- $\lambda_{\text{change}}$: plan-change penalty weight
- $\Delta_{\text{stops}}$: total stop position changes across all vehicles vs. previous plan

### 3.4 Accept / Defer / Reject Logic

```
function evaluate_order(r, O^t, V):
    for each vehicle v in V compatible with r:
        if can_insert_feasibly(r, π_v, τ, q):
            return ACCEPT, best_vehicle
    
    if time_until_pickup_TW_close(r) > commitment_horizon + cycle_minutes:
        return DEFER   # may become feasible after current frozen stops complete
    
    return REJECT, reason_code(r, V)
```

---

## 4. Input Data Specification (XLSX)

The system reads one **XLSX workbook** per operating day. File naming convention: `dispatch_YYYYMMDD.xlsx`. All sheets use row 1 as header, no merged cells, UTF-8 text.

### 4.1 Sheet: `Orders`

| Column | Type | Required | Description |
|--------|------|----------|-------------|
| `order_id` | string | ✅ | Unique ID, stable across cycles |
| `pickup_location_id` | string | ✅ | FK → `Locations.location_id` |
| `delivery_location_id` | string | ✅ | FK → `Locations.location_id` |
| `weight_kg` | float | ✅ | Weight demand |
| `volume_m3` | float | ✅ | Volume demand |
| `pallets` | int | | Number of pallets (if applicable) |
| `pickup_tw_open` | HH:MM | ✅ | Pickup time window open |
| `pickup_tw_close` | HH:MM | ✅ | Pickup time window close |
| `delivery_tw_open` | HH:MM | ✅ | Delivery time window open |
| `delivery_tw_close` | HH:MM | ✅ | Delivery time window close |
| `tw_soft` | bool | | If true, late delivery is soft penalty not hard reject |
| `requires_refrigeration` | bool | | Vehicle must have reefer unit |
| `requires_liftgate` | bool | | Vehicle must have lift gate |
| `max_vehicle_height_m` | float | | Vehicle height limit for delivery site |
| `hazmat_class` | string | | UN hazmat class code (empty if none) |
| `priority` | int | | 1=normal, 2=high, 3=SLA-guaranteed |
| `notes` | string | | Free text shown to driver |

### 4.2 Sheet: `OrderItems`

One row per line item within an order. The system validates that the sum of item weights/volumes matches `Orders` totals.

| Column | Type | Required | Description |
|--------|------|----------|-------------|
| `order_id` | string | ✅ | FK → `Orders.order_id` |
| `item_id` | string | ✅ | SKU or item code |
| `description` | string | ✅ | Human-readable item name |
| `quantity` | int | ✅ | Number of units |
| `unit_weight_kg` | float | | Per-unit weight |
| `unit_volume_m3` | float | | Per-unit volume |
| `handling_notes` | string | | "fragile", "this side up", etc. |
| `temperature_min_c` | float | | Minimum storage temperature |
| `temperature_max_c` | float | | Maximum storage temperature |

### 4.3 Sheet: `Locations`

Persistent address store — location records survive across days and are reused. The system outputs a `Locations_resolved` sheet back to the dispatcher with geocoding confidence scores.

**Input columns:**

| Column | Type | Required | Description |
|--------|------|----------|-------------|
| `location_id` | string | ✅ | Stable ID; reuse across days |
| `name` | string | | Business or place name |
| `street_number` | string | | House / building number |
| `street` | string | ✅ | Street name |
| `city` | string | ✅ | City |
| `state` | string | ✅ | Two-letter state code (WA) |
| `zip` | string | ✅ | 5-digit ZIP |
| `lat` | float | | Pre-supplied latitude (skips geocoding) |
| `lon` | float | | Pre-supplied longitude |
| `access_notes` | string | | "rear entrance", "gate code 1234" |
| `service_time_min` | int | | Default stop service time (minutes) |

**Output sheet `Locations_resolved`** (appended by system before returning to dispatcher):

| Column | Description |
|--------|-------------|
| `location_id` | Same as input |
| `resolved_lat` | Geocoded latitude |
| `resolved_lon` | Geocoded longitude |
| `geocode_tier` | 1–5 (see §5.2) |
| `confidence` | 0.0–1.0 |
| `geocode_source` | "provided" / "confirmed" / "address_match" / "interpolated" / "street_midpoint" |
| `needs_review` | true if confidence < 0.7 — flag for dispatcher to edit |
| `snapped_node_id` | CCH graph node ID after road-network snap |

### 4.4 Sheet: `Vehicles`

| Column | Type | Required | Description |
|--------|------|----------|-------------|
| `plate` | string | ✅ | License plate (primary key) |
| `vehicle_type` | string | ✅ | "van", "truck_26ft", "semi", etc. |
| `capacity_weight_kg` | float | ✅ | Max payload |
| `capacity_volume_m3` | float | ✅ | Max cargo volume |
| `capacity_pallets` | int | | Pallet positions |
| `height_m` | float | ✅ | Vehicle height (for bridge/clearance routing) |
| `gross_weight_t` | float | | Gross vehicle weight (for weight-limited roads) |
| `has_refrigeration` | bool | | Reefer unit present |
| `has_liftgate` | bool | | Lift gate present |
| `hazmat_certified` | bool | | Licensed for hazmat transport |
| `shift_start` | HH:MM | ✅ | Driver shift start |
| `shift_end` | HH:MM | ✅ | Driver shift end |
| `depot_id` | string | ✅ | Home depot |
| `fixed_cost_day` | float | ✅ | Fixed cost per day used (\$) |
| `cost_per_hour` | float | ✅ | Hourly operating cost (\$/hr) |
| `cost_per_km` | float | ✅ | Per-km fuel + variable cost (\$/km) |

### 4.5 Sheet: `Depots`

| Column | Type | Required | Description |
|--------|------|----------|-------------|
| `depot_id` | string | ✅ | Unique depot ID |
| `location_id` | string | ✅ | FK → `Locations` |
| `open_time` | HH:MM | ✅ | Depot opens |
| `close_time` | HH:MM | ✅ | Depot closes |
| `max_concurrent_docks` | int | | Concurrent loading bays |

### 4.6 Sheet: `Rules`

One row per parameter (key–value format), or single-row wide format.

| Parameter | Default | Description |
|-----------|---------|-------------|
| `cycle_minutes` | 10 | Re-optimization cycle period |
| `commitment_horizon_minutes` | 30 | Freeze horizon ahead of now |
| `max_changes_per_vehicle` | 2 | Max stop position changes per vehicle per cycle |
| `auto_approve_threshold` | 4 | Total stop changes below which plan is auto-published |
| `max_defer_cycles` | 3 | Max cycles an order stays DEFERRED before REJECT |
| `late_penalty_per_min` | 5.0 | Soft late-delivery penalty (\$/min) |
| `change_penalty_per_stop` | 2.0 | Plan-change penalty (\$/stop changed) |
| `unserved_penalty` | 500.0 | Penalty per unserved order (\$) |
| `matrix_max_n` | 200 | Max nodes per CCH matrix request |
| `sim_speed_factor` | 60 | Clock acceleration in simulation mode (D1–D3) |

---

## 5. Geocoding Architecture — Washington State

### 5.1 Scale Considerations

Washington State OSM data has approximately **13 million nodes** vs. Hanoi's ~1.85 million. All geocoding indices and data structures must be re-benchmarked for WA scale:

| Resource | Hanoi estimate | WA estimate |
|----------|---------------|-------------|
| OSM node count | ~1.85M | ~13M |
| SQLite `poi` rows | ~350K | ~2.5M |
| SQLite `streets` rows | ~180K | ~1.3M |
| Address interpolation index (TIGER) | N/A | ~8M address ranges |
| Peak geocoding RAM | ~400 MB | ~2.5–4 GB (estimate, requires measurement) |

> [!IMPORTANT]
> RAM budget: with 16 GB total and CCH snap tree + CCH metric already consuming ~1.5 GB, the geocoding subsystem must stay under 3 GB peak. Consider lazy-loading TIGER data by county, unloading after geocoding batch.

### 5.2 Five-Tier Geocoding Pipeline

```
Address input
    │
    ▼
Tier 1: Coordinates pre-supplied in Locations sheet?
    → YES: use directly, confidence = 1.0 (tier 1)
    │ NO ↓
    ▼
Tier 2: location_id previously resolved & driver-confirmed?
    → YES: return cached (lat, lon), confidence = 0.95 (tier 2)
    │ NO ↓
    ▼
Tier 3: Exact address match in database.sqlite (OSM POI / street)?
    → YES: return match, confidence = 0.85–0.90 (tier 3)
    │ NO ↓
    ▼
Tier 4: House-number interpolation via TIGER/Line address ranges
         or OpenAddresses point dataset (verify license: ODbL)?
    → YES: interpolate, confidence = 0.65–0.80 (tier 4)
    │ NO ↓
    ▼
Tier 5: Street midpoint match (city + street name, no number)?
    → confidence = 0.40 (tier 5) — flag `needs_review = true`
    │
    ▼
REJECT: Only ZIP centroid available → refuse, return error
        (ZIP centroid accuracy ~10–50 km, unusable for routing)
```

### 5.3 Data Sources

| Source | Coverage | License | Notes |
|--------|----------|---------|-------|
| OSM via `database.sqlite` | WA roads, POIs, street names | ODbL | Already parsed; reuse existing pipeline |
| TIGER/Line (US Census) | Address ranges, block faces | Public domain | Download `ADDR` shapefiles per county (39 WA counties) |
| OpenAddresses | Point-level addresses | Verify per region: CC-BY or ODbL | Check WA state file license before use |
| Phase 7 driver confirmations | Confirmed stop coordinates | Proprietary | Store back to `Locations` table |

### 5.4 Road-Network Snap

After geocoding, every coordinate is snapped to the nearest CCH graph node using the existing `snap_tree.bin` (KD-tree). The snap respects vehicle profile:
- Car routing: all navigable edges
- Truck routing: excludes edges marked with height / weight restrictions in OSM (`maxheight`, `maxweight` tags)
- Hazmat: excludes `hazmat=no` edges

> [!NOTE]
> The existing `snap_tree.bin` was built for car profile only. Truck-specific snap trees will need to be built as part of Phase 6.1 implementation when heterogeneous fleet is activated.

### 5.5 Driver-Confirmation Learning

When a driver marks "arrived" at a stop, the system records the **GPS coordinates from driver device** as `confirmed_lat / confirmed_lon` in the `Locations` table. On the next geocoding request for the same `location_id`, this confirmed coordinate takes priority (Tier 2). This allows the system to self-correct inaccurate geocodes over time without manual dispatcher intervention.

---

## 6. Algorithm Architecture

### 6.1 PyVRP Assessment (Definitive)

PyVRP (v0.8+, MIT license) is based on **HGS-CVRP** (Vidal 2022) with SWAP* neighborhood and native support for Shipment pairs (pickup + delivery).

| Capability | Supported | Notes |
|------------|-----------|-------|
| Shipment pairs (pickup → delivery, same vehicle) | ✅ Yes | Native `Shipment` object |
| Time windows | ✅ Yes | Hard and soft |
| Multi-vehicle | ✅ Yes | — |
| Warm start (initial solution) | ✅ Yes | Via `initial_solutions` parameter |
| Multi-dimensional capacity | ✅ Yes | Multiple `capacity` dimensions |
| Vehicle-order compatibility | ⚠️ Partial | Only via vehicle **profiles**; feasible if ≤5 distinct compatibility classes |
| Frozen-state constraints | ❌ No native | Must simulate: virtual depot at commitment boundary + hard-pinned shipments |
| Frozen state RAM overhead | ⚠️ Concern | One virtual depot per frozen vehicle per cycle; with 20 vehicles × 10 cycles = 200 extra nodes |
| Published PDPTW benchmarks | ❌ Not published | Must self-validate against Li & Lim (2001) with ≤3% gap before trusting |
| Dynamic order insertion | ⚠️ Partial | Re-solve from scratch each cycle (warm-started); no incremental insertion |
| Dynamic travel time weights | ❌ No native | Caller must rebuild the distance/time matrix before each solve |

**Verdict: PyVRP is suitable for MVP (D0–D1) but insufficient for production (D2–D3) without significant custom wrapping.**

Specific blockers for production:
1. No native frozen-state support — virtual-depot workaround is fragile under heterogeneous fleets.
2. No PDPTW gap guarantee — cannot certify solution quality without self-benchmarking.
3. No incremental insertion — full re-solve every 10 min with 300+ orders on 14-core machine is feasible (~2–8 s), but wasted compute when only 2–3 new orders arrive.
4. Vehicle compatibility via profiles only: works for ≤5 types (van, reefer-van, truck-26ft, reefer-truck, hazmat-truck), but breaks if more fine-grained compatibility is needed.

### 6.2 Recommended Algorithm Stack

#### Phase D0–D1 (MVP, 3–6 months)

**Algorithm:** PyVRP (HGS-CVRP/SWAP*) with Shipment modeling  
**Frozen state:** Virtual depot per vehicle at commitment boundary + hard-pinned shipments as pre-inserted stops  
**Re-optimization:** Full warm-started re-solve each cycle; time budget = `cycle_minutes × 0.6` (leave 40% for I/O + geocoding)

```python
# Pseudo-code — D1 cycle
solution_prev = None
while True:
    wait_for_cycle()
    orders = get_accepted_orders()
    matrix_time, matrix_dist = cch_matrix(all_locations)   # §7
    model = build_pyvrp_model(orders, vehicles, matrix_time, matrix_dist,
                               frozen_prefixes=get_frozen(vehicles))
    result = solve(model, initial_solution=solution_prev,
                   time_limit=cycle_minutes * 0.6 * 60)
    solution_prev = result.best
    publish_or_request_approval(result)
```

#### Phase D2–D3 (Production, 6–18 months)

**Algorithm:** Custom C++ ALNS core based on:

| Paper | Role |
|-------|------|
| Ropke & Pisinger (2006) — *An Adaptive Large Neighborhood Search Heuristic for the Pickup and Delivery Problem with Time Windows*. Transportation Science 40(4):455–472. | Core ALNS destroy/repair operators for PDPTW |
| Curtois et al. (2018) — *Large Neighbourhood Search with Adaptive Guided Ejection Search for the PDPTW*. EURO Journal on Transportation and Logistics 7(2):151–189. | Ejection search for infeasible repair |
| Ghannam & Gleixner (2022) — *Solving Dynamic Vehicle Routing with Time Windows Using Modified HGS-CVRP*. EURO Meets NeurIPS 2022 Workshop. | Dynamic VRPTW extension; warm start + frozen state handling in HGS framework |
| Vidal (2022) — *Hybrid Genetic Search for the CVRP: Open-Source Implementation and SWAP* Neighborhood*. Computers & Operations Research 140:105643. | HGS-CVRP base; neighborhood operators reusable |
| Wouda et al. (2024) — *PyVRP: A High-Performance VRP Solver Package*. INFORMS Journal on Computing. | PyVRP internals reference for D0–D1 |
| Sartori & Buriol (2020) — *A Study on the Pickup and Delivery Problem with Time Windows: Matheuristics and New Instances*. Computers & Operations Research 124:105065. | Matheuristic reference for large instances |
| Li & Lim (2001) — *A Metaheuristic for the Pickup and Delivery Problem with Time Windows*. ICTAI 2001:160–166. | Standard PDPTW benchmark dataset (100-node instances) |

**Key architectural decisions for custom C++ core:**

1. **Incremental insertion:** Maintain a priority queue of candidate insertions; only re-evaluate affected routes when new orders arrive. Expected speedup: 5–10× vs full re-solve for small-delta cycles.
2. **Native frozen state:** Routes are stored as `[frozen_prefix | unfrozen_suffix]`; operators only touch the suffix. No virtual depot overhead.
3. **Native compatibility matrix:** Per (vehicle_type, order_requirement) pair → boolean; O(1) lookup during route construction.
4. **Integration with CCH engine:** Direct C++ call to `compute_cch_matrix()` — no Python IPC overhead.
5. **Dynamic weight updates:** Accept delta-weight updates from Phase 7 ML model via shared memory or HTTP push; invalidate affected matrix cells and re-evaluate impacted routes only.

### 6.3 Vehicle-Order Compatibility Matrix

For Phase D0–D1 (PyVRP profiles), define at most 5 vehicle profiles:

| Profile | Vehicles | Serves orders requiring |
|---------|----------|------------------------|
| `std` | Van, Box truck | No special requirements |
| `reefer` | Refrigerated van, Reefer truck | `requires_refrigeration` |
| `liftgate` | Van with liftgate | `requires_liftgate` |
| `reefer_liftgate` | Reefer + liftgate combo | Both flags |
| `hazmat` | Hazmat-certified truck | `hazmat_class` set |

> [!WARNING]
> If a fleet has more than 5 distinct compatibility classes, PyVRP profiles are insufficient. Fall back to custom C++ core (D2) early.

---

## 7. CCH Matrix Engine Integration

### 7.1 Required Extension: Distance Metric

> [!IMPORTANT]
> **Current CCH engine only computes travel time (deciseconds).** The Phase 6.1 objective function requires travel distance in meters for per-km cost calculation. This is a mandatory engine change.

**Changes needed in `src/routing/`:**

```cpp
// Current output (time only):
struct MatrixResult {
    std::vector<std::vector<int32_t>> time_ds;  // deciseconds
};

// Required output (time + distance):
struct MatrixResult {
    std::vector<std::vector<int32_t>> time_ds;      // deciseconds
    std::vector<std::vector<int32_t>> distance_m;   // meters
};
```

The CCH customization phase already stores edge weights. Distance can be accumulated alongside time during the Many-to-Many Bucket Elimination sweep by carrying a secondary weight channel (sum of `length_m` for each edge traversed).

### 7.2 Many-to-Many CCH Matrix API

**Endpoint:** `POST /route/matrix`

```json
// Request
{
  "locations": [
    {"lat": 47.608, "lon": -122.335},
    {"lat": 47.654, "lon": -122.311},
    ...
  ],
  "vehicle_profile": "car",   // "car" | "truck" | "hazmat"
  "max_n": 200
}

// Response
{
  "n": 42,
  "time_ds": [[0, 312, ...], ...],       // N×N matrix, deciseconds
  "distance_m": [[0, 4120, ...], ...],   // N×N matrix, meters
  "query_time_ms": 18,
  "failed_snaps": []
}
```

**Performance target:** N=200 matrix in ≤ 500 ms on i7-12700H (8 threads).

### 7.3 Bucket Elimination Algorithm (Many-to-Many)

The existing Phase 4 implementation uses the CCH elimination tree for one-to-many queries. For N×N:

```
For each source node s in query set S:
    Upward pass on CCH tree from s → compute tent. distances to all separator nodes
    
Downward sweep (shared):
    For each separator node u (top-down in elimination order):
        For each target t in T:
            dist[s][t] = min over all u of (dist_up[s][u] + dist_down[u][t])
```

This shared downward sweep amortizes the cost: O(N · |V_CCH_up|) instead of O(N² · |V|). Expected complexity: O(N · K · log K) where K is CCH tree height ≈ log|V|.

---

## 8. Verification & Simulation Roadmap D0–D3

### D0 — Mechanism Validation (2–4 weeks)

**Goal:** Verify that the commitment/freezing mechanism and re-optimization cycle are correctly implemented before adding complexity.

- Run against **EURO Meets NeurIPS 2022** dynamic VRPTW benchmark instances (Ghannam & Gleixner 2022).
- Verify: frozen stops are never modified, objective decreases over cycles, plan delta stays within configured limits.
- No real data needed — use benchmark instances directly.

**Pass criterion:** Feasibility rate ≥ 99% across all benchmark instances; plan delta constraint never violated.

### D1 — Synthetic PDPTW Generator (4–8 weeks)

**Synthetic order generator parameters:**

| Parameter | Value |
|-----------|-------|
| Order arrival | Poisson process, λ_morning=0.8/min, λ_afternoon=0.5/min |
| Geography | 70% urban clusters (Seattle metro), 30% sparse (Eastern WA) |
| Load | Weight: lognormal(μ=50kg, σ=30kg); Volume: correlated with weight |
| Time windows | Tier A (tight, 60 min): 20%; Tier B (medium, 2 hr): 50%; Tier C (loose, 4 hr): 30% |
| Order cancellations | 5% of accepted orders cancel before pickup |
| Vehicle breakdowns | 1% chance per vehicle per day |
| Traffic noise | Phase 5 weather coefficients × Gaussian noise σ=0.1 |
| Scales | Small: 100 orders/day, 5 vehicles; Medium: 300/day, 12 vehicles; Large: 1000/day, 40 vehicles |
| Seed | Fixed (42, 123, 999) for reproducibility |
| Simulation speed | 60× real time |

**Baselines to compare against:**

1. **Hindsight:** Solve static PDPTW knowing all orders upfront (best-possible lower bound).
2. **Cheapest Insertion:** Greedy online insertion, no re-optimization.
3. **Periodic Re-opt (no stability):** Re-solve each cycle, no change penalty, no commitment.
4. **Phase 6.1 Full:** Periodic re-opt + commitment + stability penalty.

**Metrics:**

| Metric | Description |
|--------|-------------|
| Total cost (\$) | Primary objective value |
| Orders served rate | % of orders successfully delivered |
| Average lateness | Minutes past soft TW for late deliveries |
| Plan stability | Avg stops changed per vehicle per cycle |
| Re-opt time | Wall time per cycle (must be < cycle_minutes) |
| Hindsight gap | (Phase6.1_cost - Hindsight_cost) / Hindsight_cost |

### D2 — Commitment + Stability Integration (4–8 weeks)

- Implement full commitment freezing with virtual depot approach (D0–D1 PyVRP) or native frozen-state (D2–D3 C++ core).
- Add stability penalty and change-limit hard constraint.
- Compare D2 vs D1-baseline on medium-scale (300 orders/day).
- **Target:** Hindsight gap ≤ 15% for medium instances; plan stability ≤ 2 stops changed/vehicle/cycle (p95).

### D3 — Tuning & Heterogeneous Fleet (4–8 weeks)

- Add multi-vehicle-type compatibility constraints.
- Tune: `cycle_minutes`, `commitment_horizon_minutes`, `max_changes_per_vehicle`, `λ_change`.
- Run large-scale (1000 orders/day, 40 vehicles) on full i7-12700H (14 cores, 8 threads for CCH).
- **Target:** Re-opt cycle completes in < `cycle_minutes × 0.6`; total cost within 20% of hindsight for large instances.

---

## 9. Hardware & Deployment

### 9.1 Development Machine

| Resource | Spec |
|----------|------|
| CPU | Intel i7-12700H — 6P + 8E cores = 14 logical cores |
| RAM | 16 GB |
| CCH threads | Up to **8 threads** (previous incorrect assumption was 2) |
| PyVRP threads | Up to 8 (HGS internal parallelism) |
| Docker | Running; `docker compose` stack with Nginx + FastAPI + Redis |

> [!NOTE]
> The original Phase 1–5 plans incorrectly assumed a 2-CPU machine. All thread counts, solver time budgets, and performance benchmarks in Phase 6.1 are recalculated for 14 logical cores / 8 effective parallel threads.

### 9.2 Cloud Deployment Target

| Tier | Instance type (example) | vCPU | RAM | Use case |
|------|------------------------|------|-----|---------|
| Small | 2 vCPU, 8 GB | 2 | 8 GB | ≤ 50 orders/day, dev/staging |
| Medium | 4 vCPU, 16 GB | 4 | 16 GB | 100–300 orders/day, production |
| Large | 8 vCPU, 32 GB | 8 | 32 GB | 300–1000 orders/day |

**Optimization for cloud (tighter resources than dev):**

- Geocoding TIGER index: load by county on-demand, evict after 30 min idle.
- CCH matrix: cap N=100 for 2-vCPU instances; N=200 for 4+ vCPU.
- PyVRP time limit: scale with `cycle_minutes × 0.5 × (vCPU / 4)`.
- CCH threads: `min(vCPU - 1, 8)`.

### 9.3 API Changes Required

| Endpoint | Change |
|----------|--------|
| `POST /route/matrix` | Add `distance_m` to response |
| `POST /vrp/solve` | New endpoint (Phase 6.1 core) |
| `POST /vrp/cycle` | Trigger one re-optimization cycle |
| `GET /vrp/plan/{day}` | Return current plan (all vehicles) |
| `PATCH /vrp/order/{id}/status` | Accept/defer/reject with reason |
| `POST /vrp/driver/confirm-arrival` | Driver arrival confirmation (triggers geocode learning) |
| `POST /vrp/import/xlsx` | Upload daily dispatch XLSX |

---

## 10. Open Questions & Risks

| # | Question / Risk | Priority | Owner | Notes |
|---|----------------|----------|-------|-------|
| 1 | **ELD compliance:** Do WA commercial vehicles require electronic logging device (ELD) integration? If yes, driver shift hours must sync with ELD data, not just the XLSX `Vehicles` sheet. | High | Business | Check FMCSA rules for vehicles > 10,000 lbs GVW |
| 2 | **OpenAddresses license:** WA state file uses CC-BY or ODbL? Must verify before using in production geocoding pipeline. | High | Engineering | Download and check `LICENSE` file per region |
| 3 | **PyVRP PDPTW gap:** No published Li & Lim benchmark results for PyVRP. Must self-validate ≤ 3% gap before trusting D1 solution quality. | High | Engineering | Run Li & Lim 100-node instances; compare vs known best solutions |
| 4 | **Truck snap tree:** Current `snap_tree.bin` is car-only. Truck profile requires separate KD-tree excluding height/weight-restricted edges. Build time and RAM impact for WA scale unknown. | Medium | Engineering | Estimate: ~200 MB additional for truck snap tree |
| 5 | **Distance in CCH engine:** Per-km cost term requires distance_m in matrix output. Currently only time (deciseconds) is returned. Must be implemented before first D1 test. | High | Engineering | See §7.1 |
| 6 | **Commitment horizon vs. cycle period:** With 10-min cycles and 30-min horizon, 3 future cycles are frozen. Optimal ratio for solution quality vs. driver stability is unknown — requires D3 tuning. | Medium | Research | Use D2 baseline to sweep horizon from 15–60 min |
| 7 | **RAM for WA geocoding:** 13M nodes → estimated 2.5–4 GB. Exceeds available headroom if CCH data is also loaded. Mitigation: lazy county-level TIGER loading. | Medium | Engineering | Measure actual RAM after loading WA TIGER data |
| 8 | **Phase 7 integration interface:** How does the ML weight-update model push new edge weights to the routing engine? HTTP push vs. shared memory vs. file-based. Design must be settled before Phase 7 begins. | Low (now) | Architecture | Placeholder: HTTP `PATCH /routing/weights` per edge batch |

---

## Appendix A — Relationship to Other Phases

```
Phase 1: OSM Parser → database.sqlite (nodes, edges, POIs, streets)
Phase 2: CCH Preprocessing → cch_topo.bin, cch_metric.bin
Phase 3: CH → CCH upgrade, snap_tree.bin
Phase 4: One-to-Many matrix, /route/coords, /route/matrix (time only)
Phase 5: Weather coefficients, SCC mask, Polyline5 encoding, Coverage endpoint
         ↓
Phase 6.1 (this document):
  - Add distance_m to /route/matrix
  - Geocoding pipeline (5-tier, TIGER/OpenAddresses)
  - XLSX ingestion & order management
  - Dynamic PDPTW solver (PyVRP D0-D1 → C++ ALNS D2-D3)
  - Commitment/freezing engine
  - Driver app API endpoints
         ↓
Phase 7: ML model for dynamic travel time prediction
  - Feeds updated edge weights into Phase 6.1 matrix engine
  - Enables time-dependent PDPTW (TD-PDPTW)
```

## Appendix B — File & Directory Layout (Phase 6.1)

```
d:\Project\Google Maps\
├── app/
│   ├── main.py                    # Add Phase 6.1 routers
│   ├── vrp/
│   │   ├── __init__.py
│   │   ├── cycle_engine.py        # Periodic re-optimization loop
│   │   ├── order_manager.py       # Accept/defer/reject logic
│   │   ├── commitment.py          # Frozen-state computation
│   │   ├── xlsx_importer.py       # XLSX ingestion + validation
│   │   ├── geocoder.py            # 5-tier geocoding pipeline
│   │   └── solver_pyvrp.py        # D0-D1 PyVRP wrapper
│   └── routes/
│       └── vrp_routes.py          # FastAPI router for /vrp/* endpoints
├── src/routing/
│   └── matrix.cpp                 # Add distance_m output channel
├── data/
│   ├── tiger/                     # TIGER/Line address range files (by county)
│   └── openaddresses/             # OpenAddresses WA point data (verify license)
├── docs/
│   └── reports/
│       ├── phase-6.1.md           # This document
│       └── phase-6.1-simulation-results.md  # Added after D0-D3
└── tests/
    ├── test_phase6_geocoder.py
    ├── test_phase6_commitment.py
    ├── test_phase6_cycle.py
    └── data/
        ├── li_lim_instances/      # Li & Lim (2001) PDPTW benchmarks
        └── euro_nips_2022/        # EURO Meets NeurIPS 2022 instances
```

---

*Document ends. Next action: implement §7.1 (distance_m in CCH matrix) as Phase 6.1 technical prerequisite.*
