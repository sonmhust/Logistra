from __future__ import annotations

import io
import math
import os
import sqlite3
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

from app.coverage import point_in_coverage
from app.vrp.confirmation_store import DriverConfirmationStore
from app.vrp.schemas import (
    GeocodeConfidence,
    GeocodedLocation,
    GeocodeTier,
    LocationRow,
)
from app.vrp.us_address import parse_us_address

# Tham chiếu tâm các thành phố lớn bang Washington CHỈ dùng để xếp hạng ứng viên trùng tên đường;
# TUYỆT ĐỐI KHÔNG dùng làm tọa độ giao hàng fallback (sẽ bị REJECT ở Tầng 5).
WA_CITY_ANCHORS: Dict[str, Tuple[float, float]] = {
    "seattle": (47.6062, -122.3321),
    "bellevue": (47.6101, -122.2015),
    "tacoma": (47.2529, -122.4443),
    "spokane": (47.6588, -117.4260),
    "vancouver": (45.6387, -122.6615),
    "kent": (47.3809, -122.2348),
    "everett": (47.9790, -122.2021),
    "renton": (47.4829, -122.2171),
    "federal way": (47.3223, -122.3126),
    "kirkland": (47.6769, -122.2060),
    "redmond": (47.6740, -122.1215),
    "auburn": (47.3073, -122.2285),
    "puyallup": (47.1854, -122.2929),
    "olympia": (47.0379, -122.9007),
    "lacey": (47.0343, -122.8232),
    "lakewood": (47.1718, -122.5185),
    "bellingham": (48.7519, -122.4787),
    "yakima": (46.6021, -120.5059),
    "kennewick": (46.2112, -119.1372),
    "pasco": (46.2396, -119.1006),
    "richland": (46.2857, -119.2845),
    "lynnwood": (47.8209, -122.3151),
    "bothell": (47.7623, -122.2054),
    "marysville": (48.0518, -122.1771),
    "bremerton": (47.5673, -122.6329),
    "wenatchee": (47.4235, -120.3103),
    "tukwila": (47.4740, -122.2610),
    "sea tac": (47.4485, -122.2922),
    "seatac": (47.4485, -122.2922),
    "burien": (47.4704, -122.3468),
    "issauah": (47.5301, -122.0326),
    "issaquah": (47.5301, -122.0326),
}

_STREET_POI_TYPES = {
    "street",
    "highway",
    "road",
    "residential",
    "tertiary",
    "secondary",
    "primary",
    "trunk",
    "motorway",
    "unclassified",
    "service",
    "living_street",
}


def _is_street_type(ptype: str) -> bool:
    pt = (ptype or "").lower()
    return pt.startswith("street:") or pt in _STREET_POI_TYPES


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def _escape_fts5(text: str) -> str:
    tokens = [t.strip('"') for t in (text or "").split() if t.strip()]
    if not tokens:
        return ""
    return " ".join(f'"{t}"' for t in tokens)


