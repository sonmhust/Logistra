# Phase 6.1 — Dynamic Periodic PDPTW with Commitment  
## Detailed Business & Technical Specification  
*Washington State Fleet Operations · SoosleMap Engine*

**Version:** 1.2  
**Date:** 2026-11-29  
**Status:** Approved for Implementation (Grounded in 5 Primary Papers + 3-Stage Plan)  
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
11. [Three-Stage Engineering Execution Plan (Phase 6.1-A / B / C)](#11-three-stage-engineering-execution-plan-phase-61-a--b--c)

---

## 1. Executive Summary

Phase 6.1 replaces the vague Phase 6 (static CVRP fleet planner) with a production-grade **Dynamic Periodic Pickup & Delivery Problem with Time Windows and Commitment** (DP-PDPTW-C) system.

**Core capability:** A logistics dispatcher receives a daily order manifest plus a continuous stream of new orders throughout the day. The system uses a **Two-Stage Hybrid Optimization Architecture**:
1. **Day-Start Planning (Stage 0):** Solves the initial known orders to build **Route v0** before vehicles depart.
2. **Fast Online / Batch Insertion (Stage 1 — Regret Insertion):** When new orders arrive, runs **$k$-Regret Insertion** (or fast single-order feasibility + marginal cost evaluation) over the **unfrozen suffix** to decide **accept, defer, or reject** (with machine-generated reason) within milliseconds and append accepted orders cleanly.
3. **Periodic Neighborhood Re-optimization (Stage 2 — ALNS + PD-Local Search):** Every 10–15 minutes, runs **Adaptive Large Neighborhood Search (ALNS)** combined with **Pickup-Delivery Local Search** strictly on the **unfrozen suffix**, untangling suboptimal insertion sequences from Stage 1 while respecting commitment and stability bounds, then presents the updated plan for dispatcher approval (or auto-approves if change delta is below threshold).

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

### 2.2 In-Day Dynamic Order Arrival (Two-Timescale Dispatch)

New orders arrive continuously from customers or dispatch operators. The system separates **fast insertion** from **periodic structural re-optimization**:

```
┌────────────────────────────────────────────────────────────────────────┐
│ STAGE 1 — FAST INSERTION PATH (Immediate / Mini-Batch ≤ 1–2 min)      │
│                                                                        │
│  1. Collect incoming order(s) since last check                         │
│  2. Run Constrained Insertion / k-Regret Insertion on unfrozen suffixes│
│     a. Feasible insertion & Δcost ≤ accept_threshold → ACCEPT          │
│     b. No feasible slot now, TW remains open → DEFER (max_defer_cycles)│
│     c. Structurally infeasible (TW expired, no compat.) → REJECT       │
│  3. Accepted orders are pinned into tentative slots (Δ_stops = 0       │
│     relative to existing stops) so drivers see immediate updates       │
└────────────────────────────────────────────────────────────────────────┘
                                    │
                                    ▼ (accumulates over cycle_minutes)
┌────────────────────────────────────────────────────────────────────────┐
│ STAGE 2 — PERIODIC RE-OPTIMIZATION (every 10–15 min cycle)            │
│                                                                        │
│  1. Snapshot current frozen prefixes F_v (commitment horizon)          │
│  2. Refresh CCH matrix (incorporating any Phase 7 weight updates)      │
│  3. Re-try DEFERRED orders via k-Regret Insertion                      │
│  4. Run ALNS + PD-Local Search on unfrozen suffixes π_v to untangle    │
│     suboptimal sequential insertions (respecting Δ_stops ≤ k)          │
│  5. Compute plan delta vs. previously published driver plan            │
│     a. Delta ≤ auto_approve_threshold → publish automatically          │
│     b. Delta > threshold → queue for dispatcher approval               │
└────────────────────────────────────────────────────────────────────────┘
```

**Reject reason codes** (returned in API response and driver app):

| Code | Meaning |
|------|---------|
| `TW_EXPIRED` | Pickup time window has passed |
| `NO_CAPACITY` | No vehicle can carry this load in any dimension |
| `NO_COMPAT` | No compatible vehicle (refrigeration / lift gate / hazmat) |
| `GEOFENCE` | Delivery address outside permitted service area |
| `COST_EXCEEDED` | Marginal insertion cost exceeds acceptance threshold (if configured) |
| `MAX_DEFER` | Deferred too many cycles without successful insertion |

### 2.3 Commitment / Freezing (Before & After Horizon $t_{\text{commit}}$)

To bridge customer promises with operational flexibility, phase 6.1 separates **service commitment** (promised to customer) from **sequence freezing** (locked for driver) around the cutoff time $t_{\text{commit}} = t_{\text{now}} + \Delta_{\text{commit}}$ (default $\Delta_{\text{commit}} = 30\text{ min}$, configurable via `Rules.commitment_horizon_minutes`):

| Time Window / State | Customer Status | Driver Route Status | Optimizer Access |
|---------------------|-----------------|---------------------|------------------|
| Completed stops | Served | Permanently frozen ($F_v$) | Read-only |
| Stop currently en-route / serving | Committed | Frozen ($F_v$) | Read-only |
| Stops before $t_{\text{commit}}$ ($\text{ETA} \le t_{\text{now}} + \Delta_{\text{commit}}$) | Committed | **Frozen ($F_v$)** — driver already heading there | Read-only |
| Loaded orders ($p_r \in F_v$, $d_r \notin F_v$) | Committed | $p_r$ frozen; $d_r$ **hard-pinned** to vehicle $v$ | $d_r$ can only re-sequence inside $\pi_v$ (cannot switch vehicle) |
| Stops after $t_{\text{commit}}$ ($\text{ETA} > t_{\text{now}} + \Delta_{\text{commit}}$) | Accepted orders stay committed | **Unfrozen suffix ($\pi_v$)** | Stage 1 (Regret) & Stage 2 (ALNS) can insert, re-sequence, or re-assign vehicles (subject to $k$ & $\lambda_{\text{change}}$) |

Modeling: each vehicle's frozen prefix $F_v^t$ is represented directly as an immutable prefix starting from the vehicle's current/projected state at the end of $F_v^t$. The optimizer only mutates $\pi_v$, preserving driver ETAs for all frozen stops.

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

### 3.4 Accept / Defer / Reject Logic (Stage 1 Fast Insertion)

Depending on arrival cadence, Stage 1 runs either on a **mini-batch** $U$ ($|U| \ge 2$, e.g., buffered over 60–120s or collected at cycle start) using **$k$-Regret Insertion**, or on a **single order** ($|U| = 1$) using **Constrained Best Insertion** (since Regret-$k$ requires multiple competing unassigned orders to define an insertion priority):

```
function evaluate_batch(U, {π_v}, τ, δ, q):
    while U is not empty:
        for each order r in U:
            find best feasible insertion (v_1*, pos_1*, Δcost_1(r)) across compatible π_v
            find 2nd..k-th best vehicle insertions Δcost_2(r) .. Δcost_k(r)
            regret_k(r) = Σ_{m=2..k} (Δcost_m(r) - Δcost_1(r))   # (+∞ if no m-th vehicle)
        
        pick r* = argmax_{r ∈ U} (regret_k(r), -Δcost_1(r))       # highest regret first
        
        if r* has feasible (v_1*, pos_1*) AND Δcost_1(r*) ≤ accept_cost_limit(r*):
            insert (p_{r*}, d_{r*}) into π_{v_1*} at pos_1*        # existing stop order unchanged
            mark r* → ACCEPT; remove r* from U
        else:
            if structurally_infeasible(r*) OR defer_count(r*) ≥ max_defer_cycles
               OR time_until_pickup_TW_close(r*) ≤ commitment_horizon + cycle_minutes:
                mark r* → REJECT(reason_code(r*, V))
            else:
                mark r* → DEFER   # re-tried in next Stage 2 cycle after unfrozen re-opt
            remove r* from U
```

*Note:* If `r` is DEFERRED because Stage 1 insertion (keeping existing stops fixed) failed, **Stage 2 ALNS** may still free slack during the next 10-minute cycle so `r` becomes feasible before `TW_EXPIRED`. Also, once `r` is ACCEPTED, both `p_r` and `d_r` respect existing compatibility, multi-dim capacity, and TW constraints; Stage 1 insertion inserts `p_r, d_r` **without reordering existing stops**, keeping driver churn at zero until the scheduled cycle.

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
| `cycle_minutes` | 10 | Stage 2 ALNS periodic re-optimization cycle period |
| `mini_batch_seconds` | 60 | Stage 1 fast-insertion collection window (`0` = instant per order) |
| `regret_k` | 2 | Regret order $k \in \{2, 3\}$ for Stage 1 batch & Stage 2 ALNS repair |
| `commitment_horizon_minutes` | 30 | Freeze horizon $t_{\text{commit}} = t_{\text{now}} + \Delta_{\text{commit}}$ |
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

### 6.1 Optimal Architecture: Two-Stage Hybrid (Regret Insertion + ALNS + PD-Local Search)

For **Dynamic Periodic PDPTW with Commitment (DP-PDPTW-C)**, a single monolithic solver is suboptimal: running a full metaheuristic on every incoming order causes excessive driver plan churn and latency, while pure greedy/regret insertion alone degrades over hours as suboptimal insertions accumulate.

Phase 6.1 therefore adopts a **Two-Stage Hybrid Architecture** over the unfrozen suffix $\pi_v$:

```
                     New Orders / Cycle Trigger
                                │
        ┌───────────────────────┴───────────────────────┐
        ▼ (Fast Path: < 50 ms)                          ▼ (Periodic Path: every 10–15 min)
┌──────────────────────────────────┐          ┌──────────────────────────────────────────┐
│ STAGE 1: FAST INSERTION          │          │ STAGE 2: ALNS + PD-LOCAL SEARCH          │
│                                  │          │                                          │
│ • Single order (|U|=1):          │          │ • Destroy (10–35% of unfrozen pairs):    │
│   Constrained Best Insertion     │          │   Shaw / Worst / Random / Route removal  │
│   + Flexibility Lookahead        │  feeds   │ • Repair (REUSES Stage 1 engine!):       │
│ • Batch / Cycle (|U|≥2):         │─────────▶│   k-Regret Insertion (k=2, 3 + noise)    │
│   k-Regret Insertion (k=2, 3)    │          │ • Intensification (PD-Local Search):     │
│                                  │          │   PD-Relocate, PD-Exchange, Or-Opt       │
│ Output: ACCEPT / DEFER / REJECT  │          │   + Adaptive Ejection Search             │
│ Zero churn on existing stops     │          │ • Enforces F_v, pinned loads, Δ_stops ≤ k│
└──────────────────────────────────┘          └──────────────────────────────────────────┘
```

#### Why ALNS + PD-Local Search beats Guided Local Search (GLS) for Stage 2

While **Regret Insertion + Guided Local Search (GLS)** (e.g., Google OR-Tools default) works well on standard VRP/VRPTW, **ALNS + PD-Local Search** is strictly superior for tightly coupled **PDPTW with Commitment**:

| Criterion | Stage 2 = Guided Local Search (GLS) | Stage 2 = ALNS + PD-Local Search *(Selected)* |
|-----------|-------------------------------------|-----------------------------------------------|
| **Coupled $(p_r, d_r)$ moves** | Relies on small neighborhood moves (single-node relocate, 2-opt). Moving both $p_r$ and $d_r$ across tight TW/multi-dim capacity routes often requires invalid intermediate states, trapping GLS in local optima. | **Ruin-and-Recreate** removes 10–35% of correlated $(p_r, d_r)$ pairs simultaneously and rebuilds via **$k$-Regret Insertion**, making large structural jumps cleanly. |
| **Shared engine with Stage 1** | Separate paradigm from Regret Insertion. | **Unified codebase:** Stage 1's Regret-$k$ evaluator *is* ALNS's primary repair operator. |
| **Commitment & Stability ($F_v, k$)** | Hard to cap route edits cleanly in GLS penalties without ad-hoc locks; tends to reshuffle whole routes once a long edge is penalized. | Destroy operator simply **excludes $F_v$**, **keeps loaded $d_r$ pinned to vehicle $v$**, and **caps destroy budget per vehicle at $k$ stops**. |
| **Benchmark performance (Li & Lim)** | Tends to lag dedicated PDPTW solvers on dense 100+ request instances. | **State of the Art:** Ropke & Pisinger (2006), Curtois et al. (2018), Sartori & Buriol (2020). |
| **Intensification** | Strong local smoothing via edge penalties. | Retained by running lightweight **PD-Local Search** (PD-Relocate, PD-Exchange, intra-route Or-Opt) *after* each ALNS Repair step, plus optional GLS-style edge-frequency penalties on stalled iterations. |

#### Critical Implementation Nuance: Single-Order vs. Batch Regret-$k$

A common pitfall in hybrid designs is applying Regret-$k$ when orders arrive one-by-one ($|U| = 1$):
- **$k$-Regret** ranks *which unassigned order* to insert first based on $\sum_{m=2}^k (\Delta c_m(r) - \Delta c_1(r))$. When $|U| = 1$, there are no competing orders to rank, so Regret-$k$ degenerates to **Cheapest Feasible Insertion**.
- **Phase 6.1 resolution:**
  1. *Instant quoting ($|U| = 1$):* Use **Constrained Best Insertion** augmented with a **slack/flexibility preservation tie-breaker** (penalize insertions that consume scarce vehicle types like reefer/hazmat or tighten critical time windows).
  2. *Mini-batch / Cycle start / ALNS Repair ($|U| \ge 2$):* Run full **$k$-Regret Insertion** ($k \in \{2, 3\}$) over all pending/deferred/removed orders so constrained orders get priority before flexible routes fill up.

### 6.2 PyVRP Assessment (Definitive)

PyVRP (MIT license) provides native pickup-and-delivery modeling via `Model.add_shipment()`, heterogeneous `profile` support, and warm-start support via `initial_solution` (note: PyVRP v0.13+ transitioned its internal search loop from HGS toward Iterated Local Search / ILS, and v0.14+ decoupled `Location` from `Client`/`Shipment`).

| Capability | Supported | Notes |
|------------|-----------|-------|
| Shipment pairs (pickup → delivery, same vehicle) | ✅ Yes | Native `add_shipment()` |
| Time windows | ✅ Yes | Hard and soft |
| Multi-vehicle | ✅ Yes | — |
| Warm start (`initial_solution`) | ✅ Yes | Passed to `Model.solve()` |
| Multi-dimensional capacity | ✅ Yes | Multiple `load` dimensions |
| Vehicle-order compatibility | ⚠️ Partial | Only via `profile` matrices; feasible if ≤5 distinct compatibility classes |
| Frozen-state constraints | ❌ No native | Must simulate: virtual depot at commitment boundary + hard-pinned shipments |
| Frozen state RAM overhead | ⚠️ Concern | Extra virtual depot/state per frozen vehicle per cycle |
| Published PDPTW benchmarks | ❌ Not established | Must self-validate against Li & Lim (2001) with ≤3% gap before trusting |
| Dynamic order insertion | ❌ No native | Must rebuild model + re-solve; no sub-50ms Stage 1 Regret insertion |
| Dynamic travel time weights | ❌ No native | Caller must rebuild edge matrices before each solve |

**Verdict: PyVRP is suitable for Day-Start / Stage 2 MVP (D0–D1) only, and insufficient for Production (D2–D3).**

Specific blockers for production:
1. No native frozen-state prefix $F_v$ or stability budget ($\Delta_{\text{stops}} \le k$) — virtual-depot workarounds are fragile under heterogeneous loaded-in-transit orders.
2. No sub-second Stage 1 Regret Insertion API — cannot share a unified incremental evaluator with Stage 2.
3. No PDPTW gap certification on dense Li & Lim benchmarks out of the box.
4. Compatibility via profiles breaks down if fine-grained rules (height, weight, hazmat, reefer, liftgate combinations) exceed ~5 profiles.

### 6.3 Two-Stage Execution Stack (D0–D1 MVP vs. D2–D3 Production)

#### Phase D0–D1 (MVP — Python/PyVRP Stage 2 + Regret Insertion Layer)

- **Stage 0 (Day-Start):** `pyvrp.Model` with `add_shipment()` solves initial manifest (route v0).
- **Stage 1 (Fast Insertion — Custom Python/Cython prototype):** Evaluates incoming orders on unfrozen suffixes $\pi_v$ using Best Insertion ($|U|=1$) / $k$-Regret Insertion ($|U| \ge 2$) so orders receive immediate Accept/Defer/Reject responses without waiting 10 minutes.
- **Stage 2 (Periodic Cycle every `cycle_minutes`):** Re-builds PyVRP model with virtual depots at end of frozen prefixes $F_v$, warm-started from Stage 1's updated routes (`initial_solution`), solving within `cycle_minutes × 0.6`.

```python
# Pseudo-code — D1 Two-Stage Cycle
routes_active = solve_day_start_pyvrp(initial_orders, vehicles, matrix)

while shift_active:
    # --- Stage 1: Fast event / mini-batch insertion ---
    batch = collect_new_orders(window_sec=60)
    if batch:
        decisions = stage1_regret_insert(
            batch, routes_active, frozen_prefixes=get_frozen(vehicles, now()), k=2
        )
        emit_order_decisions(decisions)   # ACCEPT / DEFER / REJECT + reason

    # --- Stage 2: Every cycle_minutes (10–15 min) ---
    if cycle_timer_elapsed():
        frozen = get_frozen(vehicles, now())
        matrix_time, matrix_dist = cch_matrix(active_locations())     # §7
        pool = get_deferred_orders() + unfrozen_orders(routes_active, frozen)
        candidate = stage2_reoptimize(
            pool, frozen, matrix_time, matrix_dist,
            prev_plan=routes_active, time_limit=cycle_minutes * 0.6 * 60
        )
        routes_active = apply_stability_gate(routes_active, candidate)
```

#### Phase D2–D3 (Production — Unified C++ Hybrid Engine: Regret + ALNS + PD-LS)

In Production, **both Stage 1 and Stage 2 run inside one C++ shared library** tightly coupled with the CCH Matrix Engine:

**Core Operators & Literature Foundation (Verified from the 5 Primary Papers):**

| Paper | Concrete Mechanisms Extracted for Phase 6.1 |
|-------|----------------------------------------------|
| **Ropke & Pisinger (2006)** — *An Adaptive Large Neighborhood Search Heuristic for the PDPTW*. Transportation Science 40(4):455–472. | Shaw Removal (Eq. 17: distance + visit time + multi-dim load + shared vehicle set $K_i \cap K_j$, $p=6$), Worst Removal ($p_{\text{worst}}=3$), Random Removal, destroy fraction $\xi=0.4$; **Regret-$k$ ($k \in \{2,3,4,m\}$)** with fewest-feasible-route fallback + route-cost caching ($\Delta f_{i,r}$ invalidated only on modified route); adaptive weights $(\sigma_1,\sigma_2,\sigma_3,r)=(33,9,13,0.1)$, noise $\eta=0.025$. |
| **Mitrović-Minić, Krishnamurti & Laporte (2004)** — *Double-horizon based heuristics for the dynamic PDPTW*. Transp. Res. Part B 38(8):669–685. | **Double-Horizon Insertion Cost ($c_3$):** short-term horizon $\alpha=0$ (pure cost), long-term horizon $\alpha=0.25$ (penalize slack loss $g_p,g_d$); **Double-Horizon Objective ($z_3$)** ($\beta=0.7$); **Advanced Dynamic Waiting (ADW)** scheduling by spatial segments (cuts dynamic distance 4–10% vs. Drive-First). |
| **Ghannam & Gleixner (2023)** — *Hybrid Genetic Search for Dynamic VRPTW* (arXiv:2307.11800). | Periodic decision epochs (`must-go` vs. deferrable orders), **urgency-weighted lateness normalization** ($S_{\text{late}}$ + epoch progress factor $\frac{t-1}{T}+1$) so aging orders are not starved, dynamic add/delete/swap-out operators, and `greedy/lazy/oracle` evaluation protocol. |
| **Curtois, Landa-Silva, Qu & Laesanklang (2018)** — *Large neighbourhood search with adaptive guided ejection search for the PDPTW*. EURO J. Transp. Logist. 7(2):151–192. | **Late Acceptance Hill Climbing (LAHC)** (`LHC_LEN = 2000`) replacing Simulated Annealing (single parameter, scale-invariant across 50–1000 orders); **4 PD Local Search moves (`M1–M4`)** including 3-route pair transfer `M4`; **Adaptive Guided Ejection Search (AGES)** with LIFO + failure counter (memory footprint $\le 70\text{ MB}$ at 1000 nodes). |
| **Vidal, Crainic, Gendreau & Prins (2014)** — *A Unified Solution Framework for Multi-Attribute VRPs* (CIRRELT-2013-22 / EJOR 234:658–673). | **$O(1)$ Sequence Concatenation (`INIT`, `FORW`, `BACK`, `EVAL2`, `EVALN`)**: exact TW feasibility ($T, E, L, F$ Eq. 12–15) + PD multi-dim peak load ($Q_{\text{net}}, Q_{\max}$ extended from Eq. 9–11) + soft TW piecewise DP (Eq. 28–30) & HOS/break extensions (Eq. 16–27). |
| *Supporting references (not required for implementation)* | Li & Lim (2001) & Sartori & Buriol (2020) for benchmark test sets; Wouda et al. (2024) for D0–D1 PyVRP reference. *Note: Santini et al. (2018) is superseded by LAHC from Curtois et al. (2018).* |

**Architectural Pillars of the Unified C++ Core:**

1. **O(1) Concatenation Evaluator (Vidal et al. 2014) + Route-Level Insertion Cache (Ropke & Pisinger 2006):**
   - Each route maintains precomputed `FORW`/`BACK` segment descriptors: duration $T(\sigma)$, earliest completion $E(\sigma)$, latest start $L(\sigma)$, TW feasibility $F(\sigma)$, net load $\Delta Q^{(k)}(\sigma)$, peak prefix load $Q_{\max}^{(k)}(\sigma)$, and Double-Horizon slack loss.
   - Inserting $(p_r, d_r)$ splits a route into $\sigma_1 \oplus [p_r] \oplus \sigma_2 \oplus [d_r] \oplus \sigma_3$, checked via `EVALN` in $O(1)$ per $(p_r, d_r)$ pair. Combined with caching $\Delta f_{i, r}$ per vehicle (only the modified route $r^*$ is recomputed after each insertion), Stage 1 Regret-$k$ evaluates 20+ orders in **< 20–50 ms**.
2. **Double-Horizon Lookahead & ADW Scheduling (Mitrović-Minić et al. 2004):**
   - For insertions beyond short-term commitment horizon $t_{\text{commit}}$ (e.g., $> 30\text{ min}$), Stage 1 & Stage 2 apply Double-Horizon scoring: $c = [(1-\alpha_p)f_p + \alpha_p g_p] + [(1-\alpha_d)f_d + \alpha_d g_d]$ ($\alpha=0$ inside short-term, $\alpha=0.25$ long-term) to preserve future route slack.
   - Departure times use **ADW** over spatial stop segments rather than naive Drive-First, preventing vehicles from burning flexibility waiting outside closed windows.
3. **Commitment- & Stability-Aware Destroy Operators (Ropke & Pisinger 2006 + Ghannam & Gleixner 2023):**
   - **Shaw Removal (Eq. 17 generalized to multi-dim load & bitmask compatibility)**, **Worst Removal**, **Random Removal**, and **Route Removal** operate *strictly* on unfrozen suffixes $\pi_v$ (never touching $F_v$).
   - *Loaded-cargo rule:* If $p_r \in F_v$ (already picked up), Destroy may relocate $d_r$ **only within the same vehicle $v$'s unfrozen suffix $\pi_v$**, never across vehicles.
   - *Urgency & stability guard:* Orders approaching `pickup_tw_close` carry urgency priority (`must-go`), and per-cycle edited stops per vehicle are capped at `max_changes_per_vehicle` ($k=2$).
4. **Repair + PD-Local Search `M1–M4` + Adaptive Ejection (Curtois et al. 2018):**
   - **Repair:** Shared Stage 1 `$k$-Regret` ($k \in \{2,3,4,m\}$ + optional noise $\eta=0.025$) + Basic Greedy.
   - **Local Search Intensification:** Exhaustive `M1, M2` (best improvement) and `M3, M4` (first improvement — 3-route PD transfer breaks 2-route deadlocks) plus intra-route PD-shift/Or-Opt.
   - **AGES Recovery:** When deferred / `must-go` orders fail normal insertion, runs single/double-pair ejection guided by `failure_counter[pair]` + `PairMove`/`SwapMove`.
   - **Acceptance Criterion:** **LAHC (`LHC_LEN = 2000` scaled for cycle budget)** replaces Simulated Annealing so no temperature retuning is needed across 50, 300, or 1000 daily orders.
5. **Direct CCH + Phase 7 Coupling:**
   - Direct C++ calls to `compute_cch_matrix()` (zero Python IPC overhead).
   - Accepts Phase 7 dynamic edge-weight deltas, selectively updates affected $(i,j)$ cells in $(\tau_{ij}, \delta_{ij})$, and re-validates only impacted unfrozen suffixes.

### 6.4 Vehicle-Order Compatibility Matrix

For Phase D0–D1 (PyVRP profiles), define at most 5 vehicle profiles:

| Profile | Vehicles | Serves orders requiring |
|---------|----------|------------------------|
| `std` | Van, Box truck | No special requirements |
| `reefer` | Refrigerated van, Reefer truck | `requires_refrigeration` |
| `liftgate` | Van with liftgate | `requires_liftgate` |
| `reefer_liftgate` | Reefer + liftgate combo | Both flags |
| `hazmat` | Hazmat-certified truck | `hazmat_class` set |

In Phase D2–D3 (Custom C++ Core), vehicle compatibility uses a **native O(1) bitmask** (`(veh.features & order.req_mask) == order.req_mask && (order.max_height_m == 0 || veh.height_m <= order.max_height_m)`), removing the 5-profile limitation.

> [!WARNING]
> If a fleet has more than 5 distinct compatibility classes, PyVRP profiles are insufficient. Fast-track the transition to the custom C++ ALNS core (D2).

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

The existing `CCHEngineContext` (`include/routing/cch_endpoints.h`) already stores `lat[old_id]` and `lon[old_id]`, while `CCHMetric` (`include/routing/cch_metric.h`) stores `mid_u[arc]` / `mid_d[arc]` witnesses for every shortcut. Therefore, **no rebuild of `cch_topo.bin` or `cch_metric.bin` is needed**:
1. For base original arcs (`mid_u[a] == CCH_NO_NODE`), initialize `dist_u[a]` / `dist_d[a]` directly via `haversine(ctx.lat[order[x]], ctx.lon[order[x]], ctx.lat[order[y]], ctx.lon[order[y]])`.
2. In bottom-up rank/level order (or inside `customizeBasicParallel`), propagate `dist_u[a] = dist(x, z) + dist(z, y)` along whichever witness triangle minimized travel time `mu[a]` (and similarly for `md[a]` → `dist_d[a]`).
3. During the Many-to-Many Elimination Tree / Bucket sweep, accumulate `dist_m` alongside `time_ds` without unpacking paths, plus exact edge projection offsets `(1 - t_s) * len_s` and `t_t * len_t`. This guarantees exact match with `findShortestPathCCHEndpoints()` in milliseconds.

### 7.2 Many-to-Many CCH Matrix API (Stops-to-Stops, NOT Full Graph)

> [!NOTE]
> **$N$ is the number of active order stops & depots** (typically $N = 50\text{–}2{,}000$), **not** the 13M OSM road-graph nodes. Storing both `time_ds` and `distance_m` (`8 bytes/cell`) takes only **320 KB** at $N=200$, **8 MB** at $N=1{,}000$, and **32 MB** at $N=2{,}000$.
> - HTTP `POST /route/matrix` defaults to `max_n = 200` per request to bound JSON payload size.
> - Internal C++ solver (`src/vrp/`) supports $N$ up to $2{,}500+$ directly in memory and performs **incremental row/column expansion** when new locations arrive mid-day (computing only the $m$ new locations against existing stops unless Phase 5/7 edge weights changed).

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
2. **Cheapest Insertion:** Greedy online insertion ($|U|=1$), no Stage 2 re-optimization.
3. **Stage 1 Only ($k$-Regret Insertion):** Mini-batch $k$-Regret insertion without Stage 2 neighborhood re-optimization.
4. **Hybrid (Regret-$k$ + GLS):** Stage 1 $k$-Regret + Stage 2 Guided Local Search (OR-Tools GLS baseline) to quantify PDPTW gap vs. ALNS.
5. **Periodic Re-opt (no stability):** Full re-solve each cycle, no change penalty, no commitment.
6. **Phase 6.1 Hybrid Full:** Stage 1 $k$-Regret Insertion + Stage 2 ALNS & PD-Local Search + commitment + stability penalty.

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
| `POST /vrp/solve` | Day-start / Stage 2 full solve (Phase 6.1 core) |
| `POST /vrp/order/evaluate` | Stage 1 fast insertion ($k$-Regret / Constrained Best Insertion) → immediate ACCEPT/DEFER/REJECT |
| `POST /vrp/cycle` | Trigger one Stage 2 periodic ALNS re-optimization cycle |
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
| 9 | **Stage 1 mini-batch window (`mini_batch_seconds`):** Should incoming orders get an instant answer (`0s`, Constrained Best Insertion) or wait `60–120s` so $k$-Regret Insertion can rank multiple competing orders? | Medium | Product / Research | Sweep `0s` vs `60s` vs `120s` in D1 simulation |

---

## 11. Three-Stage Engineering Execution Plan (Phase 6.1-A / B / C)

To minimize risk and deliver testable value incrementally without touching existing Phase 1–5 binaries (`cch_topo.bin`, `cch_metric.bin`, `snap_tree.bin`), Phase 6.1 is executed in **three sequential stages**, each ending with a measurable Exit Gate:

### Stage 1 (Phase 6.1-A) — Data Foundation, Dual-Channel Matrix & WA Geocoding

**Goal:** Build and verify all non-solver infrastructure so routing distances, travel times, daily XLSX manifests, and Washington State addresses are 100% accurate and production-ready.

1. **A1 — CCH Dual-Channel Many-to-Many Matrix (`src/routing/`, `src/python/`):**
   - Add `dist_u`, `dist_d` (meters) to `CCHMetric` populated in $O(E_{\text{CCH}})$ from `ctx.lat`/`ctx.lon` + `mid_u`/`mid_d` witnesses (zero offline bin rebuild).
   - Implement Many-to-Many Elimination Tree / Bucket Sweep returning `time_ds[N][N]` and `distance_m[N][N]` simultaneously with snap offsets; expose via pybind11 + `POST /route/matrix`.
2. **A2 — XLSX Workbook Importer & Validator (`app/vrp/xlsx_importer.py`):**
   - Parse 6 sheets (`Orders`, `OrderItems`, `Locations`, `Vehicles`, `Depots`, `Rules`), enforce schema & FK checks, validate item sums match order weight/volume.
3. **A3 — 5-Tier Washington Geocoder & Driver Learning (`app/vrp/geocoder.py`, SQLite):**
   - Wire Tiers 1–5 (`Provided → Confirmed → OSM database.sqlite → County-Lazy TIGER Interpolation → Street Midpoint`, rejecting ZIP centroids) and output `Locations_resolved`.
   - Implement `POST /vrp/driver/confirm-arrival` to persist driver-confirmed coordinates back to `Locations`.

**Exit Gate A:**
- Matrix `(time_ds, distance_m)` has **0** discrepancy against `findShortestPathCCHEndpoints()` across 100 random WA pairs; $N=200$ executes in **$\le 250\text{ ms}$** (i7-12700H, 8 threads).
- Geocoding peak RAM measured **$< 3\text{ GB}$** under Washington county-lazy TIGER loading.
- 100% unit tests passing for XLSX validation and 5-tier geocoding fallback.

---

### Stage 2 (Phase 6.1-B) — Unified C++ Hybrid Solver Core (Regret + ALNS + PD-LS + AGES + LAHC)

**Goal:** Build and benchmark the standalone C++ PDPTW solver core grounded in the 5 primary papers before adding online rolling-horizon dynamics.

1. **B1 — $O(1)$ Route Sequence Evaluator (`src/vrp/evaluator.cpp` — Vidal et al. 2014 + Mitrović-Minić et al. 2004):**
   - Implement route structure `[frozen_prefix F_v | unfrozen_suffix \pi_v]` with `INIT/FORW/BACK/EVAL2/EVALN`: TW intervals ($T, E, L, F$), multi-dim PD peak loads ($\Delta Q^{(k)}, Q_{\max}^{(k)}$), soft-TW lateness, O(1) compatibility bitmask, and Double-Horizon slack scoring ($c_3, z_3$) + ADW departure scheduling.
2. **B2 — Stage 1 Fast Insertion & $k$-Regret Engine (`src/vrp/regret_insert.cpp` — Ropke & Pisinger 2006):**
   - Implement per-vehicle insertion cost caching ($\Delta f_{i,r}$), Constrained Best Insertion (`|U|=1`), and $k$-Regret ($k \in \{2,3,4,m\}$ + fewest-route fallback + noise $\eta=0.025$) for batches (`|U| \ge 2`).
3. **B3 — Stage 2 ALNS + PD-LS (`M1–M4`) + AGES + LAHC (`src/vrp/alns_solver.cpp` — Curtois et al. 2018 + Ropke & Pisinger 2006):**
   - Implement commitment-safe Destroy (`Shaw`, `Worst`, `Random`, `Route`) with adaptive roulette weights $(\sigma_1=33,\sigma_2=9,\sigma_3=13,r=0.1)$, shared `Regret-k` Repair, `M1–M4` Local Search, counter-based AGES ejection for unserved/`must-go` pairs, and **LAHC (`LHC_LEN=2000`)** acceptance; expose via pybind11.

**Exit Gate B:**
- Self-validated on **Li & Lim (2001)** (100–400 node instances): avg gap **$\le 3\%$** vs. Best Known Solutions; peak solver RAM **$< 150\text{ MB}$**.
- Stage 1 batch insertion (20 orders into 12 routes) completes in **$< 50\text{ ms}$**; Stage 2 (300 orders) completes 1 cycle within **$< 15\text{ s}$** on i7-12700H.

---

### Stage 3 (Phase 6.1-C) — Dynamic Rolling Engine, Simulation D0–D3 & Operations API/UI

**Goal:** Connect Stage 1 + Stage 2 into the rolling-horizon dispatch loop with commitment freezing, validate end-to-end via D0–D3 simulation, and ship operational endpoints & map UI.

1. **C1 — Commitment, Urgency Normalization & Stability Gate (`app/vrp/commitment.py`, `cycle_engine.py`, `order_manager.py`):**
   - Enforce $t_{\text{commit}} = t_{\text{now}} + \Delta_{\text{commit}}$ freezing, loaded-cargo vehicle pinning, Ghannam & Gleixner (2023) urgency weighting on aging `DEFER` orders, per-vehicle change cap `k=2`, and `auto_approve_threshold` gating.
   - Hook partial matrix invalidation into Phase 5 weather updates (ready for Phase 7 ML edge weights).
2. **C2 — Verification & Tuning D0–D3 (`tests/sim/`):**
   - **D0:** Validate epoch & freezing invariants on **EURO Meets NeurIPS 2022** dynamic instances.
   - **D1–D3:** Run Washington synthetic order generator (100/300/1000 orders at 60× speed) comparing all 6 baselines (Hindsight, Greedy, Regret-only, Regret+GLS, Unconstrained Re-opt, Full Phase 6.1 Double-Horizon Hybrid), sweep `cycle_minutes`, `commitment_horizon`, `mini_batch_seconds`, and `λ_change`.
3. **C3 — Operational API & Leaflet Fleet Visualization (`app/routes/vrp_routes.py`, `app/static/`):**
   - Ship `/vrp/import/xlsx`, `/vrp/order/evaluate`, `/vrp/cycle`, `/vrp/plan/{day}`, `/vrp/plan/{day}/approve`, `/vrp/driver/*`, and multi-vehicle polyline5 Fleet View on the existing Leaflet UI.

**Exit Gate C:**
- **0** frozen-prefix or loaded-cargo violations across all D0–D3 simulation runs.
- Medium (300 orders/day): Hindsight gap **$\le 15\%$** and `p95(Δ_stops/vehicle/cycle) ≤ 2`.
- Large (1000 orders/day, 40 vehicles): Stage 2 cycle finishes in **$< 60\%$** of `cycle_minutes` with Hindsight gap **$\le 20\%$**.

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
  - Two-Stage Hybrid PDPTW solver: Stage 1 (k-Regret Insertion) + Stage 2 (PyVRP MVP D0–D1 → C++ ALNS + PD-LS D2–D3)
  - Commitment/freezing engine (before/after t_commit) & stability gate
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
│   │   ├── cycle_engine.py        # Stage 2 periodic re-optimization loop
│   │   ├── regret_inserter.py     # Stage 1 fast insertion (Best / k-Regret)
│   │   ├── order_manager.py       # Accept/defer/reject logic
│   │   ├── commitment.py          # Frozen-state computation
│   │   ├── xlsx_importer.py       # XLSX ingestion + validation
│   │   ├── geocoder.py            # 5-tier geocoding pipeline
│   │   └── solver_pyvrp.py        # D0-D1 PyVRP Stage 2 wrapper
│   └── routes/
│       └── vrp_routes.py          # FastAPI router for /vrp/* endpoints
├── src/
│   ├── routing/
│   │   └── matrix.cpp             # Add distance_m output channel
│   └── vrp/                       # D2-D3 unified C++ Hybrid engine
│       ├── evaluator.cpp          # Incremental PDPTW slack/load/cost checks
│       ├── regret_insert.cpp      # Shared Stage 1 & ALNS Repair operator
│       └── alns_solver.cpp        # Stage 2 Destroy/Repair + PD-Local Search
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
