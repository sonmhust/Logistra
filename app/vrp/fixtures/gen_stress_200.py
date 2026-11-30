"""
Generate wa_stress_200_orders.xlsx
- 18 realistic vehicles (3 depots, 4 types: reefer, 3T box, 8T flatbed, 10T semi)
- 200 PDPTW orders across 50 Greater Seattle locations
- Realistic WA license plates, driver names, vehicle make/model
"""
import random
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment
from pathlib import Path

random.seed(42)

# ── Colour palette ─────────────────────────────────────────────────────────
HDR_FILLS = {
    "Locations":  "1D4ED8",   # blue
    "Depots":     "7C3AED",   # violet
    "Vehicles":   "0F766E",   # teal
    "Orders":     "B45309",   # amber
    "OrderItems": "9A3412",   # orange
    "Rules":      "374151",   # slate
}

def header_style(ws, fill_hex):
    fill = PatternFill("solid", fgColor=fill_hex)
    font = Font(bold=True, color="FFFFFF", size=11)
    for cell in ws[1]:
        cell.fill = fill
        cell.font = font
        cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 20


# ── 3 Depots + 50 customer locations ───────────────────────────────────────
LOCATIONS = [
    # Depots
    ("DEP_SEA", "Seattle Central Depot",   "410",   "S Jackson St",          "Seattle",        "WA", "98104", 47.5991, -122.3282, "depot",    "Main north hub"),
    ("DEP_KEN", "Kent South Distribution", "21210", "68th Ave S",             "Kent",           "WA", "98032", 47.4112, -122.2485, "depot",    "South hub"),
    ("DEP_EVE", "Everett North Hub",        "1600",  "W Marine View Dr",       "Everett",        "WA", "98201", 47.9780, -122.2175, "depot",    "North hub"),

    # Customer locations (50)
    ("LOC_01", "Pike Place Market",          "85",    "Pike St",                "Seattle",        "WA", "98101", 47.6097, -122.3422, "customer", "Downtown"),
    ("LOC_02", "Bellevue Square",            "575",   "Bellevue Way NE",        "Bellevue",       "WA", "98004", 47.6152, -122.2031, "customer", "Eastside"),
    ("LOC_03", "Renton Logistics Center",    "800",   "SW 16th St",             "Renton",         "WA", "98057", 47.4829, -122.2171, "customer", "Renton"),
    ("LOC_04", "Tacoma Port Terminal",       "1",     "Sitcum Plaza",           "Tacoma",         "WA", "98421", 47.2672, -122.4123, "customer", "Port"),
    ("LOC_05", "Redmond Tech Campus",        "15010", "NE 36th St",             "Redmond",        "WA", "98052", 47.6422, -122.1365, "customer", "Redmond"),
    ("LOC_06", "Kent Logistics Park",        "22400", "84th Ave S",             "Kent",           "WA", "98032", 47.3809, -122.2484, "customer", "Kent"),
    ("LOC_07", "Space Needle Plaza",         "400",   "Broad St",               "Seattle",        "WA", "98109", 47.6205, -122.3493, "customer", "Seattle Center"),
    ("LOC_08", "Ballard Commons",            "5701",  "22nd Ave NW",            "Seattle",        "WA", "98107", 47.6703, -122.3849, "customer", "Ballard"),
    ("LOC_09", "University District Hub",    "4500",  "University Way NE",      "Seattle",        "WA", "98105", 47.6615, -122.3131, "customer", "UDistrict"),
    ("LOC_10", "Tukwila Southcenter",        "2800",  "Southcenter Pkwy",       "Tukwila",        "WA", "98188", 47.4586, -122.2581, "customer", "Tukwila"),
    ("LOC_11", "Kirkland Waterfront",        "100",   "Park Ln",                "Kirkland",       "WA", "98033", 47.6765, -122.2060, "customer", "Kirkland"),
    ("LOC_12", "Lynnwood Alderwood",         "3000",  "184th St SW",            "Lynnwood",       "WA", "98037", 47.8315, -122.2712, "customer", "Lynnwood"),
    ("LOC_13", "Everett Boeing Hub",         "3003",  "W Casino Rd",            "Everett",        "WA", "98204", 47.9218, -122.2735, "customer", "Everett"),
    ("LOC_14", "Federal Way Center",         "1928",  "S Commons",              "Federal Way",    "WA", "98003", 47.3147, -122.3125, "customer", "Federal Way"),
    ("LOC_15", "Auburn Outlet",              "1101",  "Outlet Collection Way",  "Auburn",         "WA", "98001", 47.2966, -122.2435, "customer", "Auburn"),
    ("LOC_16", "Issaquah Commons",           "775",   "NW Gilman Blvd",         "Issaquah",       "WA", "98027", 47.5393, -122.0496, "customer", "Issaquah"),
    ("LOC_17", "Bothell Canyon Park",        "22833", "Bothell Everett Hwy",    "Bothell",        "WA", "98021", 47.7916, -122.2143, "customer", "Bothell"),
    ("LOC_18", "Burien Town Square",         "480",   "SW 152nd St",            "Burien",         "WA", "98166", 47.4671, -122.3396, "customer", "Burien"),
    ("LOC_19", "Mercer Island Center",       "2750",  "77th Ave SE",            "Mercer Island",  "WA", "98040", 47.5861, -122.2367, "customer", "Mercer Island"),
    ("LOC_20", "Shoreline Aurora Hub",       "17500", "Aurora Ave N",           "Shoreline",      "WA", "98133", 47.7559, -122.3457, "customer", "Shoreline"),
    ("LOC_21", "SeaTac Cargo Terminal",      "17801", "International Blvd",     "SeaTac",         "WA", "98158", 47.4435, -122.2961, "customer", "SeaTac"),
    ("LOC_22", "Woodinville Wine Hub",       "14111", "NE 145th St",            "Woodinville",    "WA", "98072", 47.7347, -122.1512, "customer", "Woodinville"),
    ("LOC_23", "Edmonds Ferry Dock",         "100",   "Railroad Ave",           "Edmonds",        "WA", "98020", 47.8108, -122.3834, "customer", "Edmonds"),
    ("LOC_24", "Puyallup Fairgrounds",       "110",   "9th Ave SW",             "Puyallup",       "WA", "98371", 47.1837, -122.2952, "customer", "Puyallup"),
    ("LOC_25", "Fife Freight Yard",          "5200",  "20th St E",              "Fife",           "WA", "98424", 47.2392, -122.3578, "customer", "Fife"),
    ("LOC_26", "Sumner Industrial Park",     "13600", "24th St E",              "Sumner",         "WA", "98390", 47.2327, -122.2449, "customer", "Sumner"),
    ("LOC_27", "Sammamish Town Center",      "22800", "SE 8th St",              "Sammamish",      "WA", "98074", 47.6027, -122.0358, "customer", "Sammamish"),
    ("LOC_28", "Mukilteo Waterfront",        "609",   "Front St",               "Mukilteo",       "WA", "98275", 47.9486, -122.3037, "customer", "Mukilteo"),
    ("LOC_29", "Marysville Hub",             "9700",  "State Ave",              "Marysville",     "WA", "98270", 48.0518, -122.1736, "customer", "Marysville"),
    ("LOC_30", "Mill Creek Center",          "15727", "Mill Creek Town Center", "Mill Creek",     "WA", "98012", 47.8606, -122.2057, "customer", "Mill Creek"),
    ("LOC_31", "Bellevue DT Office",         "929",   "108th Ave NE",           "Bellevue",       "WA", "98004", 47.6162, -122.2015, "customer", "Bellevue DT"),
    ("LOC_32", "South Renton Warehouse",     "600",   "Monster Rd SW",          "Renton",         "WA", "98057", 47.4668, -122.2277, "customer", "S Renton"),
    ("LOC_33", "Capitol Hill Store",         "1621",  "12th Ave",               "Seattle",        "WA", "98122", 47.6151, -122.3139, "customer", "Capitol Hill"),
    ("LOC_34", "Fremont Depot",              "3500",  "Phinney Ave N",          "Seattle",        "WA", "98103", 47.6557, -122.3516, "customer", "Fremont"),
    ("LOC_35", "Georgetown Industrial",      "6700",  "East Marginal Way S",    "Seattle",        "WA", "98108", 47.5438, -122.3236, "customer", "Georgetown"),
    ("LOC_36", "SODO Freight Terminal",      "1000",  "1st Ave S",              "Seattle",        "WA", "98134", 47.5826, -122.3357, "customer", "SODO"),
    ("LOC_37", "Rainier Valley Hub",         "2821",  "Rainier Ave S",          "Seattle",        "WA", "98144", 47.5720, -122.2908, "customer", "Rainier"),
    ("LOC_38", "White Center Store",         "9820",  "15th Ave SW",            "Seattle",        "WA", "98146", 47.5106, -122.3528, "customer", "White Center"),
    ("LOC_39", "Des Moines Marina",          "22307", "Dock Ave S",             "Des Moines",     "WA", "98198", 47.3985, -122.3261, "customer", "Des Moines"),
    ("LOC_40", "Normandy Park Hub",          "19740", "1st Ave S",              "Normandy Park",  "WA", "98148", 47.4327, -122.3362, "customer", "Normandy Park"),
    ("LOC_41", "Maple Valley Center",        "24100", "SE 264th St",            "Maple Valley",   "WA", "98038", 47.3609, -122.0439, "customer", "Maple Valley"),
    ("LOC_42", "Covington Market",           "26700", "185th Ave SE",           "Covington",      "WA", "98042", 47.3607, -122.1138, "customer", "Covington"),
    ("LOC_43", "Black Diamond Store",        "32627", "Railroad Ave",           "Black Diamond",  "WA", "98010", 47.3098, -122.0030, "customer", "Black Diamond"),
    ("LOC_44", "Enumclaw Freight",           "2420",  "Porter St",              "Enumclaw",       "WA", "98022", 47.2015, -121.9918, "customer", "Enumclaw"),
    ("LOC_45", "Bonney Lake Hub",            "9710",  "176th St E",             "Bonney Lake",    "WA", "98391", 47.1771, -122.1699, "customer", "Bonney Lake"),
    ("LOC_46", "Orting Valley Store",        "211",   "Washington Ave N",       "Orting",         "WA", "98360", 47.0968, -122.2168, "customer", "Orting"),
    ("LOC_47", "Duvall Valley Hub",          "15601", "Main St",                "Duvall",         "WA", "98019", 47.7406, -121.9847, "customer", "Duvall"),
    ("LOC_48", "Carnation Store",            "31916", "E Entwhistle Rd",        "Carnation",      "WA", "98014", 47.6534, -121.9152, "customer", "Carnation"),
    ("LOC_49", "North Bend Outlet",          "461",   "South Fork Ave",         "North Bend",     "WA", "98045", 47.4921, -121.7861, "customer", "North Bend"),
    ("LOC_50", "Snoqualmie Premium",         "7809",  "Center Blvd SE",         "Snoqualmie",     "WA", "98065", 47.5301, -121.8305, "customer", "Snoqualmie"),
]

