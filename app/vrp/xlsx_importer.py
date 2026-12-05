from __future__ import annotations

import datetime as dt
import io
import math
import re
from collections import defaultdict
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from openpyxl import load_workbook

from app.vrp.schemas import (
    DepotRow,
    LocationRow,
    OrderItemRow,
    OrderRow,
    RulesConfig,
    ValidationIssue,
    ValidationSeverity,
    VehicleRow,
    WorkbookImportResult,
)

REQUIRED_SHEETS: Dict[str, Tuple[str, ...]] = {
    "Locations": ("location_id", "street", "city", "state", "zip_code"),
    "Depots": ("depot_id", "location_id", "open_time", "close_time"),
    "Orders": (
        "order_id",
        "pickup_location_id",
        "delivery_location_id",
        "weight_kg",
        "volume_m3",
        "pickup_tw_start",
        "pickup_tw_end",
        "delivery_tw_start",
        "delivery_tw_end",
    ),
    "OrderItems": (
        "order_id",
        "sku",
        "quantity",
        "unit_weight_kg",
        "unit_volume_m3",
    ),
    "Rules": ("key", "value"),
}

OPTIONAL_VEHICLE_COLS: Tuple[str, ...] = (
    "vehicle_id",
    "license_plate",
    "depot_id",
    "cap_weight_kg",
    "cap_volume_m3",
    "shift_start",
    "shift_end",
)

_TIME_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$")


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, float) and math.isnan(val):
        return ""
    if isinstance(val, (int,)) or (isinstance(val, float) and val.is_integer()):
        # Tránh "98105.0" cho ZIP hoặc house_number dạng số trong Excel
        return str(int(val))
    return str(val).strip()


def _parse_optional_float(val: Any) -> Tuple[Optional[float], bool]:
    if val is None or (isinstance(val, str) and not val.strip()):
        return None, True
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return None, False
        return f, True
    except (TypeError, ValueError):
        return None, False


def _parse_float(val: Any, default: Optional[float] = None) -> Tuple[float, bool]:
    f, ok = _parse_optional_float(val)
    if not ok:
        return 0.0, False
    if f is None:
        if default is not None:
            return default, True
        return 0.0, False
    return f, True


def _parse_int(val: Any, default: Optional[int] = None) -> Tuple[int, bool]:
    f, ok = _parse_optional_float(val)
    if not ok:
        return 0, False
    if f is None:
        if default is not None:
            return default, True
        return 0, False
    return int(round(f)), True


def _parse_tags(val: Any) -> List[str]:
    s = _clean_str(val)
    if not s:
        return []
    parts = re.split(r"[,;|]+", s)
    return [p.strip().lower() for p in parts if p.strip()]


def parse_time_to_seconds(val: Any) -> Tuple[int, str, bool]:
    """Parse HH:MM[:SS], datetime.time, datetime.datetime, or Excel day fraction to seconds."""
    if val is None or (isinstance(val, str) and not val.strip()):
        return 0, "", False
    if isinstance(val, dt.datetime):
        sec = val.hour * 3600 + val.minute * 60 + val.second
        return sec, val.strftime("%H:%M:%S"), True
    if isinstance(val, dt.time):
        sec = val.hour * 3600 + val.minute * 60 + val.second
        return sec, val.strftime("%H:%M:%S"), True
    if isinstance(val, (int, float)):
        if 0.0 <= float(val) <= 2.0:
            sec = int(round(float(val) * 86400.0))
            hh, rem = divmod(sec, 3600)
            mm, _ = divmod(rem, 60)
            return sec, f"{hh:02d}:{mm:02d}", True
        return 0, str(val), False
    s = str(val).strip()
    m = _TIME_RE.match(s)
    if m:
        hh = int(m.group(1))
        mm = int(m.group(2))
        ss = int(m.group(3) or 0)
        if 0 <= mm < 60 and 0 <= ss < 60 and 0 <= hh <= 48:
            return hh * 3600 + mm * 60 + ss, s, True
        return 0, s, False
    # ISO datetime string fallback
    try:
        parsed = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        sec = parsed.hour * 3600 + parsed.minute * 60 + parsed.second
        return sec, parsed.strftime("%H:%M:%S"), True
    except ValueError:
        return 0, s, False


