from pydantic import BaseModel

class DeliveriesQuantity(BaseModel):
    min: int | None = None
    max: int | None = None

class DistanceLimits(BaseModel):
    min_km: int | None = None
    max_km: int | None = None

class TimeLimits(BaseModel):
    min_minutes: float | None = None
    max_minutes: float | None = None

class MeasuredQuantity(BaseModel):
    value: float
    unit: str

class VehicleConsumption(BaseModel):
    value: float
    unit: str
    fuel_type: str

class PlanVehicle(BaseModel):
    type: str
    quantity: int
    deliveries_qty: DeliveriesQuantity | None = None
    distance_limits: DistanceLimits | None = None
    # This type's own limits for the Duration rule; they override rebalance.min/max_time_minutes_per_route.
    time_limits: TimeLimits | None = None
    max_volume: MeasuredQuantity | None = None
    max_weight: MeasuredQuantity | None = None
    consumption: VehicleConsumption | None = None
    priority_vehicle: int
    overflow_vehicle: bool | None = None
    # "bicycle" routes this type on the bike network with bike speeds; None = a car (the engine default).
    profile: str | None = None
    # Whether this type may turn around; overrides the plan's routing.uturn_policy. None = inherit the plan.
    allow_uturns: bool | None = None
    # Clock of this type's routes; each overrides the plan's routing.* key. None = inherit the plan.
    service_time_min: float | None = None
    avg_speed_kph: float | None = None
    use_graph_travel_time: bool | None = None