LOC_IDS = [l[0] for l in LOCATIONS]
CUST_IDS = [l[0] for l in LOCATIONS if l[9] == "customer"]
DEPOT_IDS = [l[0] for l in LOCATIONS if l[9] == "depot"]


# ── 18 Vehicles: realistic names, WA plates, 4 types across 3 depots ──────
#   WA plates format: ABC-1234
def wa_plate(prefix, num):
    return f"{prefix}{num:04d}"

VEHICLES = [
    # --- Reefer / Refrigerated vans (Isuzu NPR, 1.5T) ---
    ("V_RF_01", "Isuzu NPR Reefer #1",    wa_plate("WA-RF", 1101), "D1", 1500,  9.0,  6, 300, "reefer,liftgate",        "07:00","19:30", 110, 1.30, 40, 420),
    ("V_RF_02", "Isuzu NPR Reefer #2",    wa_plate("WA-RF", 1102), "D1", 1500,  9.0,  6, 300, "reefer,liftgate",        "07:00","19:30", 110, 1.30, 40, 420),
    ("V_RF_03", "Isuzu NPR Reefer #3",    wa_plate("WA-RF", 2201), "D2", 1500,  9.0,  6, 300, "reefer,liftgate",        "07:00","19:30", 110, 1.30, 40, 420),
    ("V_RF_04", "Isuzu NPR Reefer #4",    wa_plate("WA-RF", 2202), "D2", 1500,  9.0,  6, 300, "reefer,liftgate",        "07:30","19:30", 110, 1.30, 40, 420),
    ("V_RF_05", "Isuzu NPR Reefer #5",    wa_plate("WA-RF", 3301), "D3", 1500,  9.0,  6, 300, "reefer,liftgate",        "07:00","19:00", 110, 1.30, 40, 400),

    # --- Box trucks 3T (Ford F-650 Box) ---
    ("V_3T_01", "Ford F-650 Box #1",      wa_plate("WA-3T", 1101), "D1", 3500, 18.0, 12, 600, "liftgate,high_roof",     "07:00","19:30", 145, 1.50, 45, 450),
    ("V_3T_02", "Ford F-650 Box #2",      wa_plate("WA-3T", 1102), "D1", 3500, 18.0, 12, 600, "liftgate,high_roof",     "07:00","19:30", 145, 1.50, 45, 450),
    ("V_3T_03", "Ford F-650 Box #3",      wa_plate("WA-3T", 2201), "D2", 3500, 18.0, 12, 600, "liftgate,high_roof",     "07:00","19:30", 145, 1.50, 45, 450),
    ("V_3T_04", "Ford F-650 Box #4",      wa_plate("WA-3T", 2202), "D2", 3500, 18.0, 12, 600, "liftgate,high_roof",     "07:30","20:00", 145, 1.50, 45, 450),
    ("V_3T_05", "Ford F-650 Box #5",      wa_plate("WA-3T", 3301), "D3", 3500, 18.0, 12, 600, "liftgate,high_roof",     "06:30","19:00", 145, 1.50, 45, 430),

    # --- Flatbed 8T (Freightliner M2) ---
    ("V_8T_01", "Freightliner M2 Flat #1",wa_plate("WA-8T", 1101), "D1", 8000, 40.0, 24,1200, "hazmat,high_roof",       "07:00","20:00", 210, 1.90, 55, 520),
    ("V_8T_02", "Freightliner M2 Flat #2",wa_plate("WA-8T", 1102), "D1", 8000, 40.0, 24,1200, "hazmat,high_roof",       "07:00","20:00", 210, 1.90, 55, 520),
    ("V_8T_03", "Freightliner M2 Flat #3",wa_plate("WA-8T", 2201), "D2", 8000, 40.0, 24,1200, "hazmat,high_roof",       "07:00","20:00", 210, 1.90, 55, 520),
    ("V_8T_04", "Freightliner M2 Flat #4",wa_plate("WA-8T", 3301), "D3", 8000, 40.0, 24,1200, "hazmat,high_roof",       "06:30","19:30", 210, 1.90, 55, 500),

    # --- Semi 10T (Kenworth T680 Semi) ---
    ("V_SM_01", "Kenworth T680 Semi #1",  wa_plate("WA-SM", 1101), "D1",18000, 86.0, 44,2200, "hazmat,reefer,liftgate", "06:00","21:00", 320, 2.20, 70, 650),
    ("V_SM_02", "Kenworth T680 Semi #2",  wa_plate("WA-SM", 1102), "D1",18000, 86.0, 44,2200, "hazmat,reefer,liftgate", "06:00","21:00", 320, 2.20, 70, 650),
    ("V_SM_03", "Kenworth T680 Semi #3",  wa_plate("WA-SM", 2201), "D2",18000, 86.0, 44,2200, "hazmat,reefer,liftgate", "06:00","21:00", 320, 2.20, 70, 650),
    ("V_SM_04", "Kenworth T680 Semi #4",  wa_plate("WA-SM", 3301), "D3",18000, 86.0, 44,2200, "hazmat,reefer,liftgate", "06:30","20:30", 320, 2.20, 70, 630),
]


