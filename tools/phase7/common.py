"""Shared utilities, Phase 5 WeatherGrid replica, HTTP retry helpers, and constants for Phase 7."""

from __future__ import annotations

import json
import math
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Iterable, Optional, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import yaml

SEATTLE_TZ = ZoneInfo("America/Los_Angeles")
UTC_TZ = ZoneInfo("UTC")

# 0.1° WeatherGrid khớp ĐÚNG lưới server đang chạy.
# app/main.py dựng lưới bằng WeatherGrid.build(cch_ctx.min_lat, cch_ctx.max_lat, cch_ctx.min_lon, cch_ctx.max_lon, 0.1),
# trong đó min/max là tọa độ nhỏ nhất/lớn nhất của các node trong data/cch_topo.bin.
# Giá trị dưới đây đọc trực tiếp từ data/cch_topo.bin (13.041.430 node) -> 36 hàng x 79 cột = 2.844 ô.
# (Giai đoạn 1 từng dùng nhầm khung 45.5/49.0/-124.8/-116.9 = 2.765 ô của bài test C++ Phase 5.)
# tests/test_phase7_data.py kiểm tra lại các hằng số này với data/cch_topo.bin khi file có mặt.
WA_MIN_LAT = 45.5343205
WA_MAX_LAT = 49.0725455
WA_MIN_LON = -124.7370417
WA_MAX_LON = -116.8549539
WA_CELL_DEG = 0.1
RUNTIME_GRID_ROWS = 36
RUNTIME_GRID_COLS = 79

ROAD_CLASSES = (
    "motorway_trunk",
    "primary_secondary",
    "tertiary_residential",
    "other",
)

ALPHA_MIN = 0.5
ALPHA_MAX = 5.0

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) SoosleMap-Phase7/1.0"


class ManualDownloadRequiredError(RuntimeError):
    """Raised when an external data source blocks automated download and requires manual fetch."""

    def __init__(self, source_name: str, web_url: str, target_filename: str, detail: str = ""):
        self.source_name = source_name
        self.web_url = web_url
        self.target_filename = target_filename
        msg = (
            f"\n[MANUAL DOWNLOAD REQUIRED] Nguồn '{source_name}' không thể tải tự động ({detail}).\n"
            f"  -> Trang web cần mở : {web_url}\n"
            f"  -> Lưu thành file   : {target_filename}\n"
        )
        super().__init__(msg)


@dataclass(frozen=True)
class CellBBox:
    cell_id: int
    min_lat: float
    min_lon: float
    max_lat: float
    max_lon: float
    center_lat: float
    center_lon: float


class WeatherGridPy:
    """Exact Python replica of C++ WeatherGrid (include/routing/weather_grid.h)."""

    def __init__(
        self,
        min_lat: float = WA_MIN_LAT,
        max_lat: float = WA_MAX_LAT,
        min_lon: float = WA_MIN_LON,
        max_lon: float = WA_MAX_LON,
        cell_size_deg: float = WA_CELL_DEG,
    ):
        self.cell_size_deg = float(cell_size_deg) if cell_size_deg > 1e-5 else 0.1
        self.min_lat = float(min_lat)
        self.max_lat = float(max(max_lat, self.min_lat + self.cell_size_deg))
        self.min_lon = float(min_lon)
        self.max_lon = float(max(max_lon, self.min_lon + self.cell_size_deg))
        # Match C++ std::ceil((max - min) / step) avoiding tiny float drift at exact multiples
        raw_r = (self.max_lat - self.min_lat) / self.cell_size_deg
        raw_c = (self.max_lon - self.min_lon) / self.cell_size_deg
        self.rows = max(1, int(math.ceil(round(raw_r, 9))))
        self.cols = max(1, int(math.ceil(round(raw_c, 9))))

    @classmethod
    def build(
        cls,
        min_lat: float = WA_MIN_LAT,
        max_lat: float = WA_MAX_LAT,
        min_lon: float = WA_MIN_LON,
        max_lon: float = WA_MAX_LON,
        cell_size_deg: float = WA_CELL_DEG,
    ) -> "WeatherGridPy":
        return cls(min_lat, max_lat, min_lon, max_lon, cell_size_deg)

    def num_cells(self) -> int:
        return self.rows * self.cols

    def in_bounds(self, lat: float, lon: float) -> bool:
        return (self.min_lat <= lat <= self.max_lat) and (self.min_lon <= lon <= self.max_lon)

    def get_cell_id(self, lat: float, lon: float) -> int:
        if self.rows == 0 or self.cols == 0:
            return 0
        # Add 1e-12 epsilon only against exact binary representation drift like (45.6 - 45.5)/0.1 = 0.9999999999999716
        r = int(math.floor((float(lat) - self.min_lat) / self.cell_size_deg + 1e-12))
        c = int(math.floor((float(lon) - self.min_lon) / self.cell_size_deg + 1e-12))
        r = max(0, min(self.rows - 1, r))
        c = max(0, min(self.cols - 1, c))
        return r * self.cols + c

    def get_cell_ids_vec(self, lats: np.ndarray, lons: np.ndarray) -> np.ndarray:
        lats_arr = np.asarray(lats, dtype=np.float64)
        lons_arr = np.asarray(lons, dtype=np.float64)
        r = np.floor((lats_arr - self.min_lat) / self.cell_size_deg + 1e-12).astype(np.int64)
        c = np.floor((lons_arr - self.min_lon) / self.cell_size_deg + 1e-12).astype(np.int64)
        r = np.clip(r, 0, self.rows - 1)
        c = np.clip(c, 0, self.cols - 1)
        return (r * self.cols + c).astype(np.int32)

    def get_cell_bbox(self, cell_id: int) -> CellBBox:
        cid = max(0, min(self.num_cells() - 1, int(cell_id)))
        r = cid // self.cols
        c = cid % self.cols
        min_la = self.min_lat + r * self.cell_size_deg
        max_la = min_la + self.cell_size_deg
        min_lo = self.min_lon + c * self.cell_size_deg
        max_lo = min_lo + self.cell_size_deg
        return CellBBox(
            cell_id=cid,
            min_lat=min_la,
            min_lon=min_lo,
            max_lat=max_la,
            max_lon=max_lo,
            center_lat=0.5 * (min_la + max_la),
            center_lon=0.5 * (min_lo + max_lo),
        )


