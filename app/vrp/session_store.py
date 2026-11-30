from __future__ import annotations

import datetime as dt
import io
import json
import os
import sqlite3
import threading
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

from app.vrp.schemas import DepotRow, GeocodedLocation, OrderItemRow, OrderRow, RulesConfig, VehicleRow


@dataclass
class DeferredOrderEntry:
    order: OrderRow
    reason_code: str
    detail: str
    created_at_s: float
    next_retry_at_s: float
    retry_count: int = 0


@dataclass
class DispatchSession:
    session_id: str
    current_time_s: float
    time_to_wait_s: float
    freeze_horizon_s: float
    depots: List[DepotRow]
    depot_loc_by_id: Dict[str, str]
    vehicles: List[VehicleRow]
    orders: List[OrderRow]
    order_items: List[OrderItemRow]
    rules: RulesConfig
    loc_by_id: Dict[str, GeocodedLocation]
    active_loc_ids: List[str]
    loc_to_mat_idx: Dict[str, int]
    tag_map: Dict[str, int]
    type_group_map: Dict[Any, int]
    mat_res: Any
    cpp_vehicles: List[Any]
    cpp_orders: List[Any]
    cpp_routes: List[Any]
    last_solution: Any
    fleet_summary: Dict[str, Any] = field(default_factory=dict)
    deferred_queue: List[DeferredOrderEntry] = field(default_factory=list)
    rejected_orders: List[Dict[str, Any]] = field(default_factory=list)
    next_day_backlog: List[Dict[str, Any]] = field(default_factory=list)