class WA5TierGeocoder:
    """5-Tier Washington State Geocoding Pipeline + Largest-SCC snap + Locations_resolved exporter."""

    def __init__(
        self,
        *,
        db_path: Optional[str] = None,
        confirmation_store: Optional[DriverConfirmationStore] = None,
        routing_engine_mod: Any = None,
        cch_ctx: Any = None,
        snap_tree: Any = None,
        coverage_data: Optional[dict] = None,
        max_snap_dist_m: float = 5000.0,
        snap_fn: Optional[Callable[[float, float], Tuple[bool, float, float, float, str]]] = None,
        snap_batch_fn: Optional[Callable[[List[Tuple[float, float]], float], List[Dict[str, Any]]]] = None,
    ):
        self.db_path = db_path
        self.confirmation_store = confirmation_store
        self.routing_engine = routing_engine_mod
        self.cch_ctx = cch_ctx
        self.snap_tree = snap_tree
        self.coverage_data = coverage_data
        self.max_snap_dist_m = max_snap_dist_m
        self.snap_fn = snap_fn
        self.snap_batch_fn = snap_batch_fn
        self._has_addr_city_zip = False
        if db_path and os.path.isfile(db_path):
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(addr_ranges);").fetchall()}
                self._has_addr_city_zip = ("city_norm" in cols and "zip5" in cols)
            except Exception:
                self._has_addr_city_zip = False
            finally:
                conn.close()

    def _open_ro(self) -> Optional[sqlite3.Connection]:
        if not self.db_path or not os.path.isfile(self.db_path):
            return None
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    def _snap_point(self, lat: float, lon: float) -> Tuple[bool, float, float, float, str]:
        if self.snap_fn is not None:
            return self.snap_fn(lat, lon)

        if self.cch_ctx is not None and hasattr(self.cch_ctx, "is_within_bounds"):
            if not self.cch_ctx.is_within_bounds(lat, lon):
                return False, lat, lon, -1.0, "OUT_OF_MAP_BOUNDS"

        rings = self.coverage_data.get("rings") if self.coverage_data else None
        if rings and not point_in_coverage(lat, lon, rings):
            return False, lat, lon, -1.0, "OUT_OF_COVERAGE_MASK"

        if self.routing_engine is not None and self.snap_tree is not None and self.cch_ctx is not None:
            sr = self.routing_engine.snap_nearest_cch_cached(self.snap_tree, self.cch_ctx, lat, lon)
            if not sr.valid or sr.dist_m > self.max_snap_dist_m:
                return False, lat, lon, (sr.dist_m if sr.valid else -1.0), "SNAP_TOO_FAR"
            return True, float(sr.proj_lat), float(sr.proj_lon), float(sr.dist_m), "ok"

        if self.snap_batch_fn is not None:
            results = self.snap_batch_fn([(float(lat), float(lon))], float(self.max_snap_dist_m))
            if not results:
                raise RuntimeError("snap_batch_fn returned empty response")
            item = results[0]
            ok = bool(item.get("valid", False))
            s_lat = float(item.get("lat", item.get("proj_lat", lat)))
            s_lon = float(item.get("lon", item.get("proj_lon", lon)))
            s_dist = float(item.get("dist_m", item.get("snap_dist_m", 0.0 if ok else -1.0)))
            reason = str(item.get("reason") or ("ok" if ok else "SNAP_FAILED"))
            return ok, s_lat, s_lon, s_dist, reason

        return True, lat, lon, 0.0, "ok"

    def _city_anchor(self, city_norm: str) -> Tuple[float, float]:
        if city_norm in WA_CITY_ANCHORS:
            return WA_CITY_ANCHORS[city_norm]
        if self.cch_ctx is not None and hasattr(self.cch_ctx, "center_lat"):
            return float(self.cch_ctx.center_lat), float(self.cch_ctx.center_lon)
        return WA_CITY_ANCHORS["seattle"]

    def _query_places_candidates(
        self,
        conn: sqlite3.Connection,
        query_norm: str,
        anchor_lat: float,
        anchor_lon: float,
        limit: int = 8,
    ) -> List[sqlite3.Row]:
        fts = _escape_fts5(query_norm)
        if not fts:
            return []
        sql = """
            SELECT p.name, p.type, p.lat, p.lon, p.name_norm,
                   (((p.lat - ?) * (p.lat - ?)) + ((p.lon - ?) * (p.lon - ?) * 0.45)) AS dist2
            FROM places_fts f
            JOIN places p ON f.rowid = p.id
            WHERE places_fts MATCH ?
              AND NOT (p.lat = 0.0 AND p.lon = 0.0)
            ORDER BY (
                CASE WHEN p.name_norm = ? THEN 0.0 ELSE 0.25 END
            ) + dist2 ASC
            LIMIT ?;
        """
        return conn.execute(
            sql,
            (anchor_lat, anchor_lat, anchor_lon, anchor_lon, fts, query_norm, limit),
        ).fetchall()

    def _tier3_poi_lookup(
        self,
        conn: sqlite3.Connection,
        loc: LocationRow,
        parsed,
        anchor_lat: float,
        anchor_lon: float,
    ) -> Optional[Tuple[float, float, str]]:
        candidates_queries: List[str] = []
        if parsed.house_number is not None and parsed.street_variants:
            for sv in parsed.street_variants[:3]:
                candidates_queries.append(f"{parsed.house_number} {sv}")
        if loc.name.strip():
            nm = " ".join(loc.name.lower().split())
            if nm not in candidates_queries:
                candidates_queries.append(nm)

        max_city_km = 55.0 if parsed.city_norm in WA_CITY_ANCHORS else 300.0
        for qn in candidates_queries:
            rows = self._query_places_candidates(conn, qn, anchor_lat, anchor_lon, limit=8)
            for row in rows:
                ptype = (row["type"] or "").lower()
                if _is_street_type(ptype):
                    continue
                la, lo = float(row["lat"]), float(row["lon"])
                if parsed.city_norm in WA_CITY_ANCHORS:
                    if _haversine_km(anchor_lat, anchor_lon, la, lo) > max_city_km:
                        continue
                return la, lo, f"places:{row['name']} ({ptype})"
        return None

    def _tier4_interpolate_lookup(
        self,
        conn: sqlite3.Connection,
        parsed,
        anchor_lat: float,
        anchor_lon: float,
    ) -> Optional[Tuple[float, float, str]]:
        if parsed.house_number is None or not parsed.street_variants:
            return None
        hn = parsed.house_number
        parities = [parsed.parity, "all"] if parsed.parity in ("even", "odd") else ["all", "even", "odd"]

        for sv in parsed.street_variants:
            for par in parities:
                if self._has_addr_city_zip:
                    sql = """
                        SELECT num_start, num_end, lat_start, lon_start, lat_end, lon_end, interp_type, city_norm, zip5
                        FROM addr_ranges
                        WHERE street_norm = ?
                          AND num_start <= ? AND num_end >= ?
                          AND interp_type = ?
                        ORDER BY
                          CASE WHEN ? != '' AND zip5 = ? THEN 0 ELSE 1 END,
                          CASE WHEN ? != '' AND city_norm = ? THEN 0 ELSE 1 END,
                          (((lat_start + lat_end) * 0.5 - ?) * ((lat_start + lat_end) * 0.5 - ?)
                           + ((lon_start + lon_end) * 0.5 - ?) * ((lon_start + lon_end) * 0.5 - ?) * 0.45),
                          ABS(num_start + num_end - ? * 2)
                        LIMIT 1;
                    """
                    row = conn.execute(
                        sql,
                        (
                            sv, hn, hn, par,
                            parsed.zip5, parsed.zip5,
                            parsed.city_norm, parsed.city_norm,
                            anchor_lat, anchor_lat, anchor_lon, anchor_lon,
                            hn,
                        ),
                    ).fetchone()
                else:
                    sql = """
                        SELECT num_start, num_end, lat_start, lon_start, lat_end, lon_end, interp_type
                        FROM addr_ranges
                        WHERE street_norm = ?
                          AND num_start <= ? AND num_end >= ?
                          AND interp_type = ?
                        ORDER BY
                          (((lat_start + lat_end) * 0.5 - ?) * ((lat_start + lat_end) * 0.5 - ?)
                           + ((lon_start + lon_end) * 0.5 - ?) * ((lon_start + lon_end) * 0.5 - ?) * 0.45),
                          ABS(num_start + num_end - ? * 2)
                        LIMIT 1;
                    """
                    row = conn.execute(
                        sql,
                        (
                            sv, hn, hn, par,
                            anchor_lat, anchor_lat, anchor_lon, anchor_lon,
                            hn,
                        ),
                    ).fetchone()
                if row is not None:
                    ns, ne = int(row["num_start"]), int(row["num_end"])
                    ls, los = float(row["lat_start"]), float(row["lon_start"])
                    le, loe = float(row["lat_end"]), float(row["lon_end"])
                    if parsed.city_norm in WA_CITY_ANCHORS:
                        mid_lat = 0.5 * (ls + le)
                        mid_lon = 0.5 * (los + loe)
                        if _haversine_km(anchor_lat, anchor_lon, mid_lat, mid_lon) > 60.0:
                            continue
                    if ne != ns:
                        t = (hn - ns) / float(ne - ns)
                        lat = ls + t * (le - ls)
                        lon = los + t * (loe - los)
                    else:
                        lat, lon = ls, los
                    return lat, lon, f"addr_ranges:{sv}[{ns}-{ne},{par}]"
        return None

    def _tier5_street_midpoint_lookup(
        self,
        conn: sqlite3.Connection,
        parsed,
        anchor_lat: float,
        anchor_lon: float,
    ) -> Optional[Tuple[float, float, str]]:
        if not parsed.street_variants:
            return None
        max_city_km = 55.0 if parsed.city_norm in WA_CITY_ANCHORS else 300.0
        for sv in parsed.street_variants[:4]:
            rows = self._query_places_candidates(conn, sv, anchor_lat, anchor_lon, limit=8)
            for row in rows:
                ptype = (row["type"] or "").lower()
                if not _is_street_type(ptype):
                    continue
                if row["name_norm"] != sv and sv not in (row["name_norm"] or ""):
                    continue
                la, lo = float(row["lat"]), float(row["lon"])
                if parsed.city_norm in WA_CITY_ANCHORS:
                    if _haversine_km(anchor_lat, anchor_lon, la, lo) > max_city_km:
                        continue
                return la, lo, f"street_midpoint:{row['name']} ({ptype})"
        return None

    def resolve_location(self, loc: LocationRow, conn: Optional[sqlite3.Connection] = None) -> GeocodedLocation:
        parsed = parse_us_address(
            house_number=loc.house_number,
            street=loc.street,
            city=loc.city,
            state=loc.state,
            zip_code=loc.zip_code,
        )
        base = GeocodedLocation(
            location_id=loc.location_id,
            name=loc.name,
            raw_address=parsed.raw_full,
            normalized_address=parsed.canonical_key,
            city=loc.city,
            state=parsed.state_norm.upper(),
            zip_code=parsed.zip5 or loc.zip_code,
        )

        if parsed.zip5 and parsed.street_clean.strip() == parsed.zip5:
            parsed.street_variants.clear()

        # Tầng 1: Tọa độ cung cấp sẵn trong XLSX
        if loc.lat is not None and loc.lon is not None:
            ok, s_lat, s_lon, s_dist, reason = self._snap_point(loc.lat, loc.lon)
            if ok:
                base.resolved_lat = loc.lat
                base.resolved_lon = loc.lon
                base.snapped_lat = s_lat
                base.snapped_lon = s_lon
                base.snap_dist_m = round(s_dist, 2)
                base.tier = GeocodeTier.EXACT_PROVIDED
                base.confidence = GeocodeConfidence.HIGH
                base.source_detail = "xlsx_provided"
                return base
            base.rejected = True
            base.reject_reason = f"PROVIDED_COORDS_{reason}"
            base.source_detail = "xlsx_provided_invalid"
            return base

        if not parsed.is_wa_state or not parsed.is_wa_zip:
            base.rejected = True
            base.reject_reason = "OUT_OF_WASHINGTON_SERVICE_AREA"
            return base

        # Tầng 2: Tọa độ đã được tài xế/điều phối xác nhận thực tế
        if self.confirmation_store is not None:
            conf = self.confirmation_store.lookup(loc.location_id, parsed.canonical_key)
            if conf is not None:
                ok, s_lat, s_lon, s_dist, reason = self._snap_point(conf.lat, conf.lon)
                if ok:
                    base.resolved_lat = conf.lat
                    base.resolved_lon = conf.lon
                    base.snapped_lat = s_lat
                    base.snapped_lon = s_lon
                    base.snap_dist_m = round(s_dist, 2)
                    base.tier = GeocodeTier.DRIVER_CONFIRMED
                    base.confidence = GeocodeConfidence.HIGH
                    base.source_detail = f"confirmed(count={conf.confirm_count},driver={conf.driver_id})"
                    return base

        anchor_lat, anchor_lon = self._city_anchor(parsed.city_norm)
        own_conn = conn is None
        ro_conn = conn if conn is not None else self._open_ro()
        if ro_conn is None:
            base.rejected = True
            base.reject_reason = "GEOCODER_DB_UNAVAILABLE"
            return base

        try:
            # Tầng 3: POI / Địa chỉ khớp chính xác trong OSM
            t3 = self._tier3_poi_lookup(ro_conn, loc, parsed, anchor_lat, anchor_lon)
            if t3 is not None:
                la, lo, detail = t3
                ok, s_lat, s_lon, s_dist, _ = self._snap_point(la, lo)
                if ok:
                    base.resolved_lat = la
                    base.resolved_lon = lo
                    base.snapped_lat = s_lat
                    base.snapped_lon = s_lon
                    base.snap_dist_m = round(s_dist, 2)
                    base.tier = GeocodeTier.EXACT_POI_ADDRESS
                    base.confidence = GeocodeConfidence.HIGH
                    base.source_detail = detail
                    return base

            # Tầng 4: Nội suy tuyến tính theo dải số nhà (OSM / TIGER)
            t4 = self._tier4_interpolate_lookup(ro_conn, parsed, anchor_lat, anchor_lon)
            if t4 is not None:
                la, lo, detail = t4
                ok, s_lat, s_lon, s_dist, _ = self._snap_point(la, lo)
                if ok:
                    base.resolved_lat = la
                    base.resolved_lon = lo
                    base.snapped_lat = s_lat
                    base.snapped_lon = s_lon
                    base.snap_dist_m = round(s_dist, 2)
                    base.tier = GeocodeTier.INTERPOLATED_RANGE
                    base.confidence = GeocodeConfidence.MEDIUM
                    base.source_detail = detail
                    return base

            # Tầng 5: Trung tâm đoạn đường -> cảnh báo cần review tay
            t5 = self._tier5_street_midpoint_lookup(ro_conn, parsed, anchor_lat, anchor_lon)
            if t5 is not None:
                la, lo, detail = t5
                ok, s_lat, s_lon, s_dist, _ = self._snap_point(la, lo)
                if ok:
                    base.resolved_lat = la
                    base.resolved_lon = lo
                    base.snapped_lat = s_lat
                    base.snapped_lon = s_lon
                    base.snap_dist_m = round(s_dist, 2)
                    base.tier = GeocodeTier.STREET_MIDPOINT
                    base.confidence = GeocodeConfidence.LOW
                    base.needs_review = True
                    base.source_detail = detail
                    return base

            # Từ chối tâm ZIP / Không tìm thấy địa chỉ đủ tin cậy
            base.tier = GeocodeTier.REJECTED
            base.confidence = GeocodeConfidence.NONE
            base.rejected = True
            if parsed.zip5 and not parsed.street_variants and not loc.name.strip():
                base.reject_reason = "ZIP_CENTROID_REJECTED"
            else:
                base.reject_reason = "ADDRESS_NOT_FOUND_NO_ZIP_FALLBACK"
            base.source_detail = "rejected_no_zip_fallback"
            return base
        finally:
            if own_conn:
                ro_conn.close()

    def _next_batch_candidate(
        self,
        loc: LocationRow,
        parsed: Any,
        anchor_lat: float,
        anchor_lon: float,
        ro_conn: Optional[sqlite3.Connection],
        min_stage: int,
    ) -> Tuple[Optional[Tuple[int, float, float, GeocodeTier, GeocodeConfidence, bool, str]], Optional[str]]:
        """Find the next geocoding tier candidate (stage 2..5) for resolve_batch."""
        if min_stage <= 2 and self.confirmation_store is not None:
            conf = self.confirmation_store.lookup(loc.location_id, parsed.canonical_key)
            if conf is not None:
                return (
                    2,
                    float(conf.lat),
                    float(conf.lon),
                    GeocodeTier.DRIVER_CONFIRMED,
                    GeocodeConfidence.HIGH,
                    False,
                    f"confirmed(count={conf.confirm_count},driver={conf.driver_id})",
                ), None

        if ro_conn is None:
            return None, "GEOCODER_DB_UNAVAILABLE"

        if min_stage <= 3:
            t3 = self._tier3_poi_lookup(ro_conn, loc, parsed, anchor_lat, anchor_lon)
            if t3 is not None:
                la, lo, detail = t3
                return (
                    3,
                    float(la),
                    float(lo),
                    GeocodeTier.EXACT_POI_ADDRESS,
                    GeocodeConfidence.HIGH,
                    False,
                    detail,
                ), None

        if min_stage <= 4:
            t4 = self._tier4_interpolate_lookup(ro_conn, parsed, anchor_lat, anchor_lon)
            if t4 is not None:
                la, lo, detail = t4
                return (
                    4,
                    float(la),
                    float(lo),
                    GeocodeTier.INTERPOLATED_RANGE,
                    GeocodeConfidence.MEDIUM,
                    False,
                    detail,
                ), None

        if min_stage <= 5:
            t5 = self._tier5_street_midpoint_lookup(ro_conn, parsed, anchor_lat, anchor_lon)
            if t5 is not None:
                la, lo, detail = t5
                return (
                    5,
                    float(la),
                    float(lo),
                    GeocodeTier.STREET_MIDPOINT,
                    GeocodeConfidence.LOW,
                    True,
                    detail,
                ), None

        return None, None

    def _resolve_batch_with_snap_fn(
        self,
        locs: List[LocationRow],
        ro_conn: Optional[sqlite3.Connection],
        batch_fn: Callable[[List[Tuple[float, float]], float], List[Dict[str, Any]]],
    ) -> List[GeocodedLocation]:
        results: List[Optional[GeocodedLocation]] = [None] * len(locs)
        pending: List[Dict[str, Any]] = []
        rings = self.coverage_data.get("rings") if self.coverage_data else None

        for idx, loc in enumerate(locs):
            parsed = parse_us_address(
                house_number=loc.house_number,
                street=loc.street,
                city=loc.city,
                state=loc.state,
                zip_code=loc.zip_code,
            )
            base = GeocodedLocation(
                location_id=loc.location_id,
                name=loc.name,
                raw_address=parsed.raw_full,
                normalized_address=parsed.canonical_key,
                city=loc.city,
                state=parsed.state_norm.upper(),
                zip_code=parsed.zip5 or loc.zip_code,
            )
            if parsed.zip5 and parsed.street_clean.strip() == parsed.zip5:
                parsed.street_variants.clear()

            if loc.lat is not None and loc.lon is not None:
                pending.append({
                    "idx": idx,
                    "loc": loc,
                    "parsed": parsed,
                    "base": base,
                    "anchor": (float(loc.lat), float(loc.lon)),
                    "cand": (
                        1,
                        float(loc.lat),
                        float(loc.lon),
                        GeocodeTier.EXACT_PROVIDED,
                        GeocodeConfidence.HIGH,
                        False,
                        "xlsx_provided",
                    ),
                })
                continue

            if not parsed.is_wa_state or not parsed.is_wa_zip:
                base.rejected = True
                base.reject_reason = "OUT_OF_WASHINGTON_SERVICE_AREA"
                results[idx] = base
                continue

            anchor_lat, anchor_lon = self._city_anchor(parsed.city_norm)
            cand, err_reason = self._next_batch_candidate(loc, parsed, anchor_lat, anchor_lon, ro_conn, min_stage=2)
            if err_reason is not None:
                base.rejected = True
                base.reject_reason = err_reason
                results[idx] = base
                continue
            if cand is None:
                base.tier = GeocodeTier.REJECTED
                base.confidence = GeocodeConfidence.NONE
                base.rejected = True
                if parsed.zip5 and not parsed.street_variants and not loc.name.strip():
                    base.reject_reason = "ZIP_CENTROID_REJECTED"
                else:
                    base.reject_reason = "ADDRESS_NOT_FOUND_NO_ZIP_FALLBACK"
                base.source_detail = "rejected_no_zip_fallback"
                results[idx] = base
                continue

            pending.append({
                "idx": idx,
                "loc": loc,
                "parsed": parsed,
                "base": base,
                "anchor": (anchor_lat, anchor_lon),
                "cand": cand,
            })

        while pending:
            next_pending: List[Dict[str, Any]] = []
            rpc_items: List[Dict[str, Any]] = []
            rpc_points: List[Tuple[float, float]] = []

            for item in pending:
                stage, la, lo, tier, conf, needs_review, detail = item["cand"]
                if rings and not point_in_coverage(la, lo, rings):
                    item["snap_outcome"] = (False, la, lo, -1.0, "OUT_OF_COVERAGE_MASK")
                    next_pending.append(item)
                else:
                    rpc_items.append(item)
                    rpc_points.append((float(la), float(lo)))

            if rpc_points:
                snap_res = batch_fn(rpc_points, float(self.max_snap_dist_m))
                if len(snap_res) != len(rpc_points):
                    raise RuntimeError(
                        f"snap_batch_fn returned {len(snap_res)} items for {len(rpc_points)} points"
                    )
                for item, sr in zip(rpc_items, snap_res):
                    _, la, lo, _, _, _, _ = item["cand"]
                    ok = bool(sr.get("valid", False))
                    s_lat = float(sr.get("lat", sr.get("proj_lat", la)))
                    s_lon = float(sr.get("lon", sr.get("proj_lon", lo)))
                    s_dist = float(sr.get("dist_m", sr.get("snap_dist_m", 0.0 if ok else -1.0)))
                    reason = str(sr.get("reason") or ("ok" if ok else "SNAP_FAILED"))
                    item["snap_outcome"] = (ok, s_lat, s_lon, s_dist, reason)
                    next_pending.append(item)

            fallback_pending: List[Dict[str, Any]] = []
            for item in next_pending:
                idx = item["idx"]
                loc = item["loc"]
                parsed = item["parsed"]
                base = item["base"]
                stage, la, lo, tier, conf, needs_review, detail = item["cand"]
                ok, s_lat, s_lon, s_dist, reason = item["snap_outcome"]

                if ok:
                    base.resolved_lat = la
                    base.resolved_lon = lo
                    base.snapped_lat = s_lat
                    base.snapped_lon = s_lon
                    base.snap_dist_m = round(s_dist, 2)
                    base.tier = tier
                    base.confidence = conf
                    base.needs_review = needs_review
                    base.source_detail = detail
                    results[idx] = base
                    continue

                if stage == 1:
                    base.rejected = True
                    base.reject_reason = f"PROVIDED_COORDS_{reason}"
                    base.source_detail = "xlsx_provided_invalid"
                    results[idx] = base
                    continue

                anchor_lat, anchor_lon = item["anchor"]
                nxt_cand, err_reason = self._next_batch_candidate(
                    loc, parsed, anchor_lat, anchor_lon, ro_conn, min_stage=stage + 1
                )
                if err_reason is not None:
                    base.rejected = True
                    base.reject_reason = err_reason
                    results[idx] = base
                    continue
                if nxt_cand is None:
                    base.tier = GeocodeTier.REJECTED
                    base.confidence = GeocodeConfidence.NONE
                    base.rejected = True
                    if parsed.zip5 and not parsed.street_variants and not loc.name.strip():
                        base.reject_reason = "ZIP_CENTROID_REJECTED"
                    else:
                        base.reject_reason = "ADDRESS_NOT_FOUND_NO_ZIP_FALLBACK"
                    base.source_detail = "rejected_no_zip_fallback"
                    results[idx] = base
                    continue

                item["cand"] = nxt_cand
                fallback_pending.append(item)

            pending = fallback_pending

        return [r for r in results if r is not None]

    def resolve_batch(
        self,
        locations: Iterable[LocationRow],
        snap_batch_fn: Optional[Callable[[List[Tuple[float, float]], float], List[Dict[str, Any]]]] = None,
    ) -> List[GeocodedLocation]:
        locs = list(locations)
        if not locs:
            return []
        batch_fn = snap_batch_fn if snap_batch_fn is not None else self.snap_batch_fn
        ro_conn = self._open_ro()
        try:
            if batch_fn is not None:
                return self._resolve_batch_with_snap_fn(locs, ro_conn, batch_fn)
            return [self.resolve_location(loc, conn=ro_conn) for loc in locs]
        finally:
            if ro_conn is not None:
                ro_conn.close()


