from datetime import date, datetime, timezone
from typing import Any, Literal

from sqlalchemy import JSON
from sqlalchemy.types import TypeDecorator
from pydantic import ConfigDict, field_validator
from sqlmodel import SQLModel

from .enum import LengthUnit, TimeUnit, VolumeUnit, WeightUnit

class VehicleCapacityConfig(SQLModel):
    volume_max: int | None = None
    volume_unit: VolumeUnit | None = None
    weight_max: int | None = None
    weight_unit: WeightUnit | None = None

class VehicleRouteConfig(SQLModel):
    stops_min: int | None = None
    stops_max: int | None = None
    distance_min: float | None = None
    distance_max: float | None = None
    distance_unit: LengthUnit | None = None
    time_min: float | None = None
    time_max: float | None = None
    time_unit: TimeUnit | None = None
    # Saved fleets only: what time_max measures ("workday" = driving + time at the stops, "driving" = driving alone).
    # The web applies it to the plan when the fleet is picked; a run's own rule is rebalance.time.time_limit_basis.
    time_basis: Literal["workday", "driving"] | None = None

class VehicleBehaviorConfig(SQLModel):
    priority: int | None = None
    overflow_vehicle: bool | None = None

class VehicleClockConfig(SQLModel):
    """Per-vehicle clock and U-turn rule for this plan. Each field overrides the plan's routing.* (and the catalog's
    allow_uturns) for the routes of that vehicle; None inherits. The optimizer resolves route > vehicle > plan."""

    service_time_min: float | None = None
    avg_speed_kph: float | None = None
    use_graph_travel_time: bool | None = None
    allow_uturns: bool | None = None

    @field_validator("service_time_min", mode="before")
    @classmethod
    def _service_in_range(cls, value: Any) -> Any:
        try:
            return float(value) if value is not None and float(value) >= 0 else None
        except (TypeError, ValueError):
            return None

    @field_validator("avg_speed_kph", mode="before")
    @classmethod
    def _speed_in_range(cls, value: Any) -> Any:
        try:
            return float(value) if value is not None and float(value) >= 1 else None
        except (TypeError, ValueError):
            return None

class VehicleRunConfig(SQLModel):
    capacity: VehicleCapacityConfig | None = None
    route: VehicleRouteConfig | None = None
    behavior: VehicleBehaviorConfig | None = None
    routing: VehicleClockConfig | None = None

class FleetRunProfile(SQLModel):
    route: VehicleRouteConfig | None = None
    behavior: VehicleBehaviorConfig | None = None

class VehicleOverride(VehicleRunConfig):
    vehicle_id: str

class VehiclesConfig(SQLModel):
    defaults: VehicleRunConfig | None = None
    overrides: list[VehicleOverride] | None = None

class RebalanceByVolumeConfig(SQLModel):
    enabled: bool = True
    min_volume_capacity_ratio_vehicle_initial: float | None = None
    max_volume_capacity_ratio_vehicle_initial: float | None = None
    min_volume_capacity_ratio_vehicle: float | None = None
    max_volume_capacity_ratio_vehicle: float | None = None

class RebalanceBySizeConfig(SQLModel):
    enabled: bool = True

class RebalanceByWeightConfig(SQLModel):
    enabled: bool = True
    min_weight_capacity_ratio_vehicle: float | None = None
    max_weight_capacity_ratio_vehicle: float | None = None

class RebalanceByTimeConfig(SQLModel):
    enabled: bool = True
    min_time_minutes_per_route: float | None = None
    max_time_minutes_per_route: float | None = None
    # What the rule measures: "workday" (driving + time at the stops, the default) or "driving" (driving alone).
    time_limit_basis: Literal["workday", "driving"] | None = None

class RebalanceByDistanceConfig(SQLModel):
    enabled: bool = True
    min_distance_km_per_route: float | None = None
    max_distance_km_per_route: float | None = None

class RebalanceConfig(SQLModel):
    rebalance_by_volume: RebalanceByVolumeConfig | None = None
    rebalance_by_size: RebalanceBySizeConfig | None = None
    rebalance_by_weight: RebalanceByWeightConfig | None = None
    rebalance_by_time: RebalanceByTimeConfig | None = None
    rebalance_by_distance: RebalanceByDistanceConfig | None = None

class TimeWindowsConfig(SQLModel):
    early_tolerance_min: float | None = None
    late_tolerance_min: float | None = None

class ScheduleConfig(SQLModel):
    start_at: datetime | None = None
    respect_delivery_windows: bool | None = None
    time_windows: TimeWindowsConfig | None = None