class DispatchSessionManager:
    """Quản lý các phiên điều phối đang chạy (LRU) + SQLite WAL lưu Công việc ngày mai."""

    def __init__(self, backlog_db_path: str, max_sessions: int = 8):
        self.backlog_db_path = backlog_db_path
        self.max_sessions = max_sessions
        self._sessions: "OrderedDict[str, DispatchSession]" = OrderedDict()
        self._lock = threading.Lock()

        parent = os.path.dirname(backlog_db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._conn = sqlite3.connect(backlog_db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode = WAL;")
            self._conn.execute("PRAGMA synchronous = NORMAL;")
            self._conn.execute("PRAGMA busy_timeout = 5000;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS next_day_backlog (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id  TEXT NOT NULL,
                    order_id    TEXT NOT NULL,
                    order_json  TEXT NOT NULL,
                    pickup_loc_json TEXT NOT NULL,
                    delivery_loc_json TEXT NOT NULL,
                    reason_code TEXT NOT NULL,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    created_at  TEXT NOT NULL
                );
                """
            )
            self._conn.commit()

    def create_session(self, session: DispatchSession) -> str:
        with self._lock:
            if not session.session_id:
                session.session_id = uuid.uuid4().hex[:12]
            self._sessions[session.session_id] = session
            self._sessions.move_to_end(session.session_id)
            while len(self._sessions) > self.max_sessions:
                self._sessions.popitem(last=False)
            return session.session_id

    def get_session(self, session_id: str) -> Optional[DispatchSession]:
        with self._lock:
            s = self._sessions.get(session_id)
            if s is not None:
                self._sessions.move_to_end(session_id)
            return s

    def save_next_day_orders(self, session: DispatchSession, entries: List[DeferredOrderEntry]) -> int:
        if not entries:
            return 0
        now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._lock:
            for ent in entries:
                o = ent.order
                p_loc = session.loc_by_id.get(o.pickup_location_id)
                d_loc = session.loc_by_id.get(o.delivery_location_id)
                row_obj = {
                    "order_id": o.order_id,
                    "order": o.dict(),
                    "pickup_loc": p_loc.dict() if p_loc else {},
                    "delivery_loc": d_loc.dict() if d_loc else {},
                    "reason_code": ent.reason_code,
                    "detail": ent.detail,
                    "retry_count": ent.retry_count,
                    "created_at": now_iso,
                }
                session.next_day_backlog.append(row_obj)
                self._conn.execute(
                    """
                    INSERT INTO next_day_backlog (
                        session_id, order_id, order_json, pickup_loc_json,
                        delivery_loc_json, reason_code, retry_count, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        session.session_id,
                        o.order_id,
                        json.dumps(o.dict()),
                        json.dumps(p_loc.dict() if p_loc else {}),
                        json.dumps(d_loc.dict() if d_loc else {}),
                        ent.reason_code,
                        ent.retry_count,
                        now_iso,
                    ),
                )
            self._conn.commit()
        return len(entries)


def export_next_day_backlog_xlsx(session: DispatchSession) -> bytes:
    """Xuất danh sách Công việc ngày mai thành file XLSX chuẩn 6 sheet sẵn sàng nạp lại hôm sau."""
    wb = Workbook()
    header_fill = PatternFill(start_color="1F2937", end_color="1F2937", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)

    def _style_header(ws):
        for c in ws[1]:
            c.fill = header_fill
            c.font = header_font

    # Thu thập các location liên quan
    needed_loc_ids = set()
    for d in session.depots:
        needed_loc_ids.add(d.location_id)
    for item in session.next_day_backlog:
        ord_d = item["order"]
        needed_loc_ids.add(ord_d["pickup_location_id"])
        needed_loc_ids.add(ord_d["delivery_location_id"])

    ws_loc = wb.active
    ws_loc.title = "Locations"
    ws_loc.append(["location_id", "name", "house_number", "street", "city", "state", "zip_code", "lat", "lon", "location_type", "notes"])
    _style_header(ws_loc)
    for lid in sorted(needed_loc_ids):
        gl = session.loc_by_id.get(lid)
        if gl is None:
            continue
        ws_loc.append([
            gl.location_id,
            gl.name,
            "",
            gl.raw_address,
            gl.city,
            gl.state or "WA",
            gl.zip_code,
            gl.snapped_lat or gl.resolved_lat,
            gl.snapped_lon or gl.resolved_lon,
            "customer",
            f"rolled_over:{gl.tier.value}",
        ])

    ws_dep = wb.create_sheet("Depots")
    ws_dep.append(["depot_id", "location_id", "name", "open_time", "close_time"])
    _style_header(ws_dep)
    for d in session.depots:
        ws_dep.append([d.depot_id, d.location_id, d.name, d.open_time, d.close_time])

    ws_veh = wb.create_sheet("Vehicles")
    ws_veh.append(["vehicle_id", "license_plate", "depot_id", "cap_weight_kg", "cap_volume_m3", "cap_pallets", "cap_units", "features", "shift_start", "shift_end", "fixed_cost", "cost_per_km", "cost_per_hour", "max_distance_km"])
    _style_header(ws_veh)
    for v in session.vehicles:
        ws_veh.append([
            v.vehicle_id, v.license_plate, v.depot_id, v.cap_weight_kg, v.cap_volume_m3,
            v.cap_pallets, v.cap_units, ",".join(v.features), v.shift_start, v.shift_end,
            v.fixed_cost, v.cost_per_km, v.cost_per_hour, v.max_distance_km,
        ])

    ws_ord = wb.create_sheet("Orders")
    ws_ord.append(["order_id", "pickup_location_id", "delivery_location_id", "weight_kg", "volume_m3", "pallets", "units", "pickup_tw_start", "pickup_tw_end", "delivery_tw_start", "delivery_tw_end", "service_pickup_min", "service_delivery_min", "required_features", "priority", "penalty_unserved"])
    _style_header(ws_ord)
    backlog_order_ids = set()
    for item in session.next_day_backlog:
        o = item["order"]
        backlog_order_ids.add(o["order_id"])
        ws_ord.append([
            o["order_id"], o["pickup_location_id"], o["delivery_location_id"],
            o["weight_kg"], o["volume_m3"], o["pallets"], o["units"],
            o["pickup_tw_start"], o["pickup_tw_end"], o["delivery_tw_start"], o["delivery_tw_end"],
            o["service_pickup_min"], o["service_delivery_min"],
            ",".join(o.get("required_features", [])), o["priority"], o["penalty_unserved"],
        ])

    ws_it = wb.create_sheet("OrderItems")
    ws_it.append(["order_id", "sku", "description", "quantity", "unit_weight_kg", "unit_volume_m3", "handling_flags"])
    _style_header(ws_it)
    matched_items = set()
    for it in session.order_items:
        if it.order_id in backlog_order_ids:
            matched_items.add(it.order_id)
            ws_it.append([it.order_id, it.sku, it.description, it.quantity, it.unit_weight_kg, it.unit_volume_m3, ",".join(it.handling_flags)])
    # Đơn thêm nhanh bằng form chưa có SKU chi tiết -> tạo 1 dòng OrderItems tương ứng để hợp lệ 6 sheet
    for item in session.next_day_backlog:
        o = item["order"]
        if o["order_id"] not in matched_items:
            ws_it.append([o["order_id"], f"SKU-{o['order_id']}", "Rolled-over dynamic order", 1, o["weight_kg"], o["volume_m3"], ""])

    ws_rul = wb.create_sheet("Rules")
    ws_rul.append(["key", "value"])
    _style_header(ws_rul)
    ws_rul.append(["reopt_interval_min", str(session.rules.reopt_interval_min)])
    ws_rul.append(["freeze_horizon_min", str(session.rules.freeze_horizon_min)])
    ws_rul.append(["max_changes_per_vehicle_k", str(session.rules.max_changes_per_vehicle_k)])
    ws_rul.append(["late_penalty_per_min", str(session.rules.late_penalty_per_min)])
    ws_rul.append(["stability_penalty", str(session.rules.stability_penalty)])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