# ── Order generation helpers ────────────────────────────────────────────────
FEATURES_OPTIONS = [
    None, None, None, None,          # ~44% standard
    "liftgate", "liftgate",          # ~22% liftgate
    "reefer", "reefer",              # ~22% reefer
    "hazmat",                        # ~6% hazmat
    "high_roof",                     # ~6% high_roof
]

SKU_TEMPLATES = [
    ("Frozen Seafood Pallet",   "reefer",   220, 1.20),
    ("Electronics Shipment",    "high_roof", 85,  0.60),
    ("Industrial Chemicals",    "hazmat",   650,  3.80),
    ("Retail Merchandise Box",  None,        50,  0.35),
    ("Furniture Set",           "liftgate", 180,  1.80),
    ("Medical Supplies",        "reefer",   120,  0.70),
    ("Auto Parts Pallet",       "liftgate", 320,  2.10),
    ("Construction Material",   "hazmat",   900,  5.50),
    ("Fresh Produce Crate",     "reefer",   280,  1.60),
    ("Office Equipment",        None,        90,  0.55),
    ("Beverage Pallet",         "liftgate", 450,  2.50),
    ("Textile Bales",           None,       150,  1.20),
    ("Perishable Dairy",        "reefer",   195,  1.10),
    ("Machinery Parts",         "hazmat",   750,  4.20),
    ("General Freight",         None,       110,  0.80),
]

