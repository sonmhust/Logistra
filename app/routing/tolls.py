from __future__ import annotations

import datetime as dt
import os
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import yaml

SEATTLE_TZ = ZoneInfo("America/Los_Angeles")
DEFAULT_TOLLS_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "config",
    "wsdot_tolls.yaml",
)

GANTRY_NAMES: Dict[int, str] = {
    1: "SR-520 Evergreen Point Floating Bridge",
    2: "SR-99 Alaskan Way Tunnel",
    3: "Tacoma Narrows Bridge (SR-16 Eastbound)",
    4: "I-405 Express Toll Lanes",
    5: "SR-167 HOT Lanes",
    255: "OSM Toll Road",
}

# Tham số mặc định theo hạng xe (EPA / NREL / NACFE)
DEFAULT_CLASS_SPECS: Dict[str, Dict[str, Any]] = {
    "van_light": {
        "height_m": 2.40,
        "length_m": 5.50,
        "empty_weight_kg": 2200.0,
        "gross_weight_kg": 3500.0,
        "axles": 2,
        "is_hgv": False,
        "empty_fuel_l_per_km": 0.11,
        "load_fuel_l_per_ton_km": 0.009,
        "cost_per_hour_usd": 30.0,
        "wear_cost_per_km_usd": 0.12,
    },
    "box_truck": {
        "height_m": 3.80,
        "length_m": 8.50,
        "empty_weight_kg": 5500.0,
        "gross_weight_kg": 12000.0,
        "axles": 2,
        "is_hgv": True,
        "empty_fuel_l_per_km": 0.22,
        "load_fuel_l_per_ton_km": 0.012,
        "cost_per_hour_usd": 38.0,
        "wear_cost_per_km_usd": 0.18,
    },
    "heavy_semi": {
        "height_m": 4.15,
        "length_m": 16.50,
        "empty_weight_kg": 14000.0,
        "gross_weight_kg": 36000.0,
        "axles": 5,
        "is_hgv": True,
        "empty_fuel_l_per_km": 0.32,
        "load_fuel_l_per_ton_km": 0.015,
        "cost_per_hour_usd": 48.0,
        "wear_cost_per_km_usd": 0.25,
    },
}

PROFILE_ALIASES = {
    "car": "van_light",
    "van": "van_light",
    "car_van": "van_light",
    "van_light": "van_light",
    "medium_truck": "box_truck",
    "box_truck": "box_truck",
    "truck": "box_truck",
    "heavy_truck": "heavy_semi",
    "heavy_semi": "heavy_semi",
    "semi": "heavy_semi",
}


