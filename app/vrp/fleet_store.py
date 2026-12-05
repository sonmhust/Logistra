from __future__ import annotations

import datetime as dt
import io
import json
import os
import re
import sqlite3
import threading
from typing import Any, Dict, List, Optional, Tuple

from openpyxl import load_workbook
from pydantic import BaseModel, Field

from app.vrp.schemas import ValidationIssue, VehicleRow
from app.vrp.xlsx_importer import parse_time_to_seconds


class VehicleTypeSpec(BaseModel):
    type_id: str
    name: str
    total_owned_count: int = 1
    cap_weight_kg: float
    cap_volume_m3: float
    cap_pallets: float = 0.0
    cap_units: float = 0.0
    features: List[str] = Field(default_factory=list)
    default_depot_id: str = "D1"
    default_shift_start: str = "07:00"
    default_shift_end: str = "19:00"
    fixed_cost: float = 100.0
    cost_per_km: float = 1.2
    cost_per_hour: float = 35.0
    max_distance_km: Optional[float] = None
    height_m: Optional[float] = None
    length_m: Optional[float] = None
    empty_weight_kg: Optional[float] = None
    max_gross_weight_kg: Optional[float] = None
    axles: Optional[int] = None
    empty_fuel_l_per_km: Optional[float] = None
    load_fuel_l_per_ton_km: Optional[float] = None
    reefer_cost_per_hour: float = 0.0
    allow_tolls: bool = True
    notes: str = ""
    updated_at: str = ""


class VehicleOffOverride(BaseModel):
    type_id: str
    off_count: int = 0
    active_count: Optional[int] = None
    depot_id: Optional[str] = None
    shift_start: Optional[str] = None
    shift_end: Optional[str] = None