def gen_tw(base_h, base_m, window_h, latest_h=20):
    """Generate realistic pickup or delivery time window."""
    start_m = base_h * 60 + base_m
    end_m   = start_m + window_h * 60
    end_m   = min(end_m, latest_h * 60)
    if end_m - start_m < 60:
        end_m = start_m + 60
    sh, sm = divmod(start_m, 60)
    eh, em = divmod(end_m,   60)
    return f"{sh:02d}:{sm:02d}", f"{eh:02d}:{em:02d}"

def gen_order(idx, cust_ids):
    oid = f"ORD_{idx:03d}"

    # pick & delivery location — always different
    pickup_loc   = random.choice(cust_ids + ["DEP_SEA", "DEP_KEN", "DEP_EVE"])
    delivery_loc = random.choice([c for c in cust_ids if c != pickup_loc])

    # cargo template
    tpl = random.choice(SKU_TEMPLATES)
    name, feat, base_w, base_v = tpl
    weight = round(base_w * random.uniform(0.6, 1.5))
    volume = round(base_v * random.uniform(0.7, 1.4), 2)
    pallets = max(1, round(weight / 300))
    units   = max(1, round(weight / 18))

    # time windows (spread across 07:00–19:00 day)
    p_base_h = random.randint(7, 15)
    p_base_m = random.choice([0, 15, 30, 45])
    p_window  = random.choice([2, 2, 3, 3, 4])
    ptw_s, ptw_e = gen_tw(p_base_h, p_base_m, p_window, latest_h=19)

    d_base_h = p_base_h + random.randint(0, 2)
    d_base_m = random.choice([0, 15, 30, 45])
    d_window  = random.choice([2, 3, 3, 4, 5])
    dtw_s, dtw_e = gen_tw(d_base_h, d_base_m, d_window, latest_h=20)

    svc_p = random.choice([5, 6, 7, 8, 10])
    svc_d = random.choice([5, 6, 8, 10, 12])

    priority = random.choices([1, 2, 3], weights=[50, 35, 15])[0]
    penalty  = {1: 750, 2: 900, 3: 1050}[priority]

    return (oid, pickup_loc, delivery_loc,
            weight, volume, pallets, units,
            ptw_s, ptw_e, dtw_s, dtw_e,
            svc_p, svc_d,
            feat, priority, penalty)

