from __future__ import annotations

import os
import re
import sqlite3
from typing import Any, Dict, List, Optional

from app.vrp.geocoder import WA5TierGeocoder
from app.vrp.schemas import GeocodedLocation, LocationRow
from app.vrp.us_address import parse_freeform_us_address, parse_us_address


def _external_dpv_verify(parsed_dict: dict) -> Optional[Dict[str, Any]]:
    """
    Hook xác thực DPV (Delivery Point Validation) qua API ngoài (Smarty / Google Places / USPS).
    Chỉ kích hoạt nếu biến môi trường có cấu hình key; mặc định trả None để dùng Local DB + SCC.
    """
    smarty_id = os.environ.get("SMARTY_AUTH_ID", "").strip()
    google_key = os.environ.get("GOOGLE_PLACES_API_KEY", "").strip()
    usps_key = os.environ.get("USPS_API_KEY", "").strip()
    if not (smarty_id or google_key or usps_key):
        return None
    # Stub mở rộng: khi có API key thật, gọi HTTP verify tại đây và trả về {verified, lat, lon, formatted}
    return None


def verify_and_resolve_address(
    *,
    raw_address: str = "",
    house_number: str = "",
    street: str = "",
    city: str = "",
    state: str = "WA",
    zip_code: str = "",
    location_id: str = "",
    name: str = "",
    lat: Optional[float] = None,
    lon: Optional[float] = None,
    geocoder: WA5TierGeocoder,
    persist_confirmed: bool = False,
) -> Dict[str, Any]:
    """
    Quy trình Verify 2 Lớp trước khi ghi chính thức vào Database:
    - Lớp 1: Bóc tách & làm sạch chuỗi (usaddress CRF / libpostal adapter + USPS normalizer)
    - Lớp 2: Đối chiếu với database.sqlite (5 tầng) + Largest SCC (+ DPV ngoài nếu có key)
    """
    if raw_address.strip() and not street.strip():
        parsed = parse_freeform_us_address(raw_address)
        hn_str = str(parsed.house_number) if parsed.house_number is not None else ""
        st_str = parsed.street_clean
        ct_str = parsed.city_norm.title() if parsed.city_norm else city
        st_code = parsed.state_norm.upper()
        zp_str = parsed.zip5 or zip_code
    else:
        parsed = parse_us_address(
            house_number=house_number,
            street=street,
            city=city,
            state=state,
            zip_code=zip_code,
        )
        hn_str = house_number
        st_str = parsed.street_clean or street
        ct_str = city
        st_code = parsed.state_norm.upper()
        zp_str = parsed.zip5 or zip_code

    ext = _external_dpv_verify({
        "house_number": hn_str,
        "street": st_str,
        "city": ct_str,
        "state": st_code,
        "zip_code": zp_str,
    })
    if ext and ext.get("lat") is not None and ext.get("lon") is not None:
        lat = float(ext["lat"])
        lon = float(ext["lon"])

    lid = location_id.strip() or f"VERIFY_{abs(hash(parsed.canonical_key or raw_address)) % 1000000}"
    loc_row = LocationRow(
        location_id=lid,
        name=name,
        house_number=hn_str,
        street=st_str,
        city=ct_str,
        state=st_code,
        zip_code=zp_str,
        lat=lat,
        lon=lon,
    )
    resolved: GeocodedLocation = geocoder.resolve_location(loc_row)

    # POI / Landmark fallback (vd: "Pike Place Market Seattle WA" không có số nhà / đuôi St/Ave)
    if resolved.rejected and raw_address.strip() and (parsed.is_wa_state and parsed.is_wa_zip):
        cleaned_poi = re.sub(
            r"(?i)\b(?:wa|washington|seattle|bellevue|tacoma|redmond|kent|renton|everett|kirkland|lynnwood|tukwila|auburn|federal\s+way)\b",
            " ",
            raw_address,
        )
        cleaned_poi = re.sub(r"[,.;]+", " ", cleaned_poi)
        cleaned_poi = re.sub(r"\s+", " ", cleaned_poi).strip()
        if len(cleaned_poi) >= 3:
            poi_hits = suggest_locations(query=cleaned_poi, geocoder=geocoder, limit=1)
            if poi_hits and poi_hits[0].get("lat") is not None and poi_hits[0].get("lon") is not None:
                p_lat = float(poi_hits[0]["lat"])
                p_lon = float(poi_hits[0]["lon"])
                ok_s, s_lat, s_lon, s_dist, _ = geocoder._snap_point(p_lat, p_lon)
                if ok_s:
                    resolved.resolved_lat = p_lat
                    resolved.resolved_lon = p_lon
                    resolved.snapped_lat = s_lat
                    resolved.snapped_lon = s_lon
                    resolved.snap_dist_m = s_dist
                    resolved.tier = "T3_PLACES_FTS"
                    resolved.confidence = "medium"
                    resolved.rejected = False
                    resolved.reject_reason = None
                    resolved.source_detail = f"poi_fts_fallback:{poi_hits[0].get('label', cleaned_poi)}"

    persisted = False
    if (
        persist_confirmed
        and not resolved.rejected
        and resolved.snapped_lat is not None
        and resolved.snapped_lon is not None
        and geocoder.confirmation_store is not None
    ):
        geocoder.confirmation_store.confirm(
            location_id=lid,
            canonical_addr=parsed.canonical_key,
            lat=float(resolved.resolved_lat or resolved.snapped_lat),
            lon=float(resolved.resolved_lon or resolved.snapped_lon),
            snapped_lat=resolved.snapped_lat,
            snapped_lon=resolved.snapped_lon,
            snap_dist_m=resolved.snap_dist_m,
            driver_id="verifier",
            notes="verified_2stage",
        )
        persisted = True

    return {
        "verified": not resolved.rejected,
        "persisted": persisted,
        "parsed": {
            "house_number": parsed.house_number,
            "street_clean": parsed.street_clean,
            "street_osm_full": parsed.street_osm_full,
            "street_usps_short": parsed.street_usps_short,
            "city": ct_str,
            "state": st_code,
            "zip5": parsed.zip5,
            "is_wa_state": parsed.is_wa_state,
            "is_wa_zip": parsed.is_wa_zip,
            "canonical_key": parsed.canonical_key,
        },
        "resolved": resolved.dict(),
    }


