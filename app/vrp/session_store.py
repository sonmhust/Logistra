from __future__ import annotations

import datetime as dt
import heapq
import io
import json
import os
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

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
    ttl_remaining: int = 5
    max_ttl: int = 5
    carryover_days: int = 0
    expected_revenue: float = 0.0


class BucketedDeferredQueue:
    """Bucketed Min-Heap theo ttl_remaining (0..max_ttl) tối ưu O(1) chọn bucket + early-exit khi chưa đến hạn."""

    def __init__(self, max_ttl: int = 5):
        self.max_ttl = max(1, int(max_ttl))
        self._buckets: List[List[Tuple[float, int, int, DeferredOrderEntry]]] = [
            [] for _ in range(self.max_ttl + 1)
        ]
        self._seq = 0
        self._count = 0

    def append(self, entry: DeferredOrderEntry) -> None:
        self.push(entry)

    def push(self, entry: DeferredOrderEntry) -> None:
        ttl = max(0, min(self.max_ttl, int(entry.ttl_remaining)))
        entry.ttl_remaining = ttl
        self._seq += 1
        heapq.heappush(
            self._buckets[ttl],
            (float(entry.next_retry_at_s), -int(entry.order.priority), self._seq, entry),
        )
        self._count += 1

    def pop_due(self, current_time_s: float, force_all: bool = False) -> List[DeferredOrderEntry]:
        due: List[DeferredOrderEntry] = []
        for ttl in range(self.max_ttl + 1):
            h = self._buckets[ttl]
            while h and (force_all or h[0][0] <= current_time_s):
                _, _, _, ent = heapq.heappop(h)
                self._count -= 1
                due.append(ent)
        return due

    def remove_by_order_ids(self, order_ids: Set[str]) -> int:
        if not order_ids:
            return 0
        removed = 0
        for ttl in range(self.max_ttl + 1):
            h = self._buckets[ttl]
            if not h:
                continue
            kept = [item for item in h if item[3].order.order_id not in order_ids]
            diff = len(h) - len(kept)
            if diff > 0:
                removed += diff
                self._count -= diff
                heapq.heapify(kept)
                self._buckets[ttl] = kept
        return removed

    def clear(self) -> None:
        for h in self._buckets:
            h.clear()
        self._count = 0

    def __len__(self) -> int:
        return self._count

    def __bool__(self) -> bool:
        return self._count > 0

    def __iter__(self) -> Iterator[DeferredOrderEntry]:
        for ttl in range(self.max_ttl + 1):
            for _, _, _, ent in sorted(self._buckets[ttl], key=lambda x: (x[0], x[1], x[2])):
                yield ent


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
    profile_matrices: List[Any] = field(default_factory=list)
    profile_base_matrices: List[Any] = field(default_factory=list)
    routing_profiles: List[Any] = field(default_factory=list)
    weather_cch_updates: int = 0
    weather_reopt_count: int = 0
    baseline_dry_time_s: Dict[str, float] = field(default_factory=dict)
    fleet_summary: Dict[str, Any] = field(default_factory=dict)
    deferred_queue: BucketedDeferredQueue = field(default_factory=BucketedDeferredQueue)
    rejected_orders: List[Dict[str, Any]] = field(default_factory=list)
    next_day_backlog: List[Dict[str, Any]] = field(default_factory=list)
    order_id_set: Set[str] = field(default_factory=set)
    route_epoch: int = field(default_factory=lambda: int(time.time() * 1000))
    vehicle_route_seq: Dict[str, int] = field(default_factory=dict)
    vehicle_route_sigs: Dict[str, Tuple[Any, ...]] = field(default_factory=dict)
    last_applied_cell_mults: Dict[int, float] = field(default_factory=dict)
    last_cch_cell_mults: Dict[int, float] = field(default_factory=dict)
    admin_location_multipliers: Dict[str, float] = field(default_factory=dict)
    last_per_vehicle_impact: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    last_changed_vehicles: List[Dict[str, Any]] = field(default_factory=list)
    cached_vehicle_polylines: Dict[str, List[str]] = field(default_factory=dict)