class WsdotTollSchedule:
    def __init__(self, config_path: str = DEFAULT_TOLLS_PATH):
        self.config_path = config_path
        self.data: Dict[str, Any] = {}
        if os.path.exists(config_path):
            with open(config_path, "r", encoding="utf-8") as f:
                self.data = yaml.safe_load(f) or {}

    @property
    def default_payment_method(self) -> str:
        return str(self.data.get("default_payment_method", "good_to_go")).lower()

    def get_gantry_2axle_cents(
        self,
        when: Optional[dt.datetime] = None,
        payment_method: Optional[str] = None,
    ) -> List[int]:
        table = [0] * 256
        if when is None:
            local_dt = dt.datetime.now(SEATTLE_TZ)
        elif when.tzinfo is None:
            local_dt = when.replace(tzinfo=SEATTLE_TZ)
        else:
            local_dt = when.astimezone(SEATTLE_TZ)

        hour = local_dt.hour
        is_weekend = local_dt.weekday() >= 5
        pay = (payment_method or self.default_payment_method).lower()

        default_osm = float(self.data.get("default_osm_toll_usd", 2.50))
        table[255] = int(round(default_osm * 100.0))

        for g in self.data.get("gantries", []):
            gid = int(g.get("id", 0))
            if not (1 <= gid < 256):
                continue
            rates = g.get("rates_2axle_usd", {})
            gtg = rates.get("good_to_go", {})
            sched = gtg.get("weekend" if is_weekend else "weekday", [])
            usd = 0.0
            for slot in sched:
                if int(slot.get("start_hour", 0)) <= hour < int(slot.get("end_hour", 24)):
                    usd = float(slot.get("usd", 0.0))
                    break
            if pay == "pay_by_mail" and usd > 0.0:
                usd += float(rates.get("pay_by_mail_surcharge_usd", 2.00))
            table[gid] = int(round(usd * 100.0))
        return table

    def describe_gantries(
        self,
        gantry_ids: List[int],
        axles: int = 2,
        when: Optional[dt.datetime] = None,
        payment_method: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        cents_table = self.get_gantry_2axle_cents(when=when, payment_method=payment_method)
        mult = max(1.0, float(axles) / 2.0)
        out: List[Dict[str, Any]] = []
        for gid in gantry_ids:
            g_int = int(gid)
            if g_int <= 0 or g_int >= 256:
                continue
            usd = round((cents_table[g_int] * mult) / 100.0, 2)
            out.append({
                "gantry_id": g_int,
                "name": GANTRY_NAMES.get(g_int, f"Gantry {g_int}"),
                "toll_usd": usd,
            })
        return out


def anchor_toll_datetime(shift_time_s: Optional[float] = None) -> dt.datetime:
    """Neo mốc giờ tra biểu phí cầu đường WSDOT theo giờ bắt đầu ca lập lịch (mặc định 07:00)
    trên ngày hiện tại ở múi giờ Seattle để khóa băm hồ sơ xe không bị lệch khi đồng hồ thực bước qua phút :00."""
    sec = 25200.0 if shift_time_s is None else float(shift_time_s)
    hour = int((max(0.0, sec) // 3600.0) % 24)
    now_local = dt.datetime.now(SEATTLE_TZ)
    return now_local.replace(hour=hour, minute=0, second=0, microsecond=0)


def infer_vehicle_defaults(cap_weight_kg: float, features: Optional[List[str]] = None) -> Dict[str, Any]:
    feats = {f.strip().lower() for f in (features or []) if f and f.strip()}
    if cap_weight_kg >= 10000.0 or "heavy" in feats or "semi" in feats:
        base = dict(DEFAULT_CLASS_SPECS["heavy_semi"])
    elif cap_weight_kg >= 2500.0 or "box_truck" in feats or "truck" in feats or "hgv" in feats:
        base = dict(DEFAULT_CLASS_SPECS["box_truck"])
    else:
        base = dict(DEFAULT_CLASS_SPECS["van_light"])
    base["is_hazmat"] = ("hazmat" in feats)
    return base


def build_cpp_routing_profile(
    routing_engine: Any,
    toll_schedule: Optional[WsdotTollSchedule] = None,
    *,
    profile_name: Optional[str] = None,
    height_m: Optional[float] = None,
    gross_weight_kg: Optional[float] = None,
    length_m: Optional[float] = None,
    axles: Optional[int] = None,
    is_hgv: Optional[bool] = None,
    is_hazmat: bool = False,
    avoid_tolls: bool = False,
    cost_per_hour_usd: Optional[float] = None,
    empty_fuel_l_per_km: Optional[float] = None,
    fuel_price_per_l_usd: float = 1.15,
    wear_cost_per_km_usd: Optional[float] = None,
    when: Optional[dt.datetime] = None,
    payment_method: Optional[str] = None,
    profile_id: int = 0,
) -> Any:
    key = PROFILE_ALIASES.get((profile_name or "van_light").strip().lower(), "van_light")
    spec = DEFAULT_CLASS_SPECS[key]

    h_m = float(height_m if height_m is not None else spec["height_m"])
    w_kg = float(gross_weight_kg if gross_weight_kg is not None else spec["gross_weight_kg"])
    l_m = float(length_m if length_m is not None else spec["length_m"])
    ax = int(axles if axles is not None else spec["axles"])
    hgv = bool(is_hgv if is_hgv is not None else (spec["is_hgv"] or w_kg > 3500.0))

    p = routing_engine.RoutingVehicleProfile()
    p.profile_id = int(profile_id)
    p.height_cm = max(100, int(round(h_m * 100.0)))
    p.gross_weight_100kg = max(1, int(round(w_kg / 100.0)))
    p.length_cm = max(200, int(round(l_m * 100.0)))
    p.axles = max(2, ax)
    p.is_hgv = hgv
    p.is_hazmat = bool(is_hazmat)
    p.avoid_tolls = bool(avoid_tolls)
    p.allow_dest_only = True
    p.cost_per_hour_usd = float(cost_per_hour_usd if cost_per_hour_usd is not None else spec["cost_per_hour_usd"])
    p.empty_fuel_l_per_km = float(empty_fuel_l_per_km if empty_fuel_l_per_km is not None else spec["empty_fuel_l_per_km"])
    p.fuel_price_per_l_usd = float(fuel_price_per_l_usd)
    p.wear_cost_per_km_usd = float(wear_cost_per_km_usd if wear_cost_per_km_usd is not None else spec["wear_cost_per_km_usd"])
    sched = toll_schedule or WsdotTollSchedule()
    p.gantry_2axle_cents = sched.get_gantry_2axle_cents(when=when, payment_method=payment_method)
    return p


def _quantize_height_cm(h_cm: int) -> int:
    for tier in (260, 380, 415):
        if h_cm <= tier:
            return tier
    return 450


def _quantize_weight_100kg(w_100kg: int) -> int:
    for tier in (35, 45, 120, 260, 360):
        if w_100kg <= tier:
            return tier
    return 450


def profile_signature_for_vehicle(v: Any, fuel_price_per_l_usd: float = 1.15) -> Tuple[Any, ...]:
    defaults = infer_vehicle_defaults(float(getattr(v, "cap_weight_kg", 1500.0)), getattr(v, "features", []))
    h_m = float(getattr(v, "height_m", None) or defaults["height_m"])
    l_m = float(getattr(v, "length_m", None) or defaults["length_m"])
    empty_kg = float(getattr(v, "empty_weight_kg", None) or defaults["empty_weight_kg"])
    max_gross_kg = float(getattr(v, "max_gross_weight_kg", None) or (empty_kg + float(v.cap_weight_kg)))
    axles = int(getattr(v, "axles", None) or defaults["axles"])
    is_hazmat = bool(defaults["is_hazmat"] or ("hazmat" in [f.lower() for f in getattr(v, "features", [])]))
    allow_tolls = bool(getattr(v, "allow_tolls", True))
    return (
        _quantize_height_cm(int(round(h_m * 100.0))),
        _quantize_weight_100kg(int(round(max_gross_kg / 100.0))),
        2 if axles <= 2 else (3 if axles <= 4 else 5),
        max_gross_kg > 3500.0 or bool(defaults["is_hgv"]),
        is_hazmat,
        not allow_tolls,
    )