def suggest_locations(
    *,
    query: str,
    geocoder: WA5TierGeocoder,
    session_locations: Optional[List[Dict[str, Any]]] = None,
    limit: int = 10,
) -> List[Dict[str, Any]]:
    """
    Gợi ý địa điểm cho ô nhập nhanh:
    1) Địa điểm đang có trong phiên ngày hôm nay
    2) Địa điểm đã xác nhận trong SQLite WAL (confirmed_locations)
    3) FTS5 trên OSM database.sqlite (places_fts)
    """
    q = (query or "").strip().lower()
    results: List[Dict[str, Any]] = []
    seen = set()

    # 1. Session locations
    for loc in (session_locations or []):
        text = f"{loc.get('location_id', '')} {loc.get('name', '')} {loc.get('raw_address', '')} {loc.get('city', '')}".lower()
        if not q or q in text:
            key = loc.get("location_id", text)
            if key not in seen:
                seen.add(key)
                results.append({
                    "source": "session",
                    "location_id": loc.get("location_id"),
                    "label": f"{loc.get('location_id')} — {loc.get('name') or loc.get('raw_address')}",
                    "lat": loc.get("snapped_lat") or loc.get("resolved_lat"),
                    "lon": loc.get("snapped_lon") or loc.get("resolved_lon"),
                    "raw_address": loc.get("raw_address") or loc.get("name") or loc.get("location_id"),
                })
                if len(results) >= limit:
                    return results

    if not q:
        return results

    # 2. Confirmed store
    if geocoder.confirmation_store is not None:
        for rec in geocoder.confirmation_store.list_recent(limit=50):
            if q in rec.location_id.lower() or q in rec.canonical_addr.lower():
                if rec.location_id not in seen:
                    seen.add(rec.location_id)
                    results.append({
                        "source": "confirmed",
                        "location_id": rec.location_id,
                        "label": f"[Đã xác nhận] {rec.location_id} ({rec.canonical_addr.replace('|', ' ').strip()})",
                        "lat": rec.snapped_lat or rec.lat,
                        "lon": rec.snapped_lon or rec.lon,
                        "raw_address": rec.canonical_addr.replace("|", ", "),
                    })
                    if len(results) >= limit:
                        return results

    # 3. OSM places_fts
    if geocoder.db_path and os.path.isfile(geocoder.db_path):
        tokens = [t.strip('"') for t in q.split() if t.strip()]
        if tokens:
            fts_q = " ".join(f'"{t}"*' for t in tokens)
            conn = sqlite3.connect(f"file:{geocoder.db_path}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute(
                    """
                    SELECT p.name, p.type, p.lat, p.lon
                    FROM places_fts f
                    JOIN places p ON f.rowid = p.id
                    WHERE places_fts MATCH ?
                      AND NOT (p.lat = 0.0 AND p.lon = 0.0)
                    LIMIT ?;
                    """,
                    (fts_q, limit),
                ).fetchall()
                if not rows and len(tokens) >= 2 and tokens[0].isdigit():
                    fts_q2 = " ".join(f'"{t}"*' for t in tokens[1:])
                    rows = conn.execute(
                        """
                        SELECT p.name, p.type, p.lat, p.lon
                        FROM places_fts f
                        JOIN places p ON f.rowid = p.id
                        WHERE places_fts MATCH ?
                          AND NOT (p.lat = 0.0 AND p.lon = 0.0)
                        LIMIT ?;
                        """,
                        (fts_q2, limit),
                    ).fetchall()
                for r in rows:
                    lbl = f"{r['name']} ({r['type']})"
                    if lbl not in seen:
                        seen.add(lbl)
                        results.append({
                            "source": "osm",
                            "location_id": None,
                            "label": lbl,
                            "lat": float(r["lat"]),
                            "lon": float(r["lon"]),
                            "raw_address": r["name"],
                        })
                        if len(results) >= limit:
                            break
            finally:
                conn.close()

    return results