def gen_order_item(order_row):
    oid = order_row[0]
    weight, volume = order_row[3], order_row[4]
    feat = order_row[13]
    tpl = next((t for t in SKU_TEMPLATES if t[1] == feat), SKU_TEMPLATES[-1])
    desc = tpl[0]
    return (oid, f"SKU-{oid}", desc, 1, weight, volume, feat or None)


# ── Build workbook ─────────────────────────────────────────────────────────
def build_wb():
    wb = openpyxl.Workbook()
    wb.remove(wb.active)   # remove default sheet

    # 1. Locations
    ws = wb.create_sheet("Locations")
    ws.append(["location_id","name","house_number","street","city","state","zip_code","lat","lon","location_type","notes"])
    for loc in LOCATIONS:
        ws.append(list(loc))
    header_style(ws, HDR_FILLS["Locations"])
    ws.column_dimensions["A"].width = 14
    ws.column_dimensions["B"].width = 30
    ws.column_dimensions["D"].width = 28

    # 2. Depots
    ws2 = wb.create_sheet("Depots")
    ws2.append(["depot_id","location_id","name","open_time","close_time"])
    ws2.append(["D1","DEP_SEA","Seattle Hub","06:00","22:00"])
    ws2.append(["D2","DEP_KEN","Kent Hub","06:00","22:00"])
    ws2.append(["D3","DEP_EVE","Everett Hub","05:30","22:00"])
    header_style(ws2, HDR_FILLS["Depots"])
    ws2.column_dimensions["C"].width = 20

    # 3. Vehicles
    ws3 = wb.create_sheet("Vehicles")
    ws3.append(["vehicle_id","vehicle_name","license_plate","depot_id",
                "cap_weight_kg","cap_volume_m3","cap_pallets","cap_units",
                "features","shift_start","shift_end",
                "fixed_cost","cost_per_km","cost_per_hour","max_distance_km"])
    for v in VEHICLES:
        ws3.append(list(v))
    header_style(ws3, HDR_FILLS["Vehicles"])
    ws3.column_dimensions["A"].width = 12
    ws3.column_dimensions["B"].width = 30
    ws3.column_dimensions["C"].width = 14
    ws3.column_dimensions["I"].width = 24

    # 4. Orders
    ws4 = wb.create_sheet("Orders")
    ws4.append(["order_id","pickup_location_id","delivery_location_id",
                "weight_kg","volume_m3","pallets","units",
                "pickup_tw_start","pickup_tw_end","delivery_tw_start","delivery_tw_end",
                "service_pickup_min","service_delivery_min",
                "required_features","priority","penalty_unserved"])
    orders = []
    for i in range(1, 201):
        row = gen_order(i, CUST_IDS)
        orders.append(row)
        ws4.append(list(row))
    header_style(ws4, HDR_FILLS["Orders"])
    ws4.column_dimensions["A"].width = 10

    # 5. OrderItems
    ws5 = wb.create_sheet("OrderItems")
    ws5.append(["order_id","sku","description","quantity","unit_weight_kg","unit_volume_m3","handling_flags"])
    for o in orders:
        ws5.append(list(gen_order_item(o)))
    header_style(ws5, HDR_FILLS["OrderItems"])
    ws5.column_dimensions["C"].width = 28

    # 6. Rules
    ws6 = wb.create_sheet("Rules")
    ws6.append(["key","value"])
    ws6.append(["reopt_interval_min", "15"])
    ws6.append(["freeze_horizon_min", "30"])
    header_style(ws6, HDR_FILLS["Rules"])

    return wb


if __name__ == "__main__":
    out = Path(__file__).parent / "wa_stress_200_orders.xlsx"
    wb = build_wb()
    wb.save(out)
    print(f"Saved {out}  ({out.stat().st_size/1024:.1f} KB)")
    print(f"Sheets: {wb.sheetnames}")
    orders_ws = wb["Orders"]
    print(f"Orders: {orders_ws.max_row - 1}")
    veh_ws = wb["Vehicles"]
    print(f"Vehicles: {veh_ws.max_row - 1}")
    loc_ws = wb["Locations"]
    print(f"Locations: {loc_ws.max_row - 1}")
