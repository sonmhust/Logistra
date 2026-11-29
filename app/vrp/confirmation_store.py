from __future__ import annotations

import datetime as dt
import os
import sqlite3
import threading
from dataclasses import dataclass
from typing import List, Optional


@dataclass
class ConfirmedLocationRecord:
    location_id: str
    canonical_addr: str
    lat: float
    lon: float
    snapped_lat: Optional[float]
    snapped_lon: Optional[float]
    snap_dist_m: Optional[float]
    driver_id: str
    vehicle_id: str
    notes: str
    confirm_count: int
    updated_at: str


class DriverConfirmationStore:
    """Thread-safe SQLite WAL store for Tier-2 driver-confirmed GPS coordinates."""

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
                CREATE TABLE IF NOT EXISTS confirmed_locations (
                    location_id   TEXT PRIMARY KEY,
                    canonical_addr TEXT NOT NULL DEFAULT '',
                    lat           REAL NOT NULL,
                    lon           REAL NOT NULL,
                    snapped_lat   REAL,
                    snapped_lon   REAL,
                    snap_dist_m   REAL,
                    driver_id     TEXT NOT NULL DEFAULT '',
                    vehicle_id    TEXT NOT NULL DEFAULT '',
                    notes         TEXT NOT NULL DEFAULT '',
                    confirm_count INTEGER NOT NULL DEFAULT 1,
                    updated_at    TEXT NOT NULL
                );
                """
            )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_confirmed_canonical
                ON confirmed_locations(canonical_addr);
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _to_record(row: sqlite3.Row) -> ConfirmedLocationRecord:
        return ConfirmedLocationRecord(
            location_id=row["location_id"],
            canonical_addr=row["canonical_addr"],
            lat=float(row["lat"]),
            lon=float(row["lon"]),
            snapped_lat=row["snapped_lat"],
            snapped_lon=row["snapped_lon"],
            snap_dist_m=row["snap_dist_m"],
            driver_id=row["driver_id"],
            vehicle_id=row["vehicle_id"],
            notes=row["notes"],
            confirm_count=int(row["confirm_count"]),
            updated_at=row["updated_at"],
        )

    def lookup(
        self,
        location_id: str,
        canonical_addr: str = "",
    ) -> Optional[ConfirmedLocationRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM confirmed_locations WHERE location_id = ? LIMIT 1;",
                (location_id,),
            ).fetchone()
            if row is not None:
                return self._to_record(row)
            if canonical_addr and canonical_addr.strip("|"):
                row = self._conn.execute(
                    """
                    SELECT * FROM confirmed_locations
                    WHERE canonical_addr = ?
                    ORDER BY confirm_count DESC, updated_at DESC
                    LIMIT 1;
                    """,
                    (canonical_addr,),
                ).fetchone()
                if row is not None:
                    return self._to_record(row)
        return None

    def get_by_id(self, location_id: str) -> Optional[ConfirmedLocationRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM confirmed_locations WHERE location_id = ? LIMIT 1;",
                (location_id,),
            ).fetchone()
            return self._to_record(row) if row is not None else None

    def confirm(
        self,
        *,
        location_id: str,
        lat: float,
        lon: float,
        canonical_addr: str = "",
        snapped_lat: Optional[float] = None,
        snapped_lon: Optional[float] = None,
        snap_dist_m: Optional[float] = None,
        driver_id: str = "",
        vehicle_id: str = "",
        notes: str = "",
    ) -> ConfirmedLocationRecord:
        now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._lock:
            existing = self._conn.execute(
                "SELECT confirm_count, canonical_addr FROM confirmed_locations WHERE location_id = ?;",
                (location_id,),
            ).fetchone()
            eff_canon = canonical_addr or (existing["canonical_addr"] if existing else "")
            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO confirmed_locations (
                        location_id, canonical_addr, lat, lon,
                        snapped_lat, snapped_lon, snap_dist_m,
                        driver_id, vehicle_id, notes, confirm_count, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?);
                    """,
                    (
                        location_id,
                        eff_canon,
                        lat,
                        lon,
                        snapped_lat,
                        snapped_lon,
                        snap_dist_m,
                        driver_id,
                        vehicle_id,
                        notes,
                        now_iso,
                    ),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE confirmed_locations
                    SET canonical_addr = ?,
                        lat = ?,
                        lon = ?,
                        snapped_lat = ?,
                        snapped_lon = ?,
                        snap_dist_m = ?,
                        driver_id = ?,
                        vehicle_id = ?,
                        notes = ?,
                        confirm_count = confirm_count + 1,
                        updated_at = ?
                    WHERE location_id = ?;
                    """,
                    (
                        eff_canon,
                        lat,
                        lon,
                        snapped_lat,
                        snapped_lon,
                        snap_dist_m,
                        driver_id,
                        vehicle_id,
                        notes,
                        now_iso,
                        location_id,
                    ),
                )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM confirmed_locations WHERE location_id = ?;",
                (location_id,),
            ).fetchone()
            assert row is not None
            return self._to_record(row)

    def list_recent(self, limit: int = 50) -> List[ConfirmedLocationRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM confirmed_locations ORDER BY updated_at DESC LIMIT ?;",
                (max(1, limit),),
            ).fetchall()
            return [self._to_record(r) for r in rows]