class DispatchSessionManager:
    """Quản lý các phiên điều phối đang chạy (LRU) + SQLite WAL lưu Công việc ngày mai."""

    def __init__(self, backlog_db_path: str, max_sessions: int = 8):
        self.backlog_db_path = backlog_db_path
        self.max_sessions = max_sessions
        self._sessions: "OrderedDict[str, DispatchSession]" = OrderedDict()
        self._lock = threading.Lock()
        self._last_epoch = int(time.time() * 1000)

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
                    ttl_remaining INTEGER NOT NULL DEFAULT 5,
                    carryover_days INTEGER NOT NULL DEFAULT 0,
                    created_at  TEXT NOT NULL
                );
                """
            )
            # Safe migration for existing DBs
            cols = {r[1] for r in self._conn.execute("PRAGMA table_info(next_day_backlog)").fetchall()}
            if "ttl_remaining" not in cols:
                self._conn.execute("ALTER TABLE next_day_backlog ADD COLUMN ttl_remaining INTEGER NOT NULL DEFAULT 5;")
            if "carryover_days" not in cols:
                self._conn.execute("ALTER TABLE next_day_backlog ADD COLUMN carryover_days INTEGER NOT NULL DEFAULT 0;")
            self._conn.commit()

    def next_route_epoch(self, redis_client: Any = None) -> int:
        ts_ms = int(time.time() * 1000)
        with self._lock:
            self._last_epoch = max(self._last_epoch + 1, ts_ms)
            ep = self._last_epoch
        if redis_client is not None:
            try:
                rv = int(redis_client.incr("vrp:global_route_epoch"))
                ep = max(ep, ts_ms) * 1000 + (rv % 1000)
                if rv > ep:
                    ep = rv
            except Exception:
                pass
        return ep

    def create_session(self, session: DispatchSession, redis_client: Any = None) -> str:
        ep = self.next_route_epoch(redis_client=redis_client)
        with self._lock:
            if not session.session_id:
                session.session_id = uuid.uuid4().hex[:12]
            session.route_epoch = ep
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

    def list_sessions(self) -> List[DispatchSession]:
        with self._lock:
            return list(self._sessions.values())

    def save_next_day_orders(self, session: DispatchSession, entries: List[DeferredOrderEntry]) -> int:
        if not entries:
            return 0
        now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._lock:
            for ent in entries:
                o = ent.order
                p_loc = session.loc_by_id.get(o.pickup_location_id)
                d_loc = session.loc_by_id.get(o.delivery_location_id)
                next_ttl = max(0, ent.ttl_remaining - 1)
                next_carry = ent.carryover_days + 1
                row_obj = {
                    "order_id": o.order_id,
                    "order": o.dict(),
                    "pickup_loc": p_loc.dict() if p_loc else {},
                    "delivery_loc": d_loc.dict() if d_loc else {},
                    "reason_code": ent.reason_code,
                    "detail": ent.detail,
                    "retry_count": ent.retry_count,
                    "ttl_remaining": next_ttl,
                    "max_ttl": ent.max_ttl,
                    "carryover_days": next_carry,
                    "created_at": now_iso,
                }
                session.next_day_backlog.append(row_obj)
                self._conn.execute(
                    """
                    INSERT INTO next_day_backlog (
                        session_id, order_id, order_json, pickup_loc_json,
                        delivery_loc_json, reason_code, retry_count,
                        ttl_remaining, carryover_days, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        session.session_id,
                        o.order_id,
                        json.dumps(o.dict()),
                        json.dumps(p_loc.dict() if p_loc else {}),
                        json.dumps(d_loc.dict() if d_loc else {}),
                        ent.reason_code,
                        ent.retry_count,
                        next_ttl,
                        next_carry,
                        now_iso,
                    ),
                )
            self._conn.commit()
        return len(entries)