def _read_sheet_rows(
    wb,
    sheet_name: str,
    required_cols: Sequence[str],
    issues: List[ValidationIssue],
) -> Tuple[Optional[Dict[str, int]], List[Tuple[int, List[Any]]]]:
    if sheet_name not in wb.sheetnames:
        issues.append(
            ValidationIssue(
                sheet=sheet_name,
                error_code="MISSING_SHEET",
                message=f"Thiếu sheet bắt buộc '{sheet_name}'.",
            )
        )
        return None, []

    ws = wb[sheet_name]
    if ws.merged_cells.ranges:
        coords = ", ".join(str(rng) for rng in ws.merged_cells.ranges)
        issues.append(
            ValidationIssue(
                sheet=sheet_name,
                error_code="MERGED_CELLS_NOT_ALLOWED",
                message=f"Sheet '{sheet_name}' chứa ô gộp không hợp lệ: {coords}.",
            )
        )

    rows_iter = ws.iter_rows(values_only=True)
    header_row = next(rows_iter, None)
    if header_row is None:
        issues.append(
            ValidationIssue(
                sheet=sheet_name,
                row=1,
                error_code="EMPTY_SHEET",
                message=f"Sheet '{sheet_name}' không có dòng tiêu đề.",
            )
        )
        return None, []

    col_map: Dict[str, int] = {}
    for idx, cell_val in enumerate(header_row):
        name = _clean_str(cell_val).lower()
        if name:
            if name in col_map:
                issues.append(
                    ValidationIssue(
                        sheet=sheet_name,
                        row=1,
                        column=name,
                        error_code="DUPLICATE_HEADER",
                        message=f"Cột tiêu đề '{name}' bị lặp lại.",
                    )
                )
            else:
                col_map[name] = idx

    missing_cols = [c for c in required_cols if c not in col_map]
    if missing_cols:
        issues.append(
            ValidationIssue(
                sheet=sheet_name,
                row=1,
                column=",".join(missing_cols),
                error_code="MISSING_COLUMNS",
                message=f"Sheet '{sheet_name}' thiếu cột bắt buộc: {', '.join(missing_cols)}.",
            )
        )
        return None, []

    data_rows: List[Tuple[int, List[Any]]] = []
    for row_idx, row_vals in enumerate(rows_iter, start=2):
        vals = list(row_vals)
        if all(_clean_str(v) == "" for v in vals):
            continue
        data_rows.append((row_idx, vals))
    return col_map, data_rows


def _cell(row: List[Any], col_map: Dict[str, int], col: str) -> Any:
    idx = col_map.get(col)
    if idx is None or idx >= len(row):
        return None
    return row[idx]


