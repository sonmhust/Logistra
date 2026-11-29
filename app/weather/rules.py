import os
import time
from typing import Dict, List, Optional, Tuple


DEFAULT_RULES = {
    "thresholds_mm_h": {
        "light": 0.1,
        "moderate": 2.5,
        "heavy": 7.6,
        "extreme": 50.0,
    },
    "hysteresis_cycles": 2,
    "stale_timeout_minutes": 60,
    "speed_multipliers": {
        "motorway_trunk": {"none": 1.00, "light": 0.97, "moderate": 0.92, "heavy": 0.85, "extreme": 0.75},
        "primary_secondary": {"none": 1.00, "light": 0.95, "moderate": 0.88, "heavy": 0.78, "extreme": 0.65},
        "tertiary_residential": {"none": 1.00, "light": 0.95, "moderate": 0.87, "heavy": 0.75, "extreme": 0.60},
        "flood_prone": {"none": 1.00, "light": 1.00, "moderate": 0.80, "heavy": 0.40, "extreme": "closed"},
    },
}

RAIN_LEVELS = ("none", "light", "moderate", "heavy", "extreme")


def classify_rain(mm_h: float, thresholds: dict) -> str:
    if mm_h < thresholds["light"]:
        return "none"
    if mm_h < thresholds["moderate"]:
        return "light"
    if mm_h < thresholds["heavy"]:
        return "moderate"
    if mm_h < thresholds["extreme"]:
        return "heavy"
    return "extreme"


class WeatherRuleEngine:
    """Quản lý chuyển đổi lượng mưa (mm/h) -> hệ số tốc độ theo bảng quy tắc + hysteresis."""

    def __init__(self, rules: Optional[dict] = None):
        self.rules = rules or DEFAULT_RULES
        self.thresholds = self.rules["thresholds_mm_h"]
        self.hysteresis_cycles = int(self.rules.get("hysteresis_cycles", 2))
        self.stale_timeout_s = float(self.rules.get("stale_timeout_minutes", 60)) * 60.0

        # Trạng thái hiện hành & bộ đếm hysteresis cho từng cell_id
        self.cell_mm: Dict[int, float] = {}
        self.cell_level: Dict[int, str] = {}
        self.pending_level: Dict[int, Tuple[str, int]] = {}
        self.last_success_unix: float = 0.0
        self.stale: bool = False

    def update(self, new_mm_by_cell: Dict[int, float], now_unix: Optional[float] = None) -> bool:
        """Cập nhật lượng mưa mới với hysteresis (>= 2 chu kỳ mới đổi bậc). Trả True nếu có ô đổi bậc."""
        now = now_unix if now_unix is not None else time.time()
        self.last_success_unix = now
        self.stale = False
        changed = False

        for cid, mm in new_mm_by_cell.items():
            self.cell_mm[cid] = mm
            raw_lvl = classify_rain(mm, self.thresholds)
            cur_lvl = self.cell_level.get(cid)

            if cur_lvl is None:
                # Lần đầu khởi tạo: nhận luôn bậc mới
                self.cell_level[cid] = raw_lvl
                self.pending_level.pop(cid, None)
                changed = True
                continue

            if raw_lvl == cur_lvl:
                self.pending_level.pop(cid, None)
                continue

            prev_pend, cnt = self.pending_level.get(cid, (raw_lvl, 0))
            if prev_pend == raw_lvl:
                cnt += 1
            else:
                cnt = 1

            if cnt >= self.hysteresis_cycles:
                self.cell_level[cid] = raw_lvl
                self.pending_level.pop(cid, None)
                changed = True
            else:
                self.pending_level[cid] = (raw_lvl, cnt)

        return changed

    def check_stale(self, now_unix: Optional[float] = None) -> bool:
        if self.last_success_unix <= 0.0:
            return False
        now = now_unix if now_unix is not None else time.time()
        self.stale = (now - self.last_success_unix) > self.stale_timeout_s
        return self.stale

    def get_speed_multiplier(self, road_class: str, rain_level: str) -> Tuple[float, bool]:
        """Trả (speed_mult, is_closed). Đảm bảo weather_time_mult = 1/speed_mult nằm trong [1, 5]."""
        table = self.rules["speed_multipliers"].get(
            road_class, self.rules["speed_multipliers"]["tertiary_residential"]
        )
        val = table.get(rain_level, 1.0)
        if val == "closed":
            return (0.0, True)
        mult = float(val)
        # Giới hạn time_mult = 1 / speed_mult trong [1.0, 5.0] => speed_mult trong [0.2, 1.0]
        mult = max(0.2, min(1.0, mult))
        return (mult, False)

    def to_geojson(self, grid) -> dict:
        features = []
        n_cells = grid.num_cells()
        for cid in range(n_cells):
            mm = self.cell_mm.get(cid, 0.0)
            lvl = self.cell_level.get(cid, "none")
            if mm <= 0.0 and lvl == "none":
                continue  # Chỉ xuất các ô có dữ liệu/mưa để GeoJSON gọn nhẹ
            box = grid.get_cell_bbox(cid)
            sp_primary, closed_flood = self.get_speed_multiplier("primary_secondary", lvl)
            features.append({
                "type": "Feature",
                "properties": {
                    "cell_id": cid,
                    "mm_h": round(mm, 2),
                    "rain_level": lvl,
                    "primary_speed_mult": sp_primary,
                    "flood_closed": closed_flood,
                },
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[
                        [box.min_lon, box.min_lat],
                        [box.max_lon, box.min_lat],
                        [box.max_lon, box.max_lat],
                        [box.min_lon, box.max_lat],
                        [box.min_lon, box.min_lat],
                    ]],
                },
            })
        return {"type": "FeatureCollection", "features": features}
