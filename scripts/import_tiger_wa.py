#!/usr/bin/env python3
"""
Stream US Census TIGER/Line 2024 Washington State address range shapefiles (ADDRFEAT)
county-by-county into SQLite `addr_ranges` while keeping peak RAM well below 3 GB.

Usage (inside Docker or local Python with pyshp / shapefile or stdlib struct DBF reader):
  python3 scripts/import_tiger_wa.py --db /app/data/database.sqlite --counties 53033,53053
  (Default WA King=53033, Pierce=53053, Snohomish=53061, Spokane=53063, Clark=53011)
"""
from __future__ import annotations

import argparse
import io
import os
import sqlite3
import struct
import sys
import urllib.request
import zipfile
from typing import Dict, Iterator, List, Tuple

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from app.vrp.us_address import parse_us_address

WA_PRIORITY_COUNTIES = ["53033", "53053", "53061", "53063", "53011", "53067"]
TIGER_URL_TMPL = "https://www2.census.gov/geo/tiger/TIGER2024/ADDRFEAT/tl_2024_{fips}_addrfeat.zip"


def _iter_dbf_records(dbf_bytes: bytes) -> Iterator[Dict[str, str]]:
    """Minimal dependency-free DBF parser for TIGER ADDRFEAT attributes."""
    num_records, header_len, rec_len = struct.unpack("<IHH", dbf_bytes[4:12])
    fields: List[Tuple[str, int, int]] = []
    pos = 32
    offset = 1
    while pos < header_len - 1 and dbf_bytes[pos] != 0x0D:
        name = dbf_bytes[pos : pos + 11].split(b"\x00", 1)[0].decode("ascii", errors="ignore")
        flen = dbf_bytes[pos + 16]
        fields.append((name, offset, flen))
        offset += flen
        pos += 32

    base = header_len
    for i in range(num_records):
        rec = dbf_bytes[base + i * rec_len : base + (i + 1) * rec_len]
        if not rec or rec[0:1] == b"*":
            continue
        out: Dict[str, str] = {}
        for fname, foff, flen in fields:
            out[fname] = rec[foff : foff + flen].decode("latin1", errors="ignore").strip()
        yield out


def _iter_shp_endpoints(shp_bytes: bytes) -> Iterator[Tuple[float, float, float, float]]:
    """Minimal dependency-free SHP polyline start/end coordinate reader (WGS84 lon/lat)."""
    pos = 100
    total = len(shp_bytes)
    while pos + 8 <= total:
        _, content_words = struct.unpack(">II", shp_bytes[pos : pos + 8])
        content_len = content_words * 2
        rec_start = pos + 8
        pos = rec_start + content_len
        if rec_start + 44 > total:
            break
        stype = struct.unpack("<i", shp_bytes[rec_start : rec_start + 4])[0]
        if stype not in (3, 13, 23):  # PolyLine variants
            yield (0.0, 0.0, 0.0, 0.0)
            continue
        num_parts, num_points = struct.unpack("<ii", shp_bytes[rec_start + 36 : rec_start + 44])
        pts_off = rec_start + 44 + 4 * num_parts
        if num_points < 2 or pts_off + num_points * 16 > rec_start + content_len:
            yield (0.0, 0.0, 0.0, 0.0)
            continue
        lon_s, lat_s = struct.unpack("<dd", shp_bytes[pts_off : pts_off + 16])
        end_off = pts_off + (num_points - 1) * 16
        lon_e, lat_e = struct.unpack("<dd", shp_bytes[end_off : end_off + 16])
        yield (lat_s, lon_s, lat_e, lon_e)


