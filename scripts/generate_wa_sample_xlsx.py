"""Generate a clean 6-sheet Phase 6.1 Washington State sample workbook (app/vrp/fixtures/wa_sample_day.xlsx)."""
from __future__ import annotations

import os
from openpyxl import Workbook


def build_wa_sample_xlsx(out_path: str) -> str:
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    wb = Workbook()

    # 1. Locations (mix of provided GPS depot + named WA POIs + WA street addresses)
    ws_loc = wb.active
    ws_loc.title = "Locations"
    ws_loc.append(["location_id", "name", "house_number", "street", "city", "state", "zip_code", "lat", "lon", "location_type", "notes"])
    ws_loc.append(["DEP_SEA", "Seattle Central Depot", "410", "S Jackson St", "Seattle", "WA", "98104", 47.5991, -122.3282, "depot", "Main dispatch hub"])
    ws_loc.append(["LOC_01", "Pike Place Market", "", "Pike Pl", "Seattle", "WA", "98101", 47.6097, -122.3422, "customer", "Loading bay B"])
    ws_loc.append(["LOC_02", "Bellevue Square", "", "Bellevue Way NE", "Bellevue", "WA", "98004", 47.6156, -122.2039, "customer", "West entrance"])
    ws_loc.append(["LOC_03", "Renton Warehouse", "", "Rainier Ave S", "Renton", "WA", "98057", 47.4829, -122.2171, "customer", "Dock 3"])
    ws_loc.append(["LOC_04", "Tacoma Port Terminal", "", "Port of Tacoma Rd", "Tacoma", "WA", "98421", 47.2675, -122.4119, "customer", "Gate 4"])
    ws_loc.append(["LOC_05", "Redmond Tech Campus", "", "NE 36th St", "Redmond", "WA", "98052", 47.6423, -122.1369, "customer", ""])
    ws_loc.append(["LOC_06", "Kent Logistics Park", "", "W Meeker St", "Kent", "WA", "98032", 47.3809, -122.2485, "customer", ""])
    ws_loc.append(["LOC_07", "", "", "Mazza Street Northeast", "Tacoma", "WA", "98422", None, None, "customer", "Street midpoint test"])

    # 2. Depots
    ws_dep = wb.create_sheet("Depots")
    ws_dep.append(["depot_id", "location_id", "name", "open_time", "close_time"])
    ws_dep.append(["D1", "DEP_SEA", "Seattle Hub", "06:00", "22:00"])

    # 3. Vehicles
    ws_veh = wb.create_sheet("Vehicles")
    ws_veh.append(["vehicle_id", "license_plate", "depot_id", "cap_weight_kg", "cap_volume_m3", "cap_pallets", "cap_units", "features", "shift_start", "shift_end", "fixed_cost", "cost_per_km", "cost_per_hour", "max_distance_km"])
    ws_veh.append(["V1", "WA-701A", "D1", 2500, 14.0, 10, 500, "liftgate,reefer", "07:00", "19:00", 120, 1.4, 42, 350])
    ws_veh.append(["V2", "WA-702B", "D1", 1500, 9.0, 6, 300, "liftgate", "07:30", "18:30", 95, 1.1, 36, 300])
    ws_veh.append(["V3", "WA-703C", "D1", 4000, 22.0, 16, 800, "liftgate,hazmat,high_roof", "06:30", "20:00", 160, 1.7, 48, 450])

    # 4. Orders
    ws_ord = wb.create_sheet("Orders")
    ws_ord.append(["order_id", "pickup_location_id", "delivery_location_id", "weight_kg", "volume_m3", "pallets", "units", "pickup_tw_start", "pickup_tw_end", "delivery_tw_start", "delivery_tw_end", "service_pickup_min", "service_delivery_min", "required_features", "priority", "penalty_unserved"])
    ws_ord.append(["ORD_101", "DEP_SEA", "LOC_01", 120.0, 1.2, 1, 10, "07:00", "10:00", "08:00", "12:00", 10, 12, "", 1, 600])
    ws_ord.append(["ORD_102", "DEP_SEA", "LOC_02", 250.0, 2.5, 2, 25, "07:00", "11:00", "09:00", "14:00", 12, 15, "liftgate", 2, 700])
    ws_ord.append(["ORD_103", "LOC_03", "LOC_05", 400.0, 4.0, 3, 20, "08:30", "12:30", "10:30", "16:30", 15, 15, "liftgate", 1, 800])
    ws_ord.append(["ORD_104", "LOC_06", "LOC_04", 600.0, 5.0, 4, 40, "09:00", "13:00", "11:00", "17:30", 15, 20, "", 1, 750])
    ws_ord.append(["ORD_105", "DEP_SEA", "LOC_07", 80.0, 0.8, 1, 8, "08:00", "12:00", "10:00", "17:00", 10, 10, "", 1, 500])

    # 5. OrderItems (khớp tổng weight_kg và volume_m3 từng đơn)
    ws_it = wb.create_sheet("OrderItems")
    ws_it.append(["order_id", "sku", "description", "quantity", "unit_weight_kg", "unit_volume_m3", "handling_flags"])
    ws_it.append(["ORD_101", "SKU-A1", "Fresh produce crates", 10, 12.0, 0.12, "perishable"])
    ws_it.append(["ORD_102", "SKU-B1", "Retail displays", 25, 10.0, 0.10, "fragile"])
    ws_it.append(["ORD_103", "SKU-C1", "Industrial valves", 20, 20.0, 0.20, "heavy"])
    ws_it.append(["ORD_104", "SKU-D1", "Palletized beverage", 40, 15.0, 0.125, ""])
    ws_it.append(["ORD_105", "SKU-E1", "Dry goods", 8, 10.0, 0.10, ""])

    # 6. Rules
    ws_rul = wb.create_sheet("Rules")
    ws_rul.append(["key", "value"])
    ws_rul.append(["reopt_interval_min", "15"])
    ws_rul.append(["freeze_horizon_min", "30"])
    ws_rul.append(["max_changes_per_vehicle_k", "2"])
    ws_rul.append(["late_penalty_per_min", "5.0"])
    ws_rul.append(["stability_penalty", "20.0"])
    ws_rul.append(["auto_approve_delta_pct", "2.0"])

    wb.save(out_path)
    return out_path


if __name__ == "__main__":
    default_out = os.path.join(os.path.dirname(__file__), "..", "app", "vrp", "fixtures", "wa_sample_day.xlsx")
    path = build_wa_sample_xlsx(os.path.abspath(default_out))
    print(f"Generated {path}")
