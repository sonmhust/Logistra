from __future__ import annotations

from enum import Enum
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field


class ValidationSeverity(str, Enum):
    ERROR = "error"
    WARNING = "warning"


class ValidationIssue(BaseModel):
    sheet: str
    row: Optional[int] = None
    column: Optional[str] = None
    severity: ValidationSeverity = ValidationSeverity.ERROR
    error_code: str
    message: str


class LocationRow(BaseModel):
    location_id: str
    name: str = ""
    house_number: str = ""
    street: str = ""
    city: str = ""
    state: str = "WA"
    zip_code: str = ""
    lat: Optional[float] = None
    lon: Optional[float] = None
    location_type: str = "customer"
    notes: str = ""


class DepotRow(BaseModel):
    depot_id: str
    location_id: str
    name: str = ""
    open_time: str = "06:00"
    close_time: str = "22:00"
    open_time_s: int = 21600
    close_time_s: int = 79200


class VehicleRow(BaseModel):
    vehicle_id: str
    license_plate: str
    depot_id: str
    cap_weight_kg: float
    cap_volume_m3: float
    cap_pallets: float = 0.0
    cap_units: float = 0.0
    features: List[str] = Field(default_factory=list)
    shift_start: str = "07:00"
    shift_end: str = "19:00"
    shift_start_s: int = 25200
    shift_end_s: int = 68400
    fixed_cost: float = 100.0
    cost_per_km: float = 1.2
    cost_per_hour: float = 35.0
    max_distance_km: Optional[float] = None
    # Stage 4: Physical dimensions, axles, tolls & load-based fuel (optional, auto-inferred if None)
    height_m: Optional[float] = None
    length_m: Optional[float] = None
    empty_weight_kg: Optional[float] = None
    max_gross_weight_kg: Optional[float] = None
    axles: Optional[int] = None
    empty_fuel_l_per_km: Optional[float] = None
    load_fuel_l_per_ton_km: Optional[float] = None
    reefer_cost_per_hour: float = 0.0
    allow_tolls: bool = True


class OrderRow(BaseModel):
    order_id: str
    pickup_location_id: str
    delivery_location_id: str
    weight_kg: float
    volume_m3: float
    pallets: float = 0.0
    units: float = 0.0
    pickup_tw_start: str = "07:00"
    pickup_tw_end: str = "19:00"
    delivery_tw_start: str = "07:00"
    delivery_tw_end: str = "20:00"
    pickup_tw_start_s: int = 25200
    pickup_tw_end_s: int = 68400
    delivery_tw_start_s: int = 25200
    delivery_tw_end_s: int = 72000
    service_pickup_min: float = 10.0
    service_delivery_min: float = 10.0
    required_features: List[str] = Field(default_factory=list)
    priority: int = 1
    penalty_unserved: float = 500.0
    pickup_dock_fee_usd: float = 0.0
    delivery_dock_fee_usd: float = 0.0
    handling_fee_usd: float = 0.0


class OrderItemRow(BaseModel):
    order_id: str
    sku: str
    description: str = ""
    quantity: float
    unit_weight_kg: float
    unit_volume_m3: float
    handling_flags: List[str] = Field(default_factory=list)


class RulesConfig(BaseModel):
    reopt_interval_min: int = 15
    freeze_horizon_min: int = 30
    max_changes_per_vehicle_k: int = 2
    late_penalty_per_min: float = 5.0
    stability_penalty: float = 20.0
    auto_approve_delta_pct: float = 2.0
    fuel_price_per_l_usd: float = 1.15
    toll_payment_method: str = "good_to_go"
    legacy_cost_mode: bool = False
    raw: Dict[str, str] = Field(default_factory=dict)


class WorkbookImportResult(BaseModel):
    ok: bool
    issues: List[ValidationIssue] = Field(default_factory=list)
    locations: List[LocationRow] = Field(default_factory=list)
    depots: List[DepotRow] = Field(default_factory=list)
    vehicles: List[VehicleRow] = Field(default_factory=list)
    orders: List[OrderRow] = Field(default_factory=list)
    order_items: List[OrderItemRow] = Field(default_factory=list)
    rules: RulesConfig = Field(default_factory=RulesConfig)
    summary: Dict[str, Any] = Field(default_factory=dict)


class GeocodeTier(str, Enum):
    EXACT_PROVIDED = "EXACT_PROVIDED"
    DRIVER_CONFIRMED = "DRIVER_CONFIRMED"
    EXACT_POI_ADDRESS = "EXACT_POI_ADDRESS"
    INTERPOLATED_RANGE = "INTERPOLATED_RANGE"
    STREET_MIDPOINT = "STREET_MIDPOINT"
    REJECTED = "REJECTED"


class GeocodeConfidence(str, Enum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    NONE = "none"


class GeocodedLocation(BaseModel):
    location_id: str
    name: str = ""
    raw_address: str = ""
    normalized_address: str = ""
    city: str = ""
    state: str = ""
    zip_code: str = ""
    resolved_lat: Optional[float] = None
    resolved_lon: Optional[float] = None
    snapped_lat: Optional[float] = None
    snapped_lon: Optional[float] = None
    snap_dist_m: Optional[float] = None
    tier: GeocodeTier = GeocodeTier.REJECTED
    confidence: GeocodeConfidence = GeocodeConfidence.NONE
    needs_review: bool = False
    rejected: bool = False
    reject_reason: Optional[str] = None
    source_detail: str = ""