def _build_session_workbook_bytes(
    session: DispatchSession,
    orders_data: List[Tuple[Dict[str, Any], float]],
    note_prefix: str = "session",
    fallback_item_desc: str = "Dynamic order",
) -> bytes:
    """Tạo file XLSX chuẩn 5 sheet (Locations, Depots, Orders, OrderItems, Rules) từ danh sách đơn."""
    wb = Workbook()
    header_fill = PatternFill(start_color="1F2937", end_color="1F2937", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)

    def _style_header(ws):
        for c in ws[1]:
            c.fill = header_fill
            c.font = header_font

    needed_loc_ids = {d.location_id for d in session.depots}
    order_ids_set = set()
    for ord_d, _ in orders_data:
        order_ids_set.add(ord_d["order_id"])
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
            f"{note_prefix}:{gl.tier.value}",
        ])

    ws_dep = wb.create_sheet("Depots")
    ws_dep.append(["depot_id", "location_id", "name", "open_time", "close_time"])
    _style_header(ws_dep)
    for d in session.depots:
        ws_dep.append([d.depot_id, d.location_id, d.name, d.open_time, d.close_time])

    ws_ord = wb.create_sheet("Orders")
    ws_ord.append(["order_id", "pickup_location_id", "delivery_location_id", "weight_kg", "volume_m3", "pallets", "units", "pickup_tw_start", "pickup_tw_end", "delivery_tw_start", "delivery_tw_end", "service_pickup_min", "service_delivery_min", "required_features", "priority", "penalty_unserved"])
    _style_header(ws_ord)
    for o, pen in orders_data:
        ws_ord.append([
            o["order_id"], o["pickup_location_id"], o["delivery_location_id"],
            o["weight_kg"], o["volume_m3"], o["pallets"], o["units"],
            o["pickup_tw_start"], o["pickup_tw_end"], o["delivery_tw_start"], o["delivery_tw_end"],
            o["service_pickup_min"], o["service_delivery_min"],
            ",".join(o.get("required_features", [])), o["priority"], pen,
        ])

    ws_it = wb.create_sheet("OrderItems")
    ws_it.append(["order_id", "sku", "description", "quantity", "unit_weight_kg", "unit_volume_m3", "handling_flags"])
    _style_header(ws_it)
    matched_items = set()
    for it in session.order_items:
        if it.order_id in order_ids_set:
            matched_items.add(it.order_id)
            ws_it.append([it.order_id, it.sku, it.description, it.quantity, it.unit_weight_kg, it.unit_volume_m3, ",".join(it.handling_flags)])
    for o, _ in orders_data:
        if o["order_id"] not in matched_items:
            ws_it.append([o["order_id"], f"SKU-{o['order_id']}", fallback_item_desc, 1, o["weight_kg"], o["volume_m3"], ""])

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


def export_next_day_backlog_xlsx(session: DispatchSession) -> bytes:
    """Xuất danh sách Công việc ngày mai thành file XLSX chuẩn 5 sheet sẵn sàng nạp lại hôm sau."""
    orders_data: List[Tuple[Dict[str, Any], float]] = []
    for item in session.next_day_backlog:
        o = item["order"]
        ttl_rem = int(item.get("ttl_remaining", 5))
        max_ttl = max(1, int(item.get("max_ttl", 5)))
        esc_factor = 1.0 + ((max_ttl - ttl_rem) / float(max_ttl)) * 2.0
        esc_penalty = round(float(o["penalty_unserved"]) * esc_factor, 2)
        orders_data.append((o, esc_penalty))
    return _build_session_workbook_bytes(
        session, orders_data, note_prefix="rolled_over", fallback_item_desc="Rolled-over dynamic order"
    )


def export_session_orders_xlsx(session: DispatchSession) -> bytes:
    """Xuất toàn bộ danh sách đơn hàng hiện hành (sau sửa/xóa/thêm) thành file XLSX 5 sheet."""
    orders_data: List[Tuple[Dict[str, Any], float]] = [
        (o.dict(), float(o.penalty_unserved)) for o in session.orders
    ]
    return _build_session_workbook_bytes(
        session, orders_data, note_prefix="updated", fallback_item_desc="Updated session order"
    )
