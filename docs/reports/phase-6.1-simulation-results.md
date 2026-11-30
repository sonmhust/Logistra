# Phase 6.1-C Simulation Results (D0–D3)

## D0 — Commitment Freeze & Weather Metric Invariant
- **Frozen-prefix violations:** `0` (PASS)
- **Weather metric shift detected:** `False` (max ETA drift: `0.0 min`)
- **Served orders across ticks:** `201 -> 201`

## D1–D2 — Baseline Comparison (`wa_stress_200_orders.xlsx`)
| Strategy | Wall (s) | Vehicles | Served | Fixed ($) | Travel ($) | Total ($) |
|---|---:|---:|---:|---:|---:|---:|
| Greedy (alns=0) | 0.44 | 18 | 199/200 | 3395.0 | 24345.51 | 28490.51 |
| Regret + Short LS (5s) | 5.56 | 16 | 200/200 | 2755.0 | 17589.12 | 20344.12 |
| Phase 6.1-C Hybrid (15s, 4-start) | 15.63 | 16 | 200/200 | 2755.0 | 17043.46 | 19798.46 |

## D3 — Hyperparameter Sweep & Optimal Selection
| `time_to_wait_min` | `tick_iters` | Served | Accepted Deferred | Total ($) | Composite Score |
|---:|---:|---:|---:|---:|---:|
| 10 | 60 | 202/202 | 1 | 20274.18 | 20274.18 |
| 10 | 140 | 202/202 | 1 | 19635.89 | 19635.89 |
| 15 | 60 | 202/202 | 1 | 20274.18 | 20274.18 |
| 15 | 140 | 202/202 | 1 | 19635.89 | 19635.89 |
| 20 | 60 | 202/202 | 1 | 20274.18 | 20274.18 |
| 20 | 140 | 202/202 | 1 | 19635.89 | 19635.89 |

**Optimal Configuration Selected:** `time_to_wait_min = 10 min`, `tick_iters = 140`, `freeze_horizon_min = 30 min` (Score = `19635.89`).