def export_locations_resolved_xlsx(resolved: List[GeocodedLocation]) -> bytes:
    """Export geocoded locations into a styled Locations_resolved Excel workbook."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Locations_resolved"

    headers = [
        "location_id",
        "name",
        "raw_address",
        "city",
        "state",
        "zip_code",
        "geocode_tier",
        "confidence",
        "needs_review",
        "rejected",
        "reject_reason",
        "resolved_lat",
        "resolved_lon",
        "snapped_lat",
        "snapped_lon",
        "snap_dist_m",
        "source_detail",
    ]
    ws.append(headers)

    header_fill = PatternFill(start_color="1F2937", end_color="1F2937", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = header_font

    warn_fill = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
    err_fill = PatternFill(start_color="FEE2E2", end_color="FEE2E2", fill_type="solid")

    for r_idx, loc in enumerate(resolved, start=2):
        ws.append([
            loc.location_id,
            loc.name,
            loc.raw_address,
            loc.city,
            loc.state,
            loc.zip_code,
            loc.tier.value,
            loc.confidence.value,
            "YES" if loc.needs_review else "NO",
            "YES" if loc.rejected else "NO",
            loc.reject_reason or "",
            loc.resolved_lat,
            loc.resolved_lon,
            loc.snapped_lat,
            loc.snapped_lon,
            loc.snap_dist_m,
            loc.source_detail,
        ])
        if loc.rejected:
            for c in ws[r_idx]:
                c.fill = err_fill
        elif loc.needs_review:
            for c in ws[r_idx]:
                c.fill = warn_fill

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
