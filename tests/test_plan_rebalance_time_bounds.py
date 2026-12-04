"""Duration card 0/60 must beat fleet catalog, stale time-branch, and PlanRebalance 0/420."""

from types import SimpleNamespace

from libs.lot_plan_adapter import build_plan_rebalance
from models.enum import TimeUnit
from models.lot_config import (
    LotConfig,
    RebalanceByTimeConfig,
    RebalanceConfig,
    VehicleRouteConfig,
    VehicleRunConfig,
    VehiclesConfig,
)


def _lot_db(*, route_time_min=None, route_time_max=None, route_time_unit=TimeUnit.MINUTE):
    return SimpleNamespace(
        route_time_min=route_time_min,
        route_time_max=route_time_max,
        route_time_unit=route_time_unit,
    )


def _fleet_defaults(time_min=60, time_max=90, unit=TimeUnit.MINUTE) -> VehiclesConfig:
    return VehiclesConfig(
        defaults=VehicleRunConfig(
            route=VehicleRouteConfig(
                time_min=time_min,
                time_max=time_max,
                time_unit=unit,
            )
        )
    )


def test_lot_route_limits_zero_sixty_beat_fleet_defaults():
    lot_config = LotConfig(vehicles=_fleet_defaults())
    rebalance = build_plan_rebalance(
        lot_config,
        _lot_db(route_time_min=0, route_time_max=60),
    )
    assert rebalance.min_time_minutes_per_route == 0
    assert rebalance.max_time_minutes_per_route == 60


def test_lot_route_limits_beat_stale_time_branch_and_fleet():
    """UI 0/60 on the lot must not be replaced by branch 360 or fleet 6h."""
    lot_config = LotConfig(
        rebalance=RebalanceConfig(
            rebalance_by_time=RebalanceByTimeConfig(
                enabled=True,
                min_time_minutes_per_route=0,
                max_time_minutes_per_route=360,
            )
        ),
        vehicles=_fleet_defaults(time_min=6, time_max=6, unit=TimeUnit.HOUR),
    )
    rebalance = build_plan_rebalance(
        lot_config,
        _lot_db(route_time_min=0, route_time_max=60),
    )
    assert rebalance.rebalance_by_time is True
    assert rebalance.min_time_minutes_per_route == 0
    assert rebalance.max_time_minutes_per_route == 60


def test_time_branch_beats_fleet_when_lot_has_no_time_bounds():
    lot_config = LotConfig(
        rebalance=RebalanceConfig(
            rebalance_by_time=RebalanceByTimeConfig(
                enabled=True,
                min_time_minutes_per_route=0,
                max_time_minutes_per_route=60,
            )
        ),
        vehicles=_fleet_defaults(),
    )
    rebalance = build_plan_rebalance(lot_config, _lot_db())
    assert rebalance.rebalance_by_time is True
    assert rebalance.min_time_minutes_per_route == 0
    assert rebalance.max_time_minutes_per_route == 60


def test_fleet_six_hours_fills_when_lot_and_branch_omit_max():
    lot_config = LotConfig(
        rebalance=RebalanceConfig(
            rebalance_by_time=RebalanceByTimeConfig(
                enabled=True,
                min_time_minutes_per_route=0,
            )
        ),
        vehicles=_fleet_defaults(time_min=1, time_max=6, unit=TimeUnit.HOUR),
    )
    rebalance = build_plan_rebalance(lot_config, _lot_db())
    assert rebalance.min_time_minutes_per_route == 0
    assert rebalance.max_time_minutes_per_route == 360


def test_fleet_defaults_fill_when_lot_has_no_time_bounds():
    lot_config = LotConfig(vehicles=_fleet_defaults())
    rebalance = build_plan_rebalance(lot_config, _lot_db())
    assert rebalance.min_time_minutes_per_route == 60
    assert rebalance.max_time_minutes_per_route == 90


def _link(vid, name, qty, time_max=None):
    from types import SimpleNamespace as NS
    profile = {"route": {"time_max": time_max, "time_unit": "MINUTE"}} if time_max is not None else None
    return NS(vehicle=NS(id=vid, name=name), quantity=qty, alias=None, run_profile=profile)


def test_per_vehicle_time_max_reaches_engine_as_strictest():
    """Camioneta 360 / bicicleta 300 per vehicle and no Duration card: the engine gets 300, not 60/480."""
    from libs.lot_plan_adapter import vehicle_time_bounds
    from models.lot_config import VehicleOverride
    links = [_link(1, "Camioneta", 15, 360), _link(2, "bicicleta", 8)]
    lot_config = LotConfig(vehicles=VehiclesConfig(overrides=[
        VehicleOverride(vehicle_id="bicicleta", route=VehicleRouteConfig(time_max=300, time_unit=TimeUnit.MINUTE))]))
    bounds = vehicle_time_bounds(links, lot_config)
    assert bounds == (None, 300)
    rebalance = build_plan_rebalance(lot_config, _lot_db(), bounds)
    assert rebalance.max_time_minutes_per_route == 300


def test_each_vehicle_type_travels_with_its_own_time_limits():
    from libs.lot_plan_adapter import _time_limits
    on = RebalanceConfig(rebalance_by_time=RebalanceByTimeConfig(enabled=True))

    def wire(time_max, unit=TimeUnit.MINUTE, lot=None, rebalance=on):
        route = VehicleRouteConfig(time_max=time_max, time_unit=unit) if time_max is not None else None
        limits = _time_limits(route, lot or _lot_db(), LotConfig(rebalance=rebalance))
        return limits.model_dump(exclude_none=True) if limits else None

    assert wire(360) == {"min_minutes": 0, "max_minutes": 360} and wire(5, TimeUnit.HOUR)["max_minutes"] == 300
    assert wire(None) == {"min_minutes": 0, "max_minutes": 420}  # the defaults, not the strictest of the other types
    assert wire(360, lot=_lot_db(route_time_max=420)) == {"min_minutes": 0}  # the Duration card is for every vehicle
    assert wire(360, rebalance=RebalanceConfig(rebalance_by_time=RebalanceByTimeConfig(enabled=False))) is None
    assert wire(360, rebalance=None) is None
    own = _time_limits(VehicleRouteConfig(time_min=2, time_unit=TimeUnit.HOUR), _lot_db(), LotConfig(rebalance=on))
    assert (own.min_minutes, own.max_minutes) == (120, 420)


def test_duration_card_still_beats_per_vehicle_time():
    from libs.lot_plan_adapter import vehicle_time_bounds
    links = [_link(1, "Camioneta", 15, 360)]
    lot_config = LotConfig()
    rebalance = build_plan_rebalance(lot_config, _lot_db(route_time_max=420), vehicle_time_bounds(links, lot_config))
    assert rebalance.max_time_minutes_per_route == 420


def test_driving_only_basis_reaches_the_engine_and_the_workday_default_is_not_sent():
    def rebalance_for(basis):
        lot_config = LotConfig(
            rebalance=RebalanceConfig(
                rebalance_by_time=RebalanceByTimeConfig(enabled=True, max_time_minutes_per_route=300, time_limit_basis=basis)
            ),
            vehicles=_fleet_defaults(),
        )
        return build_plan_rebalance(lot_config, _lot_db())

    assert rebalance_for("driving").time_limit_basis == "driving"
    assert rebalance_for("driving").max_time_minutes_per_route == 300
    for basis in ("workday", None):
        assert rebalance_for(basis).time_limit_basis is None
        assert "time_limit_basis" not in rebalance_for(basis).model_dump(exclude_none=True)