def read_cch_topo_bounds(topo_path: str = "data/cch_topo.bin") -> Tuple[float, float, float, float]:
    """Read (min_lat, max_lat, min_lon, max_lon) of all nodes in cch_topo.bin, same as loadCCHContext() in C++."""
    import struct

    with open(topo_path, "rb") as f:
        hdr = f.read(32)
        magic, _ver, n_nodes, _m, _lt, _ml, _nt = struct.unpack("<4s5IQ", hdr)
        if magic != b"CCHT":
            raise ValueError(f"Not a CCH topology file: {topo_path}")
        lat = np.fromfile(f, dtype=np.float64, count=n_nodes)
        lon = np.fromfile(f, dtype=np.float64, count=n_nodes)
    return float(lat.min()), float(lat.max()), float(lon.min()), float(lon.max())


def compute_alpha(
    free_flow_speed: np.ndarray | float,
    actual_speed: np.ndarray | float,
    min_alpha: float = ALPHA_MIN,
    max_alpha: float = ALPHA_MAX,
) -> np.ndarray | float:
    """Compute travel time multiplier alpha = free_flow / actual, safely handling <=0 and clamping to [0.5, 5.0]."""
    is_scalar = np.isscalar(free_flow_speed) and np.isscalar(actual_speed)
    ff = np.asarray(free_flow_speed, dtype=np.float64)
    act = np.asarray(actual_speed, dtype=np.float64)

    valid = np.isfinite(ff) & np.isfinite(act) & (ff > 0.0) & (act > 0.0)
    out = np.full(np.broadcast_shapes(ff.shape, act.shape), np.nan, dtype=np.float64)
    ff_b, act_b = np.broadcast_arrays(ff, act)
    out[valid] = np.clip(ff_b[valid] / act_b[valid], min_alpha, max_alpha)
    if is_scalar:
        return float(out.item())
    return out


def load_literature_factors(path: str = "config/phase7_literature_factors.yaml") -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def http_get_bytes(
    url: str,
    headers: Optional[dict] = None,
    timeout: float = 45.0,
    max_retries: int = 5,
    backoff_base: float = 2.0,
) -> Tuple[bytes, dict]:
    """HTTP GET with retries, Retry-After handling for 429, and SSL/connection resilience."""
    hdrs = {"User-Agent": USER_AGENT}
    if headers:
        hdrs.update(headers)

    last_err: Optional[Exception] = None
    for attempt in range(max_retries):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return resp.read(), resp_headers
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 429:
                ra = e.headers.get("Retry-After") if e.headers else None
                wait_s = float(ra) if (ra and ra.isdigit()) else min(60.0, backoff_base * (2 ** (attempt + 1)))
                time.sleep(wait_s)
                continue
            if e.code in (500, 502, 503, 504) and attempt < max_retries - 1:
                time.sleep(backoff_base * (attempt + 1))
                continue
            raise
        except Exception as e:
            last_err = e
            if attempt < max_retries - 1:
                time.sleep(backoff_base * (attempt + 1))
                continue
            raise
    raise RuntimeError(f"Failed to GET {url}: {last_err}")


def http_get_json(url: str, timeout: float = 45.0, max_retries: int = 5) -> Any:
    raw, _ = http_get_bytes(url, timeout=timeout, max_retries=max_retries)
    return json.loads(raw.decode("utf-8"))


def atomic_write_bytes(path: str, content: bytes) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "wb") as f:
        f.write(content)
    os.replace(tmp, path)