def import_vrp_workbook(
    source: Union[bytes, io.BytesIO, str],
    *,
    require_order_items: bool = True,
    tolerance: float = 1e-3,
) -> WorkbookImportResult:
    """Parse and cross-validate a 6-sheet Phase 6.1 PDPTW Excel workbook."""
    issues: List[ValidationIssue] = []

    if isinstance(source, bytes):
        stream: Any = io.BytesIO(source)
    else:
        stream = source

    try:
        wb = load_workbook(stream, data_only=True)
    except Exception as exc:
        return WorkbookImportResult(
            ok=False,
            issues=[
                ValidationIssue(
                    sheet="Workbook",
                    error_code="INVALID_XLSX",
                    message=f"Không thể đọc file XLSX: {exc}",
                )
            ],
        )

    parsed_sheets: Dict[str, Tuple[Dict[str, int], List[Tuple[int, List[Any]]]]] = {}
    for sheet_name, req_cols in REQUIRED_SHEETS.items():
        col_map, data_rows = _read_sheet_rows(wb, sheet_name, req_cols, issues)
        if col_map is not None:
            parsed_sheets[sheet_name] = (col_map, data_rows)

    # Vehicles đã được tách riêng sang Import Trucks (Fleet Catalog); chỉ đọc nếu file cũ còn đính kèm
    if "Vehicles" in wb.sheetnames:
        v_cmap, v_rows = _read_sheet_rows(wb, "Vehicles", OPTIONAL_VEHICLE_COLS, issues)
        if v_cmap is not None:
            parsed_sheets["Vehicles"] = (v_cmap, v_rows)

    locations: List[LocationRow] = []
    loc_ids = set()
    if "Locations" in parsed_sheets:
        cmap, rows = parsed_sheets["Locations"]
        for r_idx, row in rows:
            lid = _clean_str(_cell(row, cmap, "location_id"))
            if not lid:
                issues.append(ValidationIssue(sheet="Locations", row=r_idx, column="location_id", error_code="MISSING_REQUIRED", message="Thiếu location_id."))
                continue
            if lid in loc_ids:
                issues.append(ValidationIssue(sheet="Locations", row=r_idx, column="location_id", error_code="DUPLICATE_PRIMARY_KEY", message=f"Trùng location_id '{lid}'."))
                continue
            lat_val, lat_ok = _parse_optional_float(_cell(row, cmap, "lat"))
            lon_val, lon_ok = _parse_optional_float(_cell(row, cmap, "lon"))
            if not lat_ok or not lon_ok or (lat_val is None) != (lon_val is None):
                issues.append(ValidationIssue(sheet="Locations", row=r_idx, column="lat,lon", error_code="INVALID_COORDS", message="Cặp tọa độ lat/lon không hợp lệ hoặc chỉ có 1 vế."))
                continue
            loc_ids.add(lid)
            locations.append(
                LocationRow(
                    location_id=lid,
                    name=_clean_str(_cell(row, cmap, "name")),
                    house_number=_clean_str(_cell(row, cmap, "house_number")),
                    street=_clean_str(_cell(row, cmap, "street")),
                    city=_clean_str(_cell(row, cmap, "city")),
                    state=_clean_str(_cell(row, cmap, "state")) or "WA",
                    zip_code=_clean_str(_cell(row, cmap, "zip_code")),
                    lat=lat_val,
                    lon=lon_val,
                    location_type=_clean_str(_cell(row, cmap, "location_type")) or "customer",
                    notes=_clean_str(_cell(row, cmap, "notes")),
                )
            )

    depots: List[DepotRow] = []
    depot_ids = set()
    if "Depots" in parsed_sheets:
        cmap, rows = parsed_sheets["Depots"]
        for r_idx, row in rows:
            did = _clean_str(_cell(row, cmap, "depot_id"))
            lid = _clean_str(_cell(row, cmap, "location_id"))
            if not did:
                issues.append(ValidationIssue(sheet="Depots", row=r_idx, column="depot_id", error_code="MISSING_REQUIRED", message="Thiếu depot_id."))
                continue
            if did in depot_ids:
                issues.append(ValidationIssue(sheet="Depots", row=r_idx, column="depot_id", error_code="DUPLICATE_PRIMARY_KEY", message=f"Trùng depot_id '{did}'."))
                continue
            if lid not in loc_ids:
                issues.append(ValidationIssue(sheet="Depots", row=r_idx, column="location_id", error_code="MISSING_FOREIGN_KEY", message=f"Depot '{did}' tham chiếu location_id '{lid}' không tồn tại trong Locations."))
            open_s, open_str, open_ok = parse_time_to_seconds(_cell(row, cmap, "open_time"))
            close_s, close_str, close_ok = parse_time_to_seconds(_cell(row, cmap, "close_time"))
            if not open_ok or not close_ok or close_s <= open_s:
                issues.append(ValidationIssue(sheet="Depots", row=r_idx, column="open_time,close_time", error_code="INVALID_TIME_WINDOW", message=f"Giờ mở/đóng kho '{did}' không hợp lệ."))
            depot_ids.add(did)
            depots.append(
                DepotRow(
                    depot_id=did,
                    location_id=lid,
                    name=_clean_str(_cell(row, cmap, "name")),
                    open_time=open_str,
                    close_time=close_str,
                    open_time_s=open_s,
                    close_time_s=close_s,
                )
            )

    vehicles: List[VehicleRow] = []
    vehicle_ids = set()
    if "Vehicles" in parsed_sheets:
        cmap, rows = parsed_sheets["Vehicles"]
        for r_idx, row in rows:
            vid = _clean_str(_cell(row, cmap, "vehicle_id"))
            plate = _clean_str(_cell(row, cmap, "license_plate"))
            did = _clean_str(_cell(row, cmap, "depot_id"))
            if not vid or not plate:
                issues.append(ValidationIssue(sheet="Vehicles", row=r_idx, column="vehicle_id,license_plate", error_code="MISSING_REQUIRED", message="Thiếu vehicle_id hoặc license_plate."))
                continue
            if vid in vehicle_ids:
                issues.append(ValidationIssue(sheet="Vehicles", row=r_idx, column="vehicle_id", error_code="DUPLICATE_PRIMARY_KEY", message=f"Trùng vehicle_id '{vid}'."))
                continue
            if did not in depot_ids:
                issues.append(ValidationIssue(sheet="Vehicles", row=r_idx, column="depot_id", error_code="MISSING_FOREIGN_KEY", message=f"Xe '{vid}' tham chiếu depot_id '{did}' không tồn tại trong Depots."))
            w_cap, w_ok = _parse_float(_cell(row, cmap, "cap_weight_kg"))
            v_cap, v_ok = _parse_float(_cell(row, cmap, "cap_volume_m3"))
            pal_cap, pal_ok = _parse_float(_cell(row, cmap, "cap_pallets"), 0.0)
            unit_cap, unit_ok = _parse_float(_cell(row, cmap, "cap_units"), 0.0)
            if not (w_ok and v_ok and pal_ok and unit_ok) or w_cap <= 0 or v_cap <= 0 or pal_cap < 0 or unit_cap < 0:
                issues.append(ValidationIssue(sheet="Vehicles", row=r_idx, column="cap_weight_kg,cap_volume_m3", error_code="INVALID_CAPACITY", message=f"Sức chứa xe '{vid}' không hợp lệ."))
            sh_s, sh_s_str, s1_ok = parse_time_to_seconds(_cell(row, cmap, "shift_start"))
            sh_e, sh_e_str, s2_ok = parse_time_to_seconds(_cell(row, cmap, "shift_end"))
            if not s1_ok or not s2_ok or sh_e <= sh_s:
                issues.append(ValidationIssue(sheet="Vehicles", row=r_idx, column="shift_start,shift_end", error_code="INVALID_TIME_WINDOW", message=f"Ca làm việc xe '{vid}' không hợp lệ."))
            fixed_cost, fc_ok = _parse_float(_cell(row, cmap, "fixed_cost"), 100.0)
            cost_km, ck_ok = _parse_float(_cell(row, cmap, "cost_per_km"), 1.2)
            cost_hr, ch_ok = _parse_float(_cell(row, cmap, "cost_per_hour"), 35.0)
            max_dist, md_ok = _parse_optional_float(_cell(row, cmap, "max_distance_km"))
            if not (fc_ok and ck_ok and ch_ok and md_ok):
                issues.append(ValidationIssue(sheet="Vehicles", row=r_idx, column="fixed_cost,cost_per_km", error_code="INVALID_NUMBER", message=f"Chi phí xe '{vid}' không hợp lệ."))
            h_m, _ = _parse_optional_float(_cell(row, cmap, "height_m"))
            l_m, _ = _parse_optional_float(_cell(row, cmap, "length_m"))
            emp_kg, _ = _parse_optional_float(_cell(row, cmap, "empty_weight_kg"))
            gross_kg, _ = _parse_optional_float(_cell(row, cmap, "max_gross_weight_kg"))
            ax_val, ax_ok = _parse_int(_cell(row, cmap, "axles"), 0)
            axles_opt = ax_val if (ax_ok and ax_val >= 2) else None
            efuel, _ = _parse_optional_float(_cell(row, cmap, "empty_fuel_l_per_km"))
            lfuel, _ = _parse_optional_float(_cell(row, cmap, "load_fuel_l_per_ton_km"))
            reefer_hr, _ = _parse_float(_cell(row, cmap, "reefer_cost_per_hour"), 0.0)
            allow_tolls_raw = _clean_str(_cell(row, cmap, "allow_tolls")).lower()
            allow_tolls = allow_tolls_raw not in ("0", "false", "no", "off")
            vehicle_ids.add(vid)
            vehicles.append(
                VehicleRow(
                    vehicle_id=vid,
                    license_plate=plate,
                    depot_id=did,
                    cap_weight_kg=w_cap,
                    cap_volume_m3=v_cap,
                    cap_pallets=pal_cap,
                    cap_units=unit_cap,
                    features=_parse_tags(_cell(row, cmap, "features")),
                    shift_start=sh_s_str,
                    shift_end=sh_e_str,
                    shift_start_s=sh_s,
                    shift_end_s=sh_e,
                    fixed_cost=fixed_cost,
                    cost_per_km=cost_km,
                    cost_per_hour=cost_hr,
                    max_distance_km=max_dist,
                    height_m=h_m,
                    length_m=l_m,
                    empty_weight_kg=emp_kg,
                    max_gross_weight_kg=gross_kg,
                    axles=axles_opt,
                    empty_fuel_l_per_km=efuel,
                    load_fuel_l_per_ton_km=lfuel,
                    reefer_cost_per_hour=reefer_hr,
                    allow_tolls=allow_tolls,
                )
            )

    orders: List[OrderRow] = []
    order_map: Dict[str, OrderRow] = {}
    if "Orders" in parsed_sheets:
        cmap, rows = parsed_sheets["Orders"]
        for r_idx, row in rows:
            oid = _clean_str(_cell(row, cmap, "order_id"))
            p_loc = _clean_str(_cell(row, cmap, "pickup_location_id"))
            d_loc = _clean_str(_cell(row, cmap, "delivery_location_id"))
            if not oid:
                issues.append(ValidationIssue(sheet="Orders", row=r_idx, column="order_id", error_code="MISSING_REQUIRED", message="Thiếu order_id."))
                continue
            if oid in order_map:
                issues.append(ValidationIssue(sheet="Orders", row=r_idx, column="order_id", error_code="DUPLICATE_PRIMARY_KEY", message=f"Trùng order_id '{oid}'."))
                continue
            if p_loc not in loc_ids:
                issues.append(ValidationIssue(sheet="Orders", row=r_idx, column="pickup_location_id", error_code="MISSING_FOREIGN_KEY", message=f"Đơn '{oid}' tham chiếu pickup_location_id '{p_loc}' không tồn tại."))
            if d_loc not in loc_ids:
                issues.append(ValidationIssue(sheet="Orders", row=r_idx, column="delivery_location_id", error_code="MISSING_FOREIGN_KEY", message=f"Đơn '{oid}' tham chiếu delivery_location_id '{d_loc}' không tồn tại."))

            wt, wt_ok = _parse_float(_cell(row, cmap, "weight_kg"))
            vol, vol_ok = _parse_float(_cell(row, cmap, "volume_m3"))
            pal, pal_ok = _parse_float(_cell(row, cmap, "pallets"), 0.0)
            units, un_ok = _parse_float(_cell(row, cmap, "units"), 0.0)
            if not (wt_ok and vol_ok and pal_ok and un_ok) or wt < 0 or vol < 0 or pal < 0 or units < 0:
                issues.append(ValidationIssue(sheet="Orders", row=r_idx, column="weight_kg,volume_m3", error_code="INVALID_LOAD", message=f"Tải trọng đơn '{oid}' không hợp lệ."))

            ps_s, ps_str, ps_ok = parse_time_to_seconds(_cell(row, cmap, "pickup_tw_start"))
            pe_s, pe_str, pe_ok = parse_time_to_seconds(_cell(row, cmap, "pickup_tw_end"))
            ds_s, ds_str, ds_ok = parse_time_to_seconds(_cell(row, cmap, "delivery_tw_start"))
            de_s, de_str, de_ok = parse_time_to_seconds(_cell(row, cmap, "delivery_tw_end"))
            if not (ps_ok and pe_ok) or pe_s < ps_s:
                issues.append(ValidationIssue(sheet="Orders", row=r_idx, column="pickup_tw_start,pickup_tw_end", error_code="INVALID_TIME_WINDOW", message=f"Khung giờ lấy hàng đơn '{oid}' không hợp lệ."))
            if not (ds_ok and de_ok) or de_s < ds_s:
                issues.append(ValidationIssue(sheet="Orders", row=r_idx, column="delivery_tw_start,delivery_tw_end", error_code="INVALID_TIME_WINDOW", message=f"Khung giờ giao hàng đơn '{oid}' không hợp lệ."))
            if ps_ok and de_ok and de_s < ps_s:
                issues.append(ValidationIssue(sheet="Orders", row=r_idx, column="delivery_tw_end", error_code="INFEASIBLE_PRECEDENCE_TW", message=f"Hạn giao hàng của đơn '{oid}' kết thúc trước giờ mở lấy hàng."))

            srv_p, _ = _parse_float(_cell(row, cmap, "service_pickup_min"), 10.0)
            srv_d, _ = _parse_float(_cell(row, cmap, "service_delivery_min"), 10.0)
            prio, _ = _parse_int(_cell(row, cmap, "priority"), 1)
            pen, _ = _parse_float(_cell(row, cmap, "penalty_unserved"), 500.0)
            p_dock, _ = _parse_float(_cell(row, cmap, "pickup_dock_fee_usd"), 0.0)
            d_dock, _ = _parse_float(_cell(row, cmap, "delivery_dock_fee_usd"), 0.0)
            h_fee, _ = _parse_float(_cell(row, cmap, "handling_fee_usd"), 0.0)

            o = OrderRow(
                order_id=oid,
                pickup_location_id=p_loc,
                delivery_location_id=d_loc,
                weight_kg=wt,
                volume_m3=vol,
                pallets=pal,
                units=units,
                pickup_tw_start=ps_str,
                pickup_tw_end=pe_str,
                delivery_tw_start=ds_str,
                delivery_tw_end=de_str,
                pickup_tw_start_s=ps_s,
                pickup_tw_end_s=pe_s,
                delivery_tw_start_s=ds_s,
                delivery_tw_end_s=de_s,
                service_pickup_min=srv_p,
                service_delivery_min=srv_d,
                required_features=_parse_tags(_cell(row, cmap, "required_features")),
                priority=prio,
                penalty_unserved=pen,
                pickup_dock_fee_usd=p_dock,
                delivery_dock_fee_usd=d_dock,
                handling_fee_usd=h_fee,
            )
            orders.append(o)
            order_map[oid] = o

    order_items: List[OrderItemRow] = []
    item_weight_sums: Dict[str, float] = defaultdict(float)
    item_volume_sums: Dict[str, float] = defaultdict(float)
    item_counts: Dict[str, int] = defaultdict(int)

    if "OrderItems" in parsed_sheets:
        cmap, rows = parsed_sheets["OrderItems"]
        for r_idx, row in rows:
            oid = _clean_str(_cell(row, cmap, "order_id"))
            sku = _clean_str(_cell(row, cmap, "sku"))
            if not oid or not sku:
                issues.append(ValidationIssue(sheet="OrderItems", row=r_idx, column="order_id,sku", error_code="MISSING_REQUIRED", message="Thiếu order_id hoặc sku."))
                continue
            if oid not in order_map:
                issues.append(ValidationIssue(sheet="OrderItems", row=r_idx, column="order_id", error_code="MISSING_FOREIGN_KEY", message=f"OrderItems tham chiếu order_id '{oid}' không tồn tại trong Orders."))
            qty, q_ok = _parse_float(_cell(row, cmap, "quantity"))
            uw, uw_ok = _parse_float(_cell(row, cmap, "unit_weight_kg"))
            uv, uv_ok = _parse_float(_cell(row, cmap, "unit_volume_m3"))
            if not (q_ok and uw_ok and uv_ok) or qty <= 0 or uw < 0 or uv < 0:
                issues.append(ValidationIssue(sheet="OrderItems", row=r_idx, column="quantity,unit_weight_kg,unit_volume_m3", error_code="INVALID_LOAD", message=f"Số lượng/trọng lượng mặt hàng '{sku}' đơn '{oid}' không hợp lệ."))
            else:
                item_weight_sums[oid] += qty * uw
                item_volume_sums[oid] += qty * uv
                item_counts[oid] += 1

            order_items.append(
                OrderItemRow(
                    order_id=oid,
                    sku=sku,
                    description=_clean_str(_cell(row, cmap, "description")),
                    quantity=qty,
                    unit_weight_kg=uw,
                    unit_volume_m3=uv,
                    handling_flags=_parse_tags(_cell(row, cmap, "handling_flags")),
                )
            )

    # Đối chiếu chéo tổng tải OrderItems == Orders
    for oid, o in order_map.items():
        if item_counts[oid] == 0:
            if require_order_items:
                issues.append(
                    ValidationIssue(
                        sheet="OrderItems",
                        column="order_id",
                        error_code="MISSING_ORDER_ITEMS",
                        message=f"Đơn hàng '{oid}' không có chi tiết mặt hàng nào trong sheet OrderItems.",
                    )
                )
            continue
        diff_w = abs(item_weight_sums[oid] - o.weight_kg)
        if diff_w > tolerance:
            issues.append(
                ValidationIssue(
                    sheet="OrderItems",
                    column="unit_weight_kg",
                    error_code="ORDER_ITEMS_WEIGHT_MISMATCH",
                    message=(
                        f"Tổng khối lượng OrderItems ({item_weight_sums[oid]:.3f} kg) "
                        f"không khớp Orders '{oid}' ({o.weight_kg:.3f} kg)."
                    ),
                )
            )
        diff_v = abs(item_volume_sums[oid] - o.volume_m3)
        if diff_v > tolerance:
            issues.append(
                ValidationIssue(
                    sheet="OrderItems",
                    column="unit_volume_m3",
                    error_code="ORDER_ITEMS_VOLUME_MISMATCH",
                    message=(
                        f"Tổng thể tích OrderItems ({item_volume_sums[oid]:.3f} m3) "
                        f"không khớp Orders '{oid}' ({o.volume_m3:.3f} m3)."
                    ),
                )
            )

    # Parse Rules
    raw_rules: Dict[str, str] = {}
    if "Rules" in parsed_sheets:
        cmap, rows = parsed_sheets["Rules"]
        for r_idx, row in rows:
            k = _clean_str(_cell(row, cmap, "key")).lower()
            v = _clean_str(_cell(row, cmap, "value"))
            if not k:
                continue
            raw_rules[k] = v

    rules_kwargs: Dict[str, Any] = {"raw": raw_rules}
    int_fields = ("reopt_interval_min", "freeze_horizon_min", "max_changes_per_vehicle_k")
    float_fields = ("late_penalty_per_min", "stability_penalty", "auto_approve_delta_pct", "fuel_price_per_l_usd")
    for kf in int_fields:
        if kf in raw_rules and raw_rules[kf] != "":
            val, ok = _parse_int(raw_rules[kf])
            if ok:
                rules_kwargs[kf] = val
            else:
                issues.append(ValidationIssue(sheet="Rules", column=kf, error_code="INVALID_RULE_VALUE", message=f"Tham số Rules '{kf}={raw_rules[kf]}' phải là số nguyên."))
    for ff in float_fields:
        if ff in raw_rules and raw_rules[ff] != "":
            val, ok = _parse_float(raw_rules[ff])
            if ok:
                rules_kwargs[ff] = val
            else:
                issues.append(ValidationIssue(sheet="Rules", column=ff, error_code="INVALID_RULE_VALUE", message=f"Tham số Rules '{ff}={raw_rules[ff]}' phải là số thực."))
    if "toll_payment_method" in raw_rules and raw_rules["toll_payment_method"]:
        rules_kwargs["toll_payment_method"] = raw_rules["toll_payment_method"].strip().lower()
    if "legacy_cost_mode" in raw_rules and raw_rules["legacy_cost_mode"]:
        rules_kwargs["legacy_cost_mode"] = raw_rules["legacy_cost_mode"].strip().lower() in ("1", "true", "yes")
    rules = RulesConfig(**rules_kwargs)

    error_count = sum(1 for iss in issues if iss.severity == ValidationSeverity.ERROR)
    return WorkbookImportResult(
        ok=(error_count == 0),
        issues=issues,
        locations=locations,
        depots=depots,
        vehicles=vehicles,
        orders=orders,
        order_items=order_items,
        rules=rules,
        summary={
            "locations": len(locations),
            "depots": len(depots),
            "vehicles": len(vehicles),
            "orders": len(orders),
            "order_items": len(order_items),
            "errors": error_count,
            "warnings": len(issues) - error_count,
        },
    )