def _ensure_tiger_columns(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(addr_ranges);").fetchall()}
    if "city_norm" not in cols:
        conn.execute("ALTER TABLE addr_ranges ADD COLUMN city_norm TEXT NOT NULL DEFAULT '';")
    if "zip5" not in cols:
        conn.execute("ALTER TABLE addr_ranges ADD COLUMN zip5 TEXT NOT NULL DEFAULT '';")
    if "source" not in cols:
        conn.execute("ALTER TABLE addr_ranges ADD COLUMN source TEXT NOT NULL DEFAULT 'osm';")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_addr_street_zip ON addr_ranges(street_norm, zip5);")
    conn.commit()


def import_county_zip(conn: sqlite3.Connection, zip_bytes: bytes) -> int:
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        dbf_name = next(n for n in zf.namelist() if n.lower().endswith(".dbf"))
        shp_name = next(n for n in zf.namelist() if n.lower().endswith(".shp"))
        dbf_data = zf.read(dbf_name)
        shp_data = zf.read(shp_name)

    batch: List[Tuple] = []
    inserted = 0
    sql = """
        INSERT INTO addr_ranges
        (street, street_norm, num_start, num_end, lat_start, lon_start, lat_end, lon_end, interp_type, city_norm, zip5, source)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'tiger');
    """

    for rec, (la_s, lo_s, la_e, lo_e) in zip(_iter_dbf_records(dbf_data), _iter_shp_endpoints(shp_data)):
        if la_s == 0.0 and lo_s == 0.0:
            continue
        fullname = rec.get("FULLNAME", "").strip()
        if not fullname:
            continue
        parsed = parse_us_address(street=fullname, state="WA")
        if not parsed.street_osm_full:
            continue

        for side, f_col, t_col, p_col, z_col in (
            ("L", "LFROMHN", "LTOHN", "PARITYL", "ZIPL"),
            ("R", "RFROMHN", "RTOHN", "PARITYR", "ZIPR"),
        ):
            s_raw = rec.get(f_col, "")
            e_raw = rec.get(t_col, "")
            if not (s_raw.isdigit() and e_raw.isdigit()):
                continue
            ns, ne = int(s_raw), int(e_raw)
            lat1, lon1, lat2, lon2 = la_s, lo_s, la_e, lo_e
            if ns > ne:
                ns, ne = ne, ns
                lat1, lon1, lat2, lon2 = la_e, lo_e, la_s, lo_s
            parity_raw = rec.get(p_col, "").upper()
            itype = "even" if parity_raw == "E" else ("odd" if parity_raw == "O" else "all")
            zip5 = rec.get(z_col, "")[:5]
            for s_norm in {parsed.street_osm_full, parsed.street_usps_short}:
                if s_norm:
                    batch.append((fullname, s_norm, ns, ne, lat1, lon1, lat2, lon2, itype, "", zip5))
            if len(batch) >= 10000:
                conn.executemany(sql, batch)
                conn.commit()
                inserted += len(batch)
                batch.clear()

    if batch:
        conn.executemany(sql, batch)
        conn.commit()
        inserted += len(batch)
    return inserted


def main() -> None:
    parser = argparse.ArgumentParser(description="Stream WA TIGER/Line ADDRFEAT into database.sqlite")
    parser.add_argument("--db", default="/app/data/database.sqlite")
    parser.add_argument("--counties", default=",".join(WA_PRIORITY_COUNTIES))
    parser.add_argument("--cache-dir", default="/tmp/tiger_wa")
    args = parser.parse_args()

    os.makedirs(args.cache_dir, exist_ok=True)
    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    _ensure_tiger_columns(conn)

    counties = [c.strip() for c in args.counties.split(",") if c.strip()]
    total = 0
    for fips in counties:
        zpath = os.path.join(args.cache_dir, f"tl_2024_{fips}_addrfeat.zip")
        if not os.path.isfile(zpath):
            url = TIGER_URL_TMPL.format(fips=fips)
            print(f"[TIGER] Downloading {url} ...")
            urllib.request.urlretrieve(url, zpath)
        with open(zpath, "rb") as f:
            cnt = import_county_zip(conn, f.read())
        print(f"[TIGER] County {fips}: inserted {cnt} address range rows")
        total += cnt
    conn.close()
    print(f"[TIGER] Done. Total rows inserted: {total}")


if __name__ == "__main__":
    main()