class FleetTypeCatalogStore:
    """SQLite WAL store for reusable heterogeneous Vehicle Types & daily off-count selection."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode = WAL;")
            self._conn.execute("PRAGMA synchronous = NORMAL;")
            self._conn.execute("PRAGMA busy_timeout = 5000;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS vehicle_types (
                    type_id             TEXT PRIMARY KEY,
                    name                TEXT NOT NULL,
                    total_owned_count   INTEGER NOT NULL DEFAULT 1,
                    cap_weight_kg       REAL NOT NULL,
                    cap_volume_m3       REAL NOT NULL,
                    cap_pallets         REAL NOT NULL DEFAULT 0.0,
                    cap_units           REAL NOT NULL DEFAULT 0.0,
                    features_json       TEXT NOT NULL DEFAULT '[]',
                    default_depot_id    TEXT NOT NULL DEFAULT 'D1',
                    default_shift_start TEXT NOT NULL DEFAULT '07:00',
                    default_shift_end   TEXT NOT NULL DEFAULT '19:00',
                    fixed_cost          REAL NOT NULL DEFAULT 100.0,
                    cost_per_km         REAL NOT NULL DEFAULT 1.2,
                    cost_per_hour       REAL NOT NULL DEFAULT 35.0,
                    max_distance_km     REAL,
                    height_m            REAL,
                    length_m            REAL,
                    empty_weight_kg     REAL,
                    max_gross_weight_kg REAL,
                    axles               INTEGER,
                    empty_fuel_l_per_km REAL,
                    load_fuel_l_per_ton_km REAL,
                    reefer_cost_per_hour REAL NOT NULL DEFAULT 0.0,
                    allow_tolls         INTEGER NOT NULL DEFAULT 1,
                    notes               TEXT NOT NULL DEFAULT '',
                    updated_at          TEXT NOT NULL
                );
                """
            )
            existing_cols = {
                r["name"] for r in self._conn.execute("PRAGMA table_info(vehicle_types);").fetchall()
            }
            for col_name, col_def in [
                ("height_m", "REAL"),
                ("length_m", "REAL"),
                ("empty_weight_kg", "REAL"),
                ("max_gross_weight_kg", "REAL"),
                ("axles", "INTEGER"),
                ("empty_fuel_l_per_km", "REAL"),
                ("load_fuel_l_per_ton_km", "REAL"),
                ("reefer_cost_per_hour", "REAL NOT NULL DEFAULT 0.0"),
                ("allow_tolls", "INTEGER NOT NULL DEFAULT 1"),
            ]:
                if col_name not in existing_cols:
                    self._conn.execute(f"ALTER TABLE vehicle_types ADD COLUMN {col_name} {col_def};")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _row_to_spec(row: sqlite3.Row) -> VehicleTypeSpec:
        return VehicleTypeSpec(
            type_id=row["type_id"],
            name=row["name"],
            total_owned_count=int(row["total_owned_count"]),
            cap_weight_kg=float(row["cap_weight_kg"]),
            cap_volume_m3=float(row["cap_volume_m3"]),
            cap_pallets=float(row["cap_pallets"]),
            cap_units=float(row["cap_units"]),
            features=json.loads(row["features_json"] or "[]"),
            default_depot_id=row["default_depot_id"],
            default_shift_start=row["default_shift_start"],
            default_shift_end=row["default_shift_end"],
            fixed_cost=float(row["fixed_cost"]),
            cost_per_km=float(row["cost_per_km"]),
            cost_per_hour=float(row["cost_per_hour"]),
            max_distance_km=row["max_distance_km"],
            height_m=row["height_m"] if "height_m" in row.keys() else None,
            length_m=row["length_m"] if "length_m" in row.keys() else None,
            empty_weight_kg=row["empty_weight_kg"] if "empty_weight_kg" in row.keys() else None,
            max_gross_weight_kg=row["max_gross_weight_kg"] if "max_gross_weight_kg" in row.keys() else None,
            axles=row["axles"] if "axles" in row.keys() else None,
            empty_fuel_l_per_km=row["empty_fuel_l_per_km"] if "empty_fuel_l_per_km" in row.keys() else None,
            load_fuel_l_per_ton_km=row["load_fuel_l_per_ton_km"] if "load_fuel_l_per_ton_km" in row.keys() else None,
            reefer_cost_per_hour=float(row["reefer_cost_per_hour"]) if "reefer_cost_per_hour" in row.keys() else 0.0,
            allow_tolls=bool(row["allow_tolls"]) if "allow_tolls" in row.keys() else True,
            notes=row["notes"],
            updated_at=row["updated_at"],
        )

    def upsert(self, spec: VehicleTypeSpec) -> VehicleTypeSpec:
        now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
        feats = [f.strip().lower() for f in spec.features if f.strip()]
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO vehicle_types (
                    type_id, name, total_owned_count, cap_weight_kg, cap_volume_m3,
                    cap_pallets, cap_units, features_json, default_depot_id,
                    default_shift_start, default_shift_end, fixed_cost, cost_per_km,
                    cost_per_hour, max_distance_km, height_m, length_m, empty_weight_kg,
                    max_gross_weight_kg, axles, empty_fuel_l_per_km, load_fuel_l_per_ton_km,
                    reefer_cost_per_hour, allow_tolls, notes, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(type_id) DO UPDATE SET
                    name=excluded.name,
                    total_owned_count=excluded.total_owned_count,
                    cap_weight_kg=excluded.cap_weight_kg,
                    cap_volume_m3=excluded.cap_volume_m3,
                    cap_pallets=excluded.cap_pallets,
                    cap_units=excluded.cap_units,
                    features_json=excluded.features_json,
                    default_depot_id=excluded.default_depot_id,
                    default_shift_start=excluded.default_shift_start,
                    default_shift_end=excluded.default_shift_end,
                    fixed_cost=excluded.fixed_cost,
                    cost_per_km=excluded.cost_per_km,
                    cost_per_hour=excluded.cost_per_hour,
                    max_distance_km=excluded.max_distance_km,
                    height_m=excluded.height_m,
                    length_m=excluded.length_m,
                    empty_weight_kg=excluded.empty_weight_kg,
                    max_gross_weight_kg=excluded.max_gross_weight_kg,
                    axles=excluded.axles,
                    empty_fuel_l_per_km=excluded.empty_fuel_l_per_km,
                    load_fuel_l_per_ton_km=excluded.load_fuel_l_per_ton_km,
                    reefer_cost_per_hour=excluded.reefer_cost_per_hour,
                    allow_tolls=excluded.allow_tolls,
                    notes=excluded.notes,
                    updated_at=excluded.updated_at;
                """,
                (
                    spec.type_id.strip(),
                    spec.name.strip(),
                    max(0, int(spec.total_owned_count)),
                    float(spec.cap_weight_kg),
                    float(spec.cap_volume_m3),
                    float(spec.cap_pallets),
                    float(spec.cap_units),
                    json.dumps(feats),
                    spec.default_depot_id.strip() or "D1",
                    spec.default_shift_start.strip() or "07:00",
                    spec.default_shift_end.strip() or "19:00",
                    float(spec.fixed_cost),
                    float(spec.cost_per_km),
                    float(spec.cost_per_hour),
                    spec.max_distance_km,
                    spec.height_m,
                    spec.length_m,
                    spec.empty_weight_kg,
                    spec.max_gross_weight_kg,
                    spec.axles,
                    spec.empty_fuel_l_per_km,
                    spec.load_fuel_l_per_ton_km,
                    float(spec.reefer_cost_per_hour),
                    1 if spec.allow_tolls else 0,
                    spec.notes,
                    now_iso,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM vehicle_types WHERE type_id = ?;", (spec.type_id.strip(),)
            ).fetchone()
            assert row is not None
            return self._row_to_spec(row)

    def delete(self, type_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM vehicle_types WHERE type_id = ?;", (type_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def list_types(self, query: str = "") -> List[VehicleTypeSpec]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM vehicle_types ORDER BY type_id ASC;").fetchall()
        specs = [self._row_to_spec(r) for r in rows]
        q = (query or "").strip().lower()
        if not q:
            return specs
        return [
            s for s in specs
            if q in s.type_id.lower()
            or q in s.name.lower()
            or any(q in f for f in s.features)
            or q in s.notes.lower()
        ]

    def expand_daily_fleet(
        self,
        off_overrides: Optional[List[VehicleOffOverride]] = None,
        fallback_depot_id: str = "D1",
    ) -> Tuple[List[VehicleRow], Dict[str, Any]]:
        """Mặc định tất cả xe đều ra quân; chỉ trừ đi số xe nghỉ `off_count` theo từng loại."""
        all_types = self.list_types()
        ovr_map: Dict[str, VehicleOffOverride] = {}
        for o in (off_overrides or []):
            ovr_map[o.type_id] = o

        expanded: List[VehicleRow] = []
        breakdown = []
        total_owned = 0
        total_off = 0

        for spec in all_types:
            ovr = ovr_map.get(spec.type_id)
            if ovr and ovr.active_count is not None:
                active_cnt = max(0, int(ovr.active_count))
                eff_off = max(0, spec.total_owned_count - active_cnt)
            else:
                off_cnt = max(0, int(ovr.off_count)) if ovr else 0
                active_cnt = max(0, spec.total_owned_count - off_cnt)
                eff_off = spec.total_owned_count - active_cnt
            total_owned += spec.total_owned_count
            total_off += eff_off

            depot_id = (ovr.depot_id if (ovr and ovr.depot_id) else spec.default_depot_id) or fallback_depot_id
            sh_s_str = (ovr.shift_start if (ovr and ovr.shift_start) else spec.default_shift_start) or "07:00"
            sh_e_str = (ovr.shift_end if (ovr and ovr.shift_end) else spec.default_shift_end) or "19:00"
            sh_s, _, ok1 = parse_time_to_seconds(sh_s_str)
            sh_e, _, ok2 = parse_time_to_seconds(sh_e_str)
            if not ok1 or not ok2 or sh_e <= sh_s:
                sh_s, sh_e = 25200, 68400

            breakdown.append({
                "type_id": spec.type_id,
                "name": spec.name,
                "total_owned": spec.total_owned_count,
                "off_count": eff_off,
                "active_count": active_cnt,
                "features": spec.features,
            })

            for idx in range(1, active_cnt + 1):
                expanded.append(
                    VehicleRow(
                        vehicle_id=f"{spec.type_id}_{idx:02d}",
                        license_plate=f"{spec.type_id}-{idx:02d}",
                        depot_id=depot_id,
                        cap_weight_kg=spec.cap_weight_kg,
                        cap_volume_m3=spec.cap_volume_m3,
                        cap_pallets=spec.cap_pallets,
                        cap_units=spec.cap_units,
                        features=list(spec.features),
                        shift_start=sh_s_str,
                        shift_end=sh_e_str,
                        shift_start_s=sh_s,
                        shift_end_s=sh_e,
                        fixed_cost=spec.fixed_cost,
                        cost_per_km=spec.cost_per_km,
                        cost_per_hour=spec.cost_per_hour,
                        max_distance_km=spec.max_distance_km,
                        height_m=spec.height_m,
                        length_m=spec.length_m,
                        empty_weight_kg=spec.empty_weight_kg,
                        max_gross_weight_kg=spec.max_gross_weight_kg,
                        axles=spec.axles,
                        empty_fuel_l_per_km=spec.empty_fuel_l_per_km,
                        load_fuel_l_per_ton_km=spec.load_fuel_l_per_ton_km,
                        reefer_cost_per_hour=spec.reefer_cost_per_hour,
                        allow_tolls=spec.allow_tolls,
                    )
                )

        summary = {
            "total_owned": total_owned,
            "total_off": total_off,
            "total_active": len(expanded),
            "by_type": breakdown,
        }
        return expanded, summary


def import_vehicle_types_xlsx(
    store: FleetTypeCatalogStore,
    raw_bytes: bytes,
) -> Tuple[bool, List[ValidationIssue], List[VehicleTypeSpec]]:
    """Import danh mục loại xe từ file XLSX (sheet 'VehicleTypes' hoặc sheet đầu tiên)."""
    issues: List[ValidationIssue] = []
    try:
        wb = load_workbook(io.BytesIO(raw_bytes), data_only=True)
    except Exception as exc:
        return False, [ValidationIssue(sheet="Workbook", error_code="INVALID_XLSX", message=str(exc))], []

    sheet_name = "VehicleTypes" if "VehicleTypes" in wb.sheetnames else wb.sheetnames[0]
    ws = wb[sheet_name]
    if ws.merged_cells.ranges:
        coords = ", ".join(str(r) for r in ws.merged_cells.ranges)
        return False, [
            ValidationIssue(
                sheet=sheet_name,
                error_code="MERGED_CELLS_NOT_ALLOWED",
                message=f"Sheet '{sheet_name}' chứa ô gộp: {coords}.",
            )
        ], []

    rows_iter = ws.iter_rows(values_only=True)
    header = next(rows_iter, None)
    if header is None:
        return False, [ValidationIssue(sheet=sheet_name, row=1, error_code="EMPTY_SHEET", message="Thiếu tiêu đề.")], []

    cmap: Dict[str, int] = {}
    for idx, val in enumerate(header):
        if val is not None and str(val).strip():
            cmap[str(val).strip().lower()] = idx

    req_cols = ("type_id", "name", "total_owned_count", "cap_weight_kg", "cap_volume_m3")
    missing = [c for c in req_cols if c not in cmap]
    if missing:
        return False, [
            ValidationIssue(
                sheet=sheet_name,
                row=1,
                column=",".join(missing),
                error_code="MISSING_COLUMNS",
                message=f"Thiếu cột bắt buộc: {', '.join(missing)}.",
            )
        ], []

    def _get(row, col, default=None):
        i = cmap.get(col)
        if i is None or i >= len(row):
            return default
        return row[i] if row[i] is not None else default

    imported: List[VehicleTypeSpec] = []
    for r_idx, r in enumerate(rows_iter, start=2):
        vals = list(r)
        if all(v is None or str(v).strip() == "" for v in vals):
            continue
        tid = str(_get(vals, "type_id", "")).strip()
        name = str(_get(vals, "name", "")).strip()
        if not tid or not name:
            issues.append(ValidationIssue(sheet=sheet_name, row=r_idx, column="type_id,name", error_code="MISSING_REQUIRED", message="Thiếu type_id hoặc name."))
            continue
        try:
            cnt = int(float(_get(vals, "total_owned_count", 0)))
            w_cap = float(_get(vals, "cap_weight_kg", 0))
            v_cap = float(_get(vals, "cap_volume_m3", 0))
            pal_cap = float(_get(vals, "cap_pallets", 0) or 0)
            unit_cap = float(_get(vals, "cap_units", 0) or 0)
            fc = float(_get(vals, "fixed_cost", 100.0) or 100.0)
            ck = float(_get(vals, "cost_per_km", 1.2) or 1.2)
            ch = float(_get(vals, "cost_per_hour", 35.0) or 35.0)
            md_raw = _get(vals, "max_distance_km", None)
            md = float(md_raw) if (md_raw is not None and str(md_raw).strip() != "") else None
        except (TypeError, ValueError):
            issues.append(ValidationIssue(sheet=sheet_name, row=r_idx, error_code="INVALID_NUMBER", message="Giá trị số không hợp lệ."))
            continue

        if cnt < 0 or w_cap <= 0 or v_cap <= 0:
            issues.append(ValidationIssue(sheet=sheet_name, row=r_idx, error_code="INVALID_CAPACITY", message="Số lượng hoặc sức chứa không hợp lệ."))
            continue

        feats_raw = str(_get(vals, "features", "") or "")
        feats = [f.strip().lower() for f in re.split(r"[,;|]+", feats_raw) if f.strip()]
        sh_s = str(_get(vals, "default_shift_start", "07:00") or "07:00")
        sh_e = str(_get(vals, "default_shift_end", "19:00") or "19:00")
        dep = str(_get(vals, "default_depot_id", "D1") or "D1").strip()
        notes = str(_get(vals, "notes", "") or "").strip()

        spec = VehicleTypeSpec(
            type_id=tid,
            name=name,
            total_owned_count=cnt,
            cap_weight_kg=w_cap,
            cap_volume_m3=v_cap,
            cap_pallets=pal_cap,
            cap_units=unit_cap,
            features=feats,
            default_depot_id=dep,
            default_shift_start=sh_s,
            default_shift_end=sh_e,
            fixed_cost=fc,
            cost_per_km=ck,
            cost_per_hour=ch,
            max_distance_km=md,
            notes=notes,
        )
        imported.append(store.upsert(spec))

    return len(issues) == 0, issues, imported


def build_vehicle_types_template_xlsx() -> bytes:
    """Tạo file XLSX mẫu cho danh mục loại xe đặc thù (sheet VehicleTypes)."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = "VehicleTypes"
    headers = [
        "type_id", "name", "total_owned_count", "cap_weight_kg", "cap_volume_m3",
        "cap_pallets", "cap_units", "features", "default_depot_id",
        "default_shift_start", "default_shift_end", "fixed_cost",
        "cost_per_km", "cost_per_hour", "max_distance_km", "notes",
    ]
    ws.append(headers)
    fill = PatternFill(start_color="1F2937", end_color="1F2937", fill_type="solid")
    font = Font(color="FFFFFF", bold=True)
    for cell in ws[1]:
        cell.fill = fill
        cell.font = font

    ws.append(["VAN_REEFER", "Refrigerated Van 1.5T", 4, 1500, 9.0, 6, 300, "reefer,liftgate", "D1", "07:00", "19:00", 95, 1.1, 36, 320, "Temperature-controlled cold-chain van"])
    ws.append(["TRUCK_3T", "Medium Box Truck 3.5T", 6, 3500, 18.0, 12, 600, "liftgate,high_roof", "D1", "06:30", "19:30", 130, 1.4, 42, 400, "High-roof enclosed box truck with hydraulic liftgate"])
    ws.append(["TRUCK_8T_HAZ", "Heavy Hazmat Truck 8T", 2, 8000, 35.0, 20, 1000, "hazmat,liftgate", "D1", "06:00", "20:00", 210, 1.9, 50, 500, "Hazmat-certified heavy freight truck"])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