class ClusteringConfig(SQLModel):
    """Client-editable clustering flags (server-owned keys stay in plan_engine_defaults)."""

    force_vehicles_fleet_match: bool | None = None

class RoutingConfig(SQLModel):
    """Client-editable routing overrides (whitelist in CLIENT_ROUTING_KEYS)."""

    service_time_min: float | None = None
    avg_speed_kph: float | None = None
    use_graph_travel_time: bool | None = None
    # "allow" | "no_uturn"; anything else is dropped so the engine default applies.
    uturn_policy: Literal["allow", "no_uturn"] | None = None

    # Where the route ends: "depot" (round trip, the default) | "last_stop" (open route, no way back) | "point"
    # (ends at route_end_point, e.g. another depot); anything else is dropped so the engine default (round trip) applies.
    route_end: Literal["depot", "last_stop", "point"] | None = None
    route_end_point: dict[str, float] | None = None
    # Long routes across cities: each city's stops in one pass (the engine only uses it on country routes).
    visit_zones_once: bool | None = None

    @field_validator("uturn_policy", mode="before")
    @classmethod
    def _known_uturn_policy(cls, value: Any) -> Any:
        return value if value in ("allow", "no_uturn") else None

    @field_validator("route_end", mode="before")
    @classmethod
    def _known_route_end(cls, value: Any) -> Any:
        return value if value in ("depot", "last_stop", "point") else None

    @field_validator("route_end_point", mode="before")
    @classmethod
    def _valid_end_point(cls, value: Any) -> Any:
        """{"lat", "lng"} inside the world; anything else is dropped (a "point" end without it comes back to the depot)."""
        try:
            lat, lng = float(value["lat"]), float(value["lng"])
        except (TypeError, KeyError, ValueError):
            return None
        return {"lat": lat, "lng": lng} if abs(lat) <= 90 and abs(lng) <= 180 else None

class LotConfig(SQLModel):
    model_config = ConfigDict(extra="ignore")

    vehicles: VehiclesConfig | None = None
    rebalance: RebalanceConfig | None = None
    schedule: ScheduleConfig | None = None
    clustering: ClusteringConfig | None = None
    routing: RoutingConfig | None = None
    zone: str | None = None

    def plan_date(self, fallback: date | None = None) -> str:
        if self.schedule and self.schedule.start_at:
            return as_utc(self.schedule.start_at).date().isoformat()
        return (fallback or date.today()).isoformat()

class LotConfigJSON(TypeDecorator):
    impl = JSON
    cache_ok = True

    def process_bind_param(self, value: Any, dialect) -> dict | None:
        if value is None:
            return None
        if isinstance(value, LotConfig):
            return value.model_dump(mode="json")
        if isinstance(value, dict):
            return config_to_lot_config(value).model_dump(mode="json")
        return LotConfig.model_validate(value).model_dump(mode="json")

    def process_result_value(self, value: Any, dialect) -> LotConfig | None:
        if value is None:
            return None
        return LotConfig.model_validate(value)

class FleetRunProfileJSON(TypeDecorator):
    impl = JSON
    cache_ok = True

    def process_bind_param(self, value: Any, dialect) -> dict | None:
        if value is None:
            return None
        if isinstance(value, FleetRunProfile):
            return value.model_dump(mode="json", exclude_none=True) or None
        return FleetRunProfile.model_validate(value).model_dump(mode="json", exclude_none=True) or None

    def process_result_value(self, value: Any, dialect) -> FleetRunProfile | None:
        if value is None:
            return None
        return FleetRunProfile.model_validate(value)

def config_to_lot_config(config: Any) -> LotConfig | None:
    if config is None:
        return None
    if isinstance(config, LotConfig):
        return config
    if isinstance(config, dict):
        from libs.plan_engine_defaults import strip_engine_keys_from_config

        config = strip_engine_keys_from_config(config)
    return LotConfig.model_validate(config)

def merge_lot_config(
    base: LotConfig | None,
    overlay: LotConfig | None,
) -> LotConfig | None:
    if overlay is None:
        return base
    merged = merge_config_data(
        base.model_dump(mode="json") if base else None,
        overlay.model_dump(mode="json"),
    )
    return LotConfig.model_validate(merged) if merged else None

def merge_config_data(base: dict | None, overlay: dict | None) -> dict | None:
    if overlay is None:
        return base
    if not base:
        return {k: v for k, v in overlay.items() if v is not None}
    out = dict(base)
    for key, val in overlay.items():
        if val is None:
            continue
        if key in out and isinstance(out[key], dict) and isinstance(val, dict):
            out[key] = merge_config_data(out[key], val)
        else:
            out[key] = val
    return out

def as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)