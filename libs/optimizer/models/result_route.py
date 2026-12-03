from pydantic import AliasChoices, BaseModel, Field
from .result_waypoint import ResultWaypoint

class ResultRoute(BaseModel):
    route_id: str | None = None
    driver: str | None = None
    vehicle_type: str | None = None
    route_geometry: list[list[float]]
    optimized_waypoints: list[ResultWaypoint]
    # The optimizer emits per-route metrics as `total_*` (same names it uses for
    # the plan totals). Without these aliases the values are silently dropped and
    # the client falls back to a haversine estimate over `route_geometry`.
    distance_km: float | None = Field(
        default=None,
        validation_alias=AliasChoices("distance_km", "total_distance_km"),
    )
    duration_sec: float | None = Field(
        default=None,
        validation_alias=AliasChoices("duration_sec", "total_duration_sec"),
    )
    # Seconds of `duration_sec` spent serving stops; the rest is driving. Absent on results from an engine
    # that did not report it, and then the split is simply not shown.
    service_sec: float | None = Field(
        default=None,
        validation_alias=AliasChoices("service_sec", "total_service_sec"),
    )
    total_packages: int | None = None
    load_percentage: float | None = None
    route_volume_cm3: float | None = None
    executor_capacity_cm3: float | None = None
    avg_speed_kmh: float | None = None
    stops_per_hour: float | None = None
    duration_formatted: str | None = None
    duration_hours: float | None = None
    duration_minutes: float | None = None
    tw_stats: dict | None = None
    # How the optimizer routed this route: "length" (shortest path) or "travel_time". It may decide it on its own
    # (country graph), so whoever measures the plan later (the BKS referee) reads it from here, not from the request.
    weight_routes: str | None = None
