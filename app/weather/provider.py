import json
import time
import urllib.request
import urllib.error
from abc import ABC, abstractmethod
from typing import Dict, List, Tuple


class WeatherProvider(ABC):
    """Interface nguồn dữ liệu thời tiết theo từng ô lưới (mm/h)."""

    @abstractmethod
    def fetch_precipitation(self, cell_centers: List[Tuple[int, float, float]]) -> Dict[int, float]:
        """Nhận danh sách (cell_id, center_lat, center_lon), trả về {cell_id: mm_per_hour}."""
        raise NotImplementedError


class FixtureProvider(WeatherProvider):
    """Đọc dữ liệu mưa giả lập từ file JSON (dùng cho test tái lập & demo offline)."""

    def __init__(self, fixture_path: str):
        self.fixture_path = fixture_path

    def fetch_precipitation(self, cell_centers: List[Tuple[int, float, float]]) -> Dict[int, float]:
        with open(self.fixture_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        default_mm = float(data.get("default_mm_h", 0.0))
        result: Dict[int, float] = {cid: default_mm for cid, _, _ in cell_centers}

        # Hỗ trợ cấu hình theo cell_id trực tiếp hoặc theo vùng bbox
        cell_overrides = data.get("cells", {})
        for k, val in cell_overrides.items():
            cid = int(k)
            if cid in result:
                result[cid] = float(val)

        for zone in data.get("zones", []):
            min_lat = float(zone["min_lat"])
            max_lat = float(zone["max_lat"])
            min_lon = float(zone["min_lon"])
            max_lon = float(zone["max_lon"])
            mm_h = float(zone["mm_h"])
            for cid, lat, lon in cell_centers:
                if min_lat <= lat <= max_lat and min_lon <= lon <= max_lon:
                    result[cid] = max(result[cid], mm_h)

        return result


class OpenMeteoProvider(WeatherProvider):
    """Lấy lượng mưa hiện tại/theo giờ từ Open-Meteo Forecast API (không cần API key)."""

    BASE_URL = "https://api.open-meteo.com/v1/forecast"

    def __init__(self, timeout_s: float = 5.0, max_retries: int = 2, batch_coords: int = 50):
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self.batch_coords = batch_coords

    def fetch_precipitation(self, cell_centers: List[Tuple[int, float, float]]) -> Dict[int, float]:
        result: Dict[int, float] = {}
        for i in range(0, len(cell_centers), self.batch_coords):
            chunk = cell_centers[i : i + self.batch_coords]
            lats = ",".join(f"{lat:.4f}" for _, lat, _ in chunk)
            lons = ",".join(f"{lon:.4f}" for _, _, lon in chunk)
            url = f"{self.BASE_URL}?latitude={lats}&longitude={lons}&current=precipitation&timezone=UTC"

            payload = self._get_with_retry(url)
            if isinstance(payload, list):
                for (cid, _, _), item in zip(chunk, payload):
                    mm = float(item.get("current", {}).get("precipitation", 0.0))
                    result[cid] = mm
            elif isinstance(payload, dict) and len(chunk) == 1:
                mm = float(payload.get("current", {}).get("precipitation", 0.0))
                result[chunk[0][0]] = mm
        return result

    def _get_with_retry(self, url: str):
        last_err = None
        for attempt in range(self.max_retries + 1):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "SoosleMap-Weather/1.0"})
                with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except (urllib.error.URLError, TimeoutError, ValueError) as exc:
                last_err = exc
                if attempt < self.max_retries:
                    time.sleep(0.3 * (2 ** attempt))
        raise RuntimeError(f"Open-Meteo fetch failed: {last_err}")
